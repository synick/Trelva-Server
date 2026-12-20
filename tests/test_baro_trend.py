"""The dashboard's barometer trend, run in Node against the captured barograph.

The capture's last 3 hours start with noisy samples from a drive (a
different altitude) and then rise steadily. A last-minus-first trend
called that "Falling"; the Pico's own trend and a least-squares slope
(a least-squares slope over the last hour, which is what the Pico
computes) both say rising.
"""
import json
import re
import shutil
import subprocess
import time

import pytest

from backend.simarine import barograph
from backend.simarine.protocol import parse_frame, parse_history
from conftest import ROOT

node = shutil.which("node")
pytestmark = pytest.mark.skipif(node is None, reason="needs Node.js")


def run_trend(baro: dict, points: list) -> str:
    html = (ROOT / "frontend/templates/dashboard.html").read_text()
    fns = re.search(r"function baroRate\(b\) \{.*?\n\}\nfunction baroTrend\(b\) \{.*?\n\}", html, re.S).group(0)
    js = (
        "const signed = (v, d) => (v > 0 ? '+' : '') + v.toFixed(d);\n"
        f"const chartCache = {{'barometer.5.pressure_mbar|3': {{points: {json.dumps(points)}}}}};\n"
        f"{fns}\nconsole.log(baroTrend({json.dumps(baro)}));"
    )
    return subprocess.run([node, "-e", js], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture(scope="module")
def last_3h(capture):
    hist = parse_history(parse_frame(bytes.fromhex(capture["c1_packets"][0])))
    now = time.time()
    pts = barograph.points(hist, hist.newest_ts - now)          # as replay does: newest = now
    return [[t, p] for t, p in pts if t >= now - 3 * 3600]


def test_uses_the_picos_own_trend(last_3h):
    assert run_trend({"key": "barometer.5", "trend_mbar_h": 1.04}, last_3h) == "↑↑ Rising +1.04 mbar/h"
    assert run_trend({"key": "barometer.5", "trend_mbar_h": -0.5}, last_3h) == "↓ Falling -0.50 mbar/h"
    assert run_trend({"key": "barometer.5", "trend_mbar_h": 0.1}, last_3h).startswith("→ Steady")


def test_history_fallback_is_not_fooled_by_a_drive(last_3h):
    assert last_3h[-1][1] - last_3h[0][1] < -3                  # the old method: "Falling"
    trend = run_trend({"key": "barometer.5"}, last_3h)
    assert "Rising" in trend and trend.endswith("(from history)")


def test_collecting_history_until_there_is_some():
    assert run_trend({"key": "barometer.5"}, []) == "Trend: collecting history"
