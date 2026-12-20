"""
Async Pico client.

- Listens for UDP broadcasts on 43210 (sensor state ~10x/s, history ~1x/s).
- Learns the device list with a short TCP exchange on 5001, then closes the
  connection: the Pico keeps broadcasting with no client connected, and it
  only serves one TCP client at a time, so holding it open would lock out
  the Simarine phone app.
- Re-learns the device list every REDISCOVER_S, when broadcasts stall, and
  when the sensor-state layout no longer matches the known devices (the
  Pico's configuration was changed).
- reconnect() retries straight away instead of waiting out the backoff
  (the System screen's Reconnect button).

Replay mode plays back a saved capture instead of talking to a Pico.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from pathlib import Path
from typing import Any

from . import barograph
from . import protocol as p
from .devices import Device, assign_slots, decode_device, device_from_properties

log = logging.getLogger(__name__)

OFFLINE_AFTER_S = 15.0
RECONNECT_WAIT_S = 20.0
STALL_POKE_S = 20.0
REDISCOVER_S = 600.0
RECONNECT_WAIT_S = 20.0


class PicoClient:
    def __init__(self, ip: str = "", udp_port: int = 43210, tcp_port: int = 5001,
                 replay_file: str | None = None) -> None:
        self.configured_ip = "" if replay_file else ip
        self.ip = self.configured_ip
        self.udp_port = udp_port
        self.tcp_port = tcp_port
        self.replay_file = replay_file

        self.devices: list[Device] = []
        self.slots_used = 0
        self.state: dict[int, p.Value] = {}
        self.last_seen = 0.0
        self.discovered_at = 0.0
        self.packets = 0
        self.bad_packets = 0
        self.last_error = ""
        self.history: p.HistorySeries | None = None
        self.history_at = 0.0
        self.clock_skew_s: float | None = None   # Pico clock minus real time
        self.settings_changed_utc: int | None = None   # Pico's last settings change
        self.heard: dict[str, dict[str, Any]] = {}  # every Pico heard: ip -> {last, packets}

        self._ip_known = asyncio.Event()
        self._rediscover = asyncio.Event()
        self._attempt_waiters: list[asyncio.Event] = []   # reconnect() callers
        self._last_exc: Exception | None = None            # why the last read failed
        self._transport: asyncio.DatagramTransport | None = None
        self._tasks: list[asyncio.Task] = []
        if self.ip:
            self._ip_known.set()

    # ── lifecycle ───────────────────────────────────────────────────────────

    async def start(self) -> None:
        if self.replay_file:
            self._tasks.append(asyncio.create_task(self._replay_loop()))
            return
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("0.0.0.0", self.udp_port))
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _UdpProtocol(self), sock=sock)
        log.info("Listening for Pico broadcasts on UDP %d", self.udp_port)
        self._tasks.append(asyncio.create_task(self._discovery_loop()))
        self._tasks.append(asyncio.create_task(self._watchdog_loop()))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._transport:
            self._transport.close()

    # ── inbound UDP ─────────────────────────────────────────────────────────

    def handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            frame = p.parse_frame(data)
        except p.ProtocolError as exc:
            if not self.configured_ip or addr[0] == self.configured_ip:
                self.bad_packets += 1
            log.debug("Dropped packet from %s: %s", addr[0], exc)
            return
        # Note every Pico on the network, for the setup screen.
        seen = self.heard.setdefault(addr[0], {"packets": 0})
        seen["last"] = time.time()
        seen["packets"] += 1
        if self.configured_ip and addr[0] != self.configured_ip:
            return
        if not self.ip:
            self.ip = addr[0]
            log.info("Pico found at %s", self.ip)
            self._ip_known.set()
        if frame.msg_type == p.MSG_HISTORY:
            try:
                self.history = p.parse_history(frame)
                self.history_at = time.time()
            except p.ProtocolError as exc:
                self.bad_packets += 1
                log.debug("Unparseable history frame: %s", exc)
            return
        if frame.msg_type != p.MSG_SENSOR_STATE:
            return
        try:
            props = p.parse_properties(frame.payload)
        except p.ProtocolError as exc:
            self.bad_packets += 1
            log.debug("Unparseable sensor state: %s", exc)
            return
        self.state = props.values
        self.last_seen = time.monotonic()
        self.packets += 1
        self._update_clock_skew()
        self._check_settings_changed()
        if self.devices and props.values and max(props.values) >= self.slots_used:
            log.info("Sensor layout changed (slot %d >= %d); re-reading devices",
                     max(props.values), self.slots_used)
            self._rediscover.set()

    def _check_settings_changed(self) -> None:
        """Re-read the device list when the Pico says its settings changed
        (names, capacities, sensors added or removed)."""
        internal = next((d for d in self.devices if d.kind == "pico_internal"), None)
        if internal is None:
            return
        changed = decode_device(internal, self.state).get("settings_changed_utc")
        if changed is None:
            return
        if self.settings_changed_utc is not None and changed != self.settings_changed_utc:
            log.info("Pico settings changed; re-reading devices")
            self._rediscover.set()
        self.settings_changed_utc = changed

    def _update_clock_skew(self) -> None:
        system = next((d for d in self.devices if d.kind == "system"), None)
        clock = self.state.get(system.start) if system else None
        if clock is None or not clock.available or self.replay_file:
            return
        skew = clock.number - time.time()
        # The clock only has 1 s resolution: smooth it a little.
        self.clock_skew_s = skew if self.clock_skew_s is None else self.clock_skew_s * 0.9 + skew * 0.1

    def barograph_points(self, hours: float = 72) -> list[tuple[float, float]] | None:
        """The Pico's own barograph history, oldest first, or None if not heard yet."""
        if self.history is None:
            return None
        if self.replay_file:
            skew = self.history.newest_ts - time.time()   # replay: pretend it's current
        else:
            skew = self.clock_skew_s or 0.0
        since = time.time() - hours * 3600
        return [pt for pt in barograph.points(self.history, skew) if pt[0] >= since]

    def heard_picos(self, within_s: float = 30.0) -> list[dict[str, Any]]:
        """Picos whose broadcasts arrived in the last `within_s` seconds."""
        now = time.time()
        return [{"ip": ip, "packets": v["packets"], "last_ago": round(now - v["last"], 1)}
                for ip, v in sorted(self.heard.items()) if now - v["last"] < within_s]

    def set_ip(self, ip: str) -> None:
        """Switch to another Pico (or "" = the first one heard) while running."""
        if self.replay_file:
            raise RuntimeError("replay mode has no Pico address")
        if ip == self.configured_ip and (ip or self.ip):
            self._rediscover.set()
            return
        log.info("Pico address set to %s", ip or "auto")
        self.configured_ip = ip
        self.ip = ip
        self.devices, self.slots_used, self.state = [], 0, {}
        self.packets = self.bad_packets = 0
        self.last_seen = 0.0
        self.discovered_at = 0.0
        self.history, self.history_at, self.clock_skew_s = None, 0.0, None
        self.last_error = ""
        if ip:
            self._ip_known.set()
        else:
            self._ip_known.clear()
        self._rediscover.set()

    # ── TCP discovery ───────────────────────────────────────────────────────

    async def probe(self, ip: str, timeout: float = 4.0) -> list[Device]:
        """Read the device list from `ip` without changing anything."""
        return await self.discover(ip, timeout)

    async def discover(self, ip: str | None = None, timeout: float = 5.0) -> list[Device]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip or self.ip, self.tcp_port), timeout=timeout)
        try:
            async def ask(req: bytes) -> p.Frame:
                writer.write(req)
                await writer.drain()
                raw = await asyncio.wait_for(reader.read(2048), timeout=timeout)
                return p.parse_frame(raw)

            count = p.parse_device_count(await ask(p.device_count_request()))
            devices = []
            for dev_id in range(count):
                frame = await ask(p.device_info_request(dev_id))
                devices.append(device_from_properties(dev_id, p.parse_properties(frame.payload)))
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
        return devices

    def _install_devices(self, devices: list[Device]) -> None:
        self.slots_used = assign_slots(devices)
        self.devices = devices
        self.discovered_at = time.time()
        named = [d for d in devices if d.kind not in ("null",)]
        log.info("Pico has %d devices (%d sensor slots)", len(named), self.slots_used)

    async def _discovery_loop(self) -> None:
        backoff = 5.0
        while True:
            await self._ip_known.wait()
            ip = self.ip
            self._rediscover.clear()      # before reading, so a change during it isn't lost
            try:
                devices = await self.discover(ip)
                if self.ip != ip:         # the address changed while reading: start again
                    continue
                self._install_devices(devices)
                self.last_error = ""
                backoff = 5.0
                self._attempt_finished()
                try:
                    await asyncio.wait_for(self._rediscover.wait(), timeout=REDISCOVER_S)
                except asyncio.TimeoutError:
                    pass
            except (OSError, asyncio.TimeoutError, p.ProtocolError) as exc:
                if self.ip != ip:
                    continue
                self.last_error = f"discovery failed: {exc or type(exc).__name__}"
                self._last_exc = exc
                self._attempt_finished()
                log.warning("Pico %s (retrying in %.0fs)", self.last_error, backoff)
                try:   # an address change in setup cuts the wait short
                    await asyncio.wait_for(self._rediscover.wait(), timeout=backoff)
                    backoff = 5.0
                except asyncio.TimeoutError:
                    backoff = min(backoff * 2, 60.0)

    def _attempt_finished(self) -> None:
        for ev in self._attempt_waiters:
            ev.set()
        self._attempt_waiters.clear()

    async def reconnect(self, timeout: float = RECONNECT_WAIT_S) -> dict[str, Any]:
        """Retry now instead of waiting out the backoff: re-find the Pico
        (when no address is set), re-read its device list, and report it.

        Returns {"ok", "ip", "devices"} or {"ok": False, "ip", "error",
        "exception"}; "ip" is None when no Pico has been heard at all."""
        if self.replay_file:
            raise RuntimeError("replay mode has no Pico to reconnect to")
        if not self.configured_ip:
            # Forget the address: whoever broadcasts next is the Pico (it may
            # have come back on a different address).
            self.ip = ""
            self._ip_known.clear()
        done = asyncio.Event()
        self._attempt_waiters.append(done)
        self._rediscover.set()
        log.info("Reconnect requested")
        try:
            await asyncio.wait_for(done.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            if done in self._attempt_waiters:
                self._attempt_waiters.remove(done)
            return {"ok": False, "ip": self.ip or None, "error": "timed out", "exception": TimeoutError()}
        if self.last_error:
            return {"ok": False, "ip": self.ip or None, "error": self.last_error,
                    "exception": self._last_exc}
        n = len([d for d in self.devices if d.kind not in ("null", "system", "pico_internal")])
        return {"ok": True, "ip": self.ip, "devices": n}

    async def _watchdog_loop(self) -> None:
        """A TCP exchange also wakes a Pico that has stopped broadcasting."""
        while True:
            await asyncio.sleep(5)
            if self.ip and time.monotonic() - self.last_seen > STALL_POKE_S:
                self._rediscover.set()
                await asyncio.sleep(STALL_POKE_S)

    # ── replay ──────────────────────────────────────────────────────────────

    async def _replay_loop(self) -> None:
        cap = json.loads(Path(self.replay_file).read_text())
        devices = [device_from_properties(i, p.parse_properties(p.parse_frame(bytes.fromhex(h)).payload))
                   for i, h in enumerate(cap["device_info_responses"])]
        self._install_devices(devices)
        self.ip = "replay"
        frames = [bytes.fromhex(h) for h in cap["sensor_state_packets"]]
        history = [bytes.fromhex(h) for h in cap.get("c1_packets", [])][:1]
        log.info("Replaying %d captured packets from %s", len(frames), self.replay_file)
        i = 0
        while True:
            self.handle_datagram(frames[i % len(frames)], ("replay", self.udp_port))
            if history and i % 10 == 0:
                self.handle_datagram(history[0], ("replay", self.udp_port))
            i += 1
            await asyncio.sleep(0.5)

    # ── snapshot ────────────────────────────────────────────────────────────

    @property
    def online(self) -> bool:
        return self.last_seen > 0 and time.monotonic() - self.last_seen < OFFLINE_AFTER_S

    def snapshot(self) -> dict[str, Any]:
        groups: dict[str, list[dict[str, Any]]] = {
            "batteries": [], "tanks": [], "temperatures": [], "barometers": [],
            "inclinometers": [], "currents": [], "voltages": [], "resistive": [],
            "unknown": [],
        }
        group_for = {
            "battery": "batteries", "tank": "tanks", "temperature": "temperatures",
            "barometer": "barometers", "inclinometer": "inclinometers",
            "current": "currents", "voltage": "voltages", "resistive": "resistive",
            "unknown": "unknown", "module": "unknown",
        }
        pico: dict[str, Any] = {}
        have_state = bool(self.state)
        for dev in self.devices:
            if dev.kind == "null":
                continue
            readings = decode_device(dev, self.state) if have_state else {}
            if dev.kind == "system":
                pico["clock_utc"] = readings.get("clock_utc")
                continue
            if dev.kind == "pico_internal":
                pico["supply_v"] = readings.get("supply_v")
                pico["settings_changed_utc"] = readings.get("settings_changed_utc")
                pico["internal_raw"] = readings.get("raw")
                continue
            groups[group_for[dev.kind]].append({**dev.public(), **readings})

        # Shunt power, using the first battery's voltage as the bus voltage.
        bus_v = next((b.get("voltage_v") for b in groups["batteries"]
                      if b.get("voltage_v")), None)
        for c in groups["currents"]:
            if bus_v is not None and c.get("current_a") is not None:
                c["power_w"] = round(c["current_a"] * bus_v, 1)

        return {
            "online": self.online,
            "pico_ip": self.ip,
            "mode": "replay" if self.replay_file else "live",
            "last_seen_ago": round(time.monotonic() - self.last_seen, 1) if self.last_seen else None,
            "discovered_at": self.discovered_at or None,
            "packets": self.packets,
            "bad_packets": self.bad_packets,
            "error": self.last_error or None,
            "pico": {**pico, "clock_skew_s": None if self.clock_skew_s is None else round(self.clock_skew_s, 1)},
            "barograph": None if self.history is None else {
                "samples": len(self.history.samples),
                "hours": round(barograph.sample_time(0, 0) - barograph.sample_time(len(self.history.samples) - 1, 0), 0) / 3600,
                "heard_ago": round(time.time() - self.history_at, 1),
            },
            **groups,
        }


async def _wait(event: asyncio.Event, timeout: float) -> bool:
    """Wait for `event` up to `timeout` s; True (and cleared) if it was set."""
    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        return False
    event.clear()
    return True


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, client: PicoClient) -> None:
        self.client = client

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.client.handle_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        log.warning("UDP error: %s", exc)
