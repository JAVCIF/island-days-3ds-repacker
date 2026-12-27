# Island Days 3DS Translation Repacker

[English](README.md) · [Español](README.es.md)

**A Windows desktop tool for translating the Nintendo 3DS game *Island Days* (アイランドデイズ).**
Built with Python and PySide6. Current version: **1.2**.

It takes your own decrypted dump of the game, lets you translate its scripts, menus, executable
text, images and opening movie through Excel and PNG files, and writes everything as a LayeredFS
mod for Azahar/Citra-based emulators (the same folder layout works with Luma3DS on a real 3DS).
The source dump is never modified.

> Unofficial fan tool. Not affiliated with the developer or publisher.
> **No game files are included in this repository.** You need your own dump of the game.
>
> This is an independent project by JAVCIF. It was written from scratch and does not use code from
> other Island Days translation projects.

---

## Features

### Interface
- English and Spanish. The language follows the system automatically and can be changed in the
  **Language** menu (the program restarts and reopens the current project).

### Project
- Pick the `.3ds` dump, a working folder (`3DS_WORK`) and the game's mod folder (Azahar's
  *Open Mods Location*).
- Extracts the main NCCH partition, the RomFS and the decompressed ExeFS (`code.bin`) with `ctrtool`.
- Projects can be saved and reopened as JSON.

### Scripts (Excel)
- Exports the linked `Script/script` + `Script/script_j` files to `.xlsx`, with speaker, voice and
  choice information for every line, plus the speaker name list.
- Import writes normal Spanish (or any Latin text): ASCII becomes the game's full-width glyphs, and
  `á é í ó ú ü ñ ¿ ¡` are mapped to custom font slots.
- Line breaks: `<br>`, `[br]`, a real line break in the cell, or a standalone lowercase `br`.
  Words such as *hombre* or *Brasil* are never split.
- Automatic pagination after 64 visible characters per page: extra pages are appended to the end of
  the text bank and the matching `settext` + `bwait` commands are injected, so original text IDs
  never shift.
- Every import rebuilds from the original scripts, so re-importing overwrites cleanly. Clearing a
  translation removes its override and the game falls back to the original.
- Writes use a temporary file and an atomic replace.

### Executable text (`code.bin`)
- Finds the text stored inside the game program: menus, the daily activity menu, save/load/delete
  dialogs, gallery and ending titles (UTF-16 and Shift-JIS), staff credits, battle descriptions and
  weapon names. **241 strings** in the current build of the game.
- References are found in data tables, in code literal pools that an `LDR` instruction really loads,
  and in PC-relative `ADD/SUB Rd, PC, #imm` instructions.
- A translation that fits is written in place. A longer one is **moved** to free space (page
  padding, then the slots left by other moved strings and the unused tail of shorter ones), and
  every pointer or instruction that refers to it is updated. PC-relative instructions are re-encoded
  with a valid ARM immediate for the new address.
- Line breaks (`<br>`, `[br]`, Alt+Enter) and automatic word wrap: *Wrap at* (default 29) and
  *Max lines* (default 2) are configurable.
- Re-exporting can carry over the translations of an existing workbook (matched by offset and
  original text). The previous mod `code.bin` is kept as `code.bin.bak`, and a workbook without
  translations is never imported.

### Images and models
- Scans every DARC `.arc` under `RomFS/Layout` and every CGFX file under `RomFS/Model`, with preview.
- BCLIM import and export for L8, A8, LA4, LA8, HILO8, RGB565, RGB8, RGBA5551, RGBA4 and RGBA8,
  following the PICA200 channel order used by Azahar. ETC1/ETC1A4 and CGFX textures (formats
  `0x0`–`0xD`) are decoded for preview and export.
- Export everything, a selection (Ctrl/Shift-click) or whole archives to PNG. Folder exports keep
  the `Layout/<archive>.arc/<path>.png` structure and a manifest with PNG hashes.
- **Import a whole PNG folder** at once: an exported folder or loose PNGs named after the resource,
  in any sub-folder. Only images that really changed are written, each archive once, and earlier mod
  edits are kept. Names shared by several archives are resolved from sub-folder names, and a small
  dialog appears only for what is still ambiguous.
- Wrong-size and unmatched PNGs are listed in the log; the rest is still imported.

### Opening movie (USM)
- Exports `ID_OP.usm` (CRI Sofdec: MPEG-1 400×240 at 30 fps, ADX audio) as an MP4 for editing, for
  example to add lyrics.
- Imports the edited video back into a USM that the game plays: MPEG-1 with I-frames at the
  original positions and one slice per macroblock row, intra DC converted losslessly to the 11-bit
  precision Sofdec uses (`core/mpeg1dc.py`), and the CRI user data in every GOP.
- The USM writer rebuilds the original movie **byte for byte** from its own streams. By default the
  original ADX audio is reused and the video is fitted to the original frame count, so sync cannot
  drift.

### Audio browser
- Reads the CRI `.acb` + `.awb` cue sheets and resolves cue names; music, voices and sound effects
  are grouped by cue sheet and searchable.
- Preview, export in the original format, or convert to WAV (one, a selection or everything),
  including the opening's audio track. Read-only by design.

### Font patch and engine fixes
- Applies the Spanish font (proportional glyphs plus the accented letters) and the longer name
  field to `common.arc`. Image edits already made to `common.arc` in the mod are carried over.
- Fixes the game's backlog for long speaker names: the backlog copies each name into a 12-byte
  stack buffer, so a name such as `Ｍａｋｏｔｏ` overwrote saved registers. The function's stack frame
  is enlarged in `code.bin` (three instructions, checked before patching). It is applied with the
  font patch and on every executable-text import.
- The patches only apply to the tested game build (checked by SHA-256 or by the original
  instructions).

---

## Mod output

```text
<game mod folder>\
├── romfs\
│   ├── Layout\        common.arc and edited image archives
│   ├── Script\        script\ and script_j\
│   └── sound\         ID_OP.usm (if edited)
└── exefs\
    └── code.bin
```

On Azahar, choose the folder opened by *Open Mods Location* for the game. On a real 3DS with Luma3DS,
the same `romfs` folder goes in `luma/titles/0004000000120800/` and `code.bin` next to it.

---

## Running and building (Windows)

Requirements: Python 3.11 or newer (64-bit).

Files that are not in the repository and go in `resources/` (see `resources/README.txt`):
- `ctrtool.exe` (Windows x64, CTRTool 1.3.x) from [Project_CTR](https://github.com/3DSGuy/Project_CTR).
- `common_patched.arc`, the patched font archive. It contains game data, so it is distributed
  separately and never committed.

```text
run_source.bat     run from source
build.bat          build dist\IslandDays3DSRepacker.exe (PyInstaller)
run_tests.bat      run the tests
```

The tests that need game data are skipped automatically when the files are missing. Tests against
the real game run when `ISLAND_DAYS_EXEFS` (folder with `code.bin` and `exheader.bin`) or
`ISLAND_DAYS_USM` (an original `ID_OP.usm`) are set.

---

## License

[MIT](LICENSE) © 2026 JAVCIF. Third-party components are listed in [THIRD_PARTY.md](THIRD_PARTY.md).
*Island Days* and its assets belong to their respective owners.
