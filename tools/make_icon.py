"""Generates boarddesk/assets/boarddesk.ico + .png (the app logo).
Run: python tools/make_icon.py"""
import os
from PIL import Image, ImageDraw, ImageFilter

S = 1024                       # master canvas; downscaled for each icon size
OUT = os.path.join(os.path.dirname(__file__), "..", "boarddesk", "assets")


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(len(a)))


def hexc(h, a=255):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5)) + (a,)


def gradient(size, top, bottom):
    g = Image.new("RGBA", size)
    d = ImageDraw.Draw(g)
    for y in range(size[1]):
        d.line([(0, y), (size[0], y)], fill=lerp(top, bottom, y / size[1]))
    return g


def masked(img, box, radius):
    m = Image.new("L", img.size, 0)
    ImageDraw.Draw(m).rounded_rectangle(box, radius, fill=255)
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, (0, 0), m)
    return out


def draw():
    canvas = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # tile: dark rounded square with a subtle top-lit gradient + hairline border
    tile_box = (40, 40, S - 40, S - 40)
    tile = masked(gradient((S, S), hexc("#1d2330"), hexc("#0c0e13")), tile_box, 200)
    canvas.alpha_composite(tile)
    ImageDraw.Draw(canvas).rounded_rectangle(tile_box, 200, outline=hexc("#2e3542"), width=6)

    # glow behind the chip
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(glow).rounded_rectangle((300, 300, S - 300, S - 300), 80, fill=hexc("#4c8dff", 150))
    canvas.alpha_composite(glow.filter(ImageFilter.GaussianBlur(70)))

    d = ImageDraw.Draw(canvas)
    # pins: 3 per side
    pin = hexc("#8fb6ff")
    c0, c1 = 312, S - 312            # chip body edges
    for i in range(3):
        p = 400 + i * 112            # pin centre along the edge
        w = 34
        d.rounded_rectangle((p - w, 200, p + w, c0 + 20), 18, fill=pin)       # top
        d.rounded_rectangle((p - w, c1 - 20, p + w, S - 200), 18, fill=pin)   # bottom
        d.rounded_rectangle((200, p - w, c0 + 20, p + w), 18, fill=pin)       # left
        d.rounded_rectangle((c1 - 20, p - w, S - 200, p + w), 18, fill=pin)   # right

    # chip body: blue gradient
    body = masked(gradient((S, S), hexc("#6aa0ff"), hexc("#2f6fe6")), (c0, c0, c1, c1), 64)
    canvas.alpha_composite(body)

    # die: dark inset with a "data" chevron  > _  (reads as a dev / flashing tool)
    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle((388, 388, S - 388, S - 388), 36, fill=hexc("#0f1420"))
    d.line([(440, 452), (500, 512), (440, 572)], fill=hexc("#e7e9ee"), width=34, joint="curve")
    d.rounded_rectangle((528, 556, 590, 586), 12, fill=hexc("#3ccf8e"))     # green cursor
    # pin-1 marker
    d.ellipse((340, 340, 372, 372), fill=hexc("#0f1420", 170))
    return canvas


def main():
    os.makedirs(OUT, exist_ok=True)
    img = draw()
    img.resize((256, 256), Image.LANCZOS).save(os.path.join(OUT, "boarddesk.png"))
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    frames = [img.resize((s, s), Image.LANCZOS) for s in sizes]
    frames[-1].save(os.path.join(OUT, "boarddesk.ico"), sizes=[(s, s) for s in sizes],
                    append_images=frames[:-1])
    print("wrote", os.path.abspath(OUT))


if __name__ == "__main__":
    main()
