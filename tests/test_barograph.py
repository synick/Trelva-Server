from backend.simarine import barograph
from backend.simarine import protocol as p


def series(capture, i):
    return p.parse_history(p.parse_frame(bytes.fromhex(capture["c1_packets"][i])))


def test_history_frame_layout(capture):
    s = series(capture, 0)
    assert s.series_id == 0
    assert s.newest_ts % 300 == 0            # aligned to a 5-minute step
    assert len(s.samples) == 450


def test_scale_matches_live_barometer(capture):
    s = series(capture, 0)
    # Newest sample at capture time vs the barometer reading in the same capture.
    state = p.parse_properties(p.parse_frame(bytes.fromhex(capture["sensor_state_packets"][0])).payload).values
    live_mbar = state[3].number / 100                  # barometer is device 5, slot 3
    assert abs(barograph.to_mbar(s.samples[0]) - live_mbar) < 0.5
    assert all(950 < barograph.to_mbar(v) < 1050 for v in s.samples)


def test_fine_then_coarse_layout(capture):
    old, later = series(capture, 0), series(capture, 1)   # 20 minutes apart
    steps = (later.newest_ts - old.newest_ts) // 300
    assert steps == 4
    fine = barograph.FINE_SAMPLES
    # 5-minute region shifts by one sample per step...
    assert later.samples[steps:fine] == old.samples[:fine - steps]
    # ...the 10-minute region by one sample per two steps...
    assert later.samples[fine + 2:] == old.samples[fine:-2]
    # ...and each new 10-minute sample is the floor of the mean of two 5-minute ones.
    for j in range(2):
        a, b = old.samples[fine - steps + 2 * j], old.samples[fine - steps + 2 * j + 1]
        assert later.samples[fine + j] == (a + b) // 2


def test_points_cover_72_hours_oldest_first(capture):
    s = series(capture, 0)
    pts = barograph.points(s, clock_skew_s=55)
    assert pts[-1][0] == s.newest_ts - 55
    assert pts[0][0] < pts[-1][0]
    span_h = (pts[-1][0] - pts[0][0]) / 3600
    assert 71.5 < span_h < 72.1
    gaps = {round(pts[i + 1][0] - pts[i][0]) for i in range(len(pts) - 1)}
    assert gaps <= {300, 450, 600}   # 450: the join between the two resolutions
