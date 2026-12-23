from pathlib import Path
from PIL import Image, ImageOps

SOURCE_DIR = Path(__file__).parent / "game-icon-uploads"
OUTPUT_DIR = Path(__file__).parent / "game-icons" / "uploaded"
SUPPORTED = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}

def convert_image(source: Path) -> Path:
    relative = source.relative_to(SOURCE_DIR)
    destination = (OUTPUT_DIR / relative).with_suffix(".webp")
    destination.parent.mkdir(parents=True, exist_ok=True)

    with Image.open(source) as image:
        image = ImageOps.exif_transpose(image)
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA" if "transparency" in image.info else "RGB")
        image.save(destination, "WEBP", quality=90, method=6)

    return destination

def main() -> None:
    if not SOURCE_DIR.exists():
        print(f"Upload folder does not exist: {SOURCE_DIR}")
        return

    sources = sorted(
        path for path in SOURCE_DIR.rglob("*")
        if path.is_file() and path.suffix.lower() in SUPPORTED
    )
    if not sources:
        print("No supported images to convert.")
        return

    for source in sources:
        output = convert_image(source)
        print(f"{source} -> {output}")

if __name__ == "__main__":
    main()
