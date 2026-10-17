"""Regenerate packaging/icon.ico from the app icon PNG (run after changing the artwork).

    python packaging/make_icon.py
"""

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "src" / "fellowship_curator" / "resources" / "icon.png"
TARGET = ROOT / "packaging" / "icon.ico"
SIZES = [(16, 16), (20, 20), (24, 24), (32, 32), (40, 40), (48, 48), (64, 64), (128, 128),
         (256, 256)]


def main() -> None:
    image = Image.open(SOURCE).convert("RGBA")
    image.save(TARGET, format="ICO", sizes=SIZES)
    print(f"Wrote {TARGET} ({', '.join(f'{w}px' for w, _ in SIZES)})")


if __name__ == "__main__":
    main()
