import shutil

from conftest import COMMON_PATCHED, needs_common

pytestmark = needs_common
from island_repacker.core import patches
from island_repacker.core.darc import DarcArchive


def _setup(tmp_path):
    romfs = tmp_path / "romfs"
    (romfs / "Layout").mkdir(parents=True)
    # The real original common.arc is not shipped; the patched one stands in
    # for it (force=True skips the original-hash check).
    shutil.copy(COMMON_PATCHED, romfs / "Layout" / "common.arc")
    return romfs, tmp_path / "mod" / "romfs"


def test_patch_is_noop_when_already_applied(tmp_path):
    romfs, mod = _setup(tmp_path)
    first = patches.apply_common_patch(romfs, mod, force=True)
    assert not first.already_applied
    second = patches.apply_common_patch(romfs, mod, force=True)
    assert second.already_applied


def test_patch_keeps_edited_images(tmp_path):
    romfs, mod = _setup(tmp_path)
    destination = mod / "Layout" / "common.arc"
    destination.parent.mkdir(parents=True)
    archive = DarcArchive.from_path(COMMON_PATCHED)
    edited = bytearray(archive.read("timg/dialog.bclim"))
    edited[0:4] = b"\x01\x02\x03\x04"
    destination.write_bytes(archive.replace("timg/dialog.bclim", bytes(edited)))

    result = patches.apply_common_patch(romfs, mod, force=True)

    assert result.preserved_edits == ["timg/dialog.bclim"]
    assert DarcArchive.from_path(destination).read("timg/dialog.bclim") == bytes(edited)
