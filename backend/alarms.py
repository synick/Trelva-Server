"""
Alarms, modelled on the Pico's own: a low or high limit on a reading, a
delay before it triggers, and Hide / Snooze (5 or 30 min) / Dismiss on the
alarm screen. Dismiss silences an alarm until its condition clears.

The Pico's own alarm settings can't be read over the network (no known
message for them), so rules live in DATA_DIR/alarms.json. Sensible defaults
are written the first time the device list is known.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


@dataclass
class Rule:
    id: str
    metric: str
    condition: str          # "below" or "above"
    value: float
    label: str = ""
    delay_s: float = 30.0
    enabled: bool = True
    silent: bool = False


MAX_RULES = 200
MAX_TEXT = {"id": 64, "metric": 128, "label": 120}
MAX_DELAY_S = 7 * 86400


def parse_rule(r: Any) -> Rule:
    """A rule from JSON, checked: right types, sane sizes. A rule with text
    where a number belongs used to stop the alarm loop every second."""
    if not isinstance(r, dict):
        raise ValueError("each rule must be an object")
    out: dict[str, Any] = {}
    for name, limit in MAX_TEXT.items():
        v = r.get(name, "")
        if not isinstance(v, str) or len(v) > limit or (name != "label" and not v):
            raise ValueError(f"rule {name} must be text of 1-{limit} characters"
                             if name != "label" else f"rule label must be text of at most {limit} characters")
        out[name] = v
    if r.get("condition") not in ("below", "above"):
        raise ValueError(f"rule {out['id']}: condition must be 'below' or 'above'")
    out["condition"] = r["condition"]
    for name, default in (("value", None), ("delay_s", 30.0)):
        v = r.get(name, default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
            raise ValueError(f"rule {out['id']}: {name} must be a number")
        out[name] = float(v)
    if not 0 <= out["delay_s"] <= MAX_DELAY_S:
        raise ValueError(f"rule {out['id']}: delay_s must be 0 to {MAX_DELAY_S}")
    for name in ("enabled", "silent"):
        v = r.get(name, name == "enabled")
        if not isinstance(v, bool):
            raise ValueError(f"rule {out['id']}: {name} must be true or false")
        out[name] = v
    return Rule(**out)


@dataclass
class _RuleState:
    breach_since: float | None = None
    active_since: float | None = None
    snoozed_until: float = 0.0
    dismissed: bool = False


@dataclass
class AlarmEngine:
    path: Path
    rules: list[Rule] = field(default_factory=list)
    _state: dict[str, _RuleState] = field(default_factory=dict)

    def load(self) -> bool:
        if not self.path.exists():
            return False
        try:
            data = json.loads(self.path.read_text())
            raw = data.get("rules", []) if isinstance(data, dict) else []
        except (OSError, ValueError) as exc:
            log.warning("alarm rules unreadable (%s); no alarms until they're saved again", exc)
            self.rules = []
            return True
        self.rules = []
        for r in raw[:MAX_RULES]:
            try:
                self.rules.append(parse_rule(r))
            except ValueError as exc:               # skip a bad rule, keep the rest working
                log.warning("skipping an alarm rule: %s", exc)
        return True

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"rules": [asdict(r) for r in self.rules]}, indent=2))
        tmp.replace(self.path)

    def replace_rules(self, rules: list[dict[str, Any]]) -> None:
        if len(rules) > MAX_RULES:
            raise ValueError(f"at most {MAX_RULES} rules")
        parsed = [parse_rule(r) for r in rules]
        if len({r.id for r in parsed}) != len(parsed):
            raise ValueError("rule ids must be unique")
        self.rules = parsed
        self._state = {k: v for k, v in self._state.items() if k in {r.id for r in parsed}}
        self.save()

    def ensure_defaults(self, snapshot: dict[str, Any]) -> None:
        """Write default rules once, when the device list is first known."""
        if self.path.exists() or not snapshot.get("batteries") and not snapshot.get("tanks"):
            return
        rules = [Rule("pico-offline", "pico.online", "below", 0.5,
                      "Pico not reachable", delay_s=60)]
        for b in snapshot.get("batteries", []):
            rules.append(Rule(f"{b['key']}-soc-low", f"{b['key']}.soc_pct", "below", 20,
                              f"{b['name']} battery low", delay_s=60))
            rules.append(Rule(f"{b['key']}-volt-low", f"{b['key']}.voltage_v", "below", 12.0,
                              f"{b['name']} voltage low", delay_s=120))
        for t in snapshot.get("tanks", []):
            if t.get("fluid") == "waste_water":
                rules.append(Rule(f"{t['key']}-high", f"{t['key']}.level_pct", "above", 85,
                                  f"{t['name']} nearly full", delay_s=60))
            else:
                rules.append(Rule(f"{t['key']}-low", f"{t['key']}.level_pct", "below", 15,
                                  f"{t['name']} low", delay_s=60))
        self.rules = rules
        self.save()
        log.info("Wrote %d default alarm rules to %s", len(rules), self.path)

    def evaluate(self, metrics: dict[str, dict], now: float | None = None) -> None:
        now = time.time() if now is None else now
        for rule in self.rules:
            st = self._state.setdefault(rule.id, _RuleState())
            m = metrics.get(rule.metric)
            breached = (rule.enabled and m is not None and
                        (m["value"] < rule.value if rule.condition == "below"
                         else m["value"] > rule.value))
            if not breached:
                st.breach_since = st.active_since = None
                st.dismissed = False
                st.snoozed_until = 0.0
                continue
            st.breach_since = st.breach_since or now
            if st.active_since is None and now - st.breach_since >= rule.delay_s:
                st.active_since = now
                log.warning("ALARM %s: %s %s %s (now %.2f)", rule.id, rule.metric,
                            rule.condition, rule.value, m["value"])

    def active(self, metrics: dict[str, dict], now: float | None = None) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        out = []
        for rule in self.rules:
            st = self._state.get(rule.id)
            if not st or st.active_since is None or st.dismissed or st.snoozed_until > now:
                continue
            m = metrics.get(rule.metric, {})
            out.append({"id": rule.id, "label": rule.label or rule.metric,
                        "metric": rule.metric, "condition": rule.condition,
                        "limit": rule.value, "value": m.get("value"), "unit": m.get("unit", ""),
                        "since": st.active_since, "silent": rule.silent})
        return out

    def snoozed(self, metrics: dict[str, dict], now: float | None = None) -> list[dict[str, Any]]:
        """Alarms going off but snoozed: shown apart, so they can be snoozed
        longer or dismissed. Each says until when."""
        now = time.time() if now is None else now
        out = []
        for rule in self.rules:
            st = self._state.get(rule.id)
            if not st or st.active_since is None or st.dismissed or st.snoozed_until <= now:
                continue
            m = metrics.get(rule.metric, {})
            out.append({"id": rule.id, "label": rule.label or rule.metric,
                        "metric": rule.metric, "condition": rule.condition,
                        "limit": rule.value, "value": m.get("value"), "unit": m.get("unit", ""),
                        "since": st.active_since, "silent": rule.silent,
                        "snoozed_until": st.snoozed_until})
        return out

    def snooze(self, rule_id: str, minutes: float) -> None:
        self._state.setdefault(rule_id, _RuleState()).snoozed_until = time.time() + minutes * 60

    def dismiss(self, rule_id: str) -> None:
        self._state.setdefault(rule_id, _RuleState()).dismissed = True
