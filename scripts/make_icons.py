"""One-off icon generator for GrindSolve PWA icons (uses local Pillow only)."""

from pathlib import Path

from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ICONS_DIR = PROJECT_ROOT / "static" / "icons"


def draw_icon(size: int) -> Image.Image:
    """Draw a rounded dark square with a bold green 'G' at 4x supersampling."""
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded dark square background
    radius = int(s * 0.22)
    draw.rounded_rectangle(
        [0, 0, s - 1, s - 1],
        radius=radius,
        fill=(13, 17, 23, 255),
    )

    # Subtle inner border
    inset = int(s * 0.03)
    draw.rounded_rectangle(
        [inset, inset, s - 1 - inset, s - 1 - inset],
        radius=max(1, radius - inset),
        outline=(48, 54, 61, 255),
        width=max(2, int(s * 0.015)),
    )

    # Bold green geometric 'G': arc from 3 o'clock (0 deg) around to ~1:30 (318 deg)
    green = (46, 160, 67, 255)
    pad = int(s * 0.20)
    stroke = int(s * 0.13)
    bbox = [pad, pad, s - pad, s - pad]

    draw.arc(bbox, start=0, end=318, fill=green, width=stroke)

    # Horizontal crossbar of the 'G' joining cleanly at 3 o'clock
    cx = s // 2
    cy = s // 2
    bar_top = cy - stroke // 2
    bar_bottom = cy + stroke // 2
    bar_left = cx
    bar_right = s - pad - stroke // 2
    draw.rectangle([bar_left, bar_top, bar_right, bar_bottom], fill=green)

    # Round cap at the inner tip of the crossbar
    draw.ellipse(
        [bar_left - stroke // 2, bar_top, bar_left + stroke // 2, bar_bottom],
        fill=green,
    )

    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    for size in (192, 512):
        out_path = ICONS_DIR / f"icon-{size}.png"
        draw_icon(size).save(out_path, format="PNG")
        print(f"Saved {out_path}")


if __name__ == "__main__":
    main()
