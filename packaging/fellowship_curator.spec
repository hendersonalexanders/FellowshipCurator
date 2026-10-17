# PyInstaller spec. Build from the repo root:  pyinstaller packaging/fellowship_curator.spec
# (or run packaging/build.ps1, which also builds the Windows installer).
# Produces dist/Fellowship Curator/ (Windows/Linux) or dist/Fellowship Curator.app (macOS).
import re
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

APP_NAME = "Fellowship Curator"
HERE = Path(SPECPATH)  # noqa: F821 - provided by PyInstaller
VERSION = re.search(
    r'__version__ = "([^"]+)"',
    (HERE.parent / "src" / "fellowship_curator" / "__init__.py").read_text(encoding="utf-8"),
)[1]

# Integrations are discovered dynamically, so PyInstaller can't see the imports on its own.
hiddenimports = collect_submodules("fellowship_curator.integrations")
datas = collect_data_files("fellowship_curator", excludes=["**/*.py", "**/*.pyc"])

a = Analysis(
    ["launch.py"],
    pathex=["../src"],
    hiddenimports=hiddenimports,
    datas=datas,
    excludes=["tkinter", "PySide6.Qt3DCore", "PySide6.QtWebEngineCore", "PySide6.QtMultimedia"],
)
pyz = PYZ(a.pure)

version_info = None
if sys.platform == "win32":
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo,
        StringFileInfo,
        StringStruct,
        StringTable,
        VarFileInfo,
        VarStruct,
        VSVersionInfo,
    )

    parts = (*(int(p) for p in re.findall(r"\d+", VERSION)[:4]), 0, 0, 0, 0)[:4]  # 0.1.0 -> 0.1.0.0
    version_info = VSVersionInfo(
        ffi=FixedFileInfo(filevers=parts, prodvers=parts),
        kids=[
            StringFileInfo([StringTable("040904B0", [
                StringStruct("ProductName", APP_NAME),
                StringStruct("FileDescription", APP_NAME),
                StringStruct("ProductVersion", VERSION),
                StringStruct("FileVersion", VERSION),
                StringStruct("OriginalFilename", f"{APP_NAME}.exe"),
            ])]),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    console=False,
    icon=str(HERE / "icon.ico"),
    version=version_info,
)
coll = COLLECT(exe, a.binaries, a.datas, name=APP_NAME)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name=f"{APP_NAME}.app",
        bundle_identifier="com.fellowshipcurator.app",
        info_plist={"NSHighResolutionCapable": True, "CFBundleShortVersionString": VERSION},
    )
