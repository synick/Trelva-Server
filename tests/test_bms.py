"""Bluetooth battery (Topband BMS, e.g. Enerdrive B-TEC) frames and the store."""

from backend.bms import BmsStore, decode, frames_from_chunks

# One reading as an Enerdrive B-TEC sent it over BLE: notification chunks in
# order, starting mid-frame (the tail of the previous reading comes first).
CHUNKS = [bytes.fromhex(h) for h in (
    "30303030303030303030303030303030",
    "30303030303030303030303030303030",
    "304138301111111111111111",
    "6f39303333303030303541444446464646",
    "33383031303330303941303034443030",
    "454230423030303030303030",
    "46353043464230434638304346353043",
    "30303030303030303030303030303030",
    "30303030303030303030303030303030",
    "30303030303030303030303030303030",
    "304131451111111111111111",
)]


def _encode(dec: bytes) -> list[bytes]:
    """Build notification chunks for a decoded reading (fixing its checksum)."""
    body = dec[:-2] + (sum(dec[:-2]) & 0xFFFF).to_bytes(2, "big")
    text = b"o" + body.hex().upper().encode() + b"\x11" * 6
    return [text[i:i + 20] for i in range(0, len(text), 20)]


def test_real_reading_decodes():
    frames = frames_from_chunks(CHUNKS)
    assert len(frames) == 1 and len(frames[0]) == 56
    d = decode(frames[0])
    assert d["voltage_v"] == 13.2
    assert d["current_a"] == -8.87
    assert d["soc_pct"] == 77
    assert d["full_ah"] == 196.92 and d["remaining_ah"] == 151.63
    assert d["cycles"] == 154
    assert d["temp_c"] == 32.0
    assert d["problems"] == []
    assert d["cells_v"] == [3.317, 3.323, 3.32, 3.317]
    assert d["cell_delta_mv"] == 6
    assert d["power_w"] == round(13.2 * -8.87, 1)


def test_bad_checksum_is_dropped():
    bad = [bytearray(c) for c in CHUNKS]
    bad[4][0] = ord("9")                      # flip one hex digit in the middle
    assert frames_from_chunks([bytes(c) for c in bad]) == []


def test_problem_flags():
    dec = bytearray(frames_from_chunks(CHUNKS)[0])
    dec[18] = 0b0000_0101                     # too hot to charge + too cold to charge
    d = decode(frames_from_chunks(_encode(bytes(dec)))[0])
    assert d["problems"] == ["Too hot to charge", "Too cold to charge"]


def test_store_keeps_latest_and_goes_stale():
    s = BmsStore(rated_ah=200)
    assert s.push("house", name="House", chunks=CHUNKS, now=1000.0)["soc_pct"] == 77
    snap = s.snapshot(now=1010.0)[0]
    assert snap["online"] and snap["key"] == "bms.house" and snap["health_pct"] == 98.5
    assert snap["age_s"] == 10.0
    # a failed read keeps the last reading but reports the error
    assert s.push("house", error="Unreachable", now=1030.0) is None
    snap = s.snapshot(now=1031.0)[0]
    assert snap["error"] == "Unreachable" and snap["soc_pct"] == 77 and snap["online"]
    assert not s.snapshot(now=1000.0 + 181)[0]["online"]


def test_store_reports_junk():
    s = BmsStore()
    assert s.push("x", chunks=[b"hello"], now=1.0) is None
    assert "no complete reading" in s.snapshot(now=2.0)[0]["error"]
