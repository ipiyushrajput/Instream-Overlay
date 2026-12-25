"""SCTE-35 splice_info_section: decode the payloads carried in HLS ad markers.

HLS ad markers carry SCTE-35 in three encodings:
- base64, as the tag value or a ``CUE=`` attribute (EXT-X-SPLICEPOINT-SCTE35,
  EXT-OATCLS-SCTE35, EXT-X-SCTE35, EXT-X-CUE-OUT-CONT's ``SCTE35=``);
- hex with a ``0x`` prefix (EXT-X-DATERANGE's SCTE35-OUT / SCTE35-IN / SCTE35-CMD).

What we need from a section is whether it starts or ends an ad break, and how long
the break lasts when that is known. Two commands say so:
- ``splice_insert`` (0x05): ``out_of_network_indicator`` starts (1) or ends (0) a
  break, and ``break_duration`` (90 kHz) gives its length;
- ``time_signal`` (0x06) carries the meaning in segmentation descriptors
  (``CUEI``, tag 0x02): a segmentation type id says start or end, and
  ``segmentation_duration`` (90 kHz) gives the length.

The encoder exists for the origin simulator and the tests: it produces the same
sections real encoders emit, CRC included.
"""
from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass, field
from typing import Optional

SPLICE_INSERT = 0x05
TIME_SIGNAL = 0x06

# Segmentation type ids that open / close an ad break. Breaks, provider and
# distributor ads, placement opportunities and ad blocks. Program boundaries
# (0x10/0x11), chapters, promos and *overlay* placement opportunities (0x38-0x3B)
# are not ad breaks and are ignored.
SEG_OUT = {0x22, 0x30, 0x32, 0x34, 0x36, 0x44, 0x46}
SEG_IN = {0x23, 0x31, 0x33, 0x35, 0x37, 0x45, 0x47}

# How much of a break a cue is about: one ad, a placement opportunity or ad block, or the
# break. splice_insert and CUE-OUT/CUE-IN do not say, and count as the whole of it.
AD, BLOCK, BREAK, WHOLE = 1, 2, 3, 9


def _level(type_id: int) -> int:
    return BREAK if type_id in (0x22, 0x23) else AD if 0x30 <= type_id <= 0x33 else BLOCK


SEG_NAMES = {
    0x22: "break start", 0x23: "break end",
    0x30: "provider ad start", 0x31: "provider ad end",
    0x32: "distributor ad start", 0x33: "distributor ad end",
    0x34: "provider placement opportunity start", 0x35: "provider placement opportunity end",
    0x36: "distributor placement opportunity start", 0x37: "distributor placement opportunity end",
    0x44: "provider ad block start", 0x45: "provider ad block end",
    0x46: "distributor ad block start", 0x47: "distributor ad block end",
}


class Scte35Error(ValueError):
    pass


@dataclass
class Segmentation:
    event_id: int
    type_id: int
    duration_s: Optional[float] = None
    upid: str = ""
    cancelled: bool = False


@dataclass
class SpliceInfo:
    command: int
    pts_adjustment: int = 0
    # splice_insert
    event_id: Optional[int] = None
    out_of_network: Optional[bool] = None
    break_duration_s: Optional[float] = None
    splice_cancelled: bool = False
    # time_signal / splice_insert time, 90 kHz, when specified
    pts: Optional[int] = None
    segmentations: list = field(default_factory=list)

    def cue(self) -> tuple:
        """("out" | "in" | None, duration seconds or None) — what this section means
        for ad breaks."""
        if self.command == SPLICE_INSERT and not self.splice_cancelled \
                and self.out_of_network is not None:
            return ("out", self.break_duration_s) if self.out_of_network else ("in", None)
        for seg in self.segmentations:
            if seg.cancelled:
                continue
            if seg.type_id in SEG_OUT:
                return ("out", seg.duration_s)
            if seg.type_id in SEG_IN:
                return ("in", None)
        return (None, None)


    def cues(self) -> list:
        """Every break start and end in the section, as (kind, seconds or None, level),
        ends first: a message that does both ends one break and starts the next."""
        if self.command == SPLICE_INSERT and not self.splice_cancelled \
                and self.out_of_network is not None:
            return [("out", self.break_duration_s, WHOLE) if self.out_of_network
                    else ("in", None, WHOLE)]
        live = [s for s in self.segmentations if not s.cancelled]
        return ([("in", None, _level(s.type_id)) for s in live if s.type_id in SEG_IN]
                + [("out", s.duration_s, _level(s.type_id)) for s in live if s.type_id in SEG_OUT])


class _Bits:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def read(self, n: int) -> int:
        if self.pos + n > len(self.data) * 8:
            raise Scte35Error("section is truncated")
        value = 0
        for _ in range(n):
            byte = self.data[self.pos >> 3]
            value = (value << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return value

    def skip(self, n: int) -> None:
        self.read(n) if n <= 64 else setattr(self, "pos", self.pos + n)

    def bytes(self, n: int) -> bytes:
        return bytes(self.read(8) for _ in range(n))


def payload_bytes(payload: str) -> bytes:
    """Bytes of a base64 or 0x-hex SCTE-35 payload, as found in HLS tags."""
    p = (payload or "").strip().strip('"')
    if not p:
        raise Scte35Error("empty payload")
    if p[:2].lower() == "0x":
        try:
            return binascii.unhexlify(p[2:] if len(p[2:]) % 2 == 0 else "0" + p[2:])
        except (binascii.Error, ValueError) as exc:
            raise Scte35Error(f"bad hex payload: {exc}") from None
    if re.fullmatch(r"[0-9a-fA-F]+", p) and len(p) % 2 == 0 and not p.startswith("/"):
        # Bare hex is also seen; base64 SCTE-35 always starts with "/D" (0xFC).
        try:
            data = binascii.unhexlify(p)
            if data[:1] == b"\xfc":
                return data
        except binascii.Error:
            pass
    try:
        return base64.b64decode(p + "=" * (-len(p) % 4), validate=False)
    except (binascii.Error, ValueError) as exc:
        raise Scte35Error(f"bad base64 payload: {exc}") from None


def _splice_time(b: _Bits) -> Optional[int]:
    if b.read(1):
        b.read(6)
        return b.read(33)
    b.read(7)
    return None


def decode(payload) -> SpliceInfo:
    """Decode a splice_info_section from base64/hex text or raw bytes."""
    data = payload if isinstance(payload, (bytes, bytearray)) else payload_bytes(payload)
    b = _Bits(bytes(data))
    if b.read(8) != 0xFC:
        raise Scte35Error("not a SCTE-35 splice_info_section (table_id != 0xFC)")
    b.read(1)                       # section_syntax_indicator
    b.read(1)                       # private_indicator
    b.read(2)                       # sap_type / reserved
    section_length = b.read(12)
    if section_length + 3 > len(data):
        raise Scte35Error("section is truncated")
    b.read(8)                       # protocol_version
    if b.read(1):                   # encrypted_packet
        raise Scte35Error("encrypted SCTE-35 is not supported")
    b.read(6)                       # encryption_algorithm
    pts_adj = b.read(33)
    b.read(8)                       # cw_index
    b.read(12)                      # tier
    cmd_len = b.read(12)
    cmd = b.read(8)
    info = SpliceInfo(command=cmd, pts_adjustment=pts_adj)
    cmd_start = b.pos

    if cmd == SPLICE_INSERT:
        info.event_id = b.read(32)
        info.splice_cancelled = bool(b.read(1))
        b.read(7)
        if not info.splice_cancelled:
            info.out_of_network = bool(b.read(1))
            program_splice = b.read(1)
            duration_flag = b.read(1)
            immediate = b.read(1)
            b.read(4)
            if program_splice and not immediate:
                info.pts = _splice_time(b)
            if not program_splice:
                for _ in range(b.read(8)):
                    b.read(8)
                    if not immediate:
                        _splice_time(b)
            if duration_flag:
                b.read(1)           # auto_return
                b.read(6)
                info.break_duration_s = b.read(33) / 90000.0
            b.read(16)              # unique_program_id
            b.read(8)               # avail_num
            b.read(8)               # avails_expected
    elif cmd == TIME_SIGNAL:
        info.pts = _splice_time(b)
    if cmd_len != 0xFFF:
        b.pos = cmd_start + cmd_len * 8

    loop_len = b.read(16)
    end = b.pos + loop_len * 8
    while b.pos + 16 <= end:
        tag = b.read(8)
        length = b.read(8)
        body = b.pos
        if tag == 0x02 and length >= 4 and b.bytes(4) == b"CUEI":
            seg = Segmentation(event_id=b.read(32), type_id=0)
            seg.cancelled = bool(b.read(1))
            b.read(7)
            if not seg.cancelled:
                program_seg = b.read(1)
                duration_flag = b.read(1)
                b.read(6)           # delivery restrictions
                if not program_seg:
                    for _ in range(b.read(8)):
                        b.read(8)
                        b.read(7)
                        b.read(33)
                if duration_flag:
                    seg.duration_s = b.read(40) / 90000.0
                b.read(8)           # upid_type
                upid_len = b.read(8)
                seg.upid = b.bytes(upid_len).decode("latin-1")
                seg.type_id = b.read(8)
            info.segmentations.append(seg)
        b.pos = body + length * 8
    return info


def cue_of(payload: str) -> tuple:
    """("out"|"in"|None, duration or None) for a payload; (None, None) if it
    cannot be decoded — a malformed marker must never break playlist handling."""
    try:
        return decode(payload).cue()
    except Scte35Error:
        return (None, None)


def cues_of(payload: str) -> list:
    """Every (kind, duration, level) in a payload; empty if it cannot be decoded."""
    try:
        return decode(payload).cues()
    except Scte35Error:
        return []


# --- encoding (simulator and tests) ------------------------------------------------

def _crc32_mpeg2(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else (crc << 1)
            crc &= 0xFFFFFFFF
    return crc


class _Writer:
    def __init__(self) -> None:
        self.bits: list[int] = []

    def put(self, value: int, n: int) -> None:
        self.bits.extend((value >> (n - 1 - i)) & 1 for i in range(n))

    def bytes(self) -> bytes:
        assert len(self.bits) % 8 == 0
        return bytes(int("".join(map(str, self.bits[i:i + 8])), 2)
                     for i in range(0, len(self.bits), 8))


def _section(command: int, command_bytes: bytes, descriptors: bytes = b"") -> bytes:
    body = _Writer()
    body.put(0, 8)                  # protocol_version
    body.put(0, 1)                  # encrypted
    body.put(0, 6)
    body.put(0, 33)                 # pts_adjustment
    body.put(0, 8)                  # cw_index
    body.put(0xFFF, 12)             # tier
    body.put(len(command_bytes), 12)
    body.put(command, 8)
    rest = body.bytes() + command_bytes + len(descriptors).to_bytes(2, "big") + descriptors
    section_length = len(rest) + 4  # + CRC
    head = _Writer()
    head.put(0xFC, 8)
    head.put(0, 1)
    head.put(0, 1)
    head.put(3, 2)
    head.put(section_length, 12)
    data = head.bytes() + rest
    return data + _crc32_mpeg2(data).to_bytes(4, "big")


def encode_splice_insert(out: bool, duration_s: Optional[float] = None,
                         event_id: int = 1, pts: Optional[int] = None) -> bytes:
    w = _Writer()
    w.put(event_id, 32)
    w.put(0, 1)
    w.put(0x7F, 7)
    w.put(1 if out else 0, 1)       # out_of_network_indicator
    w.put(1, 1)                     # program_splice
    w.put(1 if duration_s else 0, 1)
    w.put(0 if pts is not None else 1, 1)   # splice_immediate
    w.put(0xF, 4)
    if pts is not None:
        w.put(1, 1)
        w.put(0x3F, 6)
        w.put(pts, 33)
    if duration_s:
        w.put(1, 1)                 # auto_return
        w.put(0x3F, 6)
        w.put(int(round(duration_s * 90000)), 33)
    w.put(0, 16)
    w.put(0, 8)
    w.put(0, 8)
    return _section(SPLICE_INSERT, w.bytes())


def encode_time_signal(type_id: int, duration_s: Optional[float] = None,
                       event_id: int = 1, upid: str = "", pts: int = 0) -> bytes:
    cmd = _Writer()
    cmd.put(1, 1)
    cmd.put(0x3F, 6)
    cmd.put(pts, 33)
    d = _Writer()
    d.put(event_id, 32)
    d.put(0, 1)
    d.put(0x7F, 7)
    d.put(1, 1)                     # program_segmentation
    d.put(1 if duration_s else 0, 1)
    d.put(1, 1)                     # delivery_not_restricted
    d.put(0x1F, 5)
    if duration_s:
        d.put(int(round(duration_s * 90000)), 40)
    raw = upid.encode("latin-1")
    d.put(0x09 if raw else 0, 8)    # upid type: ADI (free-form ASCII), or none
    d.put(len(raw), 8)
    for ch in raw:
        d.put(ch, 8)
    d.put(type_id, 8)
    d.put(0, 8)                     # segment_num
    d.put(0, 8)                     # segments_expected
    desc_body = b"CUEI" + d.bytes()
    descriptor = bytes([0x02, len(desc_body)]) + desc_body
    return _section(TIME_SIGNAL, cmd.bytes(), descriptor)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def hex0x(data: bytes) -> str:
    return "0x" + data.hex().upper()
