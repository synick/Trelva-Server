import asyncio
import json

from backend.alarms import AlarmEngine, Rule
from backend.history import History


def metric(v):
    return {"battery.1.soc_pct": {"value": v, "label": "soc", "unit": "%"}}


def engine(tmp_path):
    e = AlarmEngine(tmp_path / "alarms.json")
    e.rules = [Rule("low", "battery.1.soc_pct", "below", 20, "Battery low", delay_s=30)]
    return e


def test_alarm_waits_for_delay_then_fires(tmp_path):
    e = engine(tmp_path)
    e.evaluate(metric(10), now=1000)
    assert e.active(metric(10), now=1000) == []
    e.evaluate(metric(10), now=1031)
    [a] = e.active(metric(10), now=1031)
    assert a["id"] == "low" and a["value"] == 10


def test_brief_dip_does_not_fire(tmp_path):
    e = engine(tmp_path)
    e.evaluate(metric(10), now=1000)
    e.evaluate(metric(50), now=1010)
    e.evaluate(metric(10), now=1035)
    assert e.active(metric(10), now=1035) == []


def test_snooze_and_dismiss(tmp_path):
    e = engine(tmp_path)
    e.evaluate(metric(10), now=0)
    e.evaluate(metric(10), now=31)
    e.snooze("low", 5)
    assert e.active(metric(10)) == []
    e._state["low"].snoozed_until = 0
    e.dismiss("low")
    assert e.active(metric(10)) == []
    # Condition clears, then breaches again: the dismissal no longer applies.
    e.evaluate(metric(50), now=100)
    e.evaluate(metric(10), now=200)
    e.evaluate(metric(10), now=231)
    assert len(e.active(metric(10), now=231)) == 1


def test_defaults_written_once_from_devices(tmp_path):
    e = AlarmEngine(tmp_path / "alarms.json")
    snap = {"batteries": [{"key": "battery.28", "name": "Main"}],
            "tanks": [{"key": "tank.29", "name": "TANK 1", "fluid": "fresh_water"}]}
    e.ensure_defaults(snap)
    ids = {r["id"] for r in json.loads((tmp_path / "alarms.json").read_text())["rules"]}
    assert ids == {"pico-offline", "battery.28-soc-low", "battery.28-volt-low", "tank.29-low"}
    e.rules = []
    e.ensure_defaults(snap)            # file exists: user edits are kept
    assert e.rules == []


def test_history_averages_and_buckets(tmp_path):
    h = History(tmp_path / "h.db", interval_s=0)
    h.add(metric(10))
    h.add(metric(20))
    asyncio.run(h.maybe_flush())
    pts = asyncio.run(h.query("battery.1.soc_pct", hours=1))
    assert len(pts) == 1 and pts[0][1] == 15.0


def test_snoozed_alarms_are_listed_apart_until_they_ring_again(tmp_path):
    e = engine(tmp_path)
    e.evaluate(metric(10), now=1000)
    e.evaluate(metric(10), now=1031)
    e.snooze("low", 5)
    now = e._state["low"].snoozed_until - 60          # a minute before the snooze ends
    assert e.active(metric(10), now=now) == []
    [s] = e.snoozed(metric(10), now=now)
    assert s["id"] == "low" and s["value"] == 10 and s["snoozed_until"] == now + 60
    later = now + 61
    assert e.snoozed(metric(10), now=later) == []      # it's back with the others
    assert [a["id"] for a in e.active(metric(10), now=later)] == ["low"]
    e.snooze("low", 5)
    e.dismiss("low")
    assert e.snoozed(metric(10)) == [] and e.active(metric(10)) == []   # dismissed: neither


def test_a_bad_rule_in_the_file_is_skipped_not_fatal(tmp_path):
    import json as _json
    from backend.alarms import AlarmEngine
    p = tmp_path / "alarms.json"
    p.write_text(_json.dumps({"rules": [
        {"id": "ok", "metric": "battery.0.soc_pct", "condition": "below", "value": 20},
        {"id": "bad", "metric": "battery.0.soc_pct", "condition": "below", "value": "oops"},
    ]}))
    eng = AlarmEngine(p)
    eng.load()
    assert [r.id for r in eng.rules] == ["ok"]
    p.write_text("{not json")
    eng.load()
    assert eng.rules == []


def test_pairing_uses_only_the_configured_hub(tmp_path):
    import asyncio
    import pytest as _pytest
    from backend.uplink import DEFAULT_CLOUD_URL, PairError, Uplink
    assert DEFAULT_CLOUD_URL == "" or DEFAULT_CLOUD_URL.startswith("https://")   # blank in the free edition
    up = Uplink(tmp_path, lambda: {}, cloud_url="")
    with _pytest.raises(PairError, match="CLOUD_URL"):
        asyncio.run(up.pair("ABCD", cloud_url="https://attacker.example"))
    up = Uplink(tmp_path, lambda: {}, cloud_url="https://test-hub.example")
    with _pytest.raises(PairError, match="test-hub.example"):
        asyncio.run(up.pair("ABCD", cloud_url="https://hub.other.example"))
