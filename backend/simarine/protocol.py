"""
Simarine Pico wire protocol: framing, CRC, property records, requests.

Based on the format reverse-engineered by the spymarine project
(github.com/christopher-strack/spymarine, MIT) and verified against a live
Pico on 2026-12-17 (every frame's CRC checked out).

Frame layout (both TCP replies on port 5001 and UDP broadcasts on 43210):

    0-5   00 00 00 00 00 FF      fixed prefix
    6     message type           0x02 device count, 0x41 device info,
                                 0xB0 sensor state, 0xC1 history (undecoded)
    7-10  4 bytes                requests: 04 8C 55 4B; broadcasts: Pico serial
    11-12 length, big-endian     counts bytes 13 .. end
    13    FF
    14..  payload
    -2..  CRC-16 (poly 0x1189, init 0, MSB-first) over frame[1:-3]

The 0xC1 history payload is different (decoded 2026-12-17, see
barograph.py for what the samples mean):

    0     series id (00)
    1     0B
    2-5   timestamp of the newest sample, Pico clock, big-endian
    6     FF
    7-10  the same timestamp again
    11    FF
    12    record count n
    13    FF
    14..  n records of [uint16][uint16][FF], two samples each, newest first

Payload is a run of property records, each starting [id][type]:
    type 1: 4-byte value at +2, 7 bytes long
    type 3: 4-byte value at +7, 12 bytes long
    type 4: NUL-terminated ASCII at +7, 7 + len + 2 bytes long
"""

from __future__ import annotations

from dataclasses import dataclass

HEADER_LEN = 14
HEADER_PREFIX = b"\x00\x00\x00\x00\x00\xff"
REQUEST_MAGIC = bytes.fromhex("048c554b")

MSG_DEVICE_COUNT = 0x02
MSG_DEVICE_INFO = 0x41
MSG_SENSOR_STATE = 0xB0
MSG_HISTORY = 0xC1

# A 32-bit value of 0x7FFFFFFF means "not available".
NOT_AVAILABLE = 0x7FFFFFFF


class ProtocolError(ValueError):
    """A frame or property record could not be parsed."""


def crc16(data: bytes, poly: int = 0x1189) -> int:
    crc = 0
    for byte in data:
        for bit in range(8):
            c_msb = (byte >> (7 - bit)) & 1
            crc_msb = (crc >> 15) & 1
            crc = (crc << 1) & 0xFFFF
            if c_msb ^ crc_msb:
                crc ^= poly
    return crc


@dataclass(frozen=True)
class Frame:
    msg_type: int
    payload: bytes
    crc_ok: bool
    raw: bytes


def parse_frame(raw: bytes, *, verify: bool = True) -> Frame:
    if len(raw) < HEADER_LEN + 2:
        raise ProtocolError(f"frame too short ({len(raw)} bytes)")
    if raw[:6] != HEADER_PREFIX or raw[13] != 0xFF:
        raise ProtocolError(f"bad header {raw[:HEADER_LEN].hex(' ')}")
    length = int.from_bytes(raw[11:13], "big")
    if len(raw) - 13 != length:
        raise ProtocolError(f"length field {length} != actual {len(raw) - 13}")
    crc_ok = crc16(raw[1:-3]).to_bytes(2, "big") == raw[-2:]
    if verify and not crc_ok:
        raise ProtocolError("CRC mismatch")
    return Frame(msg_type=raw[6], payload=raw[HEADER_LEN:-2], crc_ok=crc_ok, raw=raw)


def make_request(msg_type: int, data: bytes = b"") -> bytes:
    length = 3 + len(data)
    frame = (HEADER_PREFIX + bytes([msg_type]) + REQUEST_MAGIC
             + length.to_bytes(2, "big") + b"\xff" + data)
    return frame + crc16(frame[1:-1]).to_bytes(2, "big")


def device_count_request() -> bytes:
    return make_request(MSG_DEVICE_COUNT)


def device_info_request(device_id: int) -> bytes:
    data = (b"\x00\x01\x00\x00\x00" + bytes([device_id & 0xFF])
            + b"\xff\x01\x03\x00\x00\x00\x00\xff\x00\x00\x00\x00\xff")
    return make_request(MSG_DEVICE_INFO, data)


def parse_device_count(frame: Frame) -> int:
    if frame.msg_type != MSG_DEVICE_COUNT or len(frame.payload) < 6:
        raise ProtocolError("not a device-count reply")
    return frame.payload[5] + 1


@dataclass(frozen=True)
class HistorySeries:
    series_id: int
    newest_ts: int           # Pico clock, Unix seconds
    samples: list[int]       # newest first


def parse_history(frame: Frame) -> HistorySeries:
    data = frame.payload
    if frame.msg_type != MSG_HISTORY or len(data) < 14 or data[1] != 0x0B:
        raise ProtocolError("not a history frame")
    count = data[12]
    if data[6] != 0xFF or data[11] != 0xFF or data[13] != 0xFF:
        raise ProtocolError("bad history header")
    if len(data) < 14 + count * 5:
        raise ProtocolError(f"history frame holds fewer than {count} records")
    samples: list[int] = []
    for off in range(14, 14 + count * 5, 5):
        if data[off + 4] != 0xFF:
            raise ProtocolError(f"bad history record at offset {off}")
        samples.append(int.from_bytes(data[off:off + 2], "big"))
        samples.append(int.from_bytes(data[off + 2:off + 4], "big"))
    return HistorySeries(series_id=data[0], newest_ts=int.from_bytes(data[2:6], "big"),
                         samples=samples)


@dataclass(frozen=True, slots=True)
class Value:
    """A 4-byte property value, read three ways (all big-endian)."""

    data: bytes

    @property
    def first(self) -> int:
        return int.from_bytes(self.data[0:2], "big", signed=True)

    @property
    def second(self) -> int:
        return int.from_bytes(self.data[2:4], "big", signed=True)

    @property
    def number(self) -> int:
        return int.from_bytes(self.data[0:4], "big")

    @property
    def signed(self) -> int:
        return int.from_bytes(self.data[0:4], "big", signed=True)

    @property
    def available(self) -> bool:
        return self.number != NOT_AVAILABLE


@dataclass
class Properties:
    values: dict[int, Value]
    strings: dict[int, str]


def parse_properties(data: bytes) -> Properties:
    values: dict[int, Value] = {}
    strings: dict[int, str] = {}
    off = 0
    while off + 2 <= len(data):
        pid, ptype = data[off], data[off + 1]
        if ptype == 1:
            values[pid] = Value(bytes(data[off + 2:off + 6]))
            off += 7
        elif ptype == 3:
            values[pid] = Value(bytes(data[off + 7:off + 11]))
            off += 12
        elif ptype == 4:
            end = data.find(b"\x00", off + 7)
            if end < 0:
                raise ProtocolError(f"unterminated string at offset {off}")
            strings[pid] = data[off + 7:end].decode("ascii", "replace")
            off = end + 2
        else:
            raise ProtocolError(f"unknown property type {ptype} at offset {off}")
    return Properties(values, strings)
