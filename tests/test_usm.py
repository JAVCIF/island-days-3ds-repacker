"""USM / Sofdec tests.

Tests marked ``real`` need the game's movie: set ISLAND_DAYS_USM to the path of
an original ID_OP.usm. FFmpeg-based tests are skipped when FFmpeg is missing.
"""

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from island_repacker.core import mpeg1dc, usm

REAL_USM = os.environ.get("ISLAND_DAYS_USM")
FFMPEG = shutil.which("ffmpeg")
real = pytest.mark.skipif(not REAL_USM or not Path(REAL_USM).is_file(), reason="set ISLAND_DAYS_USM")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="FFmpeg not in PATH")

# CRI user data found in every GOP of ID_OP.usm (IDCPREC 3 = 11-bit intra DC).
SOFDEC_USER_DATA = bytes.fromhex(
    "000001b20087718481003d00544d5047455853003030303030303238494443505245430030303030303030"
    "383030303030303033544d5047455845003030303030303030"
)


def test_utf_round_trip():
    table = usm.UtfTable(
        "TEST_TABLE",
        [
            usm.UtfColumn("name", usm.STORAGE_PER_ROW, usm.TYPE_STRING),
            usm.UtfColumn("value", usm.STORAGE_PER_ROW, 4),
            usm.UtfColumn("fixed", usm.STORAGE_CONSTANT, 2, 7),
        ],
        [{"name": "a.avi", "value": 1, "fixed": 7}, {"name": "a.avi", "value": 2, "fixed": 7}],
    )
    payload = usm.write_utf(table)
    again = usm.read_utf(payload)
    assert again.rows == table.rows and usm.write_utf(again) == payload


def test_adx_partition_matches_cri_rule():
    body = bytes(36 * 2000)
    parts = usm.partition_adx(b"H", body, b"E", 2)
    sizes = [len(part) // 36 for part in parts[1:-1]]
    assert sizes[:19] == [50] * 19 and sizes[19] == 51  # extra frame every 20 chunks
    assert sum(sizes) == 2000


def _ffmpeg_m1v(path: Path, frames: int = 60) -> bytes:
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=400x240:r=30", "-frames:v", str(frames),
         "-c:v", "mpeg1video", "-g", "13", "-bf", "2", "-flags", "+cgop", "-sc_threshold", "1000000000",
         "-b:v", "1100k", "-f", "mpeg1video", str(path)],
        check=True,
    )
    return path.read_bytes()


def _framemd5(path: Path) -> list[str]:
    output = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-f", "framemd5", "-"],
                            capture_output=True, text=True, check=True).stdout
    return [line.rsplit(",", 1)[-1].strip() for line in output.splitlines() if not line.startswith("#")]


@needs_ffmpeg
def test_dc_conversion_is_lossless(tmp_path):
    eight = _ffmpeg_m1v(tmp_path / "eight.m1v")
    eleven = usm.adapt_mpeg1_stream(mpeg1dc.convert_dc_precision(eight, 3), SOFDEC_USER_DATA)
    (tmp_path / "eleven.m1v").write_bytes(eleven)
    # FFmpeg decodes TMPGEXS streams with 11-bit DC, like Sofdec.
    assert _framemd5(tmp_path / "eleven.m1v") == _framemd5(tmp_path / "eight.m1v")
    # Every GOP carries the CRI user data and the VBR bit-rate marker.
    assert eleven.count(usm.USER_DATA) == eleven.count(usm.SEQUENCE_HEADER)
    header = eleven[eleven.find(usm.SEQUENCE_HEADER):]
    assert header[8:10] == b"\xff\xff" and header[10] & 0xC0 == 0xC0


@needs_ffmpeg
def test_split_frames_one_picture_each(tmp_path):
    stream = _ffmpeg_m1v(tmp_path / "s.m1v", 30)
    frames = usm.split_mpeg1_frames(stream)
    assert len(frames) == 30 and b"".join(frames) == stream
    assert all(frame.count(usm.PICTURE_START) == 1 for frame in frames)


@real
def test_real_usm_rebuilds_byte_identical():
    data = Path(REAL_USM).read_bytes()
    template = usm.load_template(data)
    for chunk in template.chunks:
        if chunk.payload[:4] == b"@UTF":
            assert usm.write_utf(usm.read_utf(chunk.payload)) == chunk.payload
    assert usm.split_mpeg1_frames(template.video_stream) == template.video_frames
    assert usm.build_usm(template, template.video_frames) == data
    audio = template.audio_payloads
    assert usm.partition_adx(audio[0], b"".join(audio[1:-1]), audio[-1], 2) == audio


@real
def test_real_sofdec_stream_parses_completely():
    stream = usm.load_template(Path(REAL_USM).read_bytes()).video_stream
    assert mpeg1dc.convert_dc_precision(stream, 0) == stream


@real
@needs_ffmpeg
def test_real_edit_reimport(tmp_path):
    from island_repacker.core import movie

    source = Path(REAL_USM)
    edit = movie.export_usm_for_editing(source, tmp_path / "edit.mp4")
    lyrics = tmp_path / "lyrics.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(edit), "-vf",
                    "drawbox=x=20:y=200:w=360:h=30:color=white@0.8:t=fill", "-c:v", "libx264", "-crf", "14",
                    "-c:a", "copy", str(lyrics)], check=True)
    result = movie.import_video_to_usm(source, lyrics, tmp_path / "ID_OP.usm")
    original = usm.load_template(source.read_bytes())
    rebuilt = usm.load_template((tmp_path / "ID_OP.usm").read_bytes())
    assert result.frames == len(original.video_frames)
    assert rebuilt.audio_payloads == original.audio_payloads
    keyframes = lambda t: [i for i, f in enumerate(t.video_frames) if f.startswith(usm.SEQUENCE_HEADER)]
    assert keyframes(rebuilt) == keyframes(original)
    (tmp_path / "rebuilt.m1v").write_bytes(rebuilt.video_stream)
    psnr = subprocess.run(
        [FFMPEG, "-hide_banner", "-r", "30", "-i", str(tmp_path / "rebuilt.m1v"), "-i", str(lyrics),
         "-lavfi", "[0:v][1:v]psnr", "-f", "null", "-"], capture_output=True, text=True).stderr
    average = float(psnr.rsplit("average:", 1)[1].split()[0])
    assert average > 38
