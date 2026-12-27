"""Small fixes to the game executable that the translation needs.

Each patch replaces one ARM instruction and is only applied when the original
instruction is found at its address, so a different build is never touched.
"""

from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass
import struct


@dataclass(frozen=True)
class InstructionPatch:
    virtual_address: int
    original: int
    replacement: int
    note: str


CODE_BASE = 0x100000

# Backlog: the redraw function (0x18BC04) copies each speaker name, in Shift-JIS,
# into a 12-byte buffer at sp+0xA0, directly below the saved registers. A
# full-width name of six or more characters (Ｍａｋｏｔｏ = 12 bytes + NUL)
# overwrites them, and the backlog can no longer be closed. Growing the frame
# from 0xAC to 0xEC bytes gives the name 76 bytes; no other stack offset moves.
BACKLOG_PATCHES = (
    InstructionPatch(0x18BC08, 0xE24DD0AC, 0xE24DD0EC, "backlog: sub sp, sp, #0xAC -> #0xEC"),
    InstructionPatch(0x18BD84, 0xE28DD0AC, 0xE28DD0EC, "backlog: add sp, sp, #0xAC -> #0xEC (exit 1)"),
    InstructionPatch(0x18BECC, 0xE28DD0AC, 0xE28DD0EC, "backlog: add sp, sp, #0xAC -> #0xEC (exit 2)"),
)

ENGINE_PATCHES = BACKLOG_PATCHES


class EnginePatchError(ValueError):
    pass


def apply_engine_patches(blob: bytearray, patches=ENGINE_PATCHES) -> int:
    """Apply the patches in place. Returns how many instructions were changed.

    Instructions that already hold the replacement are left alone. If any
    instruction is neither the original nor the replacement, nothing is changed.
    """

    pending = []
    for patch in patches:
        offset = patch.virtual_address - CODE_BASE
        if offset < 0 or offset + 4 > len(blob):
            raise EnginePatchError(t("Address 0x{0:08X} is outside code.bin.", patch.virtual_address))
        current = struct.unpack_from("<I", blob, offset)[0]
        if current == patch.replacement:
            continue
        if current != patch.original:
            raise EnginePatchError(
                t("Unexpected instruction at 0x{0:08X} ({1}); this code.bin is not the tested game build.", patch.virtual_address, patch.note)
            )
        pending.append((offset, patch.replacement))
    for offset, value in pending:
        struct.pack_into("<I", blob, offset, value)
    return len(pending)


def apply_engine_patches_to_mod(exefs_dir, mod_exefs_dir) -> int:
    """Make sure the mod's code.bin carries the engine fixes.

    Starts from the mod's code.bin when there is one (so translated executable
    text is kept), otherwise from the extracted original. Returns how many
    instructions were changed; 0 means the mod was already up to date.
    """

    from pathlib import Path

    destination = Path(mod_exefs_dir) / "code.bin"
    source = destination if destination.is_file() else Path(exefs_dir) / "code.bin"
    if not source.is_file():
        raise EnginePatchError(t("code.bin was not found. Extract the game on the Project tab first."))
    blob = bytearray(source.read_bytes())
    changed = apply_engine_patches(blob)
    if changed or source != destination:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".tmp")
        temporary.write_bytes(bytes(blob))
        temporary.replace(destination)
    return changed
