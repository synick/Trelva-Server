"""The Pico dropout log: gap detection, the fridge / supply / WAN context, the report."""

import io
import json

from backend.dropouts import DropoutMonitor, wan_summary
from tools import dropout_report

FRIDGE = "current.10.current_a"


def snap(ago):
    return {"last_seen_ago": ago, "currents": [{"key": "current.10", "name": "Fridge"}]}


def metrics(fridge=0.2, supply=13.2, bms_v=13.3, bms_a=-1.0):
    m = {FRIDGE: {"value": fridge}, "pico.supply_v": {"value": supply},
         "bms.main.voltage_v": {"value": bms_v}, "bms.main.current_a": {"value": bms_a}}
    return {k: v for k, v in m.items() if v["value"] is not None}


def wan(in_use="wan", ok=True):
    return {"ok": ok, "mock": False, "in_use": in_use, "primary": "wan",
            "feeds": [{"id": "wan", "state": "in_use" if in_use == "wan" else "standby"},
                      {"id": "lte", "state": "in_use" if in_use == "lte" else "standby"}]}


def run(mon, t0, seconds, ago_fn, m_fn=lambda t: metrics()):
    for t in range(t0, t0 + seconds):
        mon.observe(float(t), snap(ago_fn(t)), m_fn(t))


def events(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_gap_after_compressor_start_is_logged_with_its_context(tmp_path):
    log = tmp_path / "dropouts.jsonl"
    mon = DropoutMonitor(log, after_s=5)
    mon.started(1000.0)
    mon.wan_status(1000.0, wan("wan"))
    # Fridge idles at 0.2 A, compressor kicks in at t=1040 (5.5 A), supply sags.
    fridge = lambda t: metrics(fridge=5.5 if t >= 1040 else 0.2, supply=12.7 if t >= 1040 else 13.2)
    run(mon, 1000, 50, lambda t: 0.1, fridge)                  # healthy to 1049
    run(mon, 1050, 30, lambda t: t - 1049.5, fridge)           # silent from 1049.5
    mon.wan_status(1065.0, wan("lte"))                         # feed flips mid-gap
    run(mon, 1080, 3, lambda t: 0.2, fridge)                   # back at ~1079.8

    ev = events(log)
    kinds = [e["event"] for e in ev]
    assert kinds == ["monitor_start", "wan_change", "dropout_start", "wan_change", "dropout_end"]
    start, change, end = ev[2], ev[3], ev[4]
    assert start["ts"] == 1049.5 and start["fridge_key"] == FRIDGE
    assert start["fridge_a_last"] == 5.5 and start["fridge_a_max_60s"] == 5.5
    assert start["fridge_start_s_before"] == 9.5               # 1049.5 - 1040
    assert start["supply_v_min_60s"] == 12.7 and start["wan_in_use"] == "wan"
    assert change["during_dropout"] and change["was"] == "wan" and change["in_use"] == "lte"
    assert end["started"] == 1049.5 and 29 < end["duration_s"] < 31
    assert end["wan_at_start"] == "wan" and end["wan_at_end"] == "lte"
    assert end["bms_v_min"] == 13.3 and len(end["wan_changes"]) == 1

    out = io.StringIO()
    res = dropout_report.analyse(ev)
    dropout_report.report(res, out)
    assert res["rows"][0]["fridge"] and res["rows"][0]["wan"] and res["rows"][0]["supply_dip"]
    assert "1/1 began within 30 s of a compressor start" in out.getvalue()


def test_no_gap_before_anything_heard_and_none_while_healthy(tmp_path):
    mon = DropoutMonitor(tmp_path / "d.jsonl", after_s=5)
    run(mon, 0, 30, lambda t: None)        # Pico never heard
    run(mon, 30, 30, lambda t: 30.0 + t)   # stale from the start: not a dropout we saw begin
    run(mon, 60, 30, lambda t: 0.1)
    assert mon.count == 0 and not (tmp_path / "d.jsonl").exists()


def test_report_finds_a_regular_interval(tmp_path):
    ev = [{"event": "monitor_start", "ts": 0, "iso": "2026-12-19T00:00:00+10:00"}]
    for i in range(5):
        t = 1000 + i * 3600 + (i % 2) * 20       # hourly, give or take 20 s
        ev.append({"event": "dropout_start", "n": i + 1, "ts": t,
                   "iso": f"2026-12-19T0{i}:16:40+10:00"})
        ev.append({"event": "dropout_end", "n": i + 1, "ts": t + 60, "started": t, "duration_s": 60})
    res = dropout_report.analyse(ev)
    hourly = next(p for p in res["periods"] if p["period_min"] == 60)
    assert hourly == {"period_min": 60, "matching": 4, "of": 4}
    assert not any(r["fridge"] or r["wan"] for r in res["rows"])


def test_wan_summary_marks_an_unreachable_router():
    assert wan_summary({"ok": False, "error": "Can't reach the router"})["reachable"] is False
    assert wan_summary(wan("lte"))["in_use"] == "lte"


def test_pico_info_written_once_per_device_read(tmp_path):
    mon = DropoutMonitor(tmp_path / "d.jsonl")
    for _ in range(3):
        mon.pico_info(5.0, 100.0, {"devices": 3})
    mon.pico_info(6.0, 200.0, {"devices": 4})
    assert [e["devices"] for e in events(tmp_path / "d.jsonl")] == [3, 4]


def test_pico_internal_props_kept_without_its_id(devices):
    internal = next(d for d in devices if d.kind == "pico_internal")
    assert internal.info_props and not {4, 7} & internal.info_props.keys()
    assert "info_props" not in internal.public()
