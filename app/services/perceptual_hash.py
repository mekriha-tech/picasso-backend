"""64-bit perceptual hash (pHash) for the image fingerprint registry (issue #111).

The image is reduced to 32x32 grey by area averaging, a 2-D DCT is taken and the 8x8 lowest
frequencies are compared with their median. Visually the same picture gives (almost) the same 64
bits after resizing, JPEG/WebP/PNG re-save, small colour changes and light crops; unrelated
pictures differ in about 32 bits on average. Hamming distance is the measure of difference.

This is a similarity hint, not proof. The invisible mark (forensic_mark.py) is the proof.
"""
import math
from functools import lru_cache

import numpy as np
from PIL import Image

ALGORITHM = "phash64-v1"
SIZE = 32
LOW = 8
CLOSE = 8  # distance at or below this: the same picture, practically
POSSIBLE = 14  # up to this: similar enough to look at, not to rely on


@lru_cache(maxsize=1)
def _dct_matrix() -> np.ndarray:
    k = np.arange(SIZE)[:, None]
    n = np.arange(SIZE)[None, :]
    return np.cos(math.pi * (n + 0.5) * k / SIZE).astype(np.float64)


def phash(img: Image.Image) -> int:
    gray = img.convert("L").resize((SIZE, SIZE), Image.Resampling.BOX)
    pixels = np.asarray(gray, dtype=np.float64)
    dct = _dct_matrix() @ pixels @ _dct_matrix().T
    low = dct[:LOW, :LOW].ravel()
    median = np.median(low[1:])  # the DC term would skew the median
    bits = (low > median).astype(np.uint8)
    return int.from_bytes(np.packbits(bits).tobytes(), "big")


def variants(img: Image.Image) -> dict[str, int]:
    """Hash of the image and of its mirrored / rotated versions, to match a suspect copy that was
    flipped or turned. Keys name the transform applied to the suspect."""
    T = Image.Transpose
    out = {"as is": phash(img)}
    for name, op in (
        ("mirrored", T.FLIP_LEFT_RIGHT), ("rotated 90", T.ROTATE_90), ("rotated 180", T.ROTATE_180),
        ("rotated 270", T.ROTATE_270),
    ):
        out[name] = phash(img.transpose(op))
    return out


def to_hex(value: int) -> str:
    return f"{value:016x}"


def from_hex(text: str) -> int:
    return int(text, 16)


def distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def describe(dist: int) -> str:
    if dist <= CLOSE:
        return "very close"
    if dist <= POSSIBLE:
        return "possible"
    return "no match"
