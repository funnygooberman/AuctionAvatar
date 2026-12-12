"""Draws the app icon: the website's logo (an indigo tile with a rising arrow), in the files each
system needs. The outputs are committed, so the build doesn't need this; run it after changing
the design:

    pip install pillow
    python companion/icons/make_icons.py

Writes, next to this file:
  AuctionAvatar.ico    Windows: the tile filling the square, every size Windows asks for
  AuctionAvatar.icns   macOS: Apple's icon grid (a smaller rounded square with a soft shadow)
  window.png           the window's title bar and taskbar icon (256 px)
  header-32/48/64.png  the logo in the window's header, for different screen scales

and the website's icons, in server/app/static/assets:
  favicon.svg, favicon.ico, apple-touch-icon.png
"""

import os

from PIL import Image, ImageDraw, ImageFilter

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(HERE, "..", "..", "server", "app", "static", "assets")
TOP, BOTTOM = (99, 102, 241), (67, 56, 202)  # indigo, as on the website (#6366f1 to #4338ca)
SCALE = 4  # draw large, then shrink, for smooth edges


def gradient(size: int) -> Image.Image:
    img = Image.new("RGB", (1, size))
    for y in range(size):
        t = y / max(1, size - 1)
        img.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(TOP, BOTTOM)))
    return img.resize((size, size))


def arrow(draw: ImageDraw.ImageDraw, box: tuple, width: float) -> None:
    """The website logo's arrow (SVG viewBox 0 0 24 24: M3 17l6-6 4 4 8-8, M14 7h7v7)."""
    x0, y0, side = box[0], box[1], box[2] - box[0]
    pt = lambda x, y: (x0 + x / 24 * side, y0 + y / 24 * side)
    w = round(width / 24 * side)
    for line in ([(3, 17), (9, 11), (13, 15), (21, 7)], [(14, 7), (21, 7), (21, 14)]):
        pts = [pt(*p) for p in line]
        draw.line(pts, fill="white", width=w, joint="curve")
        for x, y in pts:  # round caps and joins
            draw.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill="white")


def tile(size: int, inset: float, radius: float, glyph: float, shadow: bool, stroke: float = 2.6) -> Image.Image:
    """inset, radius, glyph: fractions of size for the tile's margin, corner radius and arrow box.
    stroke: the arrow's width in the logo's 24-unit grid."""
    big = size * SCALE
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    m = round(big * inset)
    rect = (m, m, big - m, big - m)
    r = round(big * radius)
    if shadow:
        sh = Image.new("RGBA", (big, big), (0, 0, 0, 0))
        off = round(big * 0.012)
        ImageDraw.Draw(sh).rounded_rectangle((m, m + off, big - m, big - m + off), r, fill=(0, 0, 0, 90))
        img = Image.alpha_composite(img, sh.filter(ImageFilter.GaussianBlur(big * 0.014)))
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle(rect, r, fill=255)
    fill = gradient(big).convert("RGBA")
    img.paste(fill, (0, 0), mask)
    g = big * glyph
    c = big / 2
    arrow(ImageDraw.Draw(img), (c - g / 2, c - g / 2, c + g / 2, c + g / 2), stroke)
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    # Windows: the tile fills the icon, like most Windows app icons. Small sizes are drawn on
    # their own with a bolder, bigger arrow, so it stays readable in the taskbar and title bar.
    def win_tile(size: int) -> Image.Image:
        small = size <= 24
        return tile(size, inset=0.02, radius=0.22, glyph=0.74 if small else 0.66 if size <= 48 else 0.62,
                    shadow=False, stroke=3.6 if small else 3.0 if size <= 48 else 2.6)

    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    win = win_tile(256)
    win.save(os.path.join(HERE, "AuctionAvatar.ico"), sizes=[(n, n) for n in sizes],
             append_images=[win_tile(n) for n in sizes[:-1]])
    win.save(os.path.join(HERE, "window.png"))
    for n in (32, 48, 64):
        win_tile(n).save(os.path.join(HERE, f"header-{n}.png"))
    # macOS: Apple's grid puts an 824 px rounded square in a 1024 px canvas, with a shadow.
    mac = tile(1024, inset=100 / 1024, radius=185 / 1024, glyph=0.5, shadow=True)
    mac.save(os.path.join(HERE, "AuctionAvatar.icns"))
    mac.save(os.path.join(HERE, "preview-mac.png"))

    # Website: an SVG for browsers that take one (sharp at any size), an .ico for the rest, and
    # a square for iPhone and iPad home screens (they round the corners themselves).
    os.makedirs(SITE, exist_ok=True)
    win_tile(48).save(os.path.join(SITE, "favicon.ico"), sizes=[(16, 16), (32, 32), (48, 48)],
                      append_images=[win_tile(16), win_tile(32)])
    tile(180, inset=0, radius=0, glyph=0.6, shadow=False).convert("RGB").save(
        os.path.join(SITE, "apple-touch-icon.png"))
    with open(os.path.join(SITE, "favicon.svg"), "w", encoding="utf-8") as f:
        f.write(FAVICON_SVG)
    print("Wrote AuctionAvatar.ico, AuctionAvatar.icns, window.png, header-*.png, preview-mac.png "
          "and the website's favicons")


FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#6366f1"/>
      <stop offset="1" stop-color="#4338ca"/>
    </linearGradient>
  </defs>
  <rect x="1" y="1" width="62" height="62" rx="14" fill="url(#g)"/>
  <g transform="translate(11 11) scale(1.75)" fill="none" stroke="#fff" stroke-width="2.9"
     stroke-linecap="round" stroke-linejoin="round">
    <path d="M3 17l6-6 4 4 8-8"/>
    <path d="M14 7h7v7"/>
  </g>
</svg>
"""


if __name__ == "__main__":
    main()
