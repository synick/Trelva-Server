"""First-run setup: address validation, settings, probing a Pico, the setup API."""

import asyncio
import json

import pytest

from backend.settings import Settings, valid_pico_ip
from backend.simarine.client import PicoClient


@pytest.mark.parametrize("ip", ["192.168.1.50", "10.0.0.7", "172.16.4.2", "169.254.10.1", "127.0.0.1", " 192.168.1.50 "])
def test_local_addresses_accepted(ip):
    assert valid_pico_ip(ip) == ip.strip()


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "192.168.1.255", "0.0.0.0", "224.0.0.1",
                                "pico.local", "", "192.168.1", "::1", "192.168.1.50:5001"])
def test_other_addresses_refused(ip):
    with pytest.raises(ValueError):
        valid_pico_ip(ip)


def test_settings_round_trip(tmp_path):
    s = Settings(tmp_path / "settings.json")
    s.load()                                   # no file yet: defaults
    assert (s.pico_ip, s.setup_complete, s.checks) == ("", False, {})
    s.pico_ip = "192.168.1.50"
    s.record_check("batteries", True)
    s.record_check("tanks", False)
    s.complete()
    t = Settings(tmp_path / "settings.json")
    t.load()
    assert t.pico_ip == "192.168.1.50" and t.setup_complete
    assert t.checks["batteries"]["ok"] is True and t.checks["tanks"]["ok"] is False
    t.restart()
    u = Settings(tmp_path / "settings.json")
    u.load()
    assert not u.setup_complete and u.checks == {} and u.pico_ip == "192.168.1.50"
    with pytest.raises(ValueError):
        u.record_check("nonsense", True)


def test_settings_ignore_a_bad_file(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"pico_ip": "8.8.8.8", "setup_complete": True}))
    s = Settings(tmp_path / "settings.json")
    s.load()
    assert s.pico_ip == "" and s.setup_complete
    (tmp_path / "settings.json").write_text("{not json")
    Settings(tmp_path / "settings.json").load()          # must not raise


def test_heard_picos_and_address_change(capture):
    c = PicoClient()
    pkt = bytes.fromhex(capture["sensor_state_packets"][0])
    c.handle_datagram(pkt, ("192.168.1.50", 43210))
    c.handle_datagram(pkt, ("192.168.1.51", 43210))
    c.handle_datagram(b"not a pico", ("192.168.1.99", 43210))
    assert [h["ip"] for h in c.heard_picos()] == ["192.168.1.50", "192.168.1.51"]
    assert c.ip == "192.168.1.50"                         # auto: first one heard
    c.set_ip("192.168.1.51")
    assert c.ip == "192.168.1.51" and c.state == {} and c.devices == []
    c.handle_datagram(pkt, ("192.168.1.50", 43210))       # still heard, but ignored
    assert c.state == {} and c.heard["192.168.1.50"]["packets"] == 2
    c.handle_datagram(pkt, ("192.168.1.51", 43210))
    assert c.state


def test_replay_has_no_address_to_set(capture):
    with pytest.raises(RuntimeError):
        PicoClient(replay_file="x.json").set_ip("192.168.1.50")


def test_probe_reads_a_picos_device_list(capture):
    """A fake Pico on localhost answers with the captured replies."""
    replies = [bytes.fromhex(capture["device_count_response"])] + \
              [bytes.fromhex(h) for h in capture["device_info_responses"]]

    async def run():
        async def serve(reader, writer):
            for reply in replies:
                if not await reader.read(256):
                    break
                writer.write(reply)
                await writer.drain()
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            return await PicoClient(tcp_port=port).probe("127.0.0.1")
        finally:
            server.close()

    devices = asyncio.run(run())
    assert len(devices) == len(capture["device_info_responses"])
    assert any(d.kind == "battery" and d.name == "Main" for d in devices)


def test_probe_of_nothing_fails_fast():
    async def run():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()                         # port now closed
        await PicoClient(tcp_port=port).probe("127.0.0.1", timeout=2)

    with pytest.raises(OSError):
        asyncio.run(run())


def test_blocked_but_heard_pico_gets_the_local_network_hint():
    from main import _probe_hint

    err = OSError(65, "No route to host")
    assert "Local Network" in _probe_hint(err, heard=True)
    assert "same Wi-Fi" in _probe_hint(err, heard=False)
