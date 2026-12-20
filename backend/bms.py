"""
Bluetooth battery readings, straight from the battery's own BMS.

Batteries with a Topband BMS (Enerdrive B-TEC among them) stream a reading
every ~2.8 s on GATT characteristic FFE4 (service FFE0) once a client
subscribes; nothing has to be sent to them. Each reading is ASCII hex after
one non-hex start byte, 113 bytes in all, 56 bytes decoded, little-endian,
with a 16-bit sum of the other bytes as its last two (big-endian) bytes.

The layout follows the Topband driver in aiobmsble
(https://github.com/patman15/aiobmsble, Apache-2.0) and was checked against
an Enerdrive B-TEC battery alongside the Pico's own shunt. One difference:
aiobmsble calls bytes 8-11 "cycle charge", but on the B-TEC they are the
battery's full-charge capacity (state of charge x that = what the Pico's
shunt says is left), so that is how they are shown here.

The dashboard doesn't talk Bluetooth itself (Docker on Windows can't); a
bridge reads the battery and POSTs the raw notification chunks to /api/bms.
See deploy/windows/bms-bridge/.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

FRAME_LEN = 113            # ASCII bytes, start byte included
MAX_CELLS = 16
STALE_AFTER_S = 180.0      # no reading for this long = battery offline

_HEX = frozenset(b"0123456789ABCDEF")

# problem bits (byte 18)
PROBLEMS = (
    (1 << 0, "Too hot to charge"),
    (1 << 1, "Too hot to discharge"),
    (1 << 2, "Too cold to charge"),
    (1 << 3, "Too cold to discharge"),
    (1 << 4, "Discharge overcurrent"),
    (1 << 5, "Charge overcurrent"),
    (1 << 6, "Pack undervoltage"),
    (1 << 7, "Pack overvoltage"),
)


class FrameError(ValueError):
    pass


def frames_from_chunks(chunks: list[bytes]) -> list[bytes]:
    """Reassemble notification chunks into decoded 56-byte readings.

    Same rules as aiobmsble: a chunk with a non-hex byte starts a new frame
    at the last such byte; a frame is complete at 113 bytes; trailing non-hex
    padding is dropped; the hex is decoded and its checksum verified.
    """
    out: list[bytes] = []
    frame = bytearray()
    for data in chunks:
        start = max((i for i, c in enumerate(data) if c not in _HEX), default=-1)
        if start != -1 and (len(frame) + start <= FRAME_LEN or not frame):
            data = data[start:]
            frame.clear()
        frame.extend(data)
        if len(frame) < FRAME_LEN:
            continue
        raw = bytes(frame[:FRAME_LEN]).rstrip(bytes(c for c in range(256) if c not in _HEX))
        frame.clear()
        body = raw[1:]
        if len(body) % 2 or not _HEX.issuperset(body):
            continue
        dec = bytes.fromhex(body.decode())
        if len(dec) < 24 or sum(dec[:-2]) & 0xFFFF != int.from_bytes(dec[-2:], "big"):
            continue
        out.append(dec)
    return out


def decode(dec: bytes) -> dict[str, Any]:
    """One decoded reading -> named values."""
    if len(dec) < 24:
        raise FrameError(f"reading too short ({len(dec)} bytes)")

    def u(off: int, n: int, signed: bool = False) -> int:
        return int.from_bytes(dec[off:off + n], "little", signed=signed)

    soc = u(14, 2)
    full = u(8, 4) / 1000
    cells = [u(22 + 2 * i, 2) / 1000 for i in range(MAX_CELLS) if 24 + 2 * i <= len(dec) - 2]
    cells = [c for c in cells if c > 0]
    flags = dec[18]
    out: dict[str, Any] = {
        "voltage_v": u(0, 4) / 1000,
        "current_a": u(4, 4, signed=True) / 1000,
        "full_ah": full,
        "remaining_ah": round(full * soc / 100, 2),
        "cycles": u(12, 2),
        "soc_pct": soc,
        "temp_c": round(u(16, 2) / 10 - 273.15, 1),
        "problem_bits": flags,
        "problems": [label for bit, label in PROBLEMS if flags & bit],
        "cells_v": cells,
        "raw_hex": dec.hex(),
    }
    if cells:
        out["cell_min_v"] = min(cells)
        out["cell_max_v"] = max(cells)
        out["cell_delta_mv"] = round((max(cells) - min(cells)) * 1000)
    out["power_w"] = round(out["voltage_v"] * out["current_a"], 1)
    return out


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:32] or "battery"


@dataclass
class _Battery:
    id: str
    name: str = ""
    address: str = ""
    sample: dict[str, Any] | None = None
    at: float = 0.0            # time of the last good reading
    pushes: int = 0
    readings: int = 0
    error: str = ""
    error_at: float = 0.0
    last_push: float = 0.0


@dataclass
class BmsStore:
    """Latest reading from each Bluetooth battery, as pushed by a bridge."""

    rated_ah: float | None = None
    batteries: dict[str, _Battery] = field(default_factory=dict)

    def push(self, bid: str, *, name: str = "", address: str = "", chunks: list[bytes] | None = None,
             error: str = "", now: float | None = None) -> dict[str, Any] | None:
        now = time.time() if now is None else now
        b = self.batteries.setdefault(bid, _Battery(id=bid))
        b.name = name or b.name or bid
        b.address = address or b.address
        b.pushes += 1
        b.last_push = now
        if error:
            b.error, b.error_at = error, now
            return None
        frames = frames_from_chunks(chunks or [])
        if not frames:
            b.error, b.error_at = "no complete reading in what the bridge sent", now
            return None
        b.sample = decode(frames[-1])
        b.at = now
        b.readings += len(frames)
        b.error = ""
        return b.sample

    def snapshot(self, now: float | None = None) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        out = []
        for b in self.batteries.values():
            fresh = b.sample is not None and now - b.at < STALE_AFTER_S
            item: dict[str, Any] = {
                "id": b.id, "key": f"bms.{b.id}", "name": b.name, "address": b.address,
                "online": fresh,
                "age_s": round(now - b.at, 1) if b.at else None,
                "last_push_ago": round(now - b.last_push, 1) if b.last_push else None,
                "pushes": b.pushes, "readings": b.readings,
                "error": b.error or None,
                "rated_ah": self.rated_ah,
            }
            if b.sample:
                item.update(b.sample)
                if self.rated_ah:
                    item["health_pct"] = round(b.sample["full_ah"] / self.rated_ah * 100, 1)
            out.append(item)
        return out
