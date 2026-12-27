"""Shared PICA200 texture helpers used by BCLIM and CGFX.

Packed 16-bit formats follow the GPU/OpenGL ES convention (red in the most
significant bits, 1-bit/4-bit alpha in the least significant bits). Byte
formats are stored "reversed" in memory: RGBA8 is A,B,G,R; RGB8 is B,G,R;
LA8 is A,L; HILO8 is G,R. LA4 stores luminance in the high nibble.

This matches Citra/Azahar's texture decoder. It was confirmed against
``common.arc::timg/dialog.bclim``: its frame pixels 0x3BF5/0x3BF4 differ only
in bit 0, which is the alpha bit.
"""

from __future__ import annotations

from ..i18n import t

import struct
from typing import Final

Pixel = tuple[int, int, int, int]

# Canonical PICA format identifiers used internally by this module.
RGBA8: Final = "RGBA8"
RGB8: Final = "RGB8"
RGBA5551: Final = "RGBA5551"
RGB565: Final = "RGB565"
RGBA4: Final = "RGBA4"
LA8: Final = "LA8"
HILO8: Final = "HILO8"
L8: Final = "L8"
A8: Final = "A8"
LA4: Final = "LA4"
L4: Final = "L4"
A4: Final = "A4"
ETC1: Final = "ETC1"
ETC1A4: Final = "ETC1A4"

BITS_PER_PIXEL: Final[dict[str, int]] = {
    RGBA8: 32,
    RGB8: 24,
    RGBA5551: 16,
    RGB565: 16,
    RGBA4: 16,
    LA8: 16,
    HILO8: 16,
    L8: 8,
    A8: 8,
    LA4: 8,
    L4: 4,
    A4: 4,
    ETC1: 4,
    ETC1A4: 8,
}

# Formats with an exact per-pixel encoder (ETC is decode-only).
ENCODABLE: Final[frozenset[str]] = frozenset(
    {RGBA8, RGB8, RGBA5551, RGB565, RGBA4, LA8, HILO8, L8, A8, LA4}
)


class PicaError(ValueError):
    pass


def expand_4(value: int) -> int:
    return value * 17


def expand_5(value: int) -> int:
    return (value << 3) | (value >> 2)


def expand_6(value: int) -> int:
    return (value << 2) | (value >> 4)


def clamp_8(value: int) -> int:
    return 0 if value < 0 else 255 if value > 255 else value


def luma(red: int, green: int, blue: int) -> int:
    return clamp_8(round(red * 0.299 + green * 0.587 + blue * 0.114))


def morton_8x8(x: int, y: int) -> int:
    value = 0
    for bit in range(3):
        value |= ((x >> bit) & 1) << (bit * 2)
        value |= ((y >> bit) & 1) << (bit * 2 + 1)
    return value


def tiled_index(x: int, y: int, padded_width: int) -> int:
    """Pixel index of (x, y) in a row-major 8x8-tiled Morton texture."""

    return ((y >> 3) * (padded_width >> 3) + (x >> 3)) * 64 + morton_8x8(x & 7, y & 7)


def decode_pixel(data: bytes, pixel_index: int, fmt: str) -> Pixel:
    if fmt == RGBA8:
        offset = pixel_index * 4
        alpha, blue, green, red = data[offset : offset + 4]
        return red, green, blue, alpha
    if fmt == RGB8:
        offset = pixel_index * 3
        blue, green, red = data[offset : offset + 3]
        return red, green, blue, 255
    if fmt == RGBA5551:
        value = struct.unpack_from("<H", data, pixel_index * 2)[0]
        return (
            expand_5((value >> 11) & 0x1F),
            expand_5((value >> 6) & 0x1F),
            expand_5((value >> 1) & 0x1F),
            255 if value & 1 else 0,
        )
    if fmt == RGB565:
        value = struct.unpack_from("<H", data, pixel_index * 2)[0]
        return (
            expand_5((value >> 11) & 0x1F),
            expand_6((value >> 5) & 0x3F),
            expand_5(value & 0x1F),
            255,
        )
    if fmt == RGBA4:
        value = struct.unpack_from("<H", data, pixel_index * 2)[0]
        return (
            expand_4((value >> 12) & 0xF),
            expand_4((value >> 8) & 0xF),
            expand_4((value >> 4) & 0xF),
            expand_4(value & 0xF),
        )
    if fmt == LA8:
        offset = pixel_index * 2
        alpha, luminance = data[offset : offset + 2]
        return luminance, luminance, luminance, alpha
    if fmt == HILO8:
        offset = pixel_index * 2
        green, red = data[offset : offset + 2]
        return red, green, 0, 255
    if fmt == L8:
        luminance = data[pixel_index]
        return luminance, luminance, luminance, 255
    if fmt == A8:
        return 255, 255, 255, data[pixel_index]
    if fmt == LA4:
        value = data[pixel_index]
        luminance = expand_4((value >> 4) & 0xF)
        return luminance, luminance, luminance, expand_4(value & 0xF)
    if fmt in (L4, A4):
        packed = data[pixel_index >> 1]
        nibble = (packed >> 4) & 0xF if pixel_index & 1 else packed & 0xF
        value = expand_4(nibble)
        return (value, value, value, 255) if fmt == L4 else (255, 255, 255, value)
    raise PicaError(t("Per-pixel decoding is not available for {0}.", fmt))


def encode_pixel(pixel: Pixel, fmt: str) -> bytes:
    red, green, blue, alpha = pixel
    if fmt == RGBA8:
        return bytes((alpha, blue, green, red))
    if fmt == RGB8:
        return bytes((blue, green, red))
    if fmt == RGBA5551:
        value = ((red >> 3) << 11) | ((green >> 3) << 6) | ((blue >> 3) << 1) | (1 if alpha >= 128 else 0)
        return struct.pack("<H", value)
    if fmt == RGB565:
        return struct.pack("<H", ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3))
    if fmt == RGBA4:
        return struct.pack("<H", ((red >> 4) << 12) | ((green >> 4) << 8) | ((blue >> 4) << 4) | (alpha >> 4))
    if fmt == LA8:
        return bytes((alpha, luma(red, green, blue)))
    if fmt == HILO8:
        return bytes((green, red))
    if fmt == L8:
        return bytes((luma(red, green, blue),))
    if fmt == A8:
        return bytes((alpha,))
    if fmt == LA4:
        return bytes((((luma(red, green, blue) >> 4) << 4) | (alpha >> 4),))
    raise PicaError(t("Encoding is not supported for {0}.", fmt))


def bytes_per_pixel(fmt: str) -> int:
    bits = BITS_PER_PIXEL.get(fmt)
    if bits is None or bits % 8 or fmt in (ETC1, ETC1A4):
        raise PicaError(t("{0} is not a byte-aligned uncompressed format.", fmt))
    return bits // 8


# --------------------------------------------------------------------- ETC1

_ETC1_MODIFIERS: Final[tuple[tuple[int, int, int, int], ...]] = (
    (-8, -2, 2, 8),
    (-17, -5, 5, 17),
    (-29, -9, 9, 29),
    (-42, -13, 13, 42),
    (-60, -18, 18, 60),
    (-80, -24, 24, 80),
    (-106, -33, 33, 106),
    (-183, -47, 47, 183),
)
_ETC1_SELECTOR_MAP: Final[tuple[int, int, int, int]] = (2, 3, 1, 0)


def _signed_3(value: int) -> int:
    return value if value < 4 else value - 8


def decode_etc1_block(raw_block: bytes) -> list[list[Pixel]]:
    """Decode one 4x4 ETC1 block; result is indexed ``[y][x]``."""

    if len(raw_block) != 8:
        raise PicaError(t("Incomplete ETC1 block."))

    # Nintendo stores each 64-bit block little-endian; ETC1 fields are defined
    # big-endian, so reverse before reading canonical bit positions.
    block = raw_block[::-1]

    def get_bits(offset: int, count: int) -> int:
        return (block[7 - (offset >> 3)] >> (offset & 7)) & ((1 << count) - 1)

    flip = bool(block[3] & 0x01)
    differential = bool(block[3] & 0x02)
    table_0 = (block[3] >> 5) & 0x07
    table_1 = (block[3] >> 2) & 0x07

    if differential:
        r0, g0, b0 = get_bits(59, 5), get_bits(51, 5), get_bits(43, 5)
        r1 = r0 + _signed_3(get_bits(56, 3))
        g1 = g0 + _signed_3(get_bits(48, 3))
        b1 = b0 + _signed_3(get_bits(40, 3))
        base_0 = (expand_5(r0), expand_5(g0), expand_5(b0))
        base_1 = (expand_5(r1), expand_5(g1), expand_5(b1))
    else:
        base_0 = (expand_4(get_bits(60, 4)), expand_4(get_bits(52, 4)), expand_4(get_bits(44, 4)))
        base_1 = (expand_4(get_bits(56, 4)), expand_4(get_bits(48, 4)), expand_4(get_bits(40, 4)))

    palettes = [
        tuple(
            (clamp_8(base[0] + modifier), clamp_8(base[1] + modifier), clamp_8(base[2] + modifier), 255)
            for modifier in _ETC1_MODIFIERS[table]
        )
        for base, table in ((base_0, table_0), (base_1, table_1))
    ]

    output: list[list[Pixel]] = []
    for y in range(4):
        row: list[Pixel] = []
        for x in range(4):
            bit_index = x * 4 + y
            bit_offset = bit_index & 7
            byte_index = 7 - (bit_index >> 3)
            low = (block[byte_index] >> bit_offset) & 1
            high = (block[byte_index - 2] >> bit_offset) & 1
            selector = _ETC1_SELECTOR_MAP[low | (high << 1)]
            second_subblock = (y >= 2) if flip else (x >= 2)
            row.append(palettes[1 if second_subblock else 0][selector])
        output.append(row)
    return output


def decode_etc_alpha_block(alpha_block: bytes) -> list[list[int]]:
    """Decode the 4-bit alpha block of ETC1A4; nibble ``x * 4 + y``. Indexed ``[y][x]``."""

    if len(alpha_block) != 8:
        raise PicaError(t("Incomplete ETC1A4 alpha block."))
    packed = int.from_bytes(alpha_block, "little")
    return [[expand_4((packed >> (4 * (x * 4 + y))) & 0xF) for x in range(4)] for y in range(4)]


# ----------------------------------------------- v1.0 compatibility (BCLIM)
#
# Repacker v1.0 used a wrong channel order for these BCLIM formats. PNGs it
# exported live in that colour space, so a folder exported with v1.0 must be
# decoded/encoded with the same order to land on the right bits in game.
V10_DIFFERENT_FORMATS: Final[frozenset[str]] = frozenset({RGBA5551, RGBA4, LA4, LA8, HILO8})


def decode_pixel_v10(data: bytes, pixel_index: int, fmt: str) -> Pixel:
    if fmt == RGBA5551:
        value = struct.unpack_from("<H", data, pixel_index * 2)[0]
        return (
            expand_5(value & 0x1F),
            expand_5((value >> 5) & 0x1F),
            expand_5((value >> 10) & 0x1F),
            255 if value & 0x8000 else 0,
        )
    if fmt == RGBA4:
        value = struct.unpack_from("<H", data, pixel_index * 2)[0]
        return tuple(expand_4((value >> (channel * 4)) & 0xF) for channel in range(4))  # type: ignore[return-value]
    if fmt == LA4:
        value = data[pixel_index]
        luminance = expand_4(value & 0xF)
        return luminance, luminance, luminance, expand_4((value >> 4) & 0xF)
    if fmt == LA8:
        luminance, alpha = data[pixel_index * 2 : pixel_index * 2 + 2]
        return luminance, luminance, luminance, alpha
    if fmt == HILO8:
        red, green = data[pixel_index * 2 : pixel_index * 2 + 2]
        return red, green, 0, 255
    return decode_pixel(data, pixel_index, fmt)


def encode_pixel_v10(pixel: Pixel, fmt: str) -> bytes:
    red, green, blue, alpha = pixel
    if fmt == RGBA5551:
        value = (red >> 3) | ((green >> 3) << 5) | ((blue >> 3) << 10) | (0x8000 if alpha >= 128 else 0)
        return struct.pack("<H", value)
    if fmt == RGBA4:
        return struct.pack("<H", (red >> 4) | ((green >> 4) << 4) | ((blue >> 4) << 8) | ((alpha >> 4) << 12))
    if fmt == LA4:
        return bytes((((alpha >> 4) << 4) | (luma(red, green, blue) >> 4),))
    if fmt == LA8:
        return bytes((luma(red, green, blue), alpha))
    if fmt == HILO8:
        return bytes((red, green))
    return encode_pixel(pixel, fmt)
