#!/usr/bin/env python3
"""
discover_pico.py: find a Simarine Pico on the network and print what it has.

Listens for the Pico's UDP broadcasts (port 43210), reads its device list
over TCP (port 5001), then decodes a few sensor-state broadcasts.

  python tools/discover_pico.py                 # find the Pico by its broadcasts
  python tools/discover_pico.py --ip 192.168.x.y
  python tools/discover_pico.py --raw           # also print undecoded slots
  python tools/discover_pico.py --replay tests/fixtures/pico_capture.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.simarine import PicoClient  # noqa: E402

SKIP = {"raw"}


def fmt(d: dict) -> str:
    return "  ".join(f"{k}={v}" for k, v in d.items()
                     if k not in SKIP | {"id", "key", "kind", "name", "type_code"} and v is not None)


async def run(ip: str, timeout: float, raw: bool, replay: str | None) -> int:
    client = PicoClient(ip=ip, replay_file=replay)
    await client.start()
    print("Listening for the Pico on UDP 43210 …" if not replay else f"Replaying {replay}")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not (client.devices and client.state):
        await asyncio.sleep(0.25)
    await asyncio.sleep(1.0)  # let a few more broadcasts arrive
    snap = client.snapshot()
    await client.stop()

    if not client.devices:
        print("\nNo Pico found." if not client.ip else f"\nFound {client.ip} but could not read its devices.")
        if client.last_error:
            print(" ", client.last_error)
        print("  · Same Wi-Fi as the Pico? (the Pico must be in STA or AP mode, not REMOTE)")
        print("  · Firewall allowing inbound UDP 43210?")
        print("  · Is the Simarine app connected? The Pico serves one TCP client at a time.")
        return 1

    print(f"\nPico {snap['pico_ip']}  ·  {snap['packets']} packets  ·  supply {snap['pico'].get('supply_v')} V"
          f"  ·  clock {snap['pico'].get('clock_skew_s')} s off")
    baro = client.barograph_points(72)
    if baro:
        vals = [v for _, v in baro]
        print(f"Barograph history: {len(vals)} samples over {(baro[-1][0] - baro[0][0]) / 3600:.0f} h, "
              f"{min(vals):.1f}–{max(vals):.1f} mbar, newest {vals[-1]:.1f} mbar")
    for group in ("batteries", "tanks", "temperatures", "barometers", "inclinometers",
                  "currents", "voltages", "resistive", "unknown"):
        items = snap.get(group) or []
        if not items:
            continue
        print(f"\n{group.upper()}")
        for d in items:
            print(f"  #{d['id']:<3} {d['name'][:22]:<22} {fmt(d)}")
            if raw:
                for i, r in enumerate(d.get("raw") or []):
                    print(f"         slot {i}: {json.dumps(r)}")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ip", default="", help="Pico address (default: whoever broadcasts first)")
    ap.add_argument("--timeout", type=float, default=30, help="seconds to wait (default 30)")
    ap.add_argument("--raw", action="store_true", help="print raw sensor slots too")
    ap.add_argument("--replay", help="decode a saved capture instead of the network")
    a = ap.parse_args()
    try:
        sys.exit(asyncio.run(run(a.ip, a.timeout, a.raw, a.replay)))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
