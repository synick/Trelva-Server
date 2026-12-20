"""
Settings chosen in the first-run setup, kept in DATA_DIR/settings.json.

The Pico's address chosen in setup takes precedence over PICO_IP from the
environment, so a deployment can be set up from the browser alone.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# Screens the setup walks through, in order. Each is checked only if the
# Pico has devices for it.
CHECK_SCREENS = ("batteries", "tanks", "temps", "currents", "baro", "sensors", "tilt")


def valid_pico_ip(value: str) -> str:
    """Return the address if it is a usable local IPv4 address, else raise ValueError.

    Only private, link-local and loopback addresses are accepted: a Pico is
    always on the local network, and this stops the setup endpoints being
    used to reach anything on the internet.
    """
    try:
        addr = ipaddress.IPv4Address(value.strip())
    except ValueError:
        raise ValueError("Type the address as four numbers with dots, for example 192.168.1.50") from None
    if addr.is_unspecified or addr.is_multicast or str(addr).endswith(".255"):
        raise ValueError("That address can't be a Pico. Check the TCP IP line on the Pico's Wi-Fi screen")
    if not (addr.is_private or addr.is_link_local or addr.is_loopback):
        raise ValueError("That isn't a Pico address. Pico addresses usually start with 192.168, 10 or 172")
    return str(addr)


class Settings:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.pico_ip = ""                 # chosen in setup; "" = not chosen
        self.setup_complete = False
        self.completed_at: float | None = None
        self.checks: dict[str, dict[str, Any]] = {}   # screen -> {ok, at}

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            log.warning("Ignoring unreadable %s: %s", self.path, exc)
            return
        ip = data.get("pico_ip") or ""
        try:
            self.pico_ip = valid_pico_ip(ip) if ip else ""
        except ValueError:
            log.warning("Ignoring invalid pico_ip %r in %s", ip, self.path)
        self.setup_complete = bool(data.get("setup_complete"))
        self.completed_at = data.get("completed_at")
        checks = data.get("checks") or {}
        self.checks = {k: v for k, v in checks.items() if k in CHECK_SCREENS and isinstance(v, dict)}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "pico_ip": self.pico_ip,
            "setup_complete": self.setup_complete,
            "completed_at": self.completed_at,
            "checks": self.checks,
        }, indent=2))
        os.replace(tmp, self.path)

    def record_check(self, screen: str, ok: bool) -> None:
        if screen not in CHECK_SCREENS:
            raise ValueError(f"unknown screen {screen!r}")
        self.checks[screen] = {"ok": bool(ok), "at": round(time.time())}
        self.save()

    def complete(self) -> None:
        self.setup_complete = True
        self.completed_at = round(time.time())
        self.save()

    def restart(self) -> None:
        self.setup_complete = False
        self.checks = {}
        self.save()
