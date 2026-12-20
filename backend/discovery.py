"""
Announce the dashboard on the local network over Bonjour / mDNS, so apps
on the network can find it without typing an address.

Service type _trelva._tcp, named "Trelva on <host>", on the HTTP port, with TXT records for the
version and the API path. Needs host networking (as docker-compose.yml
already uses): multicast doesn't cross Docker's bridge. Where mDNS can't
work (some WSL2 setups), an app can fall back to probing /api/health across
the subnet, so this is a convenience, never a requirement.
"""

from __future__ import annotations

import ipaddress
import logging
import socket

log = logging.getLogger(__name__)

SERVICE_TYPE = "_trelva._tcp.local."


def lan_ipv4_addresses() -> list[str]:
    """Private, non-loopback IPv4 addresses of this host."""
    import ifaddr  # installed with zeroconf

    out: list[str] = []
    for adapter in ifaddr.get_adapters():
        for ip in adapter.ips:
            if not isinstance(ip.ip, str):
                continue  # IPv6 entries are tuples
            addr = ipaddress.ip_address(ip.ip)
            if addr.is_private and not addr.is_loopback and not addr.is_link_local:
                out.append(ip.ip)
    return sorted(set(out))


def build_service_info(port: int, version: str, addresses: list[str], hostname: str | None = None):
    from zeroconf import ServiceInfo

    host = (hostname or socket.gethostname()).split(".")[0] or "controller"
    return ServiceInfo(
        SERVICE_TYPE,
        f"Trelva on {host}.{SERVICE_TYPE}",
        port=port,
        properties={"version": version, "path": "/", "api": "/api"},
        # Its own host record: reusing the machine's name can clash with the
        # OS's mDNS responder (macOS renames itself on a conflict).
        server=f"trelva-{host}.local.",
        parsed_addresses=addresses,
    )


class Advertiser:
    def __init__(self, port: int, version: str) -> None:
        self.port = port
        self.version = version
        self._zc = None
        self._info = None

    async def start(self) -> None:
        try:
            from zeroconf.asyncio import AsyncZeroconf

            addresses = lan_ipv4_addresses()
            if not addresses:
                log.info("Bonjour: no LAN IPv4 address, not advertising")
                return
            self._info = build_service_info(self.port, self.version, addresses)
            self._zc = AsyncZeroconf()
            await self._zc.async_register_service(self._info, allow_name_change=True)
            log.info("Bonjour: advertising %s on %s port %d",
                     SERVICE_TYPE, ", ".join(addresses), self.port)
        except Exception:  # never let discovery stop the dashboard
            log.warning("Bonjour advertising failed; apps can still find "
                        "the server by scanning", exc_info=True)
            await self.stop()

    async def stop(self) -> None:
        zc, info = self._zc, self._info
        self._zc = self._info = None
        if zc is None:
            return
        try:
            if info is not None:
                await zc.async_unregister_service(info)
            await zc.async_close()
        except Exception:
            log.debug("Bonjour shutdown failed", exc_info=True)
