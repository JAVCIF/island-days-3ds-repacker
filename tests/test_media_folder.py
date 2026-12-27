import shutil

from PIL import Image

from conftest import COMMON_PATCHED, needs_common

pytestmark = needs_common
from island_repacker.core import bclim, media
from island_repacker.core.darc import DarcArchive

DIALOG = "Layout/common.arc/timg/dialog.bclim.png"


def _project(tmp_path):
    romfs = tmp_path / "romfs"
    (romfs / "Layout").mkdir(parents=True)
    shutil.copy(COMMON_PATCHED, romfs / "Layout" / "common.arc")
    assets, _ = media.scan_images(romfs)
    return romfs, tmp_path / "mod" / "romfs", assets


def _mod_dialog(mod):
    blob = DarcArchive.from_path(mod / "Layout" / "common.arc").read("timg/dialog.bclim")
    return bclim.decode(blob)


def test_untouched_export_writes_nothing(tmp_path):
    romfs, mod, assets = _project(tmp_path)
    export = tmp_path / "export"
    count, errors = media.export_all_assets(assets, export)
    assert errors == [] and count == len(assets)

    report = media.import_png_folder_to_mod(assets, export, romfs, mod)
    assert report.imported == [] and report.unchanged == len(assets)
    assert not (mod / "Layout" / "common.arc").exists()


def test_edited_png_is_imported_and_others_skipped(tmp_path):
    romfs, mod, assets = _project(tmp_path)
    export = tmp_path / "export"
    media.export_all_assets(assets, export)
    with Image.open(export / DIALOG) as image:
        edited = image.convert("RGBA")
    edited.putpixel((50, 50), (255, 0, 0, 255))
    edited.save(export / DIALOG)
    (export / "stray.png").write_bytes((export / DIALOG).read_bytes())

    report = media.import_png_folder_to_mod(assets, export, romfs, mod)

    assert report.imported == ["Layout/common.arc :: timg/dialog.bclim"]
    assert report.written_archives == ["Layout/common.arc"]
    assert report.unmatched_pngs == ["stray.png"]
    assert _mod_dialog(mod).getpixel((50, 50)) == (255, 0, 0, 255)


def test_old_export_does_not_revert_existing_mod_edit(tmp_path):
    romfs, mod, assets = _project(tmp_path)
    export = tmp_path / "export"
    media.export_all_assets(assets, export)
    dialog = next(asset for asset in assets if asset.internal_path == "timg/dialog.bclim")
    edited = media.decode_asset(dialog)
    edited.putpixel((10, 10), (0, 255, 0, 255))
    single = tmp_path / "single.png"
    edited.save(single)
    media.import_asset_to_mod(dialog, single, romfs, mod)

    # Remove the manifest so every PNG is really decoded and compared.
    (export / media.EXPORT_MANIFEST_NAME).unlink()
    report = media.import_png_folder_to_mod(assets, export, romfs, mod)

    assert report.imported == []
    assert _mod_dialog(mod).getpixel((10, 10)) == (0, 255, 0, 255)


def _legacy_dialog_png():
    blob = DarcArchive.from_path(COMMON_PATCHED).read("timg/dialog.bclim")
    return blob, bclim.decode(blob, legacy_v10=True)


def test_v10_colour_order_is_detected_automatically(tmp_path):
    blob, old_png = _legacy_dialog_png()
    assert media.detect_v10_colour_order(blob, old_png) is True
    assert media.detect_v10_colour_order(blob, bclim.decode(blob)) is False
    edited = old_png.copy()
    for x in range(40, 80):
        edited.putpixel((x, 40), (10, 20, 30, 255))
    assert media.detect_v10_colour_order(blob, edited) is True


def test_edited_v10_png_keeps_in_game_colours(tmp_path):
    romfs, mod, assets = _project(tmp_path)
    blob, old_png = _legacy_dialog_png()
    old_png.putpixel((60, 40), (10, 20, 30, 255))
    loose = tmp_path / "loose"
    loose.mkdir()
    old_png.save(loose / "dialog.png")

    report = media.import_png_folder_to_mod(assets, loose, romfs, mod)

    assert report.imported_v10 == ["Layout/common.arc :: timg/dialog.bclim"]
    original = bclim.decode(blob)
    modded = _mod_dialog(mod)
    differences = [
        (x, y)
        for y in range(original.height)
        for x in range(original.width)
        if original.getpixel((x, y)) != modded.getpixel((x, y))
    ]
    assert differences == [(60, 40)]


def test_loose_pngs_match_by_name(tmp_path):
    romfs, mod, assets = _project(tmp_path)
    dialog = next(asset for asset in assets if asset.internal_path == "timg/dialog.bclim")
    loose = tmp_path / "loose"
    loose.mkdir()
    edited = media.decode_asset(dialog)
    edited.putpixel((3, 3), (255, 0, 0, 255))
    edited.save(loose / media.single_export_name(dialog))  # timg__dialog.png

    report = media.import_png_folder_to_mod(assets, loose, romfs, mod)
    assert report.imported == [dialog.display_name]
    assert _mod_dialog(mod).getpixel((3, 3)) == (255, 0, 0, 255)


def _two_archive_project(tmp_path):
    romfs = tmp_path / "romfs"
    (romfs / "Layout").mkdir(parents=True)
    shutil.copy(COMMON_PATCHED, romfs / "Layout" / "common.arc")
    shutil.copy(COMMON_PATCHED, romfs / "Layout" / "other.arc")
    assets, _ = media.scan_images(romfs)
    return romfs, tmp_path / "mod" / "romfs", assets


def test_same_name_in_two_archives_is_ambiguous_until_resolved(tmp_path):
    romfs, mod, assets = _two_archive_project(tmp_path)
    dialog = next(a for a in assets if a.internal_path == "timg/dialog.bclim" and "other" in a.relative_source_path)
    loose = tmp_path / "loose"
    loose.mkdir()
    edited = media.decode_asset(dialog)
    edited.putpixel((3, 3), (255, 0, 0, 255))
    edited.save(loose / "dialog.png")

    plan = media.plan_png_folder(assets, loose)
    assert list(plan.ambiguous) == ["dialog.png"] and len(plan.ambiguous["dialog.png"]) == 2

    plan.resolve("dialog.png", dialog)
    media.detect_colour_orders(plan, romfs)
    report = media.import_png_plan(plan, romfs, mod)
    assert report.written_archives == ["Layout/other.arc"]


def test_archive_subfolder_disambiguates_without_asking(tmp_path):
    romfs, mod, assets = _two_archive_project(tmp_path)
    loose = tmp_path / "loose"
    (loose / "other").mkdir(parents=True)
    dialog = next(a for a in assets if a.internal_path == "timg/dialog.bclim" and "other" in a.relative_source_path)
    edited = media.decode_asset(dialog)
    edited.putpixel((3, 3), (255, 0, 0, 255))
    edited.save(loose / "other" / "dialog.png")

    plan = media.plan_png_folder(assets, loose)
    assert plan.ambiguous == {}
    assert [m.asset.relative_source_path for m in plan.matches] == ["Layout/other.arc"]


def test_selective_export_updates_existing_manifest(tmp_path):
    romfs, mod, assets = _project(tmp_path)
    export = tmp_path / "export"
    media.export_assets(assets[:1], export)
    media.export_assets(assets[1:2], export)
    manifest = media.read_export_manifest(export)
    assert set(manifest["files"]) == {media.png_export_relative_path(a) for a in assets[:2]}


def test_wrong_size_png_is_reported_and_others_continue(tmp_path):
    romfs, mod, assets = _project(tmp_path)
    export = tmp_path / "export"
    media.export_all_assets(assets, export)
    Image.new("RGBA", (5, 5)).save(export / DIALOG)
    report = media.import_png_folder_to_mod(assets, export, romfs, mod)
    assert len(report.errors) == 1 and "size" in report.errors[0]
