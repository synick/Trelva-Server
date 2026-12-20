import pytest

from backend.simarine import protocol as p


def test_device_count_request_matches_bytes_the_pico_accepted():
    # Sent to a live Pico on 2026-12-17; it replied with a valid frame.
    assert p.device_count_request().hex(" ") == "00 00 00 00 00 ff 02 04 8c 55 4b 00 03 ff a8 c0"


def test_every_captured_frame_parses_with_valid_crc(capture):
    frames = ([capture["device_count_response"]] + capture["device_info_responses"]
              + capture["sensor_state_packets"] + capture["c1_packets"])
    for h in frames:
        assert p.parse_frame(bytes.fromhex(h)).crc_ok


def test_device_count(capture):
    frame = p.parse_frame(bytes.fromhex(capture["device_count_response"]))
    assert p.parse_device_count(frame) == len(capture["device_info_responses"]) == 31


def test_corrupted_frame_is_rejected(capture):
    raw = bytearray(bytes.fromhex(capture["sensor_state_packets"][0]))
    raw[40] ^= 0xFF
    with pytest.raises(p.ProtocolError, match="CRC"):
        p.parse_frame(bytes(raw))


def test_truncated_and_foreign_packets_are_rejected():
    with pytest.raises(p.ProtocolError):
        p.parse_frame(b"\x00" * 10)
    with pytest.raises(p.ProtocolError):
        p.parse_frame(b"hello world, not a pico frame at all")


def test_value_accessors():
    v = p.Value(bytes.fromhex("fffffdf7"))
    assert v.first == -1 and v.second == -521 and v.signed == -521
    assert not p.Value(bytes.fromhex("7fffffff")).available


def test_string_property():
    data = bytes([3, 4, 0, 0, 0, 0, 0]) + b"Fridge\x00\xff" + bytes([1, 1, 0, 0, 0, 2, 0xFF])
    props = p.parse_properties(data)
    assert props.strings == {3: "Fridge"}
    assert props.values[1].second == 2
