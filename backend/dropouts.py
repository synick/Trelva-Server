"""
Pico Wi-Fi dropout log.

Every time the Pico's broadcasts stop for longer than DROPOUT_AFTER_S, the
gap is written to dropouts.jsonl (one JSON object per line) with what was
going on around it, so it can be lined up against:

  a) the fridge compressor: the fridge shunt's current over the minute
     before the gap (a compressor start is a jump of FRIDGE_STEP_A or more),
     the Pico's supply voltage (a dip), and the battery's own BMS current
     and voltage, which keep arriving over Bluetooth while the Pico is gone;
  b) regular intervals (a DHCP lease renewal, say): wall-clock start times
     and the time since the previous gap; tools/dropout_report.py looks for
     a period;
  c) the UMR's internet feed (LTE / Starlink): the feed in use when the gap
     started and ended, every feed change (logged as its own event), and
     whether the router itself answered.

Events, each with "ts" (Unix seconds) and "iso" (local time):
  monitor_start  the container (re)started: no gap is measured across it
  dropout_start  broadcasts stopped (ts = the last packet heard)
  dropout_end    broadcasts are back, with the gap's duration
  wan_change     the UMR switched feed, or stopped / started answering
  pico_info      the Pico's device list was (re)read

Nothing here identifies the Pico (no serial, Wi-Fi name or addresses).
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DROPOUT_AFTER_S = float(os.getenv("PICO_DROPOUT_S", "5"))
FRIDGE_STEP_A = float(os.getenv("FRIDGE_STEP_A", "1.5"))
WINDOW_S = 90.0          # history kept, to describe the run-up to a gap
LOOKBACK_S = 60.0        # how far back "just before the gap" reaches
STEP_SPAN_S = 5.0        # a compressor start: the jump happens within this


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _val(metrics: dict[str, dict[str, Any]], key: str | None) -> float | None:
    if key is None or key not in metrics:
        return None
    return metrics[key]["value"]


def find_fridge_key(snapshot: dict[str, Any]) -> str | None:
    """The fridge's shunt channel: PICO_FRIDGE_KEY, or the first current
    sensor whose name contains "fridge"."""
    forced = os.getenv("PICO_FRIDGE_KEY")
    if forced:
        return forced
    for c in snapshot.get("currents", []):
        if "fridge" in (c.get("name") or "").lower():
            return f"{c['key']}.current_a"
    return None


def wan_summary(status: dict[str, Any] | None) -> dict[str, Any]:
    """The parts of /api/network/status that matter for a dropout."""
    if not status:
        return {"reachable": None, "in_use": None}
    if not status.get("ok", True) or status.get("applying") and not status.get("reachable", True):
        return {"reachable": False, "in_use": None, "mock": status.get("mock")}
    return {"reachable": True, "in_use": status.get("in_use"), "primary": status.get("primary"),
            "mock": status.get("mock"),
            "states": {f["id"]: f["state"] for f in status.get("feeds", [])}}


class DropoutMonitor:
    def __init__(self, path: Path, after_s: float = DROPOUT_AFTER_S) -> None:
        self.path = path
        self.after_s = after_s
        self.samples: deque[dict[str, Any]] = deque()
        self.open: dict[str, Any] | None = None     # the gap in progress
        self.last_end: float | None = None
        self.wan: dict[str, Any] | None = None
        self.count = 0
        self._seen_data = False
        self._discovered_at: float | None = None

    # ── writing ─────────────────────────────────────────────────────────────

    def _write(self, event: str, ts: float, **fields: Any) -> dict[str, Any]:
        rec = {"event": event, "ts": round(ts, 1), "iso": _iso(ts), **fields}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as exc:
            log.warning("Can't write %s: %s", self.path, exc)
        return rec

    def started(self, now: float | None = None) -> None:
        self._write("monitor_start", now or time.time(), after_s=self.after_s)

    # ── inputs ──────────────────────────────────────────────────────────────

    def observe(self, now: float, snapshot: dict[str, Any], metrics: dict[str, dict[str, Any]]) -> None:
        """Call once a second with the tick's snapshot and flattened metrics."""
        fridge_key = find_fridge_key(snapshot)
        bms_v = next((k for k in metrics if k.startswith("bms.") and k.endswith(".voltage_v")), None)
        bms_a = next((k for k in metrics if k.startswith("bms.") and k.endswith(".current_a")), None)
        ago = snapshot.get("last_seen_ago")
        fresh = ago is not None and ago < self.after_s
        self.samples.append({
            "t": now, "fresh": fresh,
            "fridge_a": _val(metrics, fridge_key) if fresh else None,
            "supply_v": _val(metrics, "pico.supply_v") if fresh else None,
            "bms_a": _val(metrics, bms_a), "bms_v": _val(metrics, bms_v),
        })
        while self.samples and now - self.samples[0]["t"] > WINDOW_S:
            self.samples.popleft()

        if ago is None:          # nothing heard since the container started
            return
        if self.open is None and fresh:
            self._seen_data = True
        elif self.open is None and self._seen_data and ago >= self.after_s:
            self._start(now, now - ago, fridge_key)
        elif self.open is not None and fresh:
            self._end(now, now - ago)
        elif self.open is not None:
            s = self.samples[-1]
            for k, fn in (("bms_v_min", min), ("bms_a_min", min), ("bms_a_max", max)):
                src = s["bms_v"] if k.startswith("bms_v") else s["bms_a"]
                if src is not None:
                    cur = self.open.get(k)
                    self.open[k] = src if cur is None else fn(cur, src)

    def wan_status(self, now: float, status: dict[str, Any] | None) -> None:
        """Call after each UMR poll; logs a wan_change when the feed changes."""
        w = wan_summary(status)
        prev = self.wan
        self.wan = {**w, "at": now}
        if prev is None:
            self._write("wan_change", now, **w, first=True)
            return
        if (prev.get("in_use"), prev.get("reachable")) != (w.get("in_use"), w.get("reachable")):
            gap = self.open is not None
            self._write("wan_change", now, **w, was=prev.get("in_use"),
                        was_reachable=prev.get("reachable"), during_dropout=gap)
            log.info("UMR feed: %s -> %s%s", prev.get("in_use"), w.get("in_use"),
                     " (during a Pico dropout)" if gap else "")
            if gap:
                self.open.setdefault("wan_changes", []).append(
                    {"ts": round(now, 1), "in_use": w.get("in_use"), "reachable": w.get("reachable")})

    def pico_info(self, now: float, discovered_at: float | None, info: dict[str, Any]) -> None:
        """Call each tick; writes pico_info when the device list was re-read."""
        if not discovered_at or discovered_at == self._discovered_at:
            return
        self._discovered_at = discovered_at
        self._write("pico_info", discovered_at, **info)
        log.info("Pico info: %s", json.dumps(info))

    # ── gaps ────────────────────────────────────────────────────────────────

    def _runup(self, last_packet: float) -> dict[str, Any]:
        before = [s for s in self.samples if s["fresh"] and last_packet - LOOKBACK_S <= s["t"] <= last_packet + 1]
        fridge = [(s["t"], s["fridge_a"]) for s in before if s["fridge_a"] is not None]
        supply = [s["supply_v"] for s in before if s["supply_v"] is not None]
        out: dict[str, Any] = {
            "fridge_a_last": fridge[-1][1] if fridge else None,
            "fridge_a_max_60s": max((a for _, a in fridge), default=None),
            "fridge_start_s_before": None,
            "supply_v_last": supply[-1] if supply else None,
            "supply_v_min_60s": min(supply, default=None),
            "supply_v_max_60s": max(supply, default=None),
        }
        # Latest compressor start: current up by FRIDGE_STEP_A within
        # STEP_SPAN_S. Several samples in a row pass that test; the first of
        # them is when it started.
        def stepped(i: int) -> bool:
            t, a = fridge[i]
            earlier = [b for tb, b in fridge[:i] if t - tb <= STEP_SPAN_S]
            return bool(earlier) and a - min(earlier) >= FRIDGE_STEP_A

        hit = next((i for i in range(len(fridge) - 1, 0, -1) if stepped(i)), None)
        if hit is not None:
            while hit > 1 and stepped(hit - 1):
                hit -= 1
            out["fridge_start_s_before"] = round(last_packet - fridge[hit][0], 1)
        last = self.samples[-1] if self.samples else {}
        out["bms_a"] = last.get("bms_a")
        out["bms_v"] = last.get("bms_v")
        return out

    def _start(self, now: float, last_packet: float, fridge_key: str | None) -> None:
        since_prev = None if self.last_end is None else round(last_packet - self.last_end, 1)
        wan = self.wan or {}
        self.count += 1
        self.open = {"started": last_packet, "n": self.count,
                     "wan_at_start": wan.get("in_use"),
                     "umr_reachable_at_start": wan.get("reachable"),
                     "wan_checked_s_ago": round(now - wan["at"], 1) if "at" in wan else None}
        rec = self._write("dropout_start", last_packet, n=self.count, fridge_key=fridge_key,
                          since_prev_end_s=since_prev, **self._runup(last_packet),
                          wan_in_use=self.open["wan_at_start"],
                          umr_reachable=self.open["umr_reachable_at_start"])
        log.warning("Pico dropout #%d started %s (fridge %s A, compressor start %s s before, "
                    "supply %s V, feed %s)", self.count, rec["iso"], rec["fridge_a_last"],
                    rec["fridge_start_s_before"], rec["supply_v_last"], rec["wan_in_use"])

    def _end(self, now: float, first_packet: float) -> None:
        o, self.open = self.open, None
        wan = self.wan or {}
        dur = round(first_packet - o["started"], 1)
        self._write("dropout_end", first_packet, n=o["n"], started=round(o["started"], 1),
                    duration_s=dur, wan_at_start=o["wan_at_start"], wan_at_end=wan.get("in_use"),
                    wan_changes=o.get("wan_changes", []),
                    bms_v_min=o.get("bms_v_min"), bms_a_min=o.get("bms_a_min"), bms_a_max=o.get("bms_a_max"))
        self.last_end = first_packet
        log.warning("Pico dropout #%d over after %.0f s", o["n"], dur)

    # ── reading back ────────────────────────────────────────────────────────

    def recent(self, limit: int = 200) -> list[dict[str, Any]]:
        try:
            lines = self.path.read_text().splitlines()[-limit:]
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def status(self, now: float | None = None) -> dict[str, Any]:
        now = now or time.time()
        return {"after_s": self.after_s, "dropouts_since_start": self.count,
                "in_dropout": self.open is not None,
                "current_gap_s": round(now - self.open["started"], 1) if self.open else None,
                "log": str(self.path)}
