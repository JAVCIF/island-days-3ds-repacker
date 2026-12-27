from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass
from pathlib import Path
import struct
from typing import Final

from PIL import Image

from . import pica


CGFX_FORMAT_NAMES: Final[dict[int, str]] = {
    0x0: pica.RGBA8,
    0x1: pica.RGB8,
    0x2: pica.RGBA5551,
    0x3: pica.RGB565,
    0x4: pica.RGBA4,
    0x5: pica.LA8,
    0x6: pica.HILO8,
    0x7: pica.L8,
    0x8: pica.A8,
    0x9: pica.LA4,
    0xA: pica.L4,
    0xB: pica.A4,
    0xC: pica.ETC1,
    0xD: pica.ETC1A4,
}


class CgfxError(ValueError):
    pass


@dataclass(frozen=True)
class CgfxTextureInfo:
    name: str
    width: int
    height: int
    format_id: int
    mipmap_levels: int
    data_size: int
    data_offset: int
    txob_offset: int
    base_level_size: int

    @property
    def format_name(self) -> str:
        return CGFX_FORMAT_NAMES.get(self.format_id, f"Unknown CGFX {self.format_id:#x}")

    @property
    def importable(self) -> bool:
        # The repacker intentionally keeps CGFX/BCMDL textures read-only until a
        # same-size encoder and in-game round-trip have been validated.
        return False


@dataclass(frozen=True)
class CgfxScanResult:
    textures: list[CgfxTextureInfo]
    resource_type: str


def _u32(blob: bytes, offset: int) -> int:
    if offset < 0 or offset + 4 > len(blob):
        raise CgfxError(t("Unexpected end of CGFX data."))
    return struct.unpack_from("<I", blob, offset)[0]


def _read_cstring(blob: bytes, offset: int) -> str:
    if offset < 0 or offset >= len(blob):
        return ""
    end = blob.find(b"\x00", offset)
    if end < 0:
        end = len(blob)
    return blob[offset:end].decode("utf-8", "replace")


def _base_level_size(width: int, height: int, format_id: int) -> int:
    fmt = CGFX_FORMAT_NAMES.get(format_id)
    if fmt is None:
        raise CgfxError(t("Unsupported CGFX texture format {0:#x}.", format_id))
    return (width * height * pica.BITS_PER_PIXEL[fmt] + 7) // 8


def parse_cgfx_textures(blob: bytes) -> CgfxScanResult:
    if len(blob) < 0x14 or blob[:4] != b"CGFX":
        raise CgfxError(t("The selected file is not a CGFX resource."))

    resource_type = "CGFX"
    for magic, label in ((b"CMDL", "BCMDL model"), (b"CENV", "BCENV environment")):
        if magic in blob:
            resource_type = label
            break

    textures: list[CgfxTextureInfo] = []
    cursor = 0
    while True:
        magic_offset = blob.find(b"TXOB", cursor)
        if magic_offset < 0:
            break
        cursor = magic_offset + 4

        # A real embedded texture uses flags 0x20000011 immediately before TXOB.
        # Other TXOB structures are material references and must not be decoded as
        # texture payloads.
        object_offset = magic_offset - 4
        if object_offset < 0 or _u32(blob, object_offset) != 0x20000011:
            continue

        try:
            name_field = magic_offset + 0x08
            name_offset = name_field + _u32(blob, name_field)
            name = _read_cstring(blob, name_offset).strip()

            mipmap_levels = max(1, _u32(blob, magic_offset + 0x24))
            format_id = _u32(blob, magic_offset + 0x30)
            info_field = magic_offset + 0x34
            info_offset = info_field + _u32(blob, info_field)
            height = _u32(blob, info_offset)
            width = _u32(blob, info_offset + 4)
            data_size = _u32(blob, info_offset + 8)
            data_pointer_field = info_offset + 12
            data_offset = data_pointer_field + _u32(blob, data_pointer_field)
            base_size = _base_level_size(width, height, format_id)
        except (CgfxError, struct.error):
            continue

        if not name:
            name = f"texture_{object_offset:08X}"
        if width <= 0 or height <= 0 or width > 8192 or height > 8192:
            continue
        if data_size <= 0 or data_offset < 0 or data_offset + data_size > len(blob):
            continue
        if base_size > data_size:
            continue

        textures.append(
            CgfxTextureInfo(
                name=name,
                width=width,
                height=height,
                format_id=format_id,
                mipmap_levels=mipmap_levels,
                data_size=data_size,
                data_offset=data_offset,
                txob_offset=object_offset,
                base_level_size=base_size,
            )
        )

    return CgfxScanResult(textures=textures, resource_type=resource_type)


def scan_cgfx_file(path: Path) -> CgfxScanResult:
    return parse_cgfx_textures(path.read_bytes())


def _decode_uncompressed_texture(data: bytes, width: int, height: int, format_id: int) -> Image.Image:
    fmt = CGFX_FORMAT_NAMES[format_id]
    expected = (width * height * pica.BITS_PER_PIXEL[fmt] + 7) // 8
    if len(data) < expected:
        raise CgfxError(t("The CGFX texture payload is shorter than expected."))

    image = Image.new("RGBA", (width, height))
    pixels = image.load()
    padded_width = ((width + 7) // 8) * 8
    for y in range(height):
        for x in range(width):
            pixels[x, y] = pica.decode_pixel(data, pica.tiled_index(x, y, padded_width), fmt)
    return image


def _decode_etc_texture(data: bytes, width: int, height: int, with_alpha: bool) -> Image.Image:
    bytes_per_block = 16 if with_alpha else 8
    expected = (width // 4) * (height // 4) * bytes_per_block
    if len(data) < expected:
        raise CgfxError(t("The ETC payload is shorter than expected."))

    image = Image.new("RGBA", (width, height))
    pixels = image.load()
    offset = 0

    # CGFX stores 8x8 tiles in row-major order. Each tile contains four ETC 4x4
    # blocks in TL, TR, BL, BR order.
    for tile_y in range(0, height, 8):
        for tile_x in range(0, width, 8):
            for quadrant in range(4):
                block_x = tile_x + (4 if quadrant & 1 else 0)
                block_y = tile_y + (4 if quadrant & 2 else 0)
                alpha = None
                if with_alpha:
                    alpha = pica.decode_etc_alpha_block(data[offset : offset + 8])
                    offset += 8
                color = pica.decode_etc1_block(data[offset : offset + 8])
                offset += 8
                for y in range(4):
                    for x in range(4):
                        red, green, blue, _ = color[y][x]
                        pixels[block_x + x, block_y + y] = (
                            red,
                            green,
                            blue,
                            alpha[y][x] if alpha is not None else 255,
                        )
    return image


def decode_cgfx_texture(blob: bytes, info: CgfxTextureInfo) -> Image.Image:
    payload = blob[info.data_offset : info.data_offset + info.base_level_size]
    if info.format_id == 0xC:
        return _decode_etc_texture(payload, info.width, info.height, with_alpha=False)
    if info.format_id == 0xD:
        return _decode_etc_texture(payload, info.width, info.height, with_alpha=True)
    if info.format_id in CGFX_FORMAT_NAMES:
        return _decode_uncompressed_texture(payload, info.width, info.height, info.format_id)
    raise CgfxError(t("Preview for CGFX format {0:#x} is not implemented.", info.format_id))


def decode_cgfx_texture_from_path(path: Path, info: CgfxTextureInfo) -> Image.Image:
    return decode_cgfx_texture(path.read_bytes(), info)
