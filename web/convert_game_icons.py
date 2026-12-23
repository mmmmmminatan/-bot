#!/usr/bin/env python3
"""Convert uploaded game icon images to optimized WebP files.

Usage:
    python web/convert_game_icons.py

By default, source images are read from:
    web/game-icon-uploads/

Converted files are written to:
    web/game-icons/uploaded/

Original files are never modified or deleted.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent
DEFAULT_SOURCE = ROOT / "game-icon-uploads"
DEFAULT_OUTPUT = ROOT / "game-icons" / "uploaded"
SUPPORTED_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}


def convert_images(source_dir: Path, output_dir: Path, quality: int) -> tuple[int, int]:
    if not source_dir.exists() or not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory does not exist: {source_dir}")

    output_dir.mkdir(parents=True, exist_ok=True)
    converted = 0
    skipped = 0

    for source_path in sorted(source_dir.iterdir()):
        if not source_path.is_file() or source_path.suffix.lower() not in SUPPORTED_SUFFIXES:
            continue

        output_path = output_dir / f"{source_path.stem}.webp"
        try:
            with Image.open(source_path) as opened:
                image = ImageOps.exif_transpose(opened)
                if image.mode not in ("RGB", "RGBA"):
                    image = image.convert("RGBA" if "transparency" in image.info else "RGB")
                image.save(
                    output_path,
                    format="WEBP",
                    quality=quality,
                    method=6,
                    optimize=True,
                )
            converted += 1
            print(f"Converted: {source_path.name} -> {output_path.name}")
        except (OSError, UnidentifiedImageError) as exc:
            skipped += 1
            print(f"Skipped: {source_path.name} ({exc})")

    return converted, skipped


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert game icon uploads to WebP.")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--quality", type=int, default=88)
    args = parser.parse_args()

    if not 1 <= args.quality <= 100:
        parser.error("--quality must be between 1 and 100")

    converted, skipped = convert_images(args.source, args.output, args.quality)
    print(f"Done. Converted: {converted}, skipped: {skipped}")
    return 0 if converted > 0 or skipped == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
