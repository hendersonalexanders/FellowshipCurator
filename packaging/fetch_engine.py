"""Fetch the pinned llama.cpp engine (Vulkan build for Windows) into engine/ at the repo root.

    python packaging/fetch_engine.py            # download, verify, unpack
    python packaging/fetch_engine.py --zip X    # use an already-downloaded zip

The build copies engine/ next to the app's .exe; a source checkout finds it in place.
Only llama-server and the libraries it loads are kept (about 95 MB of the 107 MB).
To upgrade llama.cpp: change RELEASE and SHA256 below, rebuild, and re-run the speed check.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import shutil
import sys
import zipfile
from fnmatch import fnmatch
from pathlib import Path

import httpx

RELEASE = "b12847"
ASSET = f"llama-{RELEASE}-bin-win-vulkan-x64.zip"
URL = f"https://github.com/ggml-org/llama.cpp/releases/download/{RELEASE}/{ASSET}"
SHA256 = "f6eb269849e7417fb29236fa54a2ead43f34868ea0a11ed4882cf86086ebd896"

KEEP = [
    "llama-server.exe", "llama-server-impl.dll", "llama-common.dll", "llama.dll", "mtmd.dll",
    "ggml.dll", "ggml-base.dll", "ggml-cpu-*.dll", "ggml-vulkan.dll", "libomp.dll",
    "LICENSE*",
]

ROOT = Path(__file__).resolve().parent.parent
DEST = ROOT / "engine"
MARKER = DEST / "VERSION"
# llama.cpp's MIT license, kept in the repo so the build also works offline (with --zip).
LICENSE = Path(__file__).resolve().parent / "licenses" / "llama.cpp-LICENSE.txt"
# What engine/ must match: the release and the list of files kept. Changing either makes
# the next build unpack again instead of reusing a stale engine/.
STAMP = f"{RELEASE} " + hashlib.sha256("|".join(KEEP).encode()).hexdigest()[:12]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--zip", type=Path, help="use this zip instead of downloading")
    args = parser.parse_args()

    if MARKER.is_file() and MARKER.read_text(encoding="utf-8").strip() == STAMP:
        print(f"engine/ already has llama.cpp {RELEASE}")
        return 0

    if args.zip:
        data = args.zip.read_bytes()
    else:
        print(f"Downloading {URL}")
        data = httpx.get(URL, follow_redirects=True, timeout=300).raise_for_status().content
    digest = hashlib.sha256(data).hexdigest()
    if digest != SHA256:
        print(f"Checksum mismatch for {ASSET}: got {digest}, expected {SHA256}", file=sys.stderr)
        return 1

    if DEST.exists():
        shutil.rmtree(DEST)
    DEST.mkdir()
    kept = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            name = Path(info.filename).name
            if info.is_dir() or not any(fnmatch(name, pattern) for pattern in KEEP):
                continue
            (DEST / name).write_bytes(archive.read(info))
            kept += 1
    shutil.copyfile(LICENSE, DEST / "LICENSE-llama.cpp.txt")
    MARKER.write_text(STAMP + "\n", encoding="utf-8")

    missing = [p for p in KEEP if "*" not in p and not (DEST / p).is_file()]
    if missing:
        print(f"The zip is missing {', '.join(missing)}", file=sys.stderr)
        return 1
    size = sum(f.stat().st_size for f in DEST.iterdir()) / 1e6
    print(f"engine/: llama.cpp {RELEASE}, {kept} files, {size:.0f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
