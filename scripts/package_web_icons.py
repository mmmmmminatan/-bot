#!/usr/bin/env python3
"""Bundle all image/icon assets under web/ into one ZIP without changing originals."""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
OUT = WEB / "all-game-icons.zip"
CLASSIC_ROAD_ICON = "CCBD4B37-1B30-4507-B8BB-A179B801A8C4.png"
EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".ico"}

# Extract the original Classic Road lobby artwork from the existing bundle
# into web/ so the app can serve it as a normal standalone file.
if OUT.is_file():
    with ZipFile(OUT) as archive:
        match = next((name for name in archive.namelist()
                      if not name.endswith("/") and Path(name).name == CLASSIC_ROAD_ICON), None)
        if match:
            target = WEB / CLASSIC_ROAD_ICON
            target.write_bytes(archive.read(match))
            print(f"Restored standalone lobby icon: {target}")

files = sorted(
    p for p in WEB.rglob("*")
    if p.is_file() and p != OUT and p.suffix.lower() in EXTENSIONS
)
if not files:
    print("No loose icon/image files under web/; keeping existing archive unchanged.")
    raise SystemExit(0)

readme = [
    "MR Web - Icon & Image Asset Bundle",
    "",
    "This archive contains image/icon files found recursively under web/.",
    "Original relative paths are preserved. No source images were modified.",
    "",
    "Included files:",
    *[p.relative_to(WEB).as_posix() for p in files],
    "",
]
with ZipFile(OUT, "w", compression=ZIP_DEFLATED, compresslevel=6) as zf:
    zf.writestr("README.txt", "\n".join(readme))
    for path in files:
        zf.write(path, path.relative_to(WEB).as_posix())

print(f"Created {OUT} with {len(files)} image/icon files ({OUT.stat().st_size:,} bytes).")
