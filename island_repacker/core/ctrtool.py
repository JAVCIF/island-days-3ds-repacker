from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import subprocess
from typing import Callable

from .config import ProjectConfig
from .resources import resource_path


class CtrToolError(RuntimeError):
    pass


LogCallback = Callable[[str], None]


@dataclass(frozen=True)
class ExtractionResult:
    main_app: Path
    title_id: str
    romfs_dir: Path
    exefs_dir: Path


def find_ctrtool(explicit_path: str | Path | None = None) -> Path:
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    candidates.extend(
        [
            resource_path("resources/ctrtool.exe"),
            Path.cwd() / "ctrtool.exe",
        ]
    )
    found = shutil.which("ctrtool") or shutil.which("ctrtool.exe")
    if found:
        candidates.append(Path(found))

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise CtrToolError(
        t("ctrtool.exe was not found. Put it in the program resources folder or select it in Settings.")
    )


def _run(command: list[str], callback: LogCallback | None = None) -> None:
    if callback:
        callback("> " + " ".join(f'"{part}"' if " " in part else part for part in command))
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert process.stdout is not None
    for line in process.stdout:
        if callback:
            callback(line.rstrip())
    return_code = process.wait()
    if return_code != 0:
        raise CtrToolError(t("ctrtool exited with code {0}.", return_code))


def _extract_title_id(app_path: Path) -> str:
    match = re.search(r"_([0-9A-Fa-f]{16})\.app$", app_path.name)
    return match.group(1).upper() if match else ""


def extract_game(
    config: ProjectConfig,
    ctrtool_path: str | Path | None = None,
    callback: LogCallback | None = None,
) -> ExtractionResult:
    game_path = Path(config.game_3ds)
    if not game_path.is_file():
        raise CtrToolError(t("Select a valid .3ds file."))
    if game_path.suffix.lower() not in {".3ds", ".cci", ".3dz"}:
        raise CtrToolError(t("The selected game must be a .3ds/.cci/.3dz image."))

    ctrtool = find_ctrtool(ctrtool_path)
    work_dir = config.work_dir
    contents_dir = work_dir / "contents"
    main_dir = work_dir / "main"
    romfs_dir = main_dir / "romfs"
    exefs_dir = main_dir / "exefs"

    work_dir.mkdir(parents=True, exist_ok=True)
    if contents_dir.exists():
        shutil.rmtree(contents_dir)
    contents_dir.mkdir(parents=True)
    if main_dir.exists():
        shutil.rmtree(main_dir)
    main_dir.mkdir(parents=True)

    _run(
        [str(ctrtool), f"--contents={contents_dir}", str(game_path)],
        callback,
    )
    app_files = sorted(contents_dir.glob("*.app"), key=lambda path: path.stat().st_size, reverse=True)
    if not app_files:
        raise CtrToolError(t("No NCCH .app partitions were extracted from the game image."))
    main_app = app_files[0]
    title_id = _extract_title_id(main_app)
    if callback:
        callback(t("Main partition: {0} ({1:,} bytes)", main_app.name, main_app.stat().st_size))

    exheader_bin = main_dir / "exheader.bin"
    exefs_bin = main_dir / "exefs.bin"
    romfs_bin = main_dir / "romfs.bin"
    _run(
        [
            str(ctrtool),
            f"--exheader={exheader_bin}",
            f"--exefs={exefs_bin}",
            f"--romfs={romfs_bin}",
            str(main_app),
        ],
        callback,
    )

    exefs_dir.mkdir(parents=True, exist_ok=True)
    _run(
        [
            str(ctrtool),
            "-t",
            "exefs",
            "--decompresscode",
            f"--exefsdir={exefs_dir}",
            str(exefs_bin),
        ],
        callback,
    )

    # Direct NCCH extraction avoids the corrupted-header behavior seen with
    # some standalone romfs.bin dumps.
    romfs_dir.mkdir(parents=True, exist_ok=True)
    _run(
        [str(ctrtool), f"--romfsdir={romfs_dir}", str(main_app)],
        callback,
    )

    config.main_app = str(main_app)
    config.title_id = title_id
    config.save()
    return ExtractionResult(main_app, title_id, romfs_dir, exefs_dir)
