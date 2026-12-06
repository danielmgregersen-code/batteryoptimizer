"""Draw the add-on's icon.png (256x256) and logo.png (500x200) with Pillow.

A sun, and a battery half full with a lightning bolt, on a dark blue rounded square. Drawn at 4x and
scaled down for smooth edges. Run from the add-on folder: python tools/make_icons.py
"""
import math
import os
import sys

from PIL import Image, ImageDraw, ImageFont

SS = 4                                   # supersampling
NAVY = (18, 38, 66, 255)
SUN = (255, 196, 36, 255)
BODY = (236, 242, 248, 255)
GREEN = (52, 199, 89, 255)
BOLT = (255, 214, 10, 255)
SHADOW = (10, 22, 40, 255)


def symbol(size: int, background: bool = True) -> Image.Image:
    """The square symbol at `size` px."""
    s = size * SS
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    u = s / 256.0                        # design units: a 256-unit square

    def box(x0, y0, x1, y1):
        return [x0 * u, y0 * u, x1 * u, y1 * u]

    if background:
        d.rounded_rectangle(box(0, 0, 256, 256), radius=52 * u, fill=NAVY)
    # the sun, top left, with rays
    cx, cy, r = 84, 82, 30
    for i in range(10):
        a = i * math.pi / 5
        x0, y0 = cx + math.cos(a) * (r + 10), cy + math.sin(a) * (r + 10)
        x1, y1 = cx + math.cos(a) * (r + 26), cy + math.sin(a) * (r + 26)
        d.line([x0 * u, y0 * u, x1 * u, y1 * u], fill=SUN, width=int(9 * u))
    d.ellipse(box(cx - r, cy - r, cx + r, cy + r), fill=SUN)
    # the battery, lower right: body, terminal, half charge
    bx0, by0, bx1, by1 = 112, 92, 214, 214
    d.rounded_rectangle(box(bx0 + 34, by0 - 14, bx1 - 34, by0 + 6), radius=6 * u, fill=BODY)
    d.rounded_rectangle(box(bx0, by0, bx1, by1), radius=18 * u, fill=BODY)
    d.rounded_rectangle(box(bx0 + 10, by0 + 10, bx1 - 10, by1 - 10), radius=11 * u, fill=SHADOW)
    d.rounded_rectangle(box(bx0 + 16, by0 + 60, bx1 - 16, by1 - 16), radius=7 * u, fill=GREEN)
    # the lightning bolt across the battery
    bolt = [(170, 104), (138, 160), (162, 160), (150, 204), (190, 142), (166, 142), (180, 104)]
    d.polygon([(x * u, y * u) for x, y in bolt], fill=BOLT, outline=SHADOW)
    return img.resize((size, size), Image.LANCZOS)


def font(px: int):
    for name in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "LiberationSans-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    return ImageFont.load_default()


def logo(width: int = 500, height: int = 200) -> Image.Image:
    """The symbol on the left and "Energy Planner" on the right, on a transparent background."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    sym = symbol(height - 24)
    img.alpha_composite(sym, (12, 12))
    d = ImageDraw.Draw(img)
    f = font(int(height * 0.24))
    x = height + 6
    d.text((x, height * 0.20), "Energy", font=f, fill=(255, 196, 36, 255))
    d.text((x, height * 0.50), "Planner", font=f, fill=(52, 199, 89, 255))
    return img


def main(out_dir: str = "."):
    symbol(256).save(os.path.join(out_dir, "icon.png"), optimize=True)
    logo().save(os.path.join(out_dir, "logo.png"), optimize=True)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else ".")
