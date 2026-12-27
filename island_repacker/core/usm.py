"""CRI USM (Sofdec) reader/writer for Island Days' MPEG-1 + ADX movies.

The game's opening (``ID_OP.usm``) is classic Sofdec: MPEG-1 video
(``mpeg_codec`` 1, 400x240, 30 fps, closed GOPs ``IPBB…`` of 13 frames, one
picture per ``@SFV`` chunk) and 48 kHz stereo ADX audio. Every GOP carries a
CRI user-data block (``TMPGEXS``/``IDCPREC``); ``IDCPREC 8`` tells Sofdec that
the intra DC precision is the standard 8 bits, so it is copied into re-encoded
video.

``build_usm`` rebuilds a movie from the original file used as a template. It
regenerates the stream chunks, ``CRIUSF_DIR_STREAM``, ``VIDEO_HDRINFO``,
``AUDIO_HDRINFO`` and ``VIDEO_SEEKINFO``. Rebuilding the original from its own
streams reproduces it byte for byte (see tests).
"""

from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass, field, replace
import struct
from typing import Any

CHUNK_HEADER_SIZE = 0x18
PAYLOAD_STREAM = 0
PAYLOAD_HEADER = 1
PAYLOAD_SECTION_END = 2
PAYLOAD_SEEK = 3

VIDEO = b"@SFV"
AUDIO = b"@SFA"
CRID = b"CRID"

ADX_FRAME_BYTES_PER_CHANNEL = 18
ADX_SAMPLES_PER_FRAME = 32

SEQUENCE_HEADER = b"\x00\x00\x01\xb3"
USER_DATA = b"\x00\x00\x01\xb2"
GOP_HEADER = b"\x00\x00\x01\xb8"
PICTURE_START = b"\x00\x00\x01\x00"
SEQUENCE_END = b"\x00\x00\x01\xb7"


class UsmError(ValueError):
    pass


# ----------------------------------------------------------------- @UTF


_FIXED = {0: ">B", 1: ">b", 2: ">H", 3: ">h", 4: ">I", 5: ">i", 6: ">Q", 7: ">q", 8: ">f"}
STORAGE_ZERO = 1
STORAGE_CONSTANT = 3
STORAGE_PER_ROW = 5
TYPE_STRING = 0xA
TYPE_DATA = 0xB


@dataclass
class UtfColumn:
    name: str
    storage: int
    type: int
    constant: Any = None


@dataclass
class UtfTable:
    name: str
    columns: list[UtfColumn]
    rows: list[dict[str, Any]]
    flags: int = 0

    def set(self, row: int, column: str, value: Any) -> None:
        if not any(item.name == column and item.storage == STORAGE_PER_ROW for item in self.columns):
            raise UsmError(t("{0}.{1} is not a per-row column.", self.name, column))
        self.rows[row][column] = value


def _value_size(value_type: int) -> int:
    if value_type in _FIXED:
        return struct.calcsize(_FIXED[value_type])
    if value_type == TYPE_STRING:
        return 4
    if value_type == TYPE_DATA:
        return 8
    raise UsmError(t("Unsupported @UTF value type {0:#x}.", value_type))


def read_utf(payload: bytes) -> UtfTable:
    if payload[:4] != b"@UTF":
        raise UsmError(t("Missing @UTF table."))
    size = struct.unpack_from(">I", payload, 4)[0]
    table = payload[8 : 8 + size]
    flags, rows_offset, strings_offset, data_offset, name_offset, column_count, row_length, row_count = (
        struct.unpack_from(">HHIIIHHI", table, 0)
    )

    def string_at(offset: int) -> str:
        start = strings_offset + offset
        return table[start : table.index(b"\x00", start)].decode("ascii")

    def value_at(value_type: int, position: int) -> Any:
        if value_type in _FIXED:
            return struct.unpack_from(_FIXED[value_type], table, position)[0]
        if value_type == TYPE_STRING:
            return string_at(struct.unpack_from(">I", table, position)[0])
        offset, length = struct.unpack_from(">II", table, position)
        return bytes(table[data_offset + offset : data_offset + offset + length])

    columns: list[UtfColumn] = []
    position = 24
    for _ in range(column_count):
        column_flags = table[position]
        name = string_at(struct.unpack_from(">I", table, position + 1)[0])
        position += 5
        storage, value_type = column_flags >> 4, column_flags & 0x0F
        constant = None
        if storage == STORAGE_CONSTANT:
            constant = value_at(value_type, position)
            position += _value_size(value_type)
        columns.append(UtfColumn(name, storage, value_type, constant))

    rows: list[dict[str, Any]] = []
    for row_index in range(row_count):
        position = rows_offset + row_index * row_length
        row: dict[str, Any] = {}
        for column in columns:
            if column.storage == STORAGE_PER_ROW:
                row[column.name] = value_at(column.type, position)
                position += _value_size(column.type)
            elif column.storage == STORAGE_CONSTANT:
                row[column.name] = column.constant
            else:
                row[column.name] = None
        rows.append(row)
    return UtfTable(string_at(name_offset), columns, rows, flags)


def write_utf(table: UtfTable) -> bytes:
    strings = bytearray(b"<NULL>\x00")
    string_offsets: dict[str, int] = {"<NULL>": 0}
    blobs = bytearray()

    def add_string(value: str) -> int:
        if value not in string_offsets:
            string_offsets[value] = len(strings)
            strings.extend(value.encode("ascii") + b"\x00")
        return string_offsets[value]

    def encode(value_type: int, value: Any) -> bytes:
        if value_type in _FIXED:
            return struct.pack(_FIXED[value_type], value)
        if value_type == TYPE_STRING:
            return struct.pack(">I", add_string(value))
        offset = len(blobs)
        blobs.extend(value)
        return struct.pack(">II", offset, len(value))

    name_offset = add_string(table.name)
    column_bytes = bytearray()
    for column in table.columns:
        column_bytes.append((column.storage << 4) | column.type)
        column_bytes.extend(struct.pack(">I", add_string(column.name)))
        if column.storage == STORAGE_CONSTANT:
            column_bytes.extend(encode(column.type, column.constant))

    row_length = sum(_value_size(c.type) for c in table.columns if c.storage == STORAGE_PER_ROW)
    row_bytes = bytearray()
    for row in table.rows:
        for column in table.columns:
            if column.storage == STORAGE_PER_ROW:
                row_bytes.extend(encode(column.type, row[column.name]))

    rows_offset = 24 + len(column_bytes)
    strings_offset = rows_offset + len(row_bytes)
    body_length = strings_offset + len(strings)
    padded = (body_length + 7) & ~7
    data_offset = padded
    total = data_offset + len(blobs)
    if blobs:
        total = (total + 7) & ~7

    header = struct.pack(
        ">HHIIIHHI",
        table.flags,
        rows_offset,
        strings_offset,
        data_offset,
        name_offset,
        len(table.columns),
        row_length,
        len(table.rows),
    )
    body = header + column_bytes + row_bytes + strings
    body += b"\x00" * (data_offset - len(body)) + blobs
    body += b"\x00" * (total - len(body))
    return b"@UTF" + struct.pack(">I", len(body)) + bytes(body)


# --------------------------------------------------------------- chunks


@dataclass
class UsmChunk:
    signature: bytes
    payload_type: int
    payload: bytes
    frame_time: int = 0
    frame_rate: int = 30
    channel: int = 0
    padding: int | None = None  # None = computed on write
    r08: int = 0
    r0d: int = 0
    r0e: int = 0
    r18: int = 0
    r1c: int = 0

    def to_bytes(self, padding: int | None = None) -> bytes:
        pad = self.padding if padding is None else padding
        if pad is None:
            pad = (-(len(self.payload) + 8 + CHUNK_HEADER_SIZE)) % 32
        size = CHUNK_HEADER_SIZE + len(self.payload) + pad
        header = struct.pack(
            ">4sIBBHBBBBIIII",
            self.signature,
            size,
            self.r08,
            CHUNK_HEADER_SIZE,
            pad,
            self.channel,
            self.r0d,
            self.r0e,
            self.payload_type,
            self.frame_time,
            self.frame_rate,
            self.r18,
            self.r1c,
        )
        return header + self.payload + b"\x00" * pad


def parse_usm(data: bytes) -> list[UsmChunk]:
    chunks: list[UsmChunk] = []
    position = 0
    while position + 8 <= len(data):
        (signature, size, r08, payload_offset, padding, channel, r0d, r0e, payload_type,
         frame_time, frame_rate, r18, r1c) = struct.unpack_from(">4sIBBHBBBBIIII", data, position)
        end = position + 8 + size
        if end > len(data) or payload_offset < CHUNK_HEADER_SIZE:
            raise UsmError(t("Corrupt USM chunk at offset {0:#x}.", position))
        payload = data[position + 8 + payload_offset : end - padding]
        chunks.append(
            UsmChunk(signature, payload_type, payload, frame_time, frame_rate, channel, padding,
                     r08, r0d, r0e, r18, r1c)
        )
        position = end
    if position != len(data):
        raise UsmError(t("Trailing data after the last USM chunk."))
    return chunks


# --------------------------------------------------------------- MPEG-1


def split_mpeg1_frames(stream: bytes) -> list[bytes]:
    """Split an MPEG-1 elementary stream into one payload per picture.

    A picture that starts a GOP includes the preceding sequence header,
    user data and GOP header; the sequence end code stays on the last picture.
    """

    starts: list[int] = []
    position = 0
    pending: int | None = None
    while True:
        position = stream.find(b"\x00\x00\x01", position)
        if position < 0 or position + 3 >= len(stream):
            break
        code = stream[position + 3]
        if code == 0xB3 and pending is None:
            pending = position
        elif code == 0x00:
            starts.append(pending if pending is not None else position)
            pending = None
        position += 3
    if not starts:
        raise UsmError(t("No MPEG-1 pictures were found in the video stream."))
    if starts[0] != 0:
        starts[0] = 0
    return [stream[start:end] for start, end in zip(starts, starts[1:] + [len(stream)])]


def gop_user_data(stream: bytes) -> bytes:
    """Return the first GOP's user-data block (``00 00 01 B2`` … before the GOP header)."""

    start = stream.find(USER_DATA)
    if start < 0:
        return b""
    end = stream.find(b"\x00\x00\x01", start + 4)
    return stream[start:end] if end > 0 else b""


def adapt_mpeg1_stream(stream: bytes, user_data: bytes, vbr_bitrate: bool = True) -> bytes:
    """Make an FFmpeg MPEG-1 stream look like the original Sofdec one.

    * The CRI user-data block is inserted after every sequence header.
    * The sequence-header bit rate is set to the VBR marker (0x3FFFF).
    """

    output = bytearray()
    position = 0
    while True:
        start = stream.find(SEQUENCE_HEADER, position)
        if start < 0:
            output.extend(stream[position:])
            break
        output.extend(stream[position:start])
        end = stream.find(b"\x00\x00\x01", start + 4)
        if end < 0:
            end = len(stream)
        header = bytearray(stream[start:end])
        if vbr_bitrate and len(header) >= 12:
            # bit_rate is 18 bits starting at byte 8 (after the 32-bit start code
            # and 32 bits of size/aspect/frame-rate).
            header[8] = 0xFF
            header[9] = 0xFF
            header[10] |= 0xC0
        output.extend(header)
        if user_data and stream[end : end + 4] != USER_DATA:
            output.extend(user_data)
        position = end
    return bytes(output)


def intra_matrix_from_stream(stream: bytes) -> list[int] | None:
    """Custom intra quantiser matrix of the first sequence header (natural order)."""

    start = stream.find(SEQUENCE_HEADER)
    if start < 0:
        return None
    header = stream[start + 4 : start + 4 + 8 + 64 + 1]
    if len(header) < 8 or not (header[7] >> 1) & 1:
        return None
    bits = int.from_bytes(header[7:], "big")
    total_bits = len(header[7:]) * 8
    zigzag_values = []
    for index in range(64):
        shift = total_bits - 7 - 8 * (index + 1)
        zigzag_values.append((bits >> shift) & 0xFF)
    natural = [0] * 64
    for index, position in enumerate(_ZIGZAG):
        natural[position] = zigzag_values[index]
    return natural


_ZIGZAG = [
    0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5,
    12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7, 14, 21, 28,
    35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51,
    58, 59, 52, 45, 38, 31, 39, 46, 53, 60, 61, 54, 47, 55, 62, 63,
]


# ------------------------------------------------------------------ ADX


def adx_header_size(adx: bytes) -> int:
    if len(adx) < 4 or adx[0:2] != b"\x80\x00":
        raise UsmError(t("Not an ADX stream."))
    return struct.unpack_from(">H", adx, 2)[0] + 4


def adx_channels(adx: bytes) -> int:
    return adx[7]


def adx_total_samples(adx: bytes) -> int:
    return struct.unpack_from(">I", adx, 0x0C)[0]


def partition_adx(header: bytes, body: bytes, end_frame: bytes, channels: int, sample_rate: int = 48000) -> list[bytes]:
    """Split ADX frames into chunk payloads exactly like CRI's muxer.

    Data chunk *k* ends at ``round(k * 100 * rate / 2997)`` samples (chunk
    times advance 100 units at a 2997 time base), floored to whole 32-sample
    ADX frames. This reproduces every chunk of ``ID_OP.usm``.
    """

    frame_bytes = ADX_FRAME_BYTES_PER_CHANNEL * channels
    total_frames = len(body) // frame_bytes
    payloads = [header]
    previous = 0
    index = 0
    while previous < total_frames:
        index += 1
        samples = (2 * index * 100 * sample_rate + 2997) // (2 * 2997)
        target = min(total_frames, samples // ADX_SAMPLES_PER_FRAME)
        if target <= previous:
            continue
        payloads.append(body[previous * frame_bytes : target * frame_bytes])
        previous = target
    if end_frame:
        payloads.append(end_frame)
    return payloads


# ---------------------------------------------------------------- build


@dataclass
class UsmTemplate:
    chunks: list[UsmChunk]
    crid: UtfTable
    video_header: UtfTable
    audio_header: UtfTable | None
    seek: UtfTable | None
    video_frames: list[bytes] = field(default_factory=list)
    audio_payloads: list[bytes] = field(default_factory=list)

    @property
    def video_stream(self) -> bytes:
        return b"".join(self.video_frames)


def load_template(data: bytes) -> UsmTemplate:
    chunks = parse_usm(data)
    crid = video_header = audio_header = seek = None
    video_frames: list[bytes] = []
    audio_payloads: list[bytes] = []
    for chunk in chunks:
        if chunk.signature == CRID and chunk.payload_type == PAYLOAD_HEADER:
            crid = read_utf(chunk.payload)
        elif chunk.signature == VIDEO and chunk.payload_type == PAYLOAD_HEADER:
            video_header = read_utf(chunk.payload)
        elif chunk.signature == AUDIO and chunk.payload_type == PAYLOAD_HEADER:
            audio_header = read_utf(chunk.payload)
        elif chunk.signature == VIDEO and chunk.payload_type == PAYLOAD_SEEK:
            seek = read_utf(chunk.payload)
        elif chunk.signature == VIDEO and chunk.payload_type == PAYLOAD_STREAM:
            video_frames.append(chunk.payload)
        elif chunk.signature == AUDIO and chunk.payload_type == PAYLOAD_STREAM:
            audio_payloads.append(chunk.payload)
    if crid is None or video_header is None:
        raise UsmError(t("The USM has no CRID or VIDEO_HDRINFO table."))
    if video_header.rows[0].get("mpeg_codec") != 1:
        raise UsmError(
            t("Only MPEG-1 USM video is supported (mpeg_codec={0}).", video_header.rows[0].get('mpeg_codec'))
        )
    if len({c.channel for c in chunks if c.payload_type == PAYLOAD_STREAM}) > 1:
        raise UsmError(t("USM files with several audio/video channels are not supported."))
    return UsmTemplate(chunks, crid, video_header, audio_header, seek, video_frames, audio_payloads)


def _video_time(index: int) -> int:
    return (index * 999) // 10


def build_usm(template: UsmTemplate, video_frames: list[bytes], audio_payloads: list[bytes] | None = None) -> bytes:
    """Rebuild a USM using *template*'s layout with new stream payloads.

    ``audio_payloads`` = [ADX header, data chunks…, ADX end frame]; ``None``
    keeps the original audio unchanged.
    """

    if not video_frames:
        raise UsmError(t("The new video has no frames."))
    audio = list(template.audio_payloads if audio_payloads is None else audio_payloads)

    stream_template = {
        VIDEO: next(c for c in template.chunks if c.signature == VIDEO and c.payload_type == PAYLOAD_STREAM),
    }
    audio_template = next(
        (c for c in template.chunks if c.signature == AUDIO and c.payload_type == PAYLOAD_STREAM), None
    )

    # Stream chunks, merged by timestamp (video first on ties).
    video_chunks = [
        replace(stream_template[VIDEO], payload=frame, frame_time=_video_time(index), padding=None)
        for index, frame in enumerate(video_frames)
    ]
    audio_chunks: list[UsmChunk] = []
    if audio and audio_template is not None:
        audio_chunks.append(replace(audio_template, payload=audio[0], frame_time=0, padding=None))
        for index, payload in enumerate(audio[1:]):
            audio_chunks.append(replace(audio_template, payload=payload, frame_time=index * 100, padding=None))

    end_markers = {
        chunk.signature: chunk
        for chunk in template.chunks
        if chunk.payload_type == PAYLOAD_SECTION_END and chunk.payload.startswith(b"#CONTENTS END")
    }

    stream: list[UsmChunk] = []
    vi = ai = 0
    while vi < len(video_chunks) or ai < len(audio_chunks):
        take_video = vi < len(video_chunks) and (
            ai >= len(audio_chunks) or video_chunks[vi].frame_time <= audio_chunks[ai].frame_time
        )
        if take_video:
            stream.append(video_chunks[vi])
            vi += 1
            if vi == len(video_chunks) and VIDEO in end_markers:
                stream.append(end_markers[VIDEO])
        else:
            stream.append(audio_chunks[ai])
            ai += 1
            if ai == len(audio_chunks) and AUDIO in end_markers:
                stream.append(end_markers[AUDIO])

    # Header section: everything before the first stream chunk, minus CONTENTS END.
    first_stream = next(i for i, c in enumerate(template.chunks) if c.payload_type == PAYLOAD_STREAM)
    head = template.chunks[:first_stream]

    video_stream_size = sum(len(frame) for frame in video_frames)
    audio_stream_size = sum(len(payload) for payload in audio)
    video_row = template.video_header.rows[0]
    total_frames = len(video_frames)
    duration = total_frames * video_row["framerate_d"] / video_row["framerate_n"]
    max_video_chunk = max(len(chunk.to_bytes()) for chunk in video_chunks)
    max_video_payload = max(len(frame) for frame in video_frames)

    video_header = UtfTable(template.video_header.name, template.video_header.columns,
                            [dict(row) for row in template.video_header.rows], template.video_header.flags)
    video_header.set(0, "total_frames", total_frames)
    video_header.set(0, "ixsize", max_video_chunk)

    audio_header = None
    audio_avbps = 0
    if template.audio_header is not None and audio:
        audio_header = UtfTable(template.audio_header.name, template.audio_header.columns,
                                [dict(row) for row in template.audio_header.rows], template.audio_header.flags)
        samples = adx_total_samples(audio[0])
        audio_header.set(0, "total_samples", samples)
        audio_avbps = int(audio_stream_size * 8 / (samples / audio_header.rows[0]["sampling_rate"]))

    keyframes = [index for index, frame in enumerate(video_frames) if frame.startswith(SEQUENCE_HEADER)]
    seek = None
    if template.seek is not None:
        seek = UtfTable(template.seek.name, template.seek.columns,
                        [{"ofs_byte": 0, "ofs_frmid": index, "num_skip": 0, "resv": 0} for index in keyframes],
                        template.seek.flags)

    def render_head() -> list[bytes]:
        out = []
        for chunk in head:
            if chunk.payload_type == PAYLOAD_HEADER and chunk.signature == CRID:
                payload = write_utf(crid)
                pad = 2048 - CHUNK_HEADER_SIZE - 8 - len(payload) if len(payload) + 32 <= 2048 else None
                out.append(replace(chunk, payload=payload).to_bytes(pad))
            elif chunk.payload_type == PAYLOAD_HEADER and chunk.signature == VIDEO:
                out.append(_render_table_chunk(chunk, write_utf(video_header)))
            elif chunk.payload_type == PAYLOAD_HEADER and chunk.signature == AUDIO and audio_header is not None:
                out.append(_render_table_chunk(chunk, write_utf(audio_header)))
            elif chunk.payload_type == PAYLOAD_SEEK and seek is not None:
                out.append(_render_table_chunk(chunk, write_utf(seek)))
            else:
                out.append(chunk.to_bytes())
        return out

    crid = UtfTable(template.crid.name, template.crid.columns,
                    [dict(row) for row in template.crid.rows], template.crid.flags)
    video_avbps = int(video_stream_size * 8 / duration)
    for row_index, row in enumerate(crid.rows):
        if row_index == 0:
            continue
        if row["stmid"] == int.from_bytes(VIDEO, "big"):
            crid.set(row_index, "filesize", video_stream_size)
            crid.set(row_index, "avbps", video_avbps)
            crid.set(row_index, "minbuf", max_video_payload)
        elif row["stmid"] == int.from_bytes(AUDIO, "big"):
            crid.set(row_index, "filesize", audio_stream_size)
            crid.set(row_index, "avbps", audio_avbps)
    crid.set(0, "avbps", video_avbps + audio_avbps)

    # The seek table and metadata_size depend on final offsets: iterate.
    for _ in range(4):
        head_bytes = render_head()
        meta_chunk = next(
            (b for b, c in zip(head_bytes, head) if c.payload_type == PAYLOAD_SEEK), None
        )
        if meta_chunk is not None:
            video_header.set(0, "metadata_size", len(meta_chunk))
        offset = sum(len(b) for b in head_bytes)
        positions: dict[int, int] = {}
        stream_bytes = []
        frame_index = 0
        for chunk in stream:
            raw = chunk.to_bytes()
            if chunk.signature == VIDEO and chunk.payload_type == PAYLOAD_STREAM:
                positions[frame_index] = offset
                frame_index += 1
            stream_bytes.append(raw)
            offset += len(raw)
        if seek is not None:
            for row in seek.rows:
                row["ofs_byte"] = positions[row["ofs_frmid"]]
        crid.set(0, "filesize", offset)
        new_head = render_head()
        if new_head == head_bytes:
            return b"".join(head_bytes) + b"".join(stream_bytes)
    raise UsmError(t("USM header layout did not converge."))


def _render_table_chunk(chunk: UsmChunk, payload: bytes) -> bytes:
    # Header/metadata chunks always carry padding (32 bytes when already aligned).
    pad = 32 - (len(payload) + 8 + CHUNK_HEADER_SIZE) % 32
    return replace(chunk, payload=payload).to_bytes(pad)


def describe(template: UsmTemplate) -> dict[str, Any]:
    video = template.video_header.rows[0]
    info = {
        "width": video["width"],
        "height": video["height"],
        "frames": video["total_frames"],
        "fps": video["framerate_n"] / video["framerate_d"],
        "video_codec": "MPEG-1" if video["mpeg_codec"] == 1 else f"codec {video['mpeg_codec']}",
    }
    if template.audio_header is not None:
        audio = template.audio_header.rows[0]
        info.update(
            audio_codec={2: "ADX", 4: "HCA"}.get(audio["audio_codec"], str(audio["audio_codec"])),
            sample_rate=audio["sampling_rate"],
            channels=audio["num_channels"],
            samples=audio["total_samples"],
        )
    return info
