"""Flatten a Pico snapshot into named numeric metrics for history and alarms."""

from __future__ import annotations

from typing import Any

# group -> {field: (label, unit)}
METRIC_FIELDS: dict[str, dict[str, tuple[str, str]]] = {
    "batteries": {"soc_pct": ("State of charge", "%"), "voltage_v": ("Voltage", "V"),
                  "current_a": ("Current", "A"), "remaining_ah": ("Remaining", "Ah")},
    "tanks": {"level_pct": ("Level", "%"), "volume_l": ("Volume", "L")},
    "temperatures": {"temp_c": ("Temperature", "°C")},
    "barometers": {"pressure_mbar": ("Pressure", "mbar"), "trend_mbar_h": ("Trend", "mbar/h")},
    "inclinometers": {"angle_deg": ("Angle", "°")},
    "currents": {"current_a": ("Current", "A"), "charge_ah": ("Net charge", "Ah")},
    "voltages": {"voltage_v": ("Voltage", "V")},
}


BMS_FIELDS: dict[str, tuple[str, str]] = {
    "soc_pct": ("state of charge (BMS)", "%"), "voltage_v": ("voltage (BMS)", "V"),
    "current_a": ("current (BMS)", "A"), "temp_c": ("battery temperature", "°C"),
    "cell_min_v": ("lowest cell", "V"), "cell_max_v": ("highest cell", "V"),
    "cell_delta_mv": ("cell imbalance", "mV"), "full_ah": ("full capacity", "Ah"),
    "health_pct": ("health", "%"),
}


# Values the app shows that aren't kept in history or used by alarms: they go
# only to the Cloud Hub, so the app shows the same cards away from the van.
LIVE_FIELDS: dict[str, dict[str, tuple[str, str]]] = {
    "batteries": {"capacity_ah": ("Capacity", "Ah"), "power_w": ("Power", "W"),
                  "time_remaining_s": ("Time left", "s")},
    "tanks": {"capacity_l": ("Capacity", "L")},
    "currents": {"power_w": ("Power", "W")},
}
# Fixed text details sent in the manifest (the hub stores no text readings).
INFO_FIELDS: dict[str, tuple[str, ...]] = {"batteries": ("chemistry",)}

BMS_LIVE_FIELDS: dict[str, tuple[str, str]] = {
    "remaining_ah": ("remaining (BMS)", "Ah"), "power_w": ("power (BMS)", "W"),
    "cycles": ("cycles", ""), "rated_ah": ("rated capacity", "Ah"),
}


def cloud_values(snapshot: dict[str, Any]) -> dict[str, float]:
    """What goes to the Cloud Hub: the history readings plus the live-only ones."""
    out = {k: v["value"] for k, v in flatten(snapshot).items()}
    for group, fields in LIVE_FIELDS.items():
        for dev in snapshot.get(group, []):
            for fname in fields:
                val = dev.get(fname)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    out[f"{dev['key']}.{fname}"] = float(val)
    for b in snapshot.get("bms", []):
        if not b.get("online"):
            continue
        for fname in BMS_LIVE_FIELDS:
            val = b.get(fname)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                out[f"{b['key']}.{fname}"] = float(val)
    return out


def flatten(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{metric_key: {"value", "label", "unit"}} for every numeric reading."""
    out: dict[str, dict[str, Any]] = {}
    for group, fields in METRIC_FIELDS.items():
        for dev in snapshot.get(group, []):
            for fname, (flabel, unit) in fields.items():
                val = dev.get(fname)
                if isinstance(val, (int, float)):
                    out[f"{dev['key']}.{fname}"] = {
                        "value": float(val), "label": f"{dev['name']} {flabel.lower()}",
                        "unit": unit}
    supply = snapshot.get("pico", {}).get("supply_v")
    if isinstance(supply, (int, float)):
        out["pico.supply_v"] = {"value": float(supply), "label": "Pico supply", "unit": "V"}
    out["pico.online"] = {"value": 1.0 if snapshot.get("online") else 0.0,
                          "label": "Pico online", "unit": ""}
    # The battery's own BMS, over Bluetooth (only while its readings are fresh).
    for b in snapshot.get("bms", []):
        out[f"{b['key']}.online"] = {"value": 1.0 if b.get("online") else 0.0,
                                     "label": f"{b['name']} Bluetooth online", "unit": ""}
        if not b.get("online"):
            continue
        for fname, (flabel, unit) in BMS_FIELDS.items():
            val = b.get(fname)
            if isinstance(val, (int, float)):
                out[f"{b['key']}.{fname}"] = {"value": float(val),
                                              "label": f"{b['name']} {flabel}", "unit": unit}
        out[f"{b['key']}.problems"] = {"value": float(len(b.get("problems") or [])),
                                       "label": f"{b['name']} BMS alarms active", "unit": ""}
    return out


# The type each snapshot group's devices have in the cloud's sensor manifest.
GROUP_TYPES = {"batteries": "battery", "tanks": "tank", "temperatures": "temperature",
               "barometers": "barometer", "inclinometers": "inclinometer", "currents": "current",
               "voltages": "voltage"}


def manifest(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """The devices this van has and every value each can report, for the cloud.

    Built from the field definitions, not from the current readings, so a
    value that's briefly missing (a Bluetooth battery out of range) doesn't
    change it. One entry per physical device: tiers limit devices, not values.
    """
    out: list[dict[str, Any]] = [{
        "id": "pico", "type": "monitor", "label": "Pico",
        "values": {"supply_v": {"unit": "V", "label": "Supply"}, "online": {"unit": "", "label": "Online"}}}]
    for group, fields in METRIC_FIELDS.items():
        for dev in snapshot.get(group, []):
            if isinstance(dev, dict) and dev.get("key"):
                every = {**fields, **LIVE_FIELDS.get(group, {})}
                entry = {"id": dev["key"], "type": GROUP_TYPES[group], "label": str(dev.get("name") or dev["key"]),
                         "values": {f: {"unit": u, "label": l} for f, (l, u) in every.items()}}
                info = {f: dev[f].strip() for f in INFO_FIELDS.get(group, ())
                        if isinstance(dev.get(f), str) and dev[f].strip()}
                if info:
                    entry["info"] = info
                out.append(entry)
    for b in snapshot.get("bms", []):
        if isinstance(b, dict) and b.get("key"):
            vals = {f: {"unit": u, "label": l} for f, (l, u) in {**BMS_FIELDS, **BMS_LIVE_FIELDS}.items()}
            vals["online"] = {"unit": "", "label": "Bluetooth online"}
            vals["problems"] = {"unit": "", "label": "BMS alarms active"}
            out.append({"id": b["key"], "type": "battery", "label": str(b.get("name") or b["key"]), "values": vals})
    return out
