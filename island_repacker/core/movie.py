"""Edit-and-reinsert workflow for the game's USM movies (e.g. ``ID_OP.usm``).

1. ``export_usm_for_editing`` demuxes the USM (MPEG-1 + ADX) and writes an
   editing-friendly MP4 (H.264 + AAC, or MPEG-4 Part 2 when libx264 is missing).
2. The user edits it (lyrics, credits…) in any editor.
3. ``import_video_to_usm`` re-encodes the picture to the original Sofdec
   profile (MPEG-1, same size, 30 fps, closed IPBB GOPs with the original
   keyframe positions, same VBV buffer, 11-bit Sofdec intra DC via
   ``mpeg1dc`` and CRI user data) and rebuilds the USM with
   ``usm.build_usm``. By default the original ADX audio is reused byte for
   byte and the frame count is kept, so sync is untouched.
"""

from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass, field
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Callable

from . import mpeg1dc, usm

LogCallback = Callable[[str], None]

DEFAULT_BITRATE_KBPS = 1100
VBV_BUFFER_BITS = 24 * 16 * 1024  # vbv_buffer_size 24, as in ID_OP.usm


class MovieError(RuntimeError):
    pass


def _ffmpeg_path() -> Path:
    from .media import find_ffmpeg

    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        raise MovieError(t("FFmpeg was not found. Install imageio-ffmpeg or place ffmpeg.exe in PATH."))
    return ffmpeg


def _run(command: list[str], what: str) -> str:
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
        raise MovieError(t("FFmpeg could not {0}.\n{1}", what, completed.stdout[-2500:]))
    return completed.stdout


def _has_encoder(ffmpeg: Path, name: str) -> bool:
    output = _run([str(ffmpeg), "-hide_banner", "-encoders"], "list its encoders")
    return re.search(rf"^\s*\S+\s+{re.escape(name)}\s", output, re.MULTILINE) is not None


def _adx_file(payloads: list[bytes]) -> bytes:
    """Standalone ADX file from USM audio payloads (header + data + end frame)."""

    return b"".join(payloads)


def demux_usm(source: Path, work_dir: Path) -> tuple[usm.UsmTemplate, Path, Path | None]:
    template = usm.load_template(Path(source).read_bytes())
    work_dir.mkdir(parents=True, exist_ok=True)
    video = work_dir / "video.m1v"
    video.write_bytes(template.video_stream)
    audio = None
    if template.audio_payloads:
        audio = work_dir / "audio.adx"
        audio.write_bytes(_adx_file(template.audio_payloads))
    return template, video, audio


def export_usm_for_editing(
    source: Path,
    destination: Path,
    callback: LogCallback | None = None,
) -> Path:
    """Write an MP4 of a USM movie that any video editor can open."""

    ffmpeg = _ffmpeg_path()
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="island_usm_") as temporary:
        template, video, audio = demux_usm(Path(source), Path(temporary))
        info = usm.describe(template)
        if callback:
            callback(
                t("{0}: {1}x{2}, {3} frames at {4:g} fps, {5} + {6}", Path(source).name, info['width'], info['height'], info['frames'], info['fps'], info['video_codec'], info.get('audio_codec', 'no audio'))
            )
        command = [str(ffmpeg), "-y", "-r", f"{info['fps']:g}", "-i", str(video)]
        if audio is not None:
            command += ["-i", str(audio)]
        if _has_encoder(ffmpeg, "libx264"):
            command += ["-c:v", "libx264", "-crf", "12", "-preset", "medium", "-pix_fmt", "yuv420p"]
        else:
            command += ["-c:v", "mpeg4", "-q:v", "1"]
        if audio is not None:
            command += ["-c:a", "aac", "-b:a", "320k"]
        partial = destination.with_name(destination.stem + ".part" + destination.suffix)
        command += ["-r", f"{info['fps']:g}", "-movflags", "+faststart", str(partial)]
        if callback:
            callback(t("Encoding the editing copy…"))
        _run(command, "export the movie for editing")
        partial.replace(destination)
    return destination


@dataclass
class UsmImportResult:
    destination: Path
    frames: int
    original_frames: int
    audio: str
    size: int
    original_size: int
    warnings: list[str] = field(default_factory=list)


def _count_frames(ffmpeg: Path, path: Path) -> int:
    output = _run([str(ffmpeg), "-hide_banner", "-i", str(path), "-map", "0:v:0", "-f", "null", "-"], "count frames")
    matches = re.findall(r"frame=\s*(\d+)", output)
    return int(matches[-1]) if matches else 0


def _encode_mpeg1(
    ffmpeg: Path,
    edited: Path,
    output: Path,
    template: usm.UsmTemplate,
    frame_count: int | None,
    bitrate_kbps: int,
) -> None:
    video = template.video_header.rows[0]
    width, height = video["width"], video["height"]
    fps = video["framerate_n"] / video["framerate_d"]
    filters = [
        f"scale={width}:{height}:flags=lanczos",
        "setsar=1",
        f"fps={fps:g}",
        "format=yuv420p",
    ]
    if frame_count is not None:
        # Pad a short edit with its last frame; -frames:v trims a long one.
        filters.append("tpad=stop_mode=clone:stop=-1")
    command = [str(ffmpeg), "-y", "-i", str(edited), "-an", "-vf", ",".join(filters)]
    if frame_count is not None:
        command += ["-frames:v", str(frame_count)]
    command += [
        "-c:v", "mpeg1video",
        # Same keyframe placement as the original when the frame count is kept
        # (forced below); otherwise the original 13-frame GOP length.
        "-g", "13" if frame_count is None else "100000",
        "-bf", "2",
        "-flags", "+cgop",
        # Closed GOPs cannot use scene-change detection in FFmpeg; the
        # original keyframes are forced instead (scene cuts stay I-frames).
        "-sc_threshold", "1000000000",
        "-b:v", f"{bitrate_kbps}k",
        "-maxrate", f"{bitrate_kbps * 2}k",
        "-bufsize", str(VBV_BUFFER_BITS),
        # One slice per macroblock row, like the original (15 slices at 240 px).
        "-slices", str(max(1, (height + 15) // 16)),
        "-mbd", "rd",
        "-trellis", "2",
        "-cmp", "2",
        "-subcmp", "2",
    ]
    if frame_count is not None:
        keyframes = [
            index for index, frame in enumerate(template.video_frames) if frame.startswith(usm.SEQUENCE_HEADER)
        ]
        # Half a frame early so rounding can never push the keyframe one frame late.
        times = ",".join(f"{(index - 0.5) / fps:.6f}" for index in keyframes if index)
        if times:
            command += ["-force_key_frames", times]
    # The original's custom intra matrix (values 2–8) is NOT reused: with it
    # FFmpeg's quantiser overflows and flat areas break apart. The standard
    # MPEG-1 matrix gives ~45 dB PSNR against the edit at the same bitrate.
    command += ["-f", "mpeg1video", str(output)]
    _run(command, "encode the MPEG-1 video")


def _encode_adx(ffmpeg: Path, edited: Path, work_dir: Path, template: usm.UsmTemplate) -> list[bytes]:
    audio_row = template.audio_header.rows[0] if template.audio_header else None
    if audio_row is None or audio_row["audio_codec"] != 2:
        raise MovieError(t("The original movie has no ADX audio to replace."))
    rate, channels = audio_row["sampling_rate"], audio_row["num_channels"]
    wav = work_dir / "audio.wav"
    _run(
        [str(ffmpeg), "-y", "-i", str(edited), "-vn", "-ac", str(channels), "-ar", str(rate),
         "-c:a", "pcm_s16le", str(wav)],
        "extract the edited audio",
    )
    adx_path = work_dir / "audio_new.adx"
    _run([str(ffmpeg), "-y", "-i", str(wav), "-c:a", "adpcm_adx", "-f", "adx", str(adx_path)], "encode ADX audio")
    encoded = adx_path.read_bytes()
    body = encoded[usm.adx_header_size(encoded) :]
    frame_bytes = usm.ADX_FRAME_BYTES_PER_CHANNEL * channels
    # Drop FFmpeg's own end-of-stream frame; the original one is appended.
    while len(body) >= frame_bytes and body[-frame_bytes : -frame_bytes + 2] == b"\x80\x01":
        body = body[:-frame_bytes]
    body = body[: len(body) // frame_bytes * frame_bytes]

    samples = (wav.stat().st_size - 44) // (2 * channels)
    header = bytearray(template.audio_payloads[0])
    header[0x0C:0x10] = samples.to_bytes(4, "big")
    if header[0x12] >= 4:
        # ADX v4 stores the initial predictor history per channel; FFmpeg
        # starts from silence, so clear it.
        history_end = min(0x18 + 4 * channels, len(header))
        header[0x18:history_end] = bytes(history_end - 0x18)
    end_frame = template.audio_payloads[-1] if template.audio_payloads[-1][:2] == b"\x80\x01" else b""
    return usm.partition_adx(bytes(header), body, end_frame, channels, rate)


def import_video_to_usm(
    source_usm: Path,
    edited_video: Path,
    destination: Path,
    keep_original_audio: bool = True,
    bitrate_kbps: int = DEFAULT_BITRATE_KBPS,
    callback: LogCallback | None = None,
) -> UsmImportResult:
    """Re-encode *edited_video* and rebuild *source_usm* into *destination*.

    With ``keep_original_audio`` the original ADX is reused byte for byte and
    the video is trimmed/padded to the original frame count to stay in sync.
    """

    ffmpeg = _ffmpeg_path()
    source_usm, edited_video, destination = Path(source_usm), Path(edited_video), Path(destination)
    original_bytes = source_usm.read_bytes()
    template = usm.load_template(original_bytes)
    original_frames = len(template.video_frames)
    result_warnings: list[str] = []

    with tempfile.TemporaryDirectory(prefix="island_usm_") as temporary:
        work = Path(temporary)
        edited_frames = _count_frames(ffmpeg, edited_video)
        fps = template.video_header.rows[0]["framerate_n"] / template.video_header.rows[0]["framerate_d"]
        if keep_original_audio and edited_frames and abs(edited_frames - original_frames) > 1:
            result_warnings.append(
                f"The edited video has {edited_frames} frames (original {original_frames}); it was "
                f"{'trimmed' if edited_frames > original_frames else 'padded with its last frame'} "
                "to keep the original audio in sync. Check that it was exported at "
                f"{fps:g} fps from the editing copy."
            )

        if callback:
            callback(t("Encoding MPEG-1 video at ~{0} kbps…", bitrate_kbps))
        m1v = work / "video.m1v"
        _encode_mpeg1(
            ffmpeg,
            edited_video,
            m1v,
            template,
            original_frames if keep_original_audio else None,
            bitrate_kbps,
        )
        stream = m1v.read_bytes()
        dc_precision = template.video_header.rows[0].get("mpeg_dcprec", 8)
        if dc_precision > 8:
            # Sofdec codes intra DC with more than 8 bits; FFmpeg only writes 8.
            # Scale the DC differentials losslessly to the original precision.
            if callback:
                callback(t("Converting intra DC precision to {0} bits (Sofdec)…", dc_precision))
            stream = mpeg1dc.convert_dc_precision(stream, dc_precision - 8, callback)
        stream = usm.adapt_mpeg1_stream(stream, usm.gop_user_data(template.video_stream))
        if template.video_stream.endswith(usm.SEQUENCE_END) and not stream.endswith(usm.SEQUENCE_END):
            stream += usm.SEQUENCE_END  # FFmpeg's raw encoder does not write it
        frames = usm.split_mpeg1_frames(stream)
        if not frames[0].startswith(usm.SEQUENCE_HEADER):
            raise MovieError(t("The encoded video does not start with a sequence header."))

        audio_payloads = None
        audio_note = "original ADX kept"
        if not keep_original_audio:
            if callback:
                callback(t("Encoding ADX audio from the edited video…"))
            audio_payloads = _encode_adx(ffmpeg, edited_video, work, template)
            audio_note = "re-encoded from the edited video"

        if callback:
            callback(t("Building the USM…"))
        data = usm.build_usm(template, frames, audio_payloads)

    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".tmp")
    partial.write_bytes(data)
    partial.replace(destination)

    largest = max(len(frame) for frame in frames)
    original_largest = max(len(frame) for frame in template.video_frames)
    if largest > original_largest * 1.5:
        result_warnings.append(
            f"The largest encoded frame is {largest:,} bytes (original {original_largest:,}). "
            "If the movie stutters on hardware, import again with a lower bitrate."
        )
    return UsmImportResult(
        destination=destination,
        frames=len(frames),
        original_frames=original_frames,
        audio=audio_note,
        size=len(data),
        original_size=len(original_bytes),
        warnings=result_warnings,
    )
