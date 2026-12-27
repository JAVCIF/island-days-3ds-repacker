from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass, field
import json
from pathlib import Path, PurePosixPath
import hashlib
import shutil
import subprocess
from typing import Callable

from PIL import Image

from . import bclim, pica
from .bclim import BclimError, BclimInfo, decode, parse_info, replace_image
from .cgfx import CgfxError, CgfxTextureInfo, decode_cgfx_texture_from_path, scan_cgfx_file
from .darc import DarcArchive, DarcError


@dataclass(frozen=True)
class ImageAsset:
    source_path: Path
    relative_source_path: str
    internal_path: str
    info: BclimInfo | CgfxTextureInfo
    source_kind: str  # "layout" or "model"

    @property
    def display_name(self) -> str:
        return f"{self.relative_source_path} :: {self.internal_path}"

    @property
    def relative_arc_path(self) -> str:
        # Backward-compatible alias used by the existing UI/export code.
        return self.relative_source_path

    @property
    def arc_path(self) -> Path:
        # Backward-compatible alias used by older call sites.
        return self.source_path


@dataclass(frozen=True)
class VideoAsset:
    path: Path
    relative_path: str

    @property
    def display_name(self) -> str:
        return self.relative_path


def scan_images(romfs_root: Path) -> tuple[list[ImageAsset], list[str]]:
    assets: list[ImageAsset] = []
    warnings: list[str] = []

    layout_root = romfs_root / "Layout"
    if layout_root.exists():
        for arc_path in sorted(layout_root.rglob("*.arc")):
            try:
                archive = DarcArchive.from_path(arc_path)
            except (DarcError, OSError) as exc:
                warnings.append(f"{arc_path.relative_to(romfs_root)}: {exc}")
                continue
            for item in archive.files:
                if not item.internal_path.lower().endswith(".bclim"):
                    continue
                try:
                    info = parse_info(archive.read(item.internal_path))
                except BclimError as exc:
                    warnings.append(
                        f"{arc_path.relative_to(romfs_root)}::{item.internal_path}: {exc}"
                    )
                    continue
                assets.append(
                    ImageAsset(
                        source_path=arc_path,
                        relative_source_path=arc_path.relative_to(romfs_root).as_posix(),
                        internal_path=item.internal_path,
                        info=info,
                        source_kind="layout",
                    )
                )
    else:
        warnings.append(t("RomFS/Layout was not found."))

    model_root = romfs_root / "Model"
    if model_root.exists():
        for candidate in sorted(path for path in model_root.rglob("*") if path.is_file()):
            try:
                if candidate.stat().st_size < 4:
                    continue
                with candidate.open("rb") as handle:
                    if handle.read(4) != b"CGFX":
                        continue
                result = scan_cgfx_file(candidate)
            except (CgfxError, OSError) as exc:
                warnings.append(f"{candidate.relative_to(romfs_root)}: {exc}")
                continue

            duplicate_names: dict[str, int] = {}
            for texture in result.textures:
                duplicate_names[texture.name] = duplicate_names.get(texture.name, 0) + 1
                suffix = duplicate_names[texture.name]
                internal_name = texture.name if suffix == 1 else f"{texture.name}__{suffix}"
                assets.append(
                    ImageAsset(
                        source_path=candidate,
                        relative_source_path=candidate.relative_to(romfs_root).as_posix(),
                        internal_path=internal_name,
                        info=texture,
                        source_kind="model",
                    )
                )
    return assets, warnings


def scan_videos(romfs_root: Path) -> list[VideoAsset]:
    extensions = {".usm", ".mp4", ".m1v", ".avi", ".mpeg", ".mpg"}
    return [
        VideoAsset(path, path.relative_to(romfs_root).as_posix())
        for path in sorted(romfs_root.rglob("*"))
        if path.is_file() and path.suffix.lower() in extensions
    ]


def modded_arc_path(asset: ImageAsset, mod_romfs_root: Path | None) -> Path | None:
    """Return the mod-folder copy of a Layout archive when one exists."""

    if mod_romfs_root is None or asset.source_kind != "layout":
        return None
    candidate = Path(mod_romfs_root) / asset.relative_source_path
    return candidate if candidate.is_file() else None


def decode_asset(asset: ImageAsset, mod_romfs_root: Path | None = None) -> Image.Image:
    """Decode an image. With *mod_romfs_root*, Layout images are read from the
    mod copy of their archive when present, so previews show imported edits."""

    if asset.source_kind == "model":
        assert isinstance(asset.info, CgfxTextureInfo)
        return decode_cgfx_texture_from_path(asset.source_path, asset.info)
    modded = modded_arc_path(asset, mod_romfs_root)
    if modded is not None:
        try:
            return decode(DarcArchive.from_path(modded).read(asset.internal_path))
        except (DarcError, BclimError, OSError):
            pass  # fall back to the original resource
    archive = DarcArchive.from_path(asset.source_path)
    return decode(archive.read(asset.internal_path))


def export_asset(asset: ImageAsset, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    decode_asset(asset).save(destination, "PNG")
    return destination


def import_asset_to_mod(
    asset: ImageAsset,
    replacement_path: Path,
    romfs_root: Path,
    mod_romfs_root: Path,
) -> Path:
    if asset.source_kind != "layout":
        raise RuntimeError(
            t("CGFX/BCMDL textures are preview/export only. Model texture import is not enabled yet.")
        )
    source_arc = romfs_root / asset.relative_source_path
    destination_arc = mod_romfs_root / asset.relative_source_path
    working_arc = destination_arc if destination_arc.exists() else source_arc
    archive = DarcArchive.from_path(working_arc)
    original_bclim = archive.read(asset.internal_path)
    with Image.open(replacement_path) as replacement:
        modified_bclim = replace_image(original_bclim, replacement)
    modified_arc = archive.replace(asset.internal_path, modified_bclim)
    destination_arc.parent.mkdir(parents=True, exist_ok=True)
    destination_arc.write_bytes(modified_arc)
    return destination_arc


# ------------------------------------------------------------ folder export/import

EXPORT_MANIFEST_NAME = "_island_png_export.json"
EXPORT_MANIFEST_FORMAT = "IslandDaysPngExport"
# 2 = PICA channel order introduced in v1.1. Folders without a manifest come
# from v1.0 (or were assembled by hand).
PICA_ORDER_VERSION = 2

LogCallback = Callable[[str], None]


def png_export_relative_path(asset: ImageAsset) -> str:
    """Path of an asset inside an exported PNG folder (structured layout)."""

    return f"{asset.relative_source_path}/{asset.internal_path}.png"


def single_export_name(asset: ImageAsset) -> str:
    """Default file name of a single exported PNG (``timg__dialog.png``)."""

    name = asset.internal_path.replace("/", "__")
    if name.lower().endswith(".bclim"):
        return name[:-6] + ".png"
    return name if name.lower().endswith(".png") else name + ".png"


def _sha1_file(path: Path) -> str:
    return hashlib.sha1(path.read_bytes()).hexdigest()


def export_assets(
    assets: list[ImageAsset],
    destination: Path,
    callback: LogCallback | None = None,
) -> tuple[int, list[str]]:
    """Export *assets* (all or a selection) with the structured folder layout.

    A manifest records the SHA-1 of each PNG as written, so the folder import
    skips untouched files instantly and knows the colour order. Exporting a
    selection into a folder that already has a manifest updates its entries.
    """

    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    count = 0
    errors: list[str] = []
    existing = read_export_manifest(destination)
    hashes: dict[str, str] = {}
    if existing and existing.get("pica_order") == PICA_ORDER_VERSION:
        hashes.update(existing.get("files", {}))
    for number, asset in enumerate(assets, 1):
        if callback and (number == 1 or number % 50 == 0 or number == len(assets)):
            callback(t("Exporting PNG {0:,}/{1:,}: {2}", number, len(assets), asset.display_name))
        relative = png_export_relative_path(asset)
        output = destination / relative
        try:
            export_asset(asset, output)
            hashes[relative] = _sha1_file(output)
            count += 1
        except Exception as exc:  # noqa: BLE001 - reported per file
            errors.append(f"{asset.display_name}: {exc}")
    manifest = {
        "format": EXPORT_MANIFEST_FORMAT,
        "pica_order": PICA_ORDER_VERSION,
        "files": hashes,
    }
    (destination / EXPORT_MANIFEST_NAME).write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return count, errors


# Backwards-compatible name used by "Export all PNGs".
export_all_assets = export_assets


def read_export_manifest(folder: Path) -> dict | None:
    path = Path(folder) / EXPORT_MANIFEST_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("format") != EXPORT_MANIFEST_FORMAT:
        return None
    return data


def _asset_importable(asset: ImageAsset) -> bool:
    return asset.source_kind == "layout" and asset.info.importable


def _affected_by_v10(asset: ImageAsset) -> bool:
    return asset.source_kind == "layout" and asset.info.format_name in pica.V10_DIFFERENT_FORMATS


def _name_keys(asset: ImageAsset) -> set[str]:
    internal = asset.internal_path.lower()
    base = PurePosixPath(internal).name
    flat = internal.replace("/", "__")
    keys = {base, flat}
    for value in (base, flat):
        if value.endswith(".bclim"):
            keys.add(value[:-6])
    return keys


def _location_hints(asset: ImageAsset) -> set[str]:
    """Folder names that identify where an asset lives (archive and internal dirs)."""

    arc = PurePosixPath(asset.relative_source_path.lower())
    hints = {arc.name, arc.stem}
    hints.update(PurePosixPath(asset.internal_path.lower()).parent.parts)
    hints.discard("")
    hints.discard(".")
    return hints


@dataclass
class PngMatch:
    png: Path
    relative: str
    asset: ImageAsset
    matched_by: str  # "path", "name" or "choice"
    legacy_v10: bool | None = None  # colour order; None = not decided yet


@dataclass
class PngFolderPlan:
    folder: Path
    has_manifest: bool = False
    matches: list[PngMatch] = field(default_factory=list)
    ambiguous: dict[str, list[ImageAsset]] = field(default_factory=dict)
    unmatched: list[str] = field(default_factory=list)
    unchanged: int = 0
    skipped_read_only: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)

    def _claimed(self) -> dict[str, str]:
        return {match.asset.display_name: match.relative for match in self.matches}

    def add(self, png: Path, relative: str, asset: ImageAsset, matched_by: str) -> None:
        claimed = self._claimed()
        if asset.display_name in claimed:
            self.duplicates.append(
                f"{relative}: {asset.display_name} is already taken by {claimed[asset.display_name]}"
            )
            return
        if not _asset_importable(asset):
            self.skipped_read_only.append(f"{relative} -> {asset.display_name} ({asset.info.format_name})")
            return
        self.matches.append(PngMatch(png, relative, asset, matched_by))

    def resolve(self, relative: str, asset: ImageAsset | None) -> None:
        """Apply the user's choice for an ambiguous PNG (``None`` skips it)."""

        self.ambiguous.pop(relative, None)
        if asset is not None:
            self.add(self.folder / relative, relative, asset, "choice")

    def needs_colour_answer(self) -> list[PngMatch]:
        return [match for match in self.matches if match.legacy_v10 is None and _affected_by_v10(match.asset)]


def _find_png_for_asset(folder: Path, asset: ImageAsset) -> Path | None:
    relative = png_export_relative_path(asset)
    candidates = [relative]
    internal = asset.internal_path
    if internal.lower().endswith(".bclim"):
        candidates.append(f"{asset.relative_source_path}/{internal[:-6]}.png")
    # Also accept the Layout folder itself being selected.
    for value in list(candidates):
        if value.lower().startswith("layout/"):
            candidates.append(value[len("layout/") :])
    for value in candidates:
        path = folder / value
        if path.is_file():
            return path
    return None


def plan_png_folder(assets: list[ImageAsset], folder: Path) -> PngFolderPlan:
    """Match every PNG in *folder* to a resource.

    1. Structured paths from an export (``Layout/<arc>/<internal>.png``).
    2. Loose PNGs by name: ``dialog.png``, ``dialog.bclim.png`` or the single
       export name ``timg__dialog.png``. When several resources share the name,
       sub-folder names (``common``, ``common.arc``, ``timg``…) narrow it down;
       whatever is still ambiguous is left in ``plan.ambiguous`` for the user.
    """

    folder = Path(folder)
    manifest = read_export_manifest(folder)
    manifest_hashes: dict[str, str] = manifest.get("files", {}) if manifest else {}
    plan = PngFolderPlan(folder, has_manifest=manifest is not None)

    by_path: dict[Path, ImageAsset] = {}
    for asset in assets:
        png = _find_png_for_asset(folder, asset)
        if png is not None:
            by_path.setdefault(png.resolve(), asset)

    by_name: dict[str, list[ImageAsset]] = {}
    for asset in assets:
        for key in _name_keys(asset):
            by_name.setdefault(key, []).append(asset)

    for png in sorted(folder.rglob("*.png"), key=lambda path: path.as_posix().lower()):
        relative = png.relative_to(folder).as_posix()
        if manifest_hashes.get(relative) == _sha1_file(png):
            plan.unchanged += 1
            continue
        structured = by_path.get(png.resolve())
        if structured is not None:
            plan.add(png, relative, structured, "path")
            continue

        candidates = by_name.get(png.name.lower()[:-4], [])
        if len(candidates) > 1 and any(_asset_importable(asset) for asset in candidates):
            candidates = [asset for asset in candidates if _asset_importable(asset)]
        if len(candidates) > 1:
            folder_parts = {part.lower() for part in PurePosixPath(relative).parts[:-1]}
            narrowed = [asset for asset in candidates if _location_hints(asset) & folder_parts]
            if narrowed:
                candidates = narrowed
        if not candidates:
            plan.unmatched.append(relative)
        elif len(candidates) == 1:
            plan.add(png, relative, candidates[0], "name")
        else:
            plan.ambiguous[relative] = candidates
    if manifest is not None:
        for match in plan.matches:
            match.legacy_v10 = False
    return plan


def _pixel_agreement(first: Image.Image, second: Image.Image) -> int:
    a = memoryview(first.convert("RGBA").tobytes()).cast("I")
    b = memoryview(second.convert("RGBA").tobytes()).cast("I")
    return sum(1 for x, y in zip(a, b) if x == y)


def detect_v10_colour_order(original_blob: bytes, image: Image.Image) -> bool | None:
    """Guess whether *image* was exported by v1.0 (True) or v1.1+ (False).

    Edited images keep most pixels of the export they came from, so the decode
    that agrees with clearly more pixels wins. ``None`` when it cannot tell
    (e.g. images whose pixels look the same in both orders).
    """

    current = bclim.decode(original_blob)
    legacy = bclim.decode(original_blob, legacy_v10=True)
    if image.size != current.size:
        return None
    total = image.size[0] * image.size[1]
    new_score = _pixel_agreement(image, current)
    old_score = _pixel_agreement(image, legacy)
    winner, loser = max(new_score, old_score), min(new_score, old_score)
    if winner < total * 0.5 or winner - loser < max(1, total * 0.05):
        return None
    return old_score > new_score


def detect_colour_orders(
    plan: PngFolderPlan,
    romfs_root: Path,
    callback: LogCallback | None = None,
) -> PngFolderPlan:
    """Fill ``legacy_v10`` for matches whose format changed in v1.1."""

    pending = [match for match in plan.matches if match.legacy_v10 is None]
    archives: dict[str, DarcArchive] = {}
    for number, match in enumerate(pending, 1):
        if not _affected_by_v10(match.asset):
            match.legacy_v10 = False
            continue
        if callback and (number == 1 or number % 20 == 0 or number == len(pending)):
            callback(t("Checking colour order {0:,}/{1:,}: {2}", number, len(pending), match.relative))
        try:
            archive = archives.get(match.asset.relative_source_path)
            if archive is None:
                archive = DarcArchive.from_path(Path(romfs_root) / match.asset.relative_source_path)
                archives[match.asset.relative_source_path] = archive
            with Image.open(match.png) as image:
                image.load()
                match.legacy_v10 = detect_v10_colour_order(archive.read(match.asset.internal_path), image)
        except (BclimError, DarcError, OSError, ValueError):
            match.legacy_v10 = None
    return plan


@dataclass
class FolderImportReport:
    imported: list[str] = field(default_factory=list)
    imported_v10: list[str] = field(default_factory=list)
    unchanged: int = 0
    written_archives: list[str] = field(default_factory=list)
    skipped_read_only: list[str] = field(default_factory=list)
    skipped_ambiguous: list[str] = field(default_factory=list)
    unmatched_pngs: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def import_png_plan(
    plan: PngFolderPlan,
    romfs_root: Path,
    mod_romfs_root: Path,
    default_legacy_v10: bool = False,
    callback: LogCallback | None = None,
) -> FolderImportReport:
    """Import the matched PNGs of *plan* into the mod.

    * Each archive is rebuilt once, starting from its mod copy when present,
      so earlier edits are kept.
    * A PNG that still reproduces the current mod image or the original image
      counts as untouched and never reverts an existing edit.
    * Undecided colour orders use *default_legacy_v10*.
    """

    report = FolderImportReport(
        unchanged=plan.unchanged,
        skipped_read_only=list(plan.skipped_read_only),
        skipped_ambiguous=sorted(plan.ambiguous),
        unmatched_pngs=list(plan.unmatched),
        errors=[f"Duplicate: {item}" for item in plan.duplicates],
    )
    by_archive: dict[str, list[PngMatch]] = {}
    for match in plan.matches:
        by_archive.setdefault(match.asset.relative_source_path, []).append(match)

    total = len(plan.matches)
    done = 0
    for relative_arc, items in sorted(by_archive.items()):
        source_arc = Path(romfs_root) / relative_arc
        destination_arc = Path(mod_romfs_root) / relative_arc
        try:
            original_archive = DarcArchive.from_path(source_arc)
            data = destination_arc.read_bytes() if destination_arc.is_file() else original_archive.data
            DarcArchive(data)
        except (DarcError, OSError) as exc:
            report.errors.append(f"{relative_arc}: {exc}")
            continue

        changed = False
        for match in items:
            done += 1
            if callback and (done == 1 or done % 20 == 0 or done == total):
                callback(t("Importing PNG {0:,}/{1:,}: {2}", done, total, match.relative))
            legacy = match.legacy_v10 if match.legacy_v10 is not None else default_legacy_v10
            legacy = legacy and _affected_by_v10(match.asset)
            try:
                current_blob = DarcArchive(data).read(match.asset.internal_path)
                original_blob = original_archive.read(match.asset.internal_path)
                with Image.open(match.png) as image:
                    image.load()
                    new_blob = replace_image(current_blob, image, legacy_v10=legacy)
            except (BclimError, DarcError, OSError, ValueError) as exc:
                report.errors.append(f"{match.relative}: {exc}")
                continue
            if new_blob == current_blob or new_blob == original_blob:
                report.unchanged += 1
                continue
            data = DarcArchive(data).replace(match.asset.internal_path, new_blob)
            report.imported.append(match.asset.display_name)
            if legacy:
                report.imported_v10.append(match.asset.display_name)
            changed = True

        if changed:
            _atomic_write(destination_arc, data)
            report.written_archives.append(relative_arc)
    return report


def import_png_folder_to_mod(
    assets: list[ImageAsset],
    folder: Path,
    romfs_root: Path,
    mod_romfs_root: Path,
    legacy_v10: bool = False,
    callback: LogCallback | None = None,
) -> FolderImportReport:
    """Non-interactive folder import: ambiguous names are skipped and colour
    orders that cannot be detected use *legacy_v10*."""

    plan = plan_png_folder(assets, folder)
    detect_colour_orders(plan, romfs_root, callback)
    return import_png_plan(plan, romfs_root, mod_romfs_root, legacy_v10, callback)


def find_ffmpeg() -> Path | None:
    try:
        import imageio_ffmpeg

        executable = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if executable.is_file():
            return executable
    except Exception:
        pass
    found = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    return Path(found) if found else None


def video_preview_name(asset: VideoAsset) -> str:
    """Cache file name that stays unique for same-named videos in different folders."""

    digest = hashlib.sha1(asset.relative_path.lower().encode("utf-8")).hexdigest()[:10]
    return f"{asset.path.stem}_{digest}_preview.mp4"


def create_video_preview(source: Path, destination: Path) -> Path:
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        raise RuntimeError(
            t("FFmpeg was not found. Install imageio-ffmpeg or place ffmpeg.exe in PATH.")
        )
    destination.parent.mkdir(parents=True, exist_ok=True)

    attempts = [
        [
            str(ffmpeg),
            "-y",
            "-i",
            str(source),
            "-c:v",
            "mpeg4",
            "-q:v",
            "3",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            str(destination),
        ],
        [
            str(ffmpeg),
            "-y",
            "-i",
            str(source),
            "-an",
            "-c:v",
            "mpeg4",
            "-q:v",
            "3",
            str(destination),
        ],
    ]
    # FFmpeg writes to a partial file that is renamed only on success, so an
    # interrupted conversion is never mistaken for a valid cached preview.
    final_destination = destination
    destination = final_destination.with_name(final_destination.stem + ".part" + final_destination.suffix)
    for command in attempts:
        command[-1] = str(destination)
    last_output = ""
    for command in attempts:
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        last_output = completed.stdout
        if completed.returncode == 0 and destination.exists():
            destination.replace(final_destination)
            return final_destination
    if destination.exists():
        destination.unlink()
    raise RuntimeError(t("FFmpeg could not create a preview.\n{0}", last_output[-2000:]))
