"""
Pico device model: turn device-info replies into devices, and sensor-state
broadcasts into readings.

Every device the Pico knows about (shunt channel, tank, battery, ...) owns a
run of consecutive "sensor slots" in the 0xB0 sensor-state broadcast. The
runs are laid out in device-id order, so a device's first slot is the sum of
the slot counts of every device before it.

Field meanings marked "verified" were checked against a live Pico
(2026-12-17): readings agree with each other and with the Pico's own screen
model (e.g. remaining Ah / capacity == SoC). Unconfirmed slots are kept as
raw values for the diagnostics screen.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .protocol import Properties, Value

# Device type code -> (kind, number of sensor slots it owns).
DEVICE_KINDS: dict[int, tuple[str, int]] = {
    0: ("null", 0),
    1: ("voltage", 1),          # "PICO INTERNAL" by name is the Pico itself
    2: ("current", 2),
    3: ("temperature", 1),
    4: ("unknown", 1),
    5: ("barometer", 2),
    6: ("resistive", 1),
    7: ("unknown", 1),          # local clock (seen live)
    8: ("tank", 1),
    9: ("battery", 5),
    10: ("system", 1),          # system/network settings + UTC clock
    13: ("inclinometer", 1),
    14: ("module", 1),          # a shunt/input module itself, e.g. "SCQ25T [1234]"
}
PICO_INTERNAL_SLOTS = 6

FLUID_TYPES = {1: "fresh_water", 2: "fuel", 3: "waste_water"}
BATTERY_TYPES = {
    1: "wet_low_maintenance", 2: "wet_maintenance_free", 3: "agm",
    4: "deep_cycle", 5: "gel", 6: "lifepo4",
}
INCLINOMETER_AXES = {1: "pitch", 2: "roll"}
DISPLAY_TYPES = {1: "simple", 2: "detailed"}

# The system device (type 10) carries the Pico's Wi-Fi name and password and
# the network addresses. None of its properties leave the backend.
PRIVATE_KINDS = {"system"}


@dataclass
class Device:
    id: int
    type_code: int
    kind: str
    name: str
    slots: int
    start: int = 0
    attrs: dict[str, Any] = field(default_factory=dict)
    # The hardware module a sensor sits on (prop 4). Kept out of public():
    # only the grouping it implies is shown, as attrs["module"].
    module_uid: int | None = None
    # PICO INTERNAL's numeric properties, for the dropout log's pico_info
    # (looking for a hardware revision). Not in public().
    info_props: dict[int, int] = field(default_factory=dict)

    @property
    def key(self) -> str:
        """Stable identifier, used for history and alarms."""
        return f"{self.kind}.{self.id}"

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "key": self.key, "kind": self.kind,
                "name": self.name, "type_code": self.type_code, **self.attrs}


def _second(values: dict[int, Value], pid: int) -> int | None:
    v = values.get(pid)
    return v.second if v is not None else None


def device_from_properties(device_id: int, props: Properties) -> Device:
    values, strings = props.values, props.strings
    type_code = _second(values, 1)
    if type_code is None:
        type_code = -1
    kind, slots = DEVICE_KINDS.get(type_code, ("unknown", 1))
    name = strings.get(3, "").strip()
    attrs: dict[str, Any] = {}

    info_props: dict[int, int] = {}
    if type_code == 1 and name == "PICO INTERNAL":
        kind, slots = "pico_internal", PICO_INTERNAL_SLOTS
        # Left out: prop 4 (the module's hardware id) and prop 7 (differs per device).
        info_props = {pid: v.signed for pid, v in sorted(values.items()) if pid not in (4, 7)}
    elif kind == "tank":
        cap = _second(values, 7)
        fluid = _second(values, 6)
        attrs["capacity_l"] = cap / 10 if cap is not None else None
        attrs["fluid"] = FLUID_TYPES.get(fluid, f"type_{fluid}")
    elif kind == "battery":
        cap = _second(values, 5)
        chem = _second(values, 8)
        attrs["capacity_ah"] = cap / 100 if cap is not None else None
        attrs["chemistry"] = BATTERY_TYPES.get(chem, f"type_{chem}")
        # Verified 2026-12-17: prop 14 = TTG SOC MIN x10 (200 = the 20 %
        # reserve the time-to-go runs to); prop 16 = DISPLAY TYPE (changed
        # 1 -> 2 when the setting was switched to Detailed on the Pico).
        reserve = _second(values, 14)
        if reserve is not None:
            attrs["ttg_reserve_pct"] = reserve / 10
        display = _second(values, 16)
        if display is not None:
            attrs["display_type"] = DISPLAY_TYPES.get(display, f"type_{display}")
    elif kind == "inclinometer":
        axis = _second(values, 3)
        attrs["axis"] = INCLINOMETER_AXES.get(axis, f"axis_{axis}")
        name = name or f"Inclinometer {attrs['axis']}"

    module_uid = None
    if kind in PORT_LINK_PROP or kind == "module":
        # Verified 2026-12-17 against the module manuals and the Pico's own
        # names ("SCQ25T [1234] 3" = port 3): prop 4 = the module the sensor
        # is on, prop 5 = its port, and PORT_LINK_PROP[kind] = the device the
        # port feeds (battery, tank or temperature), 255 = nothing.
        uid = values.get(4)
        module_uid = uid.number if uid is not None else None
        if kind in PORT_LINK_PROP:
            attrs["port"] = _second(values, 5)
            link = _second(values, PORT_LINK_PROP[kind])
            attrs["feeds_id"] = link if link not in (None, 255) else None

    if kind in PRIVATE_KINDS:
        name = "System"

    return Device(id=device_id, type_code=type_code, kind=kind, name=name,
                  slots=slots, attrs=attrs, module_uid=module_uid, info_props=info_props)


# Property holding the device a module port feeds, by sensor kind.
PORT_LINK_PROP = {"current": 10, "voltage": 6, "resistive": 7}

# Modules by model: ports per kind. Used to recognise a module from its
# sensors when no name gives the model away, and to draw empty ports.
MODULE_MODELS = {
    "SCQ25T": {"current": 4, "voltage": 3, "resistive": 4},
    "SC303": {"current": 1, "voltage": 2, "resistive": 3},
    "SC503": {"current": 1, "voltage": 2, "resistive": 3},
    "SCQ25": {"current": 4},
    "SCQ50": {"current": 4},
    "ST107": {"voltage": 3, "resistive": 4},
}
_MODEL_NAME = re.compile(r"^\s*(SC[A-Z0-9]+|ST\d+)\s*\[(\w+)\]")


def link_modules(devices: list[Device]) -> None:
    """Group sensors by physical module; sets attrs module, module_model,
    module_name on every sensor, and feeds (key and name) on linked ports."""
    by_id = {d.id: d for d in devices}
    groups: dict[int, list[Device]] = {}
    for d in devices:
        if d.module_uid is not None:
            groups.setdefault(d.module_uid, []).append(d)
    for members in groups.values():
        members.sort(key=lambda d: d.id)
        named = next((m for m in members if _MODEL_NAME.match(m.name)), None)
        if named:
            m = _MODEL_NAME.match(named.name)
            model, label = m.group(1), f"{m.group(1)} [{m.group(2)}]"
        else:
            counts = {k: sum(1 for d in members if d.kind == k) for k in PORT_LINK_PROP}
            counts = {k: v for k, v in counts.items() if v}
            model = next((name for name, ports in MODULE_MODELS.items() if ports == counts), "module")
            label = model if model != "module" else "Module"
        ref = members[0].id
        for d in members:
            d.attrs.update(module=ref, module_model=model, module_name=label)
            target = by_id.get(d.attrs.get("feeds_id")) if d.attrs.get("feeds_id") is not None else None
            if target is not None:
                d.attrs["feeds"] = {"key": target.key, "kind": target.kind, "name": target.name}


def assign_slots(devices: list[Device]) -> int:
    """Lay devices out over the sensor-state slots; returns slots used."""
    start = 0
    for dev in sorted(devices, key=lambda d: d.id):
        dev.start = start
        start += dev.slots
    link_modules(devices)
    return start


# ── Reading decode ──────────────────────────────────────────────────────────

def _raw(v: Value | None) -> dict[str, Any] | None:
    if v is None:
        return None
    return {"hex": v.data.hex(), "first": v.first, "second": v.second,
            "signed": v.signed}


def decode_device(dev: Device, state: dict[int, Value]) -> dict[str, Any]:
    """Readings for one device from one sensor-state property map."""
    slot = [state.get(dev.start + i) for i in range(dev.slots)]
    s0 = slot[0] if slot else None
    r: dict[str, Any] = {}

    if dev.kind == "battery":
        if s0:                                           # verified
            r["soc_pct"] = round(s0.first / 160, 1)
            r["remaining_ah"] = s0.second / 100
        if slot[1]:
            r["current_a"] = slot[1].second / 100        # verified
        if slot[2]:
            r["voltage_v"] = slot[2].second / 1000       # verified
        if r.get("voltage_v") is not None and r.get("current_a") is not None:
            r["power_w"] = round(r["voltage_v"] * r["current_a"], 1)
        r.update(_battery_time(dev, r))
        # Slot 4: the Pico's own time-to-go, in seconds (verified 2026-12-17).
        # Negative while discharging. It runs to the "TTG SOC MIN" reserve
        # (20 % by default), not to empty, and uses averaged current
        # (~20-30 s at the default TTG AVG setting).
        ttg = slot[4] if len(slot) > 4 else None
        if ttg is not None and ttg.available and ttg.signed != 0:
            r["time_remaining_s"] = abs(ttg.signed)
            r["time_remaining_source"] = "pico"
            r["ttg_direction"] = "discharge" if ttg.signed < 0 else "charge"
        elif "time_remaining_s" in r:
            r["time_remaining_source"] = "estimate"
    elif dev.kind == "tank" and s0:                      # verified
        r["level_pct"] = s0.first / 10
        r["volume_l"] = s0.second / 10
    elif dev.kind == "temperature" and s0:               # verified
        r["temp_c"] = s0.second / 10
    elif dev.kind == "barometer" and s0:                 # verified vs Pico screen
        r["pressure_mbar"] = s0.number / 100
        # Slot 1: the Pico's pressure trend (manual 8.3.1, shown in mbar/h on
        # its barograph screen), signed, in Pa/h = 0.01 mbar/h. Verified
        # 2026-12-17: over a 12-minute live log it matched the least-squares
        # slope of the Pico's own last-hour barograph to within 2.4 Pa/h at
        # scale 1.008, stepping once a minute as the slope changed.
        s1 = slot[1] if len(slot) > 1 else None
        if s1 is not None and s1.available:
            r["trend_mbar_h"] = s1.signed / 100
    elif dev.kind == "pico_internal" and s0:             # verified vs supply
        r["supply_v"] = s0.second / 1000
        # Slots 1-3 are never broadcast. Slot 4: when the Pico's settings were
        # last changed (Unix seconds, Pico clock). Verified 2026-12-17: it
        # jumped from 2026-06-09 to the minute DISPLAY TYPE was changed on the
        # Pico, and stayed put otherwise. Slot 5 (-1002) never changed.
        s4 = slot[4] if len(slot) > 4 else None
        if s4 is not None and s4.available and s4.number > 1_500_000_000:
            r["settings_changed_utc"] = s4.number
    elif dev.kind == "voltage" and s0:
        v = s0.second / 1000
        r["voltage_v"] = v
        r["connected"] = v > 0.1
    elif dev.kind == "current" and s0:                   # verified
        r["current_a"] = s0.second / 100
        # Slot 1: the sensor's Coulomb counter (manual 7.9.2), the total charge
        # through it since last reset on the Pico, signed 32-bit mAh, same
        # sign as the current. Verified 2026-12-17: it tracked the integral
        # of the current to 1 mAh per 3.6 A·s over a 4-minute live log.
        s1 = slot[1] if len(slot) > 1 else None
        if s1 is not None and s1.available:
            r["charge_ah"] = s1.signed / 1000
    elif dev.kind == "resistive" and s0:
        r["ohm"] = s0.second if s0.second >= 0 else None
        r["connected"] = s0.second >= 0
    elif dev.kind == "inclinometer" and s0:
        r["angle_deg"] = s0.second / 10
    elif dev.kind == "system" and s0:
        r["clock_utc"] = s0.number                       # unix seconds
    elif dev.kind == "unknown" and dev.type_code == 7 and s0:
        r["clock_local"] = s0.number

    if dev.kind not in PRIVATE_KINDS:
        r["raw"] = [_raw(v) for v in slot]
    return r


def _battery_time(dev: Device, r: dict[str, Any]) -> dict[str, Any]:
    """Fallback time to empty or full (Ah / A), used when the Pico's own
    time-to-go isn't available."""
    cur = r.get("current_a")
    rem = r.get("remaining_ah")
    cap = dev.attrs.get("capacity_ah")
    if cur is None or rem is None:
        return {}
    if abs(cur) < 0.1:
        return {"state": "idle", "time_remaining_s": None}
    if cur < 0:
        return {"state": "discharging", "time_remaining_s": int(rem / -cur * 3600)}
    if cap:
        return {"state": "charging",
                "time_remaining_s": int(max(cap - rem, 0) / cur * 3600)}
    return {"state": "charging", "time_remaining_s": None}
