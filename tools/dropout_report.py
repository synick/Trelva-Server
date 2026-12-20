"""
Summarise the Pico dropout log (dropouts.jsonl) against the three suspects.

    python tools/dropout_report.py data/dropouts.jsonl
    docker exec pico-dash python tools/dropout_report.py /data/dropouts.jsonl

  fridge   how many gaps began within FRIDGE_WINDOW_S of a compressor start
           (a jump in the fridge shunt's current), or with the Pico's supply
           voltage dipping
  period   the time between gaps, and whether they line up with a fixed
           period (a DHCP lease renewal is usually half the lease time)
  wan      how many gaps had a UMR feed change, or the router not answering,
           within WAN_WINDOW_S either side
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime
from pathlib import Path

FRIDGE_WINDOW_S = 30.0
WAN_WINDOW_S = 120.0
SUPPLY_DIP_V = 0.3        # supply this far below its high in the last minute = a dip
PERIODS_MIN = (15, 30, 60, 120, 240, 360, 720, 1440)
PERIOD_TOLERANCE = 0.05   # within 5 % of a whole number of periods


def load(path: Path) -> list[dict]:
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def analyse(events: list[dict]) -> dict:
    starts = [e for e in events if e["event"] == "dropout_start"]
    ends = {e["started"]: e for e in events if e["event"] == "dropout_end"}
    wans = [e for e in events if e["event"] == "wan_change" and not e.get("first")]
    restarts = [e["ts"] for e in events if e["event"] == "monitor_start"]

    rows = []
    for s in starts:
        end = ends.get(s["ts"])
        stop = end["ts"] if end else None
        lo, hi = s["ts"] - WAN_WINDOW_S, (stop or s["ts"]) + WAN_WINDOW_S
        near = [w for w in wans if lo <= w["ts"] <= hi]
        fs = s.get("fridge_start_s_before")
        dip = (s.get("supply_v_max_60s") is not None and s.get("supply_v_min_60s") is not None
               and s["supply_v_max_60s"] - s["supply_v_min_60s"] >= SUPPLY_DIP_V)
        rows.append({
            "start": s["ts"], "iso": s["iso"], "duration_s": end["duration_s"] if end else None,
            "fridge_a": s.get("fridge_a_last"), "fridge_start_s_before": fs,
            "fridge": fs is not None and fs <= FRIDGE_WINDOW_S, "supply_dip": dip,
            "supply_v_min": s.get("supply_v_min_60s"),
            "wan": bool(near) or s.get("umr_reachable") is False,
            "wan_detail": ", ".join(f"{w.get('was')}->{w.get('in_use')}"
                                    + ("" if w.get("reachable") else " (router not answering)")
                                    for w in near) or ("router not answering" if s.get("umr_reachable") is False else ""),
        })

    # Intervals between starts, skipping any that span a container restart.
    intervals = []
    for a, b in zip(rows, rows[1:]):
        if not any(a["start"] < r < b["start"] for r in restarts):
            intervals.append(b["start"] - a["start"])
    periods = []
    for pm in PERIODS_MIN:
        p = pm * 60
        hits = [iv for iv in intervals if iv >= p * (1 - PERIOD_TOLERANCE)
                and abs(iv / p - round(iv / p)) <= PERIOD_TOLERANCE]
        if intervals:
            periods.append({"period_min": pm, "matching": len(hits), "of": len(intervals)})
    return {"rows": rows, "intervals_s": intervals, "periods": periods,
            "wan_changes": len(wans), "restarts": len(restarts)}


def _fmt(v, nd=1):
    return "-" if v is None else (f"{v:.{nd}f}" if isinstance(v, float) else str(v))


def report(res: dict, out=sys.stdout) -> None:
    rows = res["rows"]
    if not rows:
        print("No dropouts logged yet.", file=out)
        return
    print(f"{'started':25} {'gap s':>7} {'fridge A':>8} {'comp. start':>11} {'supply min':>10}  feed", file=out)
    for r in rows:
        comp = "-" if r["fridge_start_s_before"] is None else f"{r['fridge_start_s_before']:.0f} s before"
        print(f"{r['iso']:25} {_fmt(r['duration_s'], 0):>7} {_fmt(r['fridge_a']):>8} {comp:>11} "
              f"{_fmt(r['supply_v_min'], 2):>10}  {r['wan_detail'] or '-'}", file=out)
    n = len(rows)
    print(f"\n{n} dropouts, {res['wan_changes']} feed changes, {res['restarts']} container starts", file=out)
    print(f"a) fridge:  {sum(r['fridge'] for r in rows)}/{n} began within {FRIDGE_WINDOW_S:.0f} s of a "
          f"compressor start; {sum(r['supply_dip'] for r in rows)}/{n} with a supply dip "
          f">= {SUPPLY_DIP_V} V", file=out)
    iv = res["intervals_s"]
    if iv:
        print(f"b) period:  between gaps median {statistics.median(iv) / 60:.1f} min "
              f"(min {min(iv) / 60:.1f}, max {max(iv) / 60:.1f})", file=out)
        best = max(res["periods"], key=lambda p: (p["matching"], -p["period_min"]))
        for p in res["periods"]:
            if p["matching"]:
                print(f"           {p['matching']}/{p['of']} intervals are whole multiples of "
                      f"{p['period_min']} min", file=out)
        if best["matching"] < max(2, len(iv) // 2):
            print("           no clear period yet", file=out)
        hours = sorted({datetime.fromisoformat(r["iso"]).strftime("%M") for r in rows})
        print(f"           minutes past the hour: {', '.join(hours)}", file=out)
    else:
        print("b) period:  need two dropouts in one container run", file=out)
    print(f"c) wan:     {sum(r['wan'] for r in rows)}/{n} had a feed change or the router not answering "
          f"within {WAN_WINDOW_S:.0f} s", file=out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("log", type=Path, nargs="?", default=Path("data/dropouts.jsonl"))
    ap.add_argument("--json", action="store_true", help="print the analysis as JSON")
    args = ap.parse_args(argv)
    res = analyse(load(args.log))
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        report(res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
