"""MPEG-1 intra-DC precision converter for Sofdec movies.

CRI Sofdec MPEG-1 streams (marked with the ``TMPGEXS`` user data and
``mpeg_dcprec`` 11 in the USM header) code intra DC coefficients with 11-bit
precision, which standard MPEG-1 cannot express. FFmpeg decodes such streams
(it switches to 11 bits when it sees ``TMPGEXS``) but its encoder only writes
the standard 8 bits.

Going from 8 to 11 bits is lossless: every intra DC differential is simply
multiplied by 8 (the DC predictor scales the same way), so reconstruction is
identical. This module parses every slice and macroblock, rewrites only the DC
differentials and copies every other bit unchanged.

VLC tables are FFmpeg's ``libavcodec/mpeg12data.c`` / ``mpeg12.c``.
"""

from __future__ import annotations

from ..i18n import t

from typing import Callable


class Mpeg1Error(ValueError):
    pass


# ------------------------------------------------------------------ tables

_DC_LUM = [(0x4, 3), (0x0, 2), (0x1, 2), (0x5, 3), (0x6, 3), (0xE, 4), (0x1E, 5), (0x3E, 6),
           (0x7E, 7), (0xFE, 8), (0x1FE, 9), (0x1FF, 9)]
_DC_CHROMA = [(0x0, 2), (0x1, 2), (0x2, 2), (0x6, 3), (0xE, 4), (0x1E, 5), (0x3E, 6), (0x7E, 7),
              (0xFE, 8), (0x1FE, 9), (0x3FE, 10), (0x3FF, 10)]

_AC = [
    (0x3, 2), (0x4, 4), (0x5, 5), (0x6, 7), (0x26, 8), (0x21, 8), (0xA, 10), (0x1D, 12),
    (0x18, 12), (0x13, 12), (0x10, 12), (0x1A, 13), (0x19, 13), (0x18, 13), (0x17, 13), (0x1F, 14),
    (0x1E, 14), (0x1D, 14), (0x1C, 14), (0x1B, 14), (0x1A, 14), (0x19, 14), (0x18, 14), (0x17, 14),
    (0x16, 14), (0x15, 14), (0x14, 14), (0x13, 14), (0x12, 14), (0x11, 14), (0x10, 14), (0x18, 15),
    (0x17, 15), (0x16, 15), (0x15, 15), (0x14, 15), (0x13, 15), (0x12, 15), (0x11, 15), (0x10, 15),
    (0x3, 3), (0x6, 6), (0x25, 8), (0xC, 10), (0x1B, 12), (0x16, 13), (0x15, 13), (0x1F, 15),
    (0x1E, 15), (0x1D, 15), (0x1C, 15), (0x1B, 15), (0x1A, 15), (0x19, 15), (0x13, 16), (0x12, 16),
    (0x11, 16), (0x10, 16), (0x5, 4), (0x4, 7), (0xB, 10), (0x14, 12), (0x14, 13), (0x7, 5),
    (0x24, 8), (0x1C, 12), (0x13, 13), (0x6, 5), (0xF, 10), (0x12, 12), (0x7, 6), (0x9, 10),
    (0x12, 13), (0x5, 6), (0x1E, 12), (0x14, 16), (0x4, 6), (0x15, 12), (0x7, 7), (0x11, 12),
    (0x5, 7), (0x11, 13), (0x27, 8), (0x10, 13), (0x23, 8), (0x1A, 16), (0x22, 8), (0x19, 16),
    (0x20, 8), (0x18, 16), (0xE, 10), (0x17, 16), (0xD, 10), (0x16, 16), (0x8, 10), (0x15, 16),
    (0x1F, 12), (0x1A, 12), (0x19, 12), (0x17, 12), (0x16, 12), (0x1F, 13), (0x1E, 13), (0x1D, 13),
    (0x1C, 13), (0x1B, 13), (0x1F, 16), (0x1E, 16), (0x1D, 16), (0x1C, 16), (0x1B, 16),
]
_AC_ESCAPE = (0x1, 6)
_AC_EOB = (0x2, 2)

_MB_INCREMENT = [
    (0x1, 1), (0x3, 3), (0x2, 3), (0x3, 4), (0x2, 4), (0x3, 5), (0x2, 5), (0x7, 7), (0x6, 7),
    (0xB, 8), (0xA, 8), (0x9, 8), (0x8, 8), (0x7, 8), (0x6, 8), (0x17, 10), (0x16, 10), (0x15, 10),
    (0x14, 10), (0x13, 10), (0x12, 10), (0x23, 11), (0x22, 11), (0x21, 11), (0x20, 11), (0x1F, 11),
    (0x1E, 11), (0x1D, 11), (0x1C, 11), (0x1B, 11), (0x1A, 11), (0x19, 11), (0x18, 11),
]

_MB_PATTERN = [
    (0x1, 9), (0xB, 5), (0x9, 5), (0xD, 6), (0xD, 4), (0x17, 7), (0x13, 7), (0x1F, 8),
    (0xC, 4), (0x16, 7), (0x12, 7), (0x1E, 8), (0x13, 5), (0x1B, 8), (0x17, 8), (0x13, 8),
    (0xB, 4), (0x15, 7), (0x11, 7), (0x1D, 8), (0x11, 5), (0x19, 8), (0x15, 8), (0x11, 8),
    (0xF, 6), (0xF, 8), (0xD, 8), (0x3, 9), (0xF, 5), (0xB, 8), (0x7, 8), (0x7, 9),
    (0xA, 4), (0x14, 7), (0x10, 7), (0x1C, 8), (0xE, 6), (0xE, 8), (0xC, 8), (0x2, 9),
    (0x10, 5), (0x18, 8), (0x14, 8), (0x10, 8), (0xE, 5), (0xA, 8), (0x6, 8), (0x6, 9),
    (0x12, 5), (0x1A, 8), (0x16, 8), (0x12, 8), (0xD, 5), (0x9, 8), (0x5, 8), (0x5, 9),
    (0xC, 5), (0x8, 8), (0x4, 8), (0x4, 9), (0x7, 3), (0xA, 5), (0x8, 5), (0xC, 6),
]

_MOTION = [(0x1, 1), (0x1, 2), (0x1, 3), (0x1, 4), (0x3, 6), (0x5, 7), (0x4, 7), (0x3, 7),
           (0xB, 9), (0xA, 9), (0x9, 9), (0x11, 10), (0x10, 10), (0xF, 10), (0xE, 10), (0xD, 10), (0xC, 10)]

MB_INTRA = 0x01
MB_PATTERN = 0x02
MB_BACKWARD = 0x04
MB_FORWARD = 0x08
MB_QUANT = 0x10

_P_TYPES = [((3, 5), 0x01), ((1, 2), 0x02), ((1, 3), 0x08), ((1, 1), 0x0A),
            ((1, 6), 0x11), ((1, 5), 0x12), ((2, 5), 0x1A)]
_B_TYPES = [((3, 5), 0x01), ((2, 3), 0x04), ((3, 3), 0x06), ((2, 4), 0x08), ((3, 4), 0x0A),
            ((2, 2), 0x0C), ((3, 2), 0x0E), ((1, 6), 0x11), ((2, 6), 0x16), ((3, 6), 0x1A),
            ((2, 5), 0x1E)]


class _Vlc:
    """Prefix-indexed lookup: one string slice + int() per symbol."""

    def __init__(self, entries: list[tuple[tuple[int, int], object]]):
        self.width = max(length for (_, length), _ in entries)
        self.table: list[tuple[object, int] | None] = [None] * (1 << self.width)
        for (code, length), value in entries:
            base = code << (self.width - length)
            for index in range(1 << (self.width - length)):
                self.table[base + index] = (value, length)

    def read(self, bits: str, position: int) -> tuple[object, int]:
        peek = bits[position : position + self.width]
        if len(peek) < self.width:
            peek = peek.ljust(self.width, "0")
        entry = self.table[int(peek, 2)]
        if entry is None:
            raise Mpeg1Error(t("Invalid VLC at bit {0}.", position))
        return entry


_VLC_DC_LUM = _Vlc([(entry, size) for size, entry in enumerate(_DC_LUM)])
_VLC_DC_CHROMA = _Vlc([(entry, size) for size, entry in enumerate(_DC_CHROMA)])
_VLC_AC = _Vlc([(entry, index) for index, entry in enumerate(_AC)] + [(_AC_ESCAPE, "esc"), (_AC_EOB, "eob")])
_VLC_INCREMENT = _Vlc([(entry, index + 1) for index, entry in enumerate(_MB_INCREMENT)])
_VLC_PATTERN = _Vlc([(entry, index) for index, entry in enumerate(_MB_PATTERN)])
_VLC_MOTION = _Vlc([(entry, index) for index, entry in enumerate(_MOTION)])
_VLC_P = _Vlc(_P_TYPES)
_VLC_B = _Vlc(_B_TYPES)

_STUFFING = "00000001111"
_ESCAPE = "00000001000"


# ------------------------------------------------------------------ parser


def _dc_bits(size: int, value: int, chroma: bool) -> str:
    code, length = (_DC_CHROMA if chroma else _DC_LUM)[size]
    out = format(code, f"0{length}b")
    if size:
        raw = value if value > 0 else value + (1 << size) - 1
        out += format(raw, f"0{size}b")
    return out


class _SliceConverter:
    def __init__(self, picture_type: int, forward_f: int, backward_f: int, dc_shift: int):
        self.picture_type = picture_type
        self.forward_f = forward_f
        self.backward_f = backward_f
        self.dc_shift = dc_shift
        self.intra_blocks = 0

    def _motion(self, bits: str, position: int, f_code: int) -> int:
        for _ in range(2):
            code, length = _VLC_MOTION.read(bits, position)
            position += length
            if code:
                position += 1 + (f_code - 1)
        return position

    def _ac(self, bits: str, position: int, first_non_intra: bool) -> int:
        if first_non_intra and bits[position] == "1":
            position += 2  # "1s": run 0, level ±1
        while True:
            value, length = _VLC_AC.read(bits, position)
            if value == "eob":
                return position + length
            if value == "esc":
                position += length + 6
                level_byte = int(bits[position : position + 8], 2)
                position += 8
                if level_byte in (0x00, 0x80):
                    position += 8
            else:
                position += length + 1
            if position > len(bits):
                raise Mpeg1Error(t("Block runs past the end of the slice."))

    def convert(self, bits: str) -> str:
        out: list[str] = []
        copied = 0
        position = 5  # quantiser_scale
        while bits[position] == "1":  # extra_bit_slice + extra_information_slice
            position += 9
        position += 1
        while True:
            while bits.startswith(_STUFFING, position) or bits.startswith(_ESCAPE, position):
                position += 11
            _, length = _VLC_INCREMENT.read(bits, position)
            position += length

            if self.picture_type == 1:
                if bits[position] == "1":
                    mb_type, position = MB_INTRA, position + 1
                elif bits[position + 1] == "1":
                    mb_type, position = MB_INTRA | MB_QUANT, position + 2
                else:
                    raise Mpeg1Error(t("Invalid I macroblock type at bit {0}.", position))
            else:
                mb_type, length = (_VLC_P if self.picture_type == 2 else _VLC_B).read(bits, position)
                position += length
            if mb_type & MB_QUANT:
                position += 5
            if mb_type & MB_FORWARD:
                position = self._motion(bits, position, self.forward_f)
            if mb_type & MB_BACKWARD:
                position = self._motion(bits, position, self.backward_f)
            if mb_type & MB_INTRA:
                pattern = 63
            elif mb_type & MB_PATTERN:
                pattern, length = _VLC_PATTERN.read(bits, position)
                position += length
            else:
                pattern = 0

            for block in range(6):
                if not pattern & (32 >> block):
                    continue
                if mb_type & MB_INTRA:
                    chroma = block >= 4
                    size, length = (_VLC_DC_CHROMA if chroma else _VLC_DC_LUM).read(bits, position)
                    dc_start = position
                    position += length
                    if size:
                        raw = int(bits[position : position + size], 2)
                        diff = raw if raw >= (1 << (size - 1)) else raw - (1 << size) + 1
                        position += size
                    else:
                        diff = 0
                    if self.dc_shift:
                        new_diff = diff << self.dc_shift
                        new_size = size + self.dc_shift if diff else 0
                        if new_size > 11:
                            raise Mpeg1Error(t("DC differential too large for 11-bit precision."))
                        out.append(bits[copied:dc_start])
                        out.append(_dc_bits(new_size, new_diff, chroma))
                        copied = position
                    self.intra_blocks += 1
                    position = self._ac(bits, position, False)
                else:
                    position = self._ac(bits, position, True)

            if position > len(bits):
                raise Mpeg1Error(t("Macroblock runs past the end of the slice."))
            if bits.find("1", position) < 0:
                out.append(bits[copied:position])
                return "".join(out)


def _picture_info(header: bytes) -> tuple[int, int, int]:
    """picture_coding_type, forward_f_code, backward_f_code from a picture header payload."""

    bits = int.from_bytes(header[:8].ljust(8, b"\x00"), "big")
    picture_type = (bits >> (64 - 13)) & 0x7
    forward_f = backward_f = 0
    if picture_type in (2, 3):
        forward_f = (bits >> (64 - 33)) & 0x7
    if picture_type == 3:
        backward_f = (bits >> (64 - 37)) & 0x7
    return picture_type, forward_f, backward_f


def convert_dc_precision(
    stream: bytes,
    dc_shift: int = 3,
    callback: Callable[[str], None] | None = None,
) -> bytes:
    """Rewrite every intra DC differential of an MPEG-1 stream (×2**dc_shift).

    ``dc_shift=3`` turns a standard 8-bit stream into Sofdec 11-bit DC.
    ``dc_shift=0`` only parses (validation) and returns the stream unchanged.
    """

    output = bytearray()
    picture = (1, 0, 0)
    pictures = 0
    starts = []
    search = 0
    while True:
        index = stream.find(b"\x00\x00\x01", search)
        if index < 0:
            break
        starts.append(index)
        search = index + 3
    if not starts:
        raise Mpeg1Error(t("No MPEG start codes found."))
    output.extend(stream[: starts[0]])
    total = len(starts)
    for number, start in enumerate(starts):
        end = starts[number + 1] if number + 1 < total else len(stream)
        code = stream[start + 3] if start + 3 < len(stream) else -1
        unit = stream[start:end]
        if code == 0x00:
            picture = _picture_info(stream[start + 4 : start + 12])
            pictures += 1
            if callback and pictures % 300 == 0:
                callback(t("Converting DC precision: picture {0:,}", pictures))
            output.extend(unit)
        elif 0x01 <= code <= 0xAF:
            payload = unit[4:]
            bits = format(int.from_bytes(payload, "big"), f"0{len(payload) * 8}b") if payload else ""
            converted = _SliceConverter(picture[0], picture[1], picture[2], dc_shift).convert(bits)
            converted += "0" * (-len(converted) % 8)
            output.extend(unit[:4])
            output.extend(int(converted, 2).to_bytes(len(converted) // 8, "big") if converted else b"")
        else:
            output.extend(unit)
    return bytes(output)
