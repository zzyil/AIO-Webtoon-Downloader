"""Makes the Android launcher icon's artwork from the desktop app's icon.

Reads UI-source/build-resources/icon.png (the source of truth for both apps) and
writes app/src/main/res/mipmap-<density>/ic_launcher_foreground.png. Run it by
hand after the desktop icon changes, then commit the PNGs; Gradle does not call it:

    python android/make_launcher_icon.py        (needs Pillow and numpy)

The launcher cuts an adaptive icon to its own shape, so the desktop's rounded
square cannot be used as it is. It is split into this transparent artwork and
the gradient behind it, res/drawable/ic_launcher_background.xml. That file holds
the same two colours as GRADIENT_* below: change both together. The script fails
if the desktop background no longer matches them.

Scale: the desktop icon maps 1:1 onto the 72dp a launcher shows of the 108dp
canvas. At that size the artwork just fits the 66dp circle that every launcher
shape leaves visible; main() checks it.
"""
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

ANDROID = Path(__file__).resolve().parent
SOURCE = ANDROID.parent / "UI-source" / "build-resources" / "icon.png"
RES = ANDROID / "app" / "src" / "main" / "res"

GRADIENT_LEFT = (30, 11, 63)   # #1E0B3F
GRADIENT_RIGHT = (0, 0, 0)     # #000000

# 108dp at each density.
SIZES = {"mdpi": 108, "hdpi": 162, "xhdpi": 216, "xxhdpi": 324, "xxxhdpi": 432}

NOISE = 8  # colour distance from the gradient that still counts as background


def lift_artwork(icon: Image.Image) -> Image.Image:
    """The icon's artwork on transparency, its background gradient removed.

    Composited over the same gradient it gives the original back.
    """
    rgba = np.asarray(icon.convert("RGBA")).astype(float)
    rgb, inside = rgba[..., :3], rgba[..., 3] == 255
    t = np.linspace(0, 1, icon.width)[None, :, None]
    background = np.array(GRADIENT_LEFT) * (1 - t) + np.array(GRADIENT_RIGHT) * t

    distance = np.abs(rgb - background).max(axis=2) * inside
    corner = distance[: icon.height // 12]  # above the artwork: background only
    if corner.max() > NOISE:
        raise SystemExit("The desktop background changed: update GRADIENT_* and "
                         "ic_launcher_background.xml.")

    # An edge pixel is artwork mixed with background. Its share of artwork is its
    # distance relative to the solid artwork next to it.
    solid = Image.fromarray(distance.astype(np.uint8)).filter(ImageFilter.MaxFilter(7))
    solid = np.maximum(np.asarray(solid).astype(float), 1)
    alpha = np.where(distance > NOISE, np.clip(distance / solid, 0, 1), 0)
    # Flat artwork shades gently, so nearly solid means solid.
    alpha = np.where(alpha > 0.9, 1, alpha)
    colour = (rgb - (1 - alpha[..., None]) * background) / np.maximum(alpha, 1e-3)[..., None]
    out = np.dstack([np.clip(colour, 0, 255), alpha * 255])
    return Image.fromarray(out.round().astype(np.uint8), "RGBA")


def main() -> None:
    art = lift_artwork(Image.open(SOURCE))
    size = art.width

    ys, xs = np.nonzero(np.asarray(art)[..., 3] > 128)
    radius_dp = np.hypot(xs - size / 2, ys - size / 2).max() * 72 / size
    if radius_dp > 33:
        raise SystemExit(f"Artwork reaches {radius_dp:.1f}dp from the centre; "
                         "launchers may cut anything beyond 33dp.")

    canvas = Image.new("RGBA", (size * 108 // 72,) * 2)
    canvas.paste(art, ((canvas.width - size) // 2,) * 2)
    for density, pixels in SIZES.items():
        folder = RES / f"mipmap-{density}"
        folder.mkdir(parents=True, exist_ok=True)
        canvas.resize((pixels, pixels), Image.Resampling.LANCZOS).save(
            folder / "ic_launcher_foreground.png", optimize=True)
    print(f"artwork radius {radius_dp:.1f}dp of 33dp; wrote {len(SIZES)} densities")


if __name__ == "__main__":
    main()
