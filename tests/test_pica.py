import os
import struct

import pytest

from conftest import COMMON_PATCHED, needs_common
from island_repacker.core import bclim, cgfx, pica
from island_repacker.core.darc import DarcArchive


@pytest.mark.parametrize("fmt", sorted(pica.ENCODABLE))
def test_every_encodable_format_round_trips_exactly(fmt):
    bpp = pica.bytes_per_pixel(fmt)
    data = os.urandom(bpp * 256)
    for index in range(256):
        pixel = pica.decode_pixel(data, index, fmt)
        assert pica.encode_pixel(pixel, fmt) == data[index * bpp : (index + 1) * bpp]


@pytest.mark.parametrize(
    "fmt,raw,expected",
    [
        (pica.RGBA5551, struct.pack("<H", 0xF801), (255, 0, 0, 255)),
        (pica.RGBA5551, struct.pack("<H", 0x003E), (0, 0, 255, 0)),
        (pica.RGB565, struct.pack("<H", 0xF800), (255, 0, 0, 255)),
        (pica.RGBA4, struct.pack("<H", 0xF00F), (255, 0, 0, 255)),
        (pica.LA8, bytes((0x00, 0xFF)), (255, 255, 255, 0)),
        (pica.HILO8, bytes((0x10, 0x20)), (0x20, 0x10, 0, 255)),
        (pica.LA4, bytes((0xF0,)), (255, 255, 255, 0)),
    ],
)
def test_pica_channel_order(fmt, raw, expected):
    assert pica.decode_pixel(raw, 0, fmt) == expected


def _dialog_blob() -> bytes:
    return DarcArchive.from_path(COMMON_PATCHED).read("timg/dialog.bclim")


@needs_common
def test_dialog_frame_is_opaque_blue():
    # Real game texture: the window frame must be opaque and blue, with only the
    # rounded corners transparent (the old decoder made the frame transparent).
    image = bclim.decode(_dialog_blob())
    alpha = image.getchannel("A")
    transparent = alpha.histogram()[0]
    assert transparent == 32
    red, green, blue, opacity = image.getpixel((1, image.height // 2))
    assert opacity == 255 and blue > red


@needs_common
@pytest.mark.parametrize("path", ["timg/dialog.bclim", "timg/black.bclim"])
def test_bclim_reimport_of_export_is_byte_identical(path):
    blob = DarcArchive.from_path(COMMON_PATCHED).read(path)
    assert bclim.replace_image(blob, bclim.decode(blob)) == blob


def test_cgfx_and_bclim_share_the_same_rgb565_order():
    data = struct.pack("<H", 0xF800) * 64
    image = cgfx._decode_uncompressed_texture(data, 8, 8, 0x3)
    assert image.getpixel((0, 0)) == (255, 0, 0, 255)


def test_cgfx_etc1a4_alpha_order():
    alpha_block = bytes(range(8))
    decoded = pica.decode_etc_alpha_block(alpha_block)
    # nibble index x*4+y: x=0,y=1 is the high nibble of byte 0 (0x00 -> 0)
    assert decoded[1][0] == pica.expand_4((alpha_block[0] >> 4) & 0xF)
    assert decoded[0][1] == pica.expand_4(alpha_block[2] & 0xF)


@pytest.mark.parametrize("fmt", sorted(pica.V10_DIFFERENT_FORMATS))
def test_v10_compatibility_codec_round_trips(fmt):
    bpp = pica.bytes_per_pixel(fmt)
    data = os.urandom(bpp * 256)
    for index in range(256):
        pixel = pica.decode_pixel_v10(data, index, fmt)
        assert pica.encode_pixel_v10(pixel, fmt) == data[index * bpp : (index + 1) * bpp]
