"""Cloud uplink: sends this van's readings to a remote-access cloud service.

Optional and off until paired. Pairing (POST /api/cloud/pair, on the van's
Wi-Fi) takes a one-time claim code issued by the cloud service to an account
that has remote access:

  1. make a new EC P-256 key here; it never leaves this machine
  2. send a certificate request + the claim code to the cloud's /v1/provision
  3. keep the signed certificate, the cloud's root and the broker address
     in DATA_DIR/cloud/

Then it holds an MQTT/TLS connection with that certificate (topics and
messages below): one reading a minute,
every second while someone is watching (the cloud sends {"live_s": N}),
an alarm snoozed or dismissed from the app (the cloud sends
{"alarm": {"id": RULE, "action": "snooze"|"dismiss", "minutes": M}}),
and readings queued while offline are sent as a batch on reconnect. Its
sensor manifest (which devices it has, and their values' units and labels)
is published retained on d/DEVICE/manifest on connect and whenever it changes,
and so is a small read-only state (which internet feed is in use) on
d/DEVICE/state.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

import aiomqtt
import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

log = logging.getLogger("uplink")

BASE_INTERVAL_S = float(os.getenv("CLOUD_INTERVAL_S", "60"))
LIVE_INTERVAL_S = 1.0
MAX_LIVE_S = 600
QUEUE_MAX = 1440              # a day at one a minute
BATCH_MAX = 200               # records per message (well under the broker's limit)


def interval(now: float, live_until: float, base: float = BASE_INTERVAL_S) -> float:
    return LIVE_INTERVAL_S if now < live_until else base


def live_until_from(cmd: bytes, now: float) -> float | None:
    """{"live_s": N} -> when live mode ends (N capped), else None."""
    try:
        n = json.loads(cmd).get("live_s")
    except (ValueError, AttributeError, UnicodeDecodeError):
        return None
    if not isinstance(n, (int, float)) or isinstance(n, bool) or n < 0:
        return None
    return now + min(float(n), MAX_LIVE_S)


MAX_SNOOZE_MIN = 24 * 60
ALARM_ID_MAX = 64


def alarm_from(cmd: bytes) -> tuple[str, str, float] | None:
    """{"alarm": {"id", "action", "minutes"}} -> (rule id, "snooze"|"dismiss", minutes), else None."""
    try:
        a = json.loads(cmd).get("alarm")
    except (ValueError, AttributeError, UnicodeDecodeError):
        return None
    if not isinstance(a, dict):
        return None
    rid, action = a.get("id"), a.get("action")
    if not isinstance(rid, str) or not 0 < len(rid) <= ALARM_ID_MAX or action not in ("snooze", "dismiss"):
        return None
    minutes = a.get("minutes", 5)
    if action == "snooze":
        if not isinstance(minutes, (int, float)) or isinstance(minutes, bool) or not 0 < minutes <= MAX_SNOOZE_MIN:
            return None
    return rid, action, float(minutes) if action == "snooze" else 0.0


def record(metrics: dict[str, Any], now: float) -> dict[str, Any] | None:
    m = {k: round(float(v), 3) for k, v in metrics.items()
         if isinstance(v, (int, float)) and not isinstance(v, bool)}
    return {"ts": int(now), "m": m} if m else None


def messages(queue: deque) -> list[bytes]:
    """The queue as 'up' messages: one record alone, more in batches."""
    recs = list(queue)
    if len(recs) == 1:
        return [json.dumps({"v": 1, **recs[0]}, separators=(",", ":")).encode()]
    return [json.dumps({"v": 1, "batch": recs[i:i + BATCH_MAX]}, separators=(",", ":")).encode()
            for i in range(0, len(recs), BATCH_MAX)]


def manifest_message(devices: list[dict[str, Any]]) -> bytes | None:
    """The manifest as a 'manifest' message, or None when there's nothing yet."""
    if len(devices) <= 1:                   # only the Pico placeholder: not read yet
        return None
    return json.dumps({"v": 1, "devices": devices}, separators=(",", ":"), sort_keys=True).encode()


def network_state(status: dict[str, Any]) -> dict[str, Any]:
    """The router status, cut down to what the cloud shows: the feed in use."""
    feeds = {f.get("id"): f for f in status.get("feeds") or [] if isinstance(f, dict)}
    in_use = status.get("in_use")
    return {"ok": bool(status.get("ok")), "in_use": in_use,
            "label": (feeds.get(in_use) or {}).get("label") if in_use else None,
            "primary": status.get("primary")}


ALARM_RULE_FIELDS = ("id", "metric", "condition", "value", "label", "delay_s", "enabled", "silent")
ACTIVE_ALARM_FIELDS = ("id", "label", "metric", "condition", "limit", "unit", "since", "silent")


def alarms_state(rules: list[dict[str, Any]], active: list[dict[str, Any]],
                 snoozed: list[dict[str, Any]] = ()) -> dict[str, Any]:
    """Alarm rules, the alarms going off and the snoozed ones, for the cloud.

    Alarms leave out their live value, so this only changes when an alarm
    starts, stops or is snoozed, or a rule changes; the reading itself is in /up."""
    return {"rules": [{k: r.get(k) for k in ALARM_RULE_FIELDS} for r in rules],
            "active": [{k: a.get(k) for k in ACTIVE_ALARM_FIELDS} for a in active],
            "snoozed": [{k: a.get(k) for k in ACTIVE_ALARM_FIELDS + ("snoozed_until",)} for a in snoozed]}


def state_message(state: dict[str, Any] | None) -> bytes | None:
    """The state as a 'state' message (no timestamp, so it's only resent on change)."""
    if not state:
        return None
    return json.dumps({"v": 1, **state}, separators=(",", ":"), sort_keys=True).encode()


def make_key_and_csr() -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "campvan-gateway")]))
           .sign(key, hashes.SHA256()))
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    return key_pem, csr.public_bytes(serialization.Encoding.PEM)


# The Cloud Hub a Controller pairs with when CLOUD_URL isn't set. A pairing
# request can't name another one: anyone on the van's Wi-Fi could send it, and
# point the van at a hub they run. To use another hub (testing), set CLOUD_URL.
DEFAULT_CLOUD_URL = ""


def _same_hub(a: str, b: str) -> bool:
    return a.strip().rstrip("/").lower() == b.strip().rstrip("/").lower()


class PairError(Exception):
    pass


class Uplink:
    def __init__(self, data_dir: Path, metrics: Callable[[], dict[str, Any]], cloud_url: str = "",
                 manifest: Callable[[], list[dict[str, Any]]] | None = None,
                 state: Callable[[], dict[str, Any] | None] | None = None,
                 on_alarm: Callable[[str, str, float], None] | None = None):
        self.on_alarm = on_alarm
        self.dir = data_dir / "cloud"
        self.metrics = metrics
        self.manifest = manifest
        self._manifest_sent: str | None = None
        self.state = state
        self._state_sent: bytes | None = None
        self.cloud_url = cloud_url.rstrip("/")
        self.queue: deque = deque(maxlen=QUEUE_MAX)
        self.live_until = 0.0
        self.connected = False
        self.last_sent: float | None = None
        self.last_error: str | None = None
        self._wake = asyncio.Event()

    # ── pairing ─────────────────────────────────────────────────────────
    @property
    def device(self) -> dict[str, Any] | None:
        try:
            return json.loads((self.dir / "device.json").read_text())
        except (OSError, ValueError):
            return None

    async def pair(self, code: str, name: str = "", cloud_url: str = "") -> dict[str, Any]:
        url = self.cloud_url or DEFAULT_CLOUD_URL
        if not url:
            raise PairError("no cloud address: set CLOUD_URL")
        if cloud_url.strip() and not _same_hub(cloud_url, url):
            raise PairError(f"this Controller pairs only with {url}; "
                            "to use another hub, set CLOUD_URL on the Controller")
        key_pem, csr_pem = make_key_and_csr()
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.post(f"{url}/v1/provision",
                                 json={"claim_code": code, "csr": csr_pem.decode(), "name": name})
        except httpx.HTTPError as exc:
            raise PairError(f"can't reach the cloud: {exc}") from exc
        if r.status_code != 200:
            try:
                detail = r.json().get("detail")
            except ValueError:
                detail = r.text[:200]
            raise PairError(f"cloud refused ({r.status_code}): {detail}")
        got = r.json()
        self.dir.mkdir(parents=True, exist_ok=True)
        key_path = self.dir / "key.pem"
        key_path.write_bytes(key_pem)
        os.chmod(key_path, 0o600)
        (self.dir / "cert.pem").write_text(got["cert"])
        (self.dir / "ca.pem").write_text(got["ca"])
        device = {"device_id": got["device_id"], "mqtt_host": got["mqtt_host"], "mqtt_port": got["mqtt_port"],
                  "cloud_url": url, "name": name, "paired_at": int(time.time())}
        (self.dir / "device.json").write_text(json.dumps(device, indent=1))
        log.info("paired with the cloud as %s", device["device_id"])
        self._wake.set()            # drop any old connection, use the new identity
        return device

    def forget(self) -> None:
        for f in ("device.json", "cert.pem", "key.pem", "ca.pem"):
            (self.dir / f).unlink(missing_ok=True)
        self.queue.clear()
        self._wake.set()

    def status(self) -> dict[str, Any]:
        d = self.device
        return {"paired": d is not None, "device_id": d and d["device_id"], "name": d and d.get("name"),
                "connected": self.connected, "last_sent": self.last_sent, "queued": len(self.queue),
                "live": time.time() < self.live_until, "error": self.last_error}

    # ── sending ─────────────────────────────────────────────────────────
    def _tls(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=str(self.dir / "ca.pem"))
        ctx.load_cert_chain(self.dir / "cert.pem", self.dir / "key.pem")
        return ctx

    def sample(self, now: float) -> None:
        try:
            rec = record(self.metrics(), now)
        except Exception:
            log.exception("reading metrics failed")
            return
        if rec:
            self.queue.append(rec)

    async def run(self) -> None:
        next_sample = 0.0
        while True:
            d = self.device
            if not d:
                self.connected = False
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), 30)
                except asyncio.TimeoutError:
                    pass
                continue
            dev = d["device_id"]
            will = aiomqtt.Will(f"d/{dev}/status", b"offline", qos=1, retain=True)
            try:
                async with aiomqtt.Client(d["mqtt_host"], int(d["mqtt_port"]), tls_context=self._tls(),
                                          identifier=dev, will=will, keepalive=60) as client:
                    self.connected, self.last_error = True, None
                    self._wake.clear()
                    await client.publish(f"d/{dev}/status", b"online", qos=1, retain=True)
                    await client.subscribe(f"d/{dev}/cmd", qos=1)
                    self._manifest_sent = self._state_sent = None
                    await self._send_manifest(client, dev)
                    await self._send_state(client, dev)
                    log.info("cloud connected as %s", dev)
                    listener = asyncio.create_task(self._listen(client))
                    try:
                        while not self._wake.is_set():
                            now = time.time()
                            # A viewer just arrived: don't wait out the minute.
                            next_sample = min(next_sample, now + interval(now, self.live_until))
                            if now >= next_sample:
                                self.sample(now)
                                next_sample = now + interval(now, self.live_until)
                            await self._send_manifest(client, dev)
                            await self._send_state(client, dev)
                            if self.queue:
                                await self._flush(client, dev)
                            if listener.done():
                                listener.result()            # raises what ended it
                            await asyncio.sleep(min(1.0, max(0.05, next_sample - time.time())))
                    finally:
                        listener.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as exc:          # MqttError, TLS, a bad address ...
                self.last_error = str(exc) or type(exc).__name__
                log.warning("cloud connection: %s", self.last_error)
            self.connected = False
            # Keep sampling at the normal rate while away; the queue backfills.
            for _ in range(15):
                if self._wake.is_set():
                    break
                now = time.time()
                if now >= next_sample:
                    self.sample(now)
                    next_sample = now + BASE_INTERVAL_S
                await asyncio.sleep(1)

    async def _send_manifest(self, client: aiomqtt.Client, dev: str) -> None:
        """Publish the sensor manifest (retained) when it's new or has changed."""
        if not self.manifest:
            return
        try:
            body = manifest_message(self.manifest())
        except Exception:
            log.exception("building the manifest failed")
            return
        if body and body != self._manifest_sent:
            await client.publish(f"d/{dev}/manifest", body, qos=1, retain=True)
            self._manifest_sent = body

    async def _send_state(self, client: aiomqtt.Client, dev: str) -> None:
        """Publish the read-only state (retained) when it's new or has changed."""
        if not self.state:
            return
        try:
            body = state_message(self.state())
        except Exception:
            log.exception("building the state failed")
            return
        if body and body != self._state_sent:
            await client.publish(f"d/{dev}/state", body, qos=1, retain=True)
            self._state_sent = body

    async def _flush(self, client: aiomqtt.Client, dev: str) -> None:
        n = len(self.queue)
        for msg in messages(self.queue):
            await client.publish(f"d/{dev}/up", msg, qos=1)
        for _ in range(n):
            self.queue.popleft()
        self.last_sent = time.time()

    async def _listen(self, client: aiomqtt.Client) -> None:
        async for msg in client.messages:
            raw = bytes(msg.payload)
            until = live_until_from(raw, time.time())
            if until is not None:
                self.live_until = until
            alarm = alarm_from(raw)
            if alarm and self.on_alarm:
                try:
                    self.on_alarm(*alarm)
                    log.info("alarm %s: %s from the cloud", alarm[0], alarm[1])
                except Exception:
                    log.exception("alarm command failed")
