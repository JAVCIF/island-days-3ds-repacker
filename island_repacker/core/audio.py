from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import wave
from typing import Any, Callable

from .media import find_ffmpeg


class AudioError(RuntimeError):
    pass


@dataclass(frozen=True)
class AwbEntry:
    index: int
    file_id: int
    offset: int
    size: int


@dataclass(frozen=True)
class AudioAsset:
    kind: str
    source_path: Path
    relative_source_path: str
    category: str
    cue_sheet: str
    cue_name: str
    aliases: tuple[str, ...]
    cue_id: int | None
    file_id: int | None
    entry_index: int | None
    offset: int
    size: int
    codec: str
    sample_rate: int | None = None
    channels: int | None = None
    total_samples: int | None = None
    duration_seconds: float | None = None
    original_suffix: str = ".bin"

    @property
    def display_name(self) -> str:
        return self.cue_name or (
            f"{self.cue_sheet}_{self.file_id:05d}" if self.file_id is not None else self.source_path.stem
        )

    @property
    def safe_stem(self) -> str:
        value = self.display_name.strip() or "audio"
        value = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", value)
        value = re.sub(r"\s+", " ", value).strip(" .")
        if self.file_id is not None:
            return f"{self.file_id:05d}_{value}"[:180]
        return value[:180]


# ---------------------------------------------------------------------------
# Nintendo CWAV / BCWAV


@dataclass(frozen=True)
class BcwavInfo:
    endian: str
    codec_id: int
    codec_name: str
    sample_rate: int
    channels: int
    total_samples: int
    loop_flag: bool
    loop_start: int
    info_offset: int
    data_offset: int
    channel_data_offsets: tuple[int, ...]
    coefficient_offsets: tuple[int | None, ...]

    @property
    def duration_seconds(self) -> float | None:
        return self.total_samples / self.sample_rate if self.sample_rate else None


def _bcwav_unpack(data: bytes, endian: str, fmt: str, offset: int):
    size = struct.calcsize(endian + fmt)
    if offset < 0 or offset + size > len(data):
        raise AudioError(t("Truncated BCWAV structure."))
    return struct.unpack_from(endian + fmt, data, offset)


def parse_bcwav(data: bytes) -> BcwavInfo:
    if len(data) < 0x40 or data[:4] != b"CWAV":
        raise AudioError(t("Not a Nintendo CWAV/BCWAV file."))

    bom = data[4:6]
    if bom == b"\xff\xfe":
        endian = "<"
    elif bom == b"\xfe\xff":
        endian = ">"
    else:
        raise AudioError(t("BCWAV has an unsupported byte-order marker."))

    file_size = _bcwav_unpack(data, endian, "I", 0x0C)[0]
    if file_size > len(data) or file_size < 0x40:
        raise AudioError(t("BCWAV file size is invalid."))
    info_offset = _bcwav_unpack(data, endian, "I", 0x18)[0]
    data_offset = _bcwav_unpack(data, endian, "I", 0x24)[0]
    if info_offset + 0x20 > len(data) or data[info_offset:info_offset + 4] != b"INFO":
        raise AudioError(t("BCWAV INFO block is missing or malformed."))
    if data_offset + 0x08 > len(data) or data[data_offset:data_offset + 4] != b"DATA":
        raise AudioError(t("BCWAV DATA block is missing or malformed."))

    codec_id = data[info_offset + 0x08]
    codec_names = {0: "PCM8", 1: "PCM16", 2: "DSP ADPCM", 3: "IMA ADPCM"}
    codec_name = codec_names.get(codec_id, f"Unknown 0x{codec_id:02X}")
    loop_flag = bool(data[info_offset + 0x09])
    sample_rate = _bcwav_unpack(data, endian, "I", info_offset + 0x0C)[0]
    loop_start = _bcwav_unpack(data, endian, "i", info_offset + 0x10)[0]
    total_samples = _bcwav_unpack(data, endian, "i", info_offset + 0x14)[0]
    channel_table = info_offset + 0x1C
    channels = _bcwav_unpack(data, endian, "I", channel_table)[0]
    if channels <= 0 or channels > 32:
        raise AudioError(t("BCWAV channel count is invalid: {0}.", channels))
    if sample_rate <= 0 or sample_rate > 768000:
        raise AudioError(t("BCWAV sample rate is invalid: {0}.", sample_rate))
    if total_samples < 0:
        raise AudioError(t("BCWAV sample count is invalid."))

    channel_data_offsets: list[int] = []
    coefficient_offsets: list[int | None] = []
    for channel in range(channels):
        entry = channel_table + 0x04 + channel * 0x08
        channel_info_relative = _bcwav_unpack(data, endian, "I", entry + 0x04)[0]
        channel_info = channel_table + channel_info_relative
        if channel_info + 0x10 > len(data):
            raise AudioError(t("BCWAV channel {0} info is truncated.", channel))
        data_relative = _bcwav_unpack(data, endian, "I", channel_info + 0x04)[0]
        channel_data = data_offset + 0x08 + data_relative
        if channel_data < 0 or channel_data > file_size:
            raise AudioError(t("BCWAV channel {0} data offset is invalid.", channel))
        channel_data_offsets.append(channel_data)

        adpcm_relative = _bcwav_unpack(data, endian, "I", channel_info + 0x0C)[0]
        if adpcm_relative == 0xFFFFFFFF:
            coefficient_offsets.append(None)
        else:
            adpcm_info = channel_info + adpcm_relative
            if adpcm_info < 0 or adpcm_info > file_size:
                raise AudioError(t("BCWAV channel {0} ADPCM info offset is invalid.", channel))
            coefficient_offsets.append(adpcm_info)

    return BcwavInfo(
        endian=endian,
        codec_id=codec_id,
        codec_name=codec_name,
        sample_rate=sample_rate,
        channels=channels,
        total_samples=total_samples,
        loop_flag=loop_flag,
        loop_start=loop_start,
        info_offset=info_offset,
        data_offset=data_offset,
        channel_data_offsets=tuple(channel_data_offsets),
        coefficient_offsets=tuple(coefficient_offsets),
    )


def _clamp16(value: int) -> int:
    return -32768 if value < -32768 else 32767 if value > 32767 else value


def _decode_bcwav_dsp_channel(data: bytes, info: BcwavInfo, channel: int) -> list[int]:
    coefficient_offset = info.coefficient_offsets[channel]
    if coefficient_offset is None or coefficient_offset + 0x26 > len(data):
        raise AudioError(t("BCWAV channel {0} DSP coefficients are missing.", channel))
    coefficients = list(_bcwav_unpack(data, info.endian, "16h", coefficient_offset))
    history1, history2 = _bcwav_unpack(data, info.endian, "hh", coefficient_offset + 0x22)

    samples: list[int] = []
    frame_count = (info.total_samples + 13) // 14
    start = info.channel_data_offsets[channel]
    for frame_index in range(frame_count):
        frame_offset = start + frame_index * 8
        frame = data[frame_offset:frame_offset + 8]
        if len(frame) < 8:
            raise AudioError(t("BCWAV channel {0} DSP stream ended early.", channel))
        scale = 1 << (frame[0] & 0x0F)
        predictor = (frame[0] >> 4) & 0x0F
        if predictor >= 8:
            raise AudioError(
                t("BCWAV channel {0} uses invalid DSP predictor {1} at frame {2}.", channel, predictor, frame_index)
            )
        coefficient1 = coefficients[predictor * 2]
        coefficient2 = coefficients[predictor * 2 + 1]
        for sample_index in range(14):
            packed = frame[1 + sample_index // 2]
            nibble = (packed >> 4) & 0x0F if sample_index % 2 == 0 else packed & 0x0F
            if nibble >= 8:
                nibble -= 16
            value = ((nibble * scale) << 11)
            value = (value + 1024 + coefficient1 * history1 + coefficient2 * history2) >> 11
            value = _clamp16(value)
            samples.append(value)
            history2, history1 = history1, value
            if len(samples) >= info.total_samples:
                return samples
    return samples[:info.total_samples]


def decode_bcwav_pcm(data: bytes) -> tuple[bytes, BcwavInfo]:
    info = parse_bcwav(data)
    channel_samples: list[list[int]] = []
    if info.codec_id == 2:
        for channel in range(info.channels):
            channel_samples.append(_decode_bcwav_dsp_channel(data, info, channel))
    elif info.codec_id == 1:
        for channel, start in enumerate(info.channel_data_offsets):
            byte_count = info.total_samples * 2
            end = start + byte_count
            if end > len(data):
                raise AudioError(t("BCWAV channel {0} PCM16 stream ended early.", channel))
            channel_samples.append(list(_bcwav_unpack(data, info.endian, f"{info.total_samples}h", start)))
    elif info.codec_id == 0:
        for channel, start in enumerate(info.channel_data_offsets):
            end = start + info.total_samples
            if end > len(data):
                raise AudioError(t("BCWAV channel {0} PCM8 stream ended early.", channel))
            # NintendoWare PCM8 is signed; expand it to 16-bit PCM for WAV output.
            channel_samples.append([struct.unpack("b", bytes((value,)))[0] << 8 for value in data[start:end]])
    elif info.codec_id == 3:
        raise AudioError(
            t("This BCWAV uses IMA ADPCM. The built-in decoder currently supports "
            "PCM8, PCM16 and DSP ADPCM; use vgmstream for this uncommon variant.")
        )
    else:
        raise AudioError(t("Unsupported BCWAV codec: {0}.", info.codec_name))

    output = bytearray(info.total_samples * info.channels * 2)
    cursor = 0
    for sample_index in range(info.total_samples):
        for channel in range(info.channels):
            struct.pack_into("<h", output, cursor, channel_samples[channel][sample_index])
            cursor += 2
    return bytes(output), info


def decode_bcwav_to_wav(data: bytes, destination: Path) -> BcwavInfo:
    pcm, info = decode_bcwav_pcm(data)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(destination), "wb") as output:
        output.setnchannels(info.channels)
        output.setsampwidth(2)
        output.setframerate(info.sample_rate)
        output.writeframes(pcm)
    return info


# ---------------------------------------------------------------------------
# CRI @UTF / ACB metadata


def _u16be(data: bytes, offset: int) -> int:
    return struct.unpack_from(">H", data, offset)[0]


def _u32be(data: bytes, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def _read_cstring(data: bytes, offset: int) -> str:
    if offset < 0 or offset >= len(data):
        return ""
    end = data.find(b"\0", offset)
    if end < 0:
        end = len(data)
    return data[offset:end].decode("utf-8", errors="replace")


def _read_utf_value(
    data: bytes,
    offset: int,
    value_type: int,
    strings_offset: int,
    data_offset: int,
) -> tuple[Any, int]:
    if value_type == 0x0:
        return data[offset], offset + 1
    if value_type == 0x1:
        return struct.unpack_from(">b", data, offset)[0], offset + 1
    if value_type == 0x2:
        return _u16be(data, offset), offset + 2
    if value_type == 0x3:
        return struct.unpack_from(">h", data, offset)[0], offset + 2
    if value_type == 0x4:
        return _u32be(data, offset), offset + 4
    if value_type == 0x5:
        return struct.unpack_from(">i", data, offset)[0], offset + 4
    if value_type == 0x6:
        return struct.unpack_from(">Q", data, offset)[0], offset + 8
    if value_type == 0x7:
        return struct.unpack_from(">q", data, offset)[0], offset + 8
    if value_type == 0x8:
        return struct.unpack_from(">f", data, offset)[0], offset + 4
    if value_type == 0xA:
        string_offset = _u32be(data, offset)
        return _read_cstring(data, strings_offset + string_offset), offset + 4
    if value_type == 0xB:
        blob_offset = _u32be(data, offset)
        blob_size = _u32be(data, offset + 4)
        start = data_offset + blob_offset
        end = start + blob_size
        if start < 0 or end > len(data):
            raise AudioError(t("Malformed @UTF data reference."))
        return data[start:end], offset + 8
    raise AudioError(t("Unsupported @UTF value type 0x{0:X}.", value_type))


def parse_utf_table(data: bytes) -> dict[str, Any]:
    if len(data) < 0x20 or data[:4] != b"@UTF":
        raise AudioError(t("The ACB table does not start with @UTF."))

    # CRI's table header stores the row offset as a 16-bit field at 0x0A.
    rows_offset = 8 + _u16be(data, 0x0A)
    strings_offset = 8 + _u32be(data, 0x0C)
    data_offset = 8 + _u32be(data, 0x10)
    table_name = _read_cstring(data, strings_offset + _u32be(data, 0x14))
    column_count = _u16be(data, 0x18)
    row_width = _u16be(data, 0x1A)
    row_count = _u32be(data, 0x1C)

    if not (0x20 <= rows_offset <= len(data)):
        raise AudioError(t("Malformed @UTF row offset."))
    if not (0x20 <= strings_offset <= len(data)):
        raise AudioError(t("Malformed @UTF string offset."))
    if not (0x20 <= data_offset <= len(data)):
        raise AudioError(t("Malformed @UTF data offset."))

    columns: list[tuple[str, int, int, Any]] = []
    cursor = 0x20
    for _ in range(column_count):
        if cursor + 5 > len(data):
            raise AudioError(t("Truncated @UTF column table."))
        flags = data[cursor]
        cursor += 1
        storage = flags & 0xF0
        value_type = flags & 0x0F
        name_offset = _u32be(data, cursor)
        cursor += 4
        name = _read_cstring(data, strings_offset + name_offset)
        constant: Any = None
        if storage == 0x30:
            constant, cursor = _read_utf_value(
                data, cursor, value_type, strings_offset, data_offset
            )
        columns.append((name, storage, value_type, constant))

    rows: list[dict[str, Any]] = []
    for row_index in range(row_count):
        row_cursor = rows_offset + row_index * row_width
        if row_cursor + row_width > len(data):
            raise AudioError(t("Truncated @UTF row data."))
        row: dict[str, Any] = {}
        for name, storage, value_type, constant in columns:
            if storage == 0x10:
                value = 0
            elif storage == 0x30:
                value = constant
            elif storage == 0x50:
                value, row_cursor = _read_utf_value(
                    data, row_cursor, value_type, strings_offset, data_offset
                )
            else:
                raise AudioError(t("Unsupported @UTF storage type 0x{0:X}.", storage))
            row[name] = value
        rows.append(row)

    return {"name": table_name, "rows": rows, "columns": columns}


def _nested_table(header_row: dict[str, Any], key: str) -> list[dict[str, Any]]:
    blob = header_row.get(key, b"")
    if not isinstance(blob, bytes) or not blob:
        return []
    try:
        return parse_utf_table(blob)["rows"]
    except AudioError:
        return []


def _u16_list(blob: Any) -> list[int]:
    if not isinstance(blob, bytes):
        return []
    return [_u16be(blob, offset) for offset in range(0, len(blob) - 1, 2)]


def parse_acb_cue_map(acb_path: Path) -> tuple[dict[int, list[tuple[int, str]]], list[str]]:
    """Return AWB file ID -> [(cue ID, cue name), ...].

    The resolver follows the common ACB path used by this game:
    Cue -> Sequence -> Track -> Synth -> Waveform -> external AWB ID.
    It also supports cues that reference a Synth directly. Unknown structures fall
    back to cue order when the cue and waveform counts match.
    """

    warnings: list[str] = []
    try:
        root = parse_utf_table(acb_path.read_bytes())
    except (OSError, AudioError) as exc:
        return {}, [f"{acb_path.name}: could not parse ACB metadata ({exc})"]
    if not root["rows"]:
        return {}, [f"{acb_path.name}: empty ACB header"]

    header = root["rows"][0]
    cue_rows = _nested_table(header, "CueTable")
    name_rows = _nested_table(header, "CueNameTable")
    waveform_rows = _nested_table(header, "WaveformTable")
    synth_rows = _nested_table(header, "SynthTable")
    sequence_rows = _nested_table(header, "SequenceTable")
    track_rows = _nested_table(header, "TrackTable")

    cue_names: dict[int, str] = {}
    for row in name_rows:
        try:
            cue_names[int(row.get("CueIndex", -1))] = str(row.get("CueName", ""))
        except (TypeError, ValueError):
            continue

    def waveform_id(index: int) -> int | None:
        if 0 <= index < len(waveform_rows):
            value = waveform_rows[index].get("Id")
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
        return None

    def synth_waveforms(index: int) -> list[int]:
        if not (0 <= index < len(synth_rows)):
            return []
        values = _u16_list(synth_rows[index].get("ReferenceItems"))
        result: list[int] = []
        for pos in range(0, len(values) - 1, 2):
            reference_type, reference_index = values[pos], values[pos + 1]
            # ACB reference type 1 is a waveform reference.
            if reference_type == 1:
                resolved = waveform_id(reference_index)
                if resolved is not None:
                    result.append(resolved)
        return result

    def track_waveforms(index: int) -> list[int]:
        if not (0 <= index < len(track_rows)):
            return []
        event_index = track_rows[index].get("EventIndex")
        try:
            return synth_waveforms(int(event_index))
        except (TypeError, ValueError):
            return []

    def sequence_waveforms(index: int) -> list[int]:
        if not (0 <= index < len(sequence_rows)):
            return []
        result: list[int] = []
        for track_index in _u16_list(sequence_rows[index].get("TrackIndex")):
            result.extend(track_waveforms(track_index))
        return result

    cue_map: dict[int, list[tuple[int, str]]] = {}
    resolved_count = 0
    for cue_index, row in enumerate(cue_rows):
        try:
            cue_id = int(row.get("CueId", cue_index))
            reference_type = int(row.get("ReferenceType", -1))
            reference_index = int(row.get("ReferenceIndex", -1))
        except (TypeError, ValueError):
            continue
        name = cue_names.get(cue_index, f"cue_{cue_id:05d}")
        wave_ids: list[int] = []
        if reference_type == 2:  # Synth
            wave_ids = synth_waveforms(reference_index)
        elif reference_type == 3:  # Sequence
            wave_ids = sequence_waveforms(reference_index)
        for awb_id in dict.fromkeys(wave_ids):
            cue_map.setdefault(awb_id, []).append((cue_id, name))
            resolved_count += 1

    if not cue_map and cue_rows and len(cue_rows) == len(waveform_rows):
        warnings.append(
            t("{0}: used order-based cue mapping because the reference graph was unsupported.", acb_path.name)
        )
        for cue_index, cue_row in enumerate(cue_rows):
            awb_id = waveform_id(cue_index)
            if awb_id is None:
                continue
            cue_id = int(cue_row.get("CueId", cue_index))
            cue_map.setdefault(awb_id, []).append(
                (cue_id, cue_names.get(cue_index, f"cue_{cue_id:05d}"))
            )
    elif cue_rows and resolved_count < len(cue_rows):
        warnings.append(
            t("{0}: resolved {1:,} of {2:,} cue references; unmatched AWB entries remain available by numeric ID.", acb_path.name, resolved_count, len(cue_rows))
        )

    return cue_map, warnings


# ---------------------------------------------------------------------------
# AFS2 / ADX


def _read_le_int(data: bytes, offset: int, width: int) -> int:
    if width not in (1, 2, 4, 8):
        raise AudioError(t("Unsupported AFS2 integer width {0}.", width))
    return int.from_bytes(data[offset : offset + width], "little", signed=False)


def _align(value: int, alignment: int) -> int:
    if alignment <= 1:
        return value
    return (value + alignment - 1) // alignment * alignment


def parse_awb_entries(path: Path) -> list[AwbEntry]:
    with path.open("rb") as stream:
        header = stream.read(0x20)
        if len(header) < 0x10 or header[:4] != b"AFS2":
            raise AudioError(t("Not an AFS2/AWB archive."))
        offset_size = header[5]
        id_size = header[6]
        count = int.from_bytes(header[8:12], "little")
        alignment = int.from_bytes(header[12:14], "little") or 1
        if count > 1_000_000:
            raise AudioError(t("Unreasonable AFS2 entry count."))
        table_size = 0x10 + count * id_size + (count + 1) * offset_size
        stream.seek(0)
        table = stream.read(table_size)
        if len(table) < table_size:
            raise AudioError(t("Truncated AFS2 table."))

    cursor = 0x10
    ids = [_read_le_int(table, cursor + index * id_size, id_size) for index in range(count)]
    cursor += count * id_size
    offsets = [
        _read_le_int(table, cursor + index * offset_size, offset_size)
        for index in range(count + 1)
    ]
    file_size = path.stat().st_size
    entries: list[AwbEntry] = []
    for index in range(count):
        start = _align(offsets[index], alignment)
        end = offsets[index + 1]
        if index == count - 1:
            end = min(end, file_size)
        if start < 0 or end < start or end > file_size:
            raise AudioError(t("Invalid AFS2 offset for entry {0}.", index))
        entries.append(AwbEntry(index, ids[index], start, end - start))
    return entries


def _read_asset_prefix(path: Path, offset: int, size: int = 0x40) -> bytes:
    with path.open("rb") as stream:
        stream.seek(offset)
        return stream.read(size)


def parse_audio_metadata(prefix: bytes) -> tuple[str, int | None, int | None, int | None, float | None, str]:
    if len(prefix) >= 0x14 and prefix[:2] in (b"\x80\x00", b"\x80\x01"):
        channels = prefix[7]
        rate = _u32be(prefix, 8)
        samples = _u32be(prefix, 12)
        duration = samples / rate if rate else None
        return "ADX", rate, channels, samples, duration, ".adx"
    if prefix.startswith((b"HCA\x00", b"EHCA")):
        return "HCA", None, None, None, None, ".hca"
    if prefix.startswith(b"RIFF"):
        return "WAV", None, None, None, None, ".wav"
    if prefix.startswith(b"OggS"):
        return "OGG", None, None, None, None, ".ogg"
    if prefix.startswith(b"CWAV"):
        return "BCWAV", None, None, None, None, ".bcwav"
    if prefix.startswith((b"CSTM", b"FSTM")):
        return "BCSTM", None, None, None, None, ".bcstm"
    return "Binary", None, None, None, None, ".bin"


def _category_for_sheet(stem: str) -> str:
    upper = stem.upper()
    if "VOICE" in upper:
        return "Voices"
    if "SONG" in upper or "BGM" in upper:
        return "Music"
    if "SE" in upper:
        return "Sound effects"
    return "CRI audio"


def _scan_awb(
    romfs_root: Path,
    awb_path: Path,
    callback: Callable[[str], None] | None,
) -> tuple[list[AudioAsset], list[str]]:
    warnings: list[str] = []
    if callback:
        callback(t("Scanning {0}…", awb_path.name))
    entries = parse_awb_entries(awb_path)
    acb_path = awb_path.with_suffix(".acb")
    cue_map: dict[int, list[tuple[int, str]]] = {}
    if acb_path.is_file():
        cue_map, cue_warnings = parse_acb_cue_map(acb_path)
        warnings.extend(cue_warnings)
    else:
        warnings.append(t("{0}: matching ACB was not found; numeric IDs will be used.", awb_path.name))

    relative = awb_path.relative_to(romfs_root).as_posix()
    sheet = awb_path.stem
    category = _category_for_sheet(sheet)
    assets: list[AudioAsset] = []
    for entry in entries:
        prefix = _read_asset_prefix(awb_path, entry.offset)
        codec, rate, channels, samples, duration, suffix = parse_audio_metadata(prefix)
        linked_cues = cue_map.get(entry.file_id, [])
        primary_id: int | None = linked_cues[0][0] if linked_cues else None
        primary_name = linked_cues[0][1] if linked_cues else f"{sheet}_{entry.file_id:05d}"
        aliases = tuple(name for _, name in linked_cues[1:])
        assets.append(
            AudioAsset(
                kind="awb",
                source_path=awb_path,
                relative_source_path=relative,
                category=category,
                cue_sheet=sheet,
                cue_name=primary_name,
                aliases=aliases,
                cue_id=primary_id,
                file_id=entry.file_id,
                entry_index=entry.index,
                offset=entry.offset,
                size=entry.size,
                codec=codec,
                sample_rate=rate,
                channels=channels,
                total_samples=samples,
                duration_seconds=duration,
                original_suffix=suffix,
            )
        )
    return assets, warnings


def _scan_embedded_nintendo_audio(
    romfs_root: Path,
    container_path: Path,
) -> tuple[list[AudioAsset], list[str]]:
    """Best-effort extraction inventory for CWAV/CSTM streams embedded in BCSAR."""

    warnings: list[str] = []
    try:
        data = container_path.read_bytes()
    except OSError as exc:
        return [], [f"{container_path.name}: {exc}"]
    matches: list[tuple[int, bytes]] = []
    for magic in (b"CWAV", b"CSTM", b"FSTM"):
        start = 0
        while True:
            offset = data.find(magic, start)
            if offset < 0:
                break
            matches.append((offset, magic))
            start = offset + 4
    matches.sort()

    assets: list[AudioAsset] = []
    seen_ranges: set[tuple[int, int]] = set()
    for index, (offset, magic) in enumerate(matches):
        if offset + 0x10 > len(data):
            continue
        bom = data[offset + 4 : offset + 6]
        endian = "little" if bom == b"\xff\xfe" else "big" if bom == b"\xfe\xff" else None
        if endian is None:
            continue
        size = int.from_bytes(data[offset + 0x0C : offset + 0x10], endian)
        if size < 0x20 or offset + size > len(data):
            continue
        key = (offset, size)
        if key in seen_ranges:
            continue
        seen_ranges.add(key)
        codec = "BCWAV" if magic == b"CWAV" else "BCSTM"
        suffix = ".bcwav" if magic == b"CWAV" else ".bcstm"
        rate: int | None = None
        channels: int | None = None
        samples: int | None = None
        duration: float | None = None
        if magic == b"CWAV":
            try:
                bcwav = parse_bcwav(data[offset:offset + size])
                codec = f"BCWAV / {bcwav.codec_name}"
                rate = bcwav.sample_rate
                channels = bcwav.channels
                samples = bcwav.total_samples
                duration = bcwav.duration_seconds
            except AudioError as exc:
                warnings.append(
                    t("{0} embedded CWAV {1}: metadata parse failed ({2})", container_path.name, index, exc)
                )
        assets.append(
            AudioAsset(
                kind="slice",
                source_path=container_path,
                relative_source_path=container_path.relative_to(romfs_root).as_posix(),
                category="Nintendo audio",
                cue_sheet=container_path.stem,
                cue_name=f"{container_path.stem}_{index:04d}",
                aliases=(),
                cue_id=None,
                file_id=index,
                entry_index=index,
                offset=offset,
                size=size,
                codec=codec,
                sample_rate=rate,
                channels=channels,
                total_samples=samples,
                duration_seconds=duration,
                original_suffix=suffix,
            )
        )
    if not assets:
        warnings.append(
            t("{0}: no directly embedded CWAV/CSTM streams were found; the container remains listed only in the scan report.", container_path.name)
        )
    return assets, warnings


def scan_audio(
    romfs_root: Path,
    callback: Callable[[str], None] | None = None,
) -> tuple[list[AudioAsset], list[str]]:
    sound_root = romfs_root / "sound"
    if not sound_root.exists():
        # Be tolerant of capitalization differences.
        sound_root = next((path for path in romfs_root.iterdir() if path.name.lower() == "sound"), sound_root)
    if not sound_root.exists():
        return [], ["RomFS/sound was not found."]

    assets: list[AudioAsset] = []
    warnings: list[str] = []

    for awb_path in sorted(sound_root.rglob("*.awb")):
        try:
            found, found_warnings = _scan_awb(romfs_root, awb_path, callback)
            assets.extend(found)
            warnings.extend(found_warnings)
        except (OSError, AudioError) as exc:
            warnings.append(f"{awb_path.relative_to(romfs_root)}: {exc}")

    direct_extensions = {".adx", ".hca", ".wav", ".ogg", ".mp3", ".flac", ".aac", ".bcwav", ".bcstm"}
    for path in sorted(sound_root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in direct_extensions:
            continue
        prefix = _read_asset_prefix(path, 0)
        codec, rate, channels, samples, duration, suffix = parse_audio_metadata(prefix)
        if codec == "BCWAV":
            try:
                bcwav = parse_bcwav(path.read_bytes())
                codec = f"BCWAV / {bcwav.codec_name}"
                rate = bcwav.sample_rate
                channels = bcwav.channels
                samples = bcwav.total_samples
                duration = bcwav.duration_seconds
            except AudioError as exc:
                warnings.append(t("{0}: BCWAV metadata parse failed ({1})", path.relative_to(romfs_root), exc))
        assets.append(
            AudioAsset(
                kind="file",
                source_path=path,
                relative_source_path=path.relative_to(romfs_root).as_posix(),
                category="Loose audio",
                cue_sheet=path.parent.name,
                cue_name=path.stem,
                aliases=(),
                cue_id=None,
                file_id=None,
                entry_index=None,
                offset=0,
                size=path.stat().st_size,
                codec=codec if codec != "Binary" else path.suffix[1:].upper(),
                sample_rate=rate,
                channels=channels,
                total_samples=samples,
                duration_seconds=duration,
                original_suffix=suffix if codec != "Binary" else path.suffix.lower(),
            )
        )

    for usm_path in sorted(sound_root.rglob("*.usm")):
        assets.append(
            AudioAsset(
                kind="usm",
                source_path=usm_path,
                relative_source_path=usm_path.relative_to(romfs_root).as_posix(),
                category="Video audio",
                cue_sheet=usm_path.stem,
                cue_name=f"{usm_path.stem}_audio",
                aliases=(),
                cue_id=None,
                file_id=None,
                entry_index=None,
                offset=0,
                size=usm_path.stat().st_size,
                codec="USM audio track",
                original_suffix=".wav",
            )
        )

    for bcsar_path in sorted(sound_root.rglob("*.bcsar")):
        if callback:
            callback(t("Inspecting {0}…", bcsar_path.name))
        found, found_warnings = _scan_embedded_nintendo_audio(romfs_root, bcsar_path)
        assets.extend(found)
        warnings.extend(found_warnings)

    assets.sort(key=lambda item: (item.category.lower(), item.cue_sheet.lower(), item.file_id or -1, item.cue_name.lower()))
    return assets, warnings


# ---------------------------------------------------------------------------
# Extraction / conversion


def read_audio_bytes(asset: AudioAsset) -> bytes:
    if asset.kind in {"awb", "slice"}:
        with asset.source_path.open("rb") as stream:
            stream.seek(asset.offset)
            data = stream.read(asset.size)
        if len(data) != asset.size:
            raise AudioError(t("The source archive ended before the selected audio entry."))
        return data
    if asset.kind == "file":
        return asset.source_path.read_bytes()
    raise AudioError(t("This audio track must be demultiplexed with FFmpeg."))


def _run_ffmpeg(command: list[str], description: str) -> None:
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode != 0:
        raise AudioError(t("FFmpeg could not {0}.\n{1}", description, completed.stdout[-2500:]))


def _temporary_original(asset: AudioAsset, cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    destination = cache_dir / f"{asset.safe_stem}{asset.original_suffix}"
    source_mtime = asset.source_path.stat().st_mtime
    if destination.exists() and destination.stat().st_mtime >= source_mtime:
        return destination
    if asset.kind == "usm":
        ffmpeg = find_ffmpeg()
        if ffmpeg is None:
            raise AudioError(t("FFmpeg was not found. Install imageio-ffmpeg or place ffmpeg.exe in PATH."))
        _run_ffmpeg(
            [str(ffmpeg), "-y", "-i", str(asset.source_path), "-vn", "-c:a", "copy", str(destination)],
            "demultiplex the USM audio",
        )
    else:
        destination.write_bytes(read_audio_bytes(asset))
    return destination


def create_audio_preview(asset: AudioAsset, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and destination.stat().st_mtime >= asset.source_path.stat().st_mtime:
        return destination

    if asset.original_suffix.lower() == ".bcwav" or asset.codec.upper().startswith("BCWAV"):
        decode_bcwav_to_wav(read_audio_bytes(asset), destination)
        return destination

    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        raise AudioError(t("FFmpeg was not found. Install imageio-ffmpeg or place ffmpeg.exe in PATH."))
    source = asset.source_path if asset.kind == "usm" else _temporary_original(
        asset, destination.parent / "original"
    )
    _run_ffmpeg(
        [
            str(ffmpeg),
            "-y",
            "-i",
            str(source),
            "-vn",
            "-c:a",
            "pcm_s16le",
            str(destination),
        ],
        "create the WAV preview",
    )
    if not destination.exists():
        raise AudioError(t("FFmpeg did not create the WAV preview."))
    return destination


def export_audio_original(asset: AudioAsset, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if asset.kind == "usm":
        # FFmpeg can decode the CRI USM audio track reliably, while a raw stream copy
        # is not a standalone ADX file on every USM revision. Export a WAV instead.
        return export_audio_wav(asset, destination)
    if asset.kind == "file" and asset.offset == 0 and asset.size == asset.source_path.stat().st_size:
        shutil.copy2(asset.source_path, destination)
    else:
        destination.write_bytes(read_audio_bytes(asset))
    return destination


def export_audio_wav(asset: AudioAsset, destination: Path, cache_dir: Path | None = None) -> Path:
    """Convert *asset* to WAV.

    Raw intermediate copies go to *cache_dir* (normally ``3DS_WORK/cache``),
    never into the user's export folder. Without a cache folder a temporary
    directory is used and removed afterwards.
    """

    destination.parent.mkdir(parents=True, exist_ok=True)
    if asset.original_suffix.lower() == ".bcwav" or asset.codec.upper().startswith("BCWAV"):
        decode_bcwav_to_wav(read_audio_bytes(asset), destination)
        return destination

    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        raise AudioError(t("FFmpeg was not found. Install imageio-ffmpeg or place ffmpeg.exe in PATH."))
    if asset.kind == "usm":
        _convert_to_wav(ffmpeg, asset.source_path, destination)
        return destination
    if cache_dir is not None:
        source = _temporary_original(asset, Path(cache_dir) / asset.cue_sheet)
        _convert_to_wav(ffmpeg, source, destination)
        return destination
    with tempfile.TemporaryDirectory(prefix="island_audio_") as temporary:
        source = _temporary_original(asset, Path(temporary))
        _convert_to_wav(ffmpeg, source, destination)
    return destination


def _convert_to_wav(ffmpeg: Path, source: Path, destination: Path) -> None:
    _run_ffmpeg(
        [
            str(ffmpeg),
            "-y",
            "-i",
            str(source),
            "-vn",
            "-c:a",
            "pcm_s16le",
            str(destination),
        ],
        "convert the selected audio to WAV",
    )
