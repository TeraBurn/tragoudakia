"""Draws icon.ico: a white music note on a coral-to-orange circle."""
from pathlib import Path
from PIL import Image, ImageDraw

S = 1024
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
grad = Image.new("RGBA", (S, S))
gd = ImageDraw.Draw(grad)
for y in range(S):  # top coral to bottom warm orange
    t = y / S
    gd.line([(0, y), (S, y)], fill=(int(232 - 20 * t), int(80 + 60 * t), int(60 - 30 * t), 255))
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).ellipse((24, 24, S - 24, S - 24), fill=255)
img.paste(grad, (0, 0), mask)
d = ImageDraw.Draw(img)
W = (255, 255, 255, 255)
# two note heads, two stems and a double beam
d.ellipse((250, 640, 450, 790), fill=W)
d.ellipse((590, 580, 790, 730), fill=W)
d.rectangle((410, 300, 455, 720), fill=W)
d.rectangle((750, 240, 795, 660), fill=W)
d.polygon([(410, 300), (795, 240), (795, 330), (410, 390)], fill=W)
out = Path(__file__).resolve().parent.parent / "icon.ico"
img.save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
img.resize((256, 256), Image.LANCZOS).save(out.with_suffix(".png"))
# Mac: icons there leave a margin around the artwork (about 82% of the canvas).
mac = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
mac.paste(img.resize((840, 840), Image.LANCZOS), (92, 92))
mac.save(out.with_suffix(".icns"))
print(out)
