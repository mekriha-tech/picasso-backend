"""Synthetic artwork-like images and edit helpers for the forensic mark tests (no real photos, no
network)."""
import io

import numpy as np
from PIL import Image


def textured(w=960, h=640, seed=3) -> Image.Image:
    """Multi-scale noise: soft washes down to fine grain, a stand-in for a painting."""
    rng = np.random.default_rng(seed)
    a = np.zeros((h, w, 3), np.float32)
    for sc, amp in ((200, 50), (60, 30), (20, 20), (6, 12), (2, 8)):
        for c in range(3):
            small = rng.standard_normal((h // sc + 2, w // sc + 2)).astype(np.float32)
            a[..., c] += np.asarray(Image.fromarray(small).resize((w, h), Image.BICUBIC)) * amp
    a -= a.min()
    a = a / a.max() * 255
    return Image.fromarray(a.astype(np.uint8))


def psnr(a: Image.Image, b: Image.Image) -> float:
    x, y = np.asarray(a, np.float32), np.asarray(b, np.float32)
    return float(10 * np.log10(255**2 / np.mean((x - y) ** 2)))


def reencode(img: Image.Image, fmt: str, quality: int | None = None) -> Image.Image:
    buf = io.BytesIO()
    kwargs = {"quality": quality} if quality else {}
    img.save(buf, fmt, **kwargs)
    buf.seek(0)
    return Image.open(buf).convert("RGB")


def scaled(img: Image.Image, factor: float) -> Image.Image:
    return img.resize((round(img.width * factor), round(img.height * factor)), Image.LANCZOS)


def cropped(img: Image.Image, fraction: float) -> Image.Image:
    w, h = int(img.width * fraction), int(img.height * fraction)
    x, y = int((img.width - w) * 0.26), int((img.height - h) * 0.42)
    return img.crop((x, y, x + w, y + h))


def to_bytes(img: Image.Image, fmt="PNG", **kw) -> bytes:
    buf = io.BytesIO()
    img.save(buf, fmt, **kw)
    return buf.getvalue()
