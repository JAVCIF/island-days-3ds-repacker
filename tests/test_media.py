from pathlib import Path

from island_repacker.core.media import VideoAsset, video_preview_name


def test_video_preview_names_are_unique_per_folder():
    first = VideoAsset(Path("a/ID_OP.usm"), "a/ID_OP.usm")
    second = VideoAsset(Path("b/ID_OP.usm"), "b/ID_OP.usm")
    assert video_preview_name(first) != video_preview_name(second)
