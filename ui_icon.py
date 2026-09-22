"""PIL-drawn tray icon states for LazyPCUser (no image assets needed)."""
from __future__ import annotations

from PIL import Image, ImageDraw

_COLORS = {
    # (outer ring, inner face)
    "green": ((40, 167, 69), (230, 255, 235)),
    "amber": ((240, 173, 32), (255, 243, 205)),
    "red": ((220, 53, 69), (255, 235, 238)),
}


def draw_icon(state: str = "green", size: int = 64) -> Image.Image:
    ring, face = _COLORS.get(state, _COLORS["green"])
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    m = 4  # margin
    d.ellipse([m, m, size - m, size - m], fill=face, outline=ring, width=max(3, size // 10))
    # Simple "screen + cursor" motif: dark rounded bar and a pointer triangle.
    dark = (30, 36, 48, 255)
    d.rounded_rectangle([size * 0.22, size * 0.30, size * 0.66, size * 0.56],
                        radius=3, fill=dark)
    d.polygon([(size * 0.60, size * 0.52), (size * 0.80, size * 0.62),
               (size * 0.63, size * 0.78)], fill=dark)
    return img
