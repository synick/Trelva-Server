from backend.simarine.devices import decode_device


def by_name(devices, kind, name):
    return next(d for d in devices if d.kind == kind and d.name == name)


def test_device_list_matches_the_van(devices):
    kinds = [d.kind for d in devices]
    assert kinds.count("battery") == 1
    assert kinds.count("tank") == 1
    assert kinds.count("current") == 5
    assert "pico_internal" in kinds and "barometer" in kinds

    main = by_name(devices, "battery", "Main")
    assert main.attrs == {"capacity_ah": 198.0, "chemistry": "lifepo4",
                          "ttg_reserve_pct": 20.0, "display_type": "simple"}
    tank = by_name(devices, "tank", "TANK 1")
    assert tank.attrs == {"capacity_l": 45.0, "fluid": "fresh_water"}


def test_slot_layout(devices, state):
    assert by_name(devices, "battery", "Main").start == 34
    assert by_name(devices, "tank", "TANK 1").start == 39
    assert by_name(devices, "temperature", "Cabin").start == 40
    assert max(state) == 40  # the broadcast ends exactly at the last device


def test_battery_readings_agree_with_each_other(devices, state):
    main = by_name(devices, "battery", "Main")
    r = decode_device(main, state)
    assert 80 < r["soc_pct"] < 100
    assert abs(r["remaining_ah"] / 198.0 * 100 - r["soc_pct"]) < 0.2
    assert 12.5 < r["voltage_v"] < 14.6
    assert r["current_a"] < 0 and r["state"] == "discharging"
    assert r["power_w"] == round(r["voltage_v"] * r["current_a"], 1)
    # Time to go is the Pico's own figure (slot 4), not our estimate.
    assert r["time_remaining_source"] == "pico" and r["ttg_direction"] == "discharge"
    assert r["time_remaining_s"] == abs(state[main.start + 4].signed)


def test_display_type_detailed():
    from backend.simarine.devices import device_from_properties
    from backend.simarine.protocol import Properties, Value

    props = Properties({1: Value(bytes.fromhex("00000009")), 16: Value(bytes.fromhex("00000002"))},
                       {3: "Main"})
    assert device_from_properties(28, props).attrs["display_type"] == "detailed"


def test_slot4_is_time_to_go_to_the_20pct_reserve():
    """Logged live at 1 Hz: slot 4 == (remaining - 20 % of capacity) / average current."""
    import json
    from statistics import mean
    from conftest import ROOT

    log = json.loads((ROOT / "tests/fixtures/battery_ttg_log.json").read_text())
    rows, cap = log["rows"], log["capacity_ah"]
    avg_a = mean(-r["current_a"] for r in rows)

    def error(floor):
        return mean(abs(abs(r["slot4"]) - (r["rem_ah"] - floor * cap) * 3600 / avg_a) / abs(r["slot4"])
                    for r in rows)

    assert all(r["slot4"] < 0 for r in rows)          # discharging -> negative
    assert error(0.20) < 0.01
    assert error(0.20) < min(error(0.0), error(0.15), error(0.25)) / 5
    assert {r["slot3_hex"] for r in rows} == {"7fffffff"}   # slot 3 not available here


def test_tank_level_matches_volume(devices, state):
    tank = by_name(devices, "tank", "TANK 1")
    r = decode_device(tank, state)
    assert abs(r["volume_l"] / 45.0 * 100 - r["level_pct"]) < 0.5


def test_other_sensors(devices, state):
    assert 0 < decode_device(by_name(devices, "temperature", "Cabin"), state)["temp_c"] < 50
    baro = next(d for d in devices if d.kind == "barometer")
    assert 950 < decode_device(baro, state)["pressure_mbar"] < 1050
    pico = next(d for d in devices if d.kind == "pico_internal")
    assert 11 < decode_device(pico, state)["supply_v"] < 15
    main_power = next(d for d in devices if d.kind == "current" and d.name == "Main Power")
    assert decode_device(main_power, state)["current_a"] < 0


def test_unplugged_resistive_input_reads_none(devices, state):
    unplugged = [decode_device(d, state) for d in devices if d.kind == "resistive"]
    assert any(r["ohm"] is None and not r["connected"] for r in unplugged)


def test_shunt_slot1_is_the_coulomb_counter_in_mah():
    """Logged live: the counter tracks the integral of the current, 1 count per mAh (3.6 A·s)."""
    import json
    from conftest import ROOT

    rows = json.loads((ROOT / "tests/fixtures/shunt_counter_log.json").read_text())["rows"]
    amp_s = sum((a["current_a"] + b["current_a"]) / 2 * (b["t"] - a["t"]) for a, b in zip(rows, rows[1:]))
    counted_mah = rows[-1]["counter"] - rows[0]["counter"]
    assert amp_s < -1000                                   # several minutes of real draw
    assert abs(counted_mah - amp_s / 3.6) / abs(amp_s / 3.6) < 0.03


def test_current_sensors_report_their_charge_total(devices, state):
    from backend.simarine.devices import decode_device

    for dev in (d for d in devices if d.kind == "current"):
        r = decode_device(dev, state)
        assert r["charge_ah"] == state[dev.start + 1].signed / 1000


def test_sensors_are_grouped_by_module_with_ports(devices):
    """Prop 4 = module, prop 5 = port, link prop = what the port feeds."""
    by_id = {d.id: d for d in devices}
    quad = [d for d in devices if d.attrs.get("module_model") == "SCQ25T"]
    assert sorted((d.kind, d.attrs["port"]) for d in quad if d.kind != "module") == sorted(
        [("current", n) for n in range(1, 5)] + [("voltage", n) for n in range(1, 4)]
        + [("resistive", n) for n in range(1, 5)])
    assert len({d.attrs["module"] for d in quad}) == 1
    assert by_id[12].attrs["port"] == 3 and by_id[12].attrs["feeds"]["kind"] == "battery"   # Solar Input
    assert by_id[17].attrs["feeds"] == {"key": "tank.29", "kind": "tank", "name": "TANK 1"}
    assert by_id[11].attrs["feeds_id"] is None and "feeds" not in by_id[11].attrs          # unused shunt
    single = [d for d in devices if d.attrs.get("module_model") == "SC303"]
    assert {(d.kind, d.attrs["port"]) for d in single} >= {("current", 1), ("voltage", 1), ("resistive", 3)}
    assert by_id[27].attrs["feeds"]["kind"] == "temperature"                               # NTC socket


def test_module_hardware_id_stays_out_of_the_api(devices):
    for d in devices:
        if d.module_uid is not None:
            assert "module_uid" not in d.public()
            if d.module_uid > 9999:   # a real serial (the scrubbed capture uses 1 and 2)
                assert str(d.module_uid) not in str(d.public())


def test_module_model_is_recognised_from_ports_when_names_are_custom(devices):
    import copy
    from backend.simarine.devices import link_modules

    devs = copy.deepcopy(devices)
    for d in devs:
        d.name = "renamed"
        d.attrs = {k: v for k, v in d.attrs.items() if not k.startswith("module")}
    link_modules(devs)
    models = {d.attrs.get("module_model") for d in devs if d.module_uid is not None}
    assert models == {"SCQ25T", "SC303"}


def test_barometer_slot1_is_the_pressure_trend_in_pa_per_hour():
    """Logged live: slot 1 follows the least-squares slope of the Pico's last-hour barograph, in Pa/h."""
    import json
    import statistics as st
    from conftest import ROOT

    rows = json.loads((ROOT / "tests/fixtures/baro_trend_log.json").read_text())["rows"]
    hours = [-i * 300 / 3600 for i in range(13)]                  # 5-minute samples, newest first
    errors = []
    for r in rows:
        ys = r["barograph_pa"]
        mx, my = st.mean(hours), st.mean(ys)
        slope = sum((x - mx) * (y - my) for x, y in zip(hours, ys)) / sum((x - mx) ** 2 for x in hours)
        errors.append(abs(r["slot1"] - slope))
    assert len(rows) > 20 and st.mean(errors) < 5                  # Pa/h; the trend itself is ~100


def test_barometer_reports_its_trend(devices, state):
    from backend.simarine.devices import decode_device

    baro = next(d for d in devices if d.kind == "barometer")
    s1 = state[baro.start + 1]
    r = decode_device(baro, state)
    assert r.get("trend_mbar_h") == (s1.signed / 100 if s1.available else None)


def test_pico_reports_when_its_settings_last_changed(devices, state):
    """Pico-internal slot 4: the Pico's last settings change (here 9 June 2026)."""
    from backend.simarine.devices import decode_device

    internal = next(d for d in devices if d.kind == "pico_internal")
    assert decode_device(internal, state)["settings_changed_utc"] == state[internal.start + 4].number == 1780981675


def test_client_rereads_devices_when_pico_settings_change(devices, state):
    import dataclasses
    from backend.simarine import protocol as p
    from backend.simarine.client import PicoClient
    from backend.simarine.devices import assign_slots

    client = PicoClient()
    client.devices = [dataclasses.replace(d) for d in devices]
    assign_slots(client.devices)
    slot = next(d for d in client.devices if d.kind == "pico_internal").start + 4

    client.state = dict(state)
    client._check_settings_changed()
    assert not client._rediscover.is_set()                     # first sighting: nothing to compare

    client.state[slot] = p.Value((1797508970).to_bytes(4, "big"))
    client._check_settings_changed()
    assert client._rediscover.is_set()
    assert client.settings_changed_utc == 1797508970
