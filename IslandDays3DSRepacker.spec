# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

root = Path(SPECPATH)
ctrtool = root / "resources" / "ctrtool.exe"
if not ctrtool.exists():
    raise SystemExit(
        "Missing resources/ctrtool.exe. Copy your Windows x64 ctrtool.exe there before building."
    )

binaries = collect_dynamic_libs("imageio_ffmpeg")
datas = collect_data_files("imageio_ffmpeg")
datas += [
    (str(root / "resources" / "common_patched.arc"), "resources"),
    (str(root / "resources" / "prog.ico"), "resources"),
    (str(ctrtool), "resources"),
]

a = Analysis(
    [str(root / "app.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=[
        "PySide6.QtMultimedia",
        "PySide6.QtMultimediaWidgets",
        "PIL.ImageQt",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="IslandDays3DSRepacker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # UPX can corrupt Qt DLLs and triggers antivirus false positives
    console=False,
    icon=str(root / "resources" / "prog.ico"),
)
