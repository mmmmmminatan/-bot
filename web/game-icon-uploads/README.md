# Game icon uploads

Place PNG, JPG/JPEG, BMP, or TIFF game icon images in this folder.
You can create subfolders to organize them.

When the files are pushed to the `main` branch, GitHub Actions converts
each supported image to WebP and saves the result under:

`web/game-icons/uploaded/`

The original uploaded files remain here. Converted files use the same
filename with a `.webp` extension. For example:

`game-icon-uploads/sample.png` -> `game-icons/uploaded/sample.webp`

The conversion keeps transparency where present and uses WebP quality 90.
