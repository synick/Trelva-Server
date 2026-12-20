"""
The Pico's barograph history, as broadcast in 0xC1 frames (~1/s).

Decoded 2026-12-17 by comparing snapshots 5, 15 and 20 minutes apart and
matching them against live barometer readings:

- 450 samples, newest first, the newest taken at the frame's timestamp.
- Samples 0-35 are 5-minute samples (3 hours).
- Samples 36-449 are 10-minute samples (69 hours). Each is the mean of two
  5-minute samples, rounded down, recomputed on every broadcast, so on odd
  5-minute steps the pairing (and thus every older value) shifts by one.
- Value + 80000 = pressure in pascals (19112 -> 991.12 mbar; the live
  barometer read 991.18 mbar on average over the same minutes).

That is 72 hours in all: the Pico's longest barograph interval.
"""

from __future__ import annotations

from .protocol import HistorySeries

FINE_SAMPLES = 36
FINE_STEP_S = 300
COARSE_STEP_S = 600
PASCAL_OFFSET = 80000


def sample_time(index: int, newest_ts: float) -> float:
    """Time a sample stands for (a 10-minute sample: the middle of its pair)."""
    if index < FINE_SAMPLES:
        return newest_ts - index * FINE_STEP_S
    pair_start = FINE_SAMPLES + 2 * (index - FINE_SAMPLES)
    return newest_ts - (pair_start + 0.5) * FINE_STEP_S


def to_mbar(raw: int) -> float:
    return (raw + PASCAL_OFFSET) / 100


def points(series: HistorySeries, clock_skew_s: float = 0.0) -> list[tuple[float, float]]:
    """[(unix time, mbar)] oldest first, with the Pico's clock error removed.

    clock_skew_s is the Pico clock minus real time (positive if it runs fast).
    """
    newest = series.newest_ts - clock_skew_s
    return [(sample_time(i, newest), to_mbar(raw))
            for i, raw in reversed(list(enumerate(series.samples)))]
