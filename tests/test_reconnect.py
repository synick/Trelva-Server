"""The Reconnect button: PicoClient.reconnect() retries now and says how it went."""

import asyncio
import socket

from backend.simarine import PicoClient


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _client(ip: str) -> PicoClient:
    # A port nothing listens on: TCP discovery to 127.0.0.1 is refused at once.
    return PicoClient(ip=ip, udp_port=_free_udp_port(), tcp_port=1)


def test_reconnect_success_cuts_the_backoff_short(devices):
    async def run():
        c = _client("127.0.0.1")
        calls = 0

        async def discover(ip=None, timeout=5.0):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError(113, "No route to host")
            return devices

        c.discover = discover
        await c.start()
        try:
            await asyncio.sleep(0.1)            # first attempt fails, loop backs off 5 s
            assert "No route to host" in c.last_error
            result = await c.reconnect(timeout=3)
        finally:
            await c.stop()
        assert result["ok"] is True
        assert result["ip"] == "127.0.0.1" and result["devices"] > 0
        assert c.last_error == "" and c.devices
        assert calls == 2

    asyncio.run(run())


def test_reconnect_reports_a_failure():
    async def run():
        c = _client("127.0.0.1")
        await c.start()
        try:
            result = await c.reconnect(timeout=3)
        finally:
            await c.stop()
        assert result["ok"] is False
        assert result["ip"] == "127.0.0.1" and result["error"].startswith("discovery failed")
        assert isinstance(result["exception"], ConnectionRefusedError)

    asyncio.run(run())


def test_reconnect_without_any_broadcast_times_out():
    async def run():
        c = _client("")                       # auto-find, and nothing broadcasts
        await c.start()
        try:
            result = await c.reconnect(timeout=0.5)
        finally:
            await c.stop()
        assert result["ok"] is False
        assert result["ip"] is None

    asyncio.run(run())
