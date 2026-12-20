import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
FIXTURE = ROOT / "tests" / "fixtures" / "pico_capture.json"


@pytest.fixture(scope="session")
def capture() -> dict:
    return json.loads(FIXTURE.read_text())


@pytest.fixture(scope="session")
def devices(capture):
    from backend.simarine import protocol as p
    from backend.simarine.devices import assign_slots, device_from_properties

    devs = [device_from_properties(i, p.parse_properties(p.parse_frame(bytes.fromhex(h)).payload))
            for i, h in enumerate(capture["device_info_responses"])]
    assign_slots(devs)
    return devs


@pytest.fixture(scope="session")
def state(capture):
    from backend.simarine import protocol as p

    return p.parse_properties(p.parse_frame(bytes.fromhex(capture["sensor_state_packets"][0])).payload).values


@pytest.fixture(autouse=True)
def _fresh_router_state(monkeypatch):
    """Each test starts with no switch in progress and the default mock list."""
    from commands import network
    monkeypatch.setattr(network, "_applying", None)
    monkeypatch.setattr(network, "_mock_sources", [dict(s) for s in network._mock_sources])
