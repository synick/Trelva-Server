"""Bonjour announcement: built correctly, and never fatal."""

import asyncio

from backend.discovery import SERVICE_TYPE, Advertiser, build_service_info


def test_service_info():
    info = build_service_info(8080, "1.2.3", ["192.168.1.50"], hostname="vanpi.local")
    assert info.type == SERVICE_TYPE == "_campvan._tcp.local."
    assert info.name == "campvan-dash on vanpi._campvan._tcp.local."
    assert info.server == "campvan-dash-vanpi.local."
    assert info.port == 8080
    assert info.parsed_addresses() == ["192.168.1.50"]
    assert info.properties[b"version"] == b"1.2.3"


def test_advertiser_failure_is_not_fatal(monkeypatch):
    import backend.discovery as d

    def boom():
        raise OSError("no multicast here")

    monkeypatch.setattr(d, "lan_ipv4_addresses", boom)
    adv = Advertiser(8080, "dev")
    asyncio.run(adv.start())   # must not raise
    asyncio.run(adv.stop())
