from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass
from io import BytesIO
import struct
from typing import Final

from PIL import Image

from . import pica


FORMAT_NAMES: Final[dict[int, str]] = {
    0: pica.L8,
    1: pica.A8,
    2: pica.LA4,
    3: pica.LA8,
    4: pica.HILO8,
    5: pica.RGB565,
    6: pica.RGB8,
    7: pica.RGBA5551,
    8: pica.RGBA4,
    9: pica.RGBA8,
    10: pica.ETC1,
    11: pica.ETC1A4,
}

# Import/round-trip support. ETC1/ETC1A4 are deliberately read-only until an
# encoder is validated against this game's files.
IMPORTABLE_FORMATS: Final[set[int]] = set(range(10))


class BclimError(ValueError):
    pass


@dataclass(frozen=True)
class BclimInfo:
    width: int
    height: int
    format_id: int
    data_size: int
    padded_width: int
    padded_height: int

    @property
    def format_name(self) -> str:
        return FORMAT_NAMES.get(self.format_id, f"Unknown {self.format_id}")

    @property
    def importable(self) -> bool:
        return self.format_id in IMPORTABLE_FORMATS


def _next_power_of_two(value: int) -> int:
    if value <= 0:
        raise BclimError(t("Invalid image dimension."))
    return 1 << (value - 1).bit_length()


def parse_info(blob: bytes) -> BclimInfo:
    if len(blob) < 0x28 or blob[-0x28:-0x24] != b"CLIM":
        raise BclimError(t("The selected resource is not a valid BCLIM file."))

    width, height = struct.unpack_from("<HH", blob, len(blob) - 0x0C)
    format_id = struct.unpack_from("<I", blob, len(blob) - 0x08)[0]
    data_size = struct.unpack_from("<I", blob, len(blob) - 0x04)[0]

    padded_width = max(8, _next_power_of_two(width))
    padded_height = max(8, _next_power_of_two(height))
    if data_size > len(blob) - 0x28:
        raise BclimError(t("The BCLIM data size exceeds the available resource."))

    return BclimInfo(
        width=width,
        height=height,
        format_id=format_id,
        data_size=data_size,
        padded_width=padded_width,
        padded_height=padded_height,
    )


def _pica_format(format_id: int) -> str:
    name = FORMAT_NAMES.get(format_id)
    if name is None:
        raise BclimError(t("Unsupported BCLIM format: {0}", format_id))
    return name


def _decode_etc_texture(data: bytes, width: int, height: int, with_alpha: bool) -> Image.Image:
    expected = width * height * (1 if with_alpha else 1 / 2)
    if len(data) < int(expected):
        raise BclimError(t("The ETC payload is shorter than the padded dimensions require."))

    # BCLIM ETC data uses a column-major tile walk with a transposed colour
    # copy. This layout was validated on the game's window1.bclim (ETC1A4) and
    # intentionally differs from the CGFX ETC path. Only the block decoders are
    # shared with pica.py.
    pixels: list[tuple[int, int, int, int]] = [(0, 0, 0, 0)] * (width * height)
    offset = 0
    for tile_x in range(0, width, 8):
        for tile_y in range(0, height, 8):
            for quadrant in range(4):
                if with_alpha:
                    alpha_bits = int.from_bytes(data[offset : offset + 8], "little")
                    offset += 8
                    alpha_y = 0 if quadrant in (0, 2) else 4
                    alpha_x = 0 if quadrant in (0, 1) else 4
                    for y in range(tile_y + alpha_y, tile_y + alpha_y + 4):
                        for x in range(tile_x + alpha_x, tile_x + alpha_x + 4):
                            alpha_4 = alpha_bits & 0x0F
                            alpha_bits >>= 4
                            old = pixels[x * height + y]
                            pixels[x * height + y] = (old[0], old[1], old[2], pica.expand_4(alpha_4))

                color_x = 0 if quadrant in (0, 1) else 4
                color_y = 0 if quadrant in (0, 2) else 4
                block = pica.decode_etc1_block(data[offset : offset + 8])
                offset += 8
                decoded = [pixel for row in block for pixel in row]
                index = 0
                for x in range(tile_x + color_x, tile_x + color_x + 4):
                    for y in range(tile_y + color_y, tile_y + color_y + 4):
                        color = decoded[index]
                        index += 1
                        old = pixels[x * height + y]
                        pixels[x * height + y] = (
                            color[0],
                            color[1],
                            color[2],
                            old[3] if with_alpha else 255,
                        )

    image = Image.new("RGBA", (width, height))
    destination = image.load()
    for x in range(width):
        for y in range(height):
            destination[x, y] = pixels[x * height + y]
    return image


def decode(blob: bytes, include_padding: bool = False, legacy_v10: bool = False) -> Image.Image:
    """Decode a BCLIM. ``legacy_v10`` reproduces the v1.0 channel order (compatibility only)."""
    info = parse_info(blob)
    data = blob[: info.data_size]

    if info.format_id in (10, 11):
        padded = _decode_etc_texture(
            data,
            info.padded_width,
            info.padded_height,
            with_alpha=info.format_id == 11,
        )
        if include_padding:
            return padded
        return padded.crop((0, 0, info.width, info.height))

    fmt = _pica_format(info.format_id)
    required = info.padded_width * info.padded_height * pica.bytes_per_pixel(fmt)
    if required > len(data):
        raise BclimError(t("The BCLIM payload is shorter than its padded dimensions require."))

    output_width = info.padded_width if include_padding else info.width
    output_height = info.padded_height if include_padding else info.height
    decode_pixel = pica.decode_pixel_v10 if legacy_v10 else pica.decode_pixel
    image = Image.new("RGBA", (output_width, output_height))
    pixels = image.load()
    for y in range(output_height):
        for x in range(output_width):
            pixels[x, y] = decode_pixel(data, pica.tiled_index(x, y, info.padded_width), fmt)
    return image


def replace_image(blob: bytes, replacement: Image.Image, legacy_v10: bool = False) -> bytes:
    """Encode *replacement* into *blob*; ``legacy_v10`` reads it in the v1.0 colour order."""
    info = parse_info(blob)
    if not info.importable:
        raise BclimError(t("{0} can be previewed only; importing is disabled.", info.format_name))
    if replacement.size != (info.width, info.height):
        raise BclimError(
            t("The replacement must keep the original size: {0} x {1}.", info.width, info.height)
        )

    fmt = _pica_format(info.format_id)
    # Decode the full padded texture so untouched padding is preserved exactly.
    padded = decode(blob, include_padding=True, legacy_v10=legacy_v10)
    padded.paste(replacement.convert("RGBA"), (0, 0))
    pixels = padded.load()

    encode_pixel = pica.encode_pixel_v10 if legacy_v10 else pica.encode_pixel
    bpp = pica.bytes_per_pixel(fmt)
    payload = bytearray(info.data_size)
    for y in range(info.padded_height):
        for x in range(info.padded_width):
            offset = pica.tiled_index(x, y, info.padded_width) * bpp
            payload[offset : offset + bpp] = encode_pixel(pixels[x, y], fmt)

    result = bytearray(blob)
    result[: info.data_size] = payload
    return bytes(result)


def replace_image_from_path(blob: bytes, image_path: str) -> bytes:
    with Image.open(image_path) as image:
        return replace_image(blob, image)


def to_png_bytes(blob: bytes) -> bytes:
    output = BytesIO()
    decode(blob).save(output, format="PNG")
    return output.getvalue()
