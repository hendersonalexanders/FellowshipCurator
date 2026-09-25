# PyInstaller spec. Build from the repo root:  pyinstaller packaging/fellowship_curator.spec
# Produces dist/Fellowship Curator/ (Windows/Linux) or dist/Fellowship Curator.app (macOS).
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

APP_NAME = "Fellowship Curator"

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

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    console=False,
    # icon="icon.ico",  # add once there is an icon (use .icns on macOS)
)
coll = COLLECT(exe, a.binaries, a.datas, name=APP_NAME)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name=f"{APP_NAME}.app",
        bundle_identifier="com.fellowshipcurator.app",
        info_plist={"NSHighResolutionCapable": True},
    )
