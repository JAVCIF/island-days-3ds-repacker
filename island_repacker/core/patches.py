from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass, field
from pathlib import Path
import hashlib

from .darc import DarcArchive, DarcError
from .resources import resource_path


ORIGINAL_COMMON_SHA256 = "649abd77cdcea2b3b277dd0e12e9f509e001a4d8929352b81f8dd8cf6e6e40c9"
PATCHED_COMMON_SHA256 = "6a90eab00b1970b3c53c35901e8f8aa9ecb3e66e1f0e3da917269e31673bc8dd"


class PatchError(ValueError):
    pass


@dataclass
class CommonPatchResult:
    destination: Path
    already_applied: bool = False
    preserved_edits: list[str] = field(default_factory=list)
    dropped_edits: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if self.already_applied:
            return f"common.arc patch already present: {self.destination}"
        text = f"common.arc patch applied: {self.destination}"
        if self.preserved_edits:
            text += "\nKept your edited resources: " + ", ".join(self.preserved_edits)
        if self.dropped_edits:
            text += "\nCould NOT keep (size differs in the patched archive): " + ", ".join(self.dropped_edits)
        return text


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _merge_user_edits(
    current: bytes, original: bytes, patched: bytes
) -> tuple[bytes, list[str], list[str]]:
    """Carry resources edited in *current* over to the *patched* archive.

    A resource counts as a user edit when it differs from both the original and
    the patched version (e.g. a translated ``timg/*.bclim``). Resources equal to
    the original simply receive the patched version.
    """

    try:
        current_arc = DarcArchive(current)
        original_arc = DarcArchive(original)
        patched_arc = DarcArchive(patched)
    except DarcError as exc:
        raise PatchError(t("Could not parse common.arc while merging edits: {0}", exc)) from exc

    def read_or_none(archive: DarcArchive, path: str) -> bytes | None:
        try:
            return archive.read(path)
        except DarcError:
            return None

    output = patched
    preserved: list[str] = []
    dropped: list[str] = []
    for item in current_arc.files:
        path = item.internal_path
        mine = current_arc.read(path)
        if mine == read_or_none(original_arc, path) or mine == read_or_none(patched_arc, path):
            continue
        target = read_or_none(patched_arc, path)
        if target is None or len(target) != len(mine):
            dropped.append(path)
            continue
        output = DarcArchive(output).replace(path, mine)
        preserved.append(path)
    return output, preserved, dropped


def apply_common_patch(romfs_root: Path, mod_romfs_root: Path, force: bool = False) -> CommonPatchResult:
    source = romfs_root / "Layout" / "common.arc"
    if not source.exists():
        raise PatchError(t("RomFS/Layout/common.arc was not found."))
    source_hash = sha256(source)
    if source_hash != ORIGINAL_COMMON_SHA256 and not force:
        raise PatchError(
            t("common.arc does not match the tested Island Days build. Expected {0}, found {1}.", ORIGINAL_COMMON_SHA256, source_hash)
        )

    patched = resource_path("resources/common_patched.arc")
    if not patched.exists():
        raise PatchError(t("The bundled common.arc patch is missing."))
    if sha256(patched) != PATCHED_COMMON_SHA256:
        raise PatchError(t("The bundled common.arc patch failed its integrity check."))

    destination = mod_romfs_root / "Layout" / "common.arc"
    result = CommonPatchResult(destination)
    patched_bytes = patched.read_bytes()

    if destination.is_file():
        current = destination.read_bytes()
        if hashlib.sha256(current).hexdigest() == PATCHED_COMMON_SHA256:
            result.already_applied = True
            return result
        # The mod copy holds image edits (made before or after the patch):
        # rebuild from the patched archive and transplant them.
        patched_bytes, result.preserved_edits, result.dropped_edits = _merge_user_edits(
            current, source.read_bytes(), patched_bytes
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    temporary.write_bytes(patched_bytes)
    temporary.replace(destination)
    return result
