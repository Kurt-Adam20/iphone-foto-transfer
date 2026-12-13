"""Maak een nep-DCIM om de app zonder iPhone te testen (alleen Pillow nodig).

python tools/make_testdata.py <doelmap>
"""
import math
import os
import random
import sys
import time

from PIL import Image, ImageDraw, ImageFilter

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIF = True
except Exception:
    HEIF = False

PALETTES = [((30, 87, 153), (246, 160, 77)), ((47, 107, 58), (232, 225, 196)), ((192, 57, 43), (249, 231, 159)),
            ((11, 57, 84), (135, 195, 143)), ((93, 64, 55), (255, 204, 128)), ((20, 40, 70), (240, 240, 235))]


def scene(seed, size=(1200, 900)):
    rnd = random.Random(seed)
    a, b = PALETTES[seed % len(PALETTES)]
    im = Image.new("RGB", size)
    px = im.load()
    w, h = size
    ang = rnd.random() * math.pi
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            t = ((x * math.cos(ang) + y * math.sin(ang)) / (w + h) + 0.5) % 1
            c = tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))
            px[x, y] = c
            if x + 1 < w:
                px[x + 1, y] = c
            if y + 1 < h:
                px[x, y + 1] = c
                if x + 1 < w:
                    px[x + 1, y + 1] = c
    d = ImageDraw.Draw(im)
    for _ in range(3):
        r = rnd.randint(60, 220)
        cx, cy = rnd.randint(0, w), rnd.randint(0, h)
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=tuple(min(255, v + 40) for v in b))
    return im.filter(ImageFilter.GaussianBlur(3))


def main(out):
    base = time.mktime((2026, 6, 1, 12, 0, 0, 0, 0, -1))
    d1 = os.path.join(out, "DCIM", "100APPLE")
    os.makedirs(d1, exist_ok=True)
    n = 0
    for i in range(30):
        p = os.path.join(d1, f"IMG_{4000 + i}." + ("HEIC" if HEIF and i % 5 == 0 else "JPG"))
        scene(i).save(p, quality=85)
        t = base + i * 86400 * 5
        os.utime(p, (t, t))
        n += 1
    # reeks van bijna gelijke foto's binnen een paar seconden
    for k in range(3):
        p = os.path.join(d1, f"IMG_{4100 + k}.JPG")
        scene(99).filter(ImageFilter.GaussianBlur(k * 2)).save(p, quality=85)
        os.utime(p, (base + 200 * 86400 + k, base + 200 * 86400 + k))
    # exacte kopie
    src = os.path.join(d1, "IMG_4003.JPG")
    dup = os.path.join(d1, "IMG_4203.JPG")
    with open(src, "rb") as a, open(dup, "wb") as b:
        b.write(a.read())
    os.utime(dup, (base + 201 * 86400,) * 2)
    # screenshot
    p = os.path.join(d1, "IMG_4300.PNG")
    Image.new("RGB", (1170, 2532), (245, 245, 247)).save(p)
    os.utime(p, (base + 202 * 86400,) * 2)
    print(f"testdata in {out}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "testdata")
