"""Invisible forensic watermark (issue #111): proof that an image came from Canvico after the
metadata is gone ("Save as", re-upload, screenshot of the site image at full size).

What is embedded
----------------
Only an opaque payload: a version byte and a random 48-bit mark id (the row in
`image_fingerprints` that maps it to an artwork image), protected by a Reed-Solomon code
(7 data + 6 parity bytes = 104 bits, corrects 3 wrong bytes). No artist name, no email, no
readable text. Without the key the pixels reveal nothing, and the pattern cannot be computed to
be subtracted.

How it is embedded (spread spectrum on a periodic tile)
-------------------------------------------------------
Every payload bit and one synchronisation pattern own an orthonormal, band-limited pattern on a
127x127 tile (frequencies 0.05-0.18 cycles/pixel, i.e. wavelengths of 5.5 to 20 px, which survives
JPEG/WebP quantisation and 50% downscaling). The patterns are derived from a secret key with
SHAKE-256 and our own Gram-Schmidt, so they never depend on a numpy version. The sum
(+pattern for a 1 bit, -pattern for a 0 bit) is repeated over the whole image and added to the
luma only (the same small number added to R, G and B, so no colour shift). Typical amplitude is
~2 grey levels rms.

Detection (blind: needs only the key, not the original)
-------------------------------------------------------
Because the mark repeats with period 127 px, the image is "folded" onto one tile, which averages
the artwork itself away and keeps the mark. Edits are undone first:
- Crop: the folded tile is only circularly shifted; the shift is found by cross-correlating with
  the sync pattern.
- Resize: the repeat period of the mark shows up as a peak in the autocorrelation of the
  high-passed image; that gives the scale, which is then refined in 0.15% steps.
- Mirrored copies are tried too.
The payload bits are read by correlating the aligned tile with each bit pattern, the
Reed-Solomon code fixes stray bit errors, and a sync score (z-score of the cross-correlation
peak) plus the RS check make a false positive on an unmarked image practically impossible.

What it does not survive: see docs/STORAGE.md ("Invisible watermark") for measured numbers.
Rotation by an arbitrary angle, non-uniform stretching, heavy crops (below ~256 px or under about
a third of the image), a very low JPEG quality, and a determined attacker who averages many
images, adds noise or re-synthesises the picture can remove it. Screenshots at a smaller scale
often keep it. Nothing here can stop a copy; it only gives proof of origin.
"""
import hashlib
import itertools
import math
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from PIL import Image

from app.core.config import settings
from app.services import rs_code

SCHEME_VERSION = 1
TILE = 127  # prime-ish and not a multiple of 8 or 16, so JPEG/WebP block grids do not echo it
BAND = (0.05, 0.18)  # cycles per pixel
DATA_BYTES = 7  # version + 6 byte id
PARITY_BYTES = 6
N_BITS = (DATA_BYTES + PARITY_BYTES) * 8
MARK_ID_BYTES = 6
BIT_AMPLITUDE = 26.0  # coefficient per bit pattern (unit-energy patterns); ~2 grey levels rms total
SYNC_AMPLITUDE = 4.0 * BIT_AMPLITUDE
EMBED_BAND_ROWS = 64  # rows processed at a time while embedding: keeps the peak memory flat

# detection
MAX_ANALYSIS_EDGE = 2200
MIN_ANALYSIS_EDGE = 2 * TILE
MIN_SYNC_Z = 4.0
MAX_CORRECTED_BYTES = 2
SCALE_RANGE = (0.3, 2.3)
FINE_STEP = 0.0015
FINE_STEPS = (0, 1, -1, 2, -2, 3, -3)
MAX_SCALE_CANDIDATES = 4
MIN_PERIOD_Z = 4.5
HIGHPASS_RADIUS = 8
CHASE_BITS = 10  # least reliable bits whose flips are tried when the plain read fails
CHASE_MAX_FLIPS = 3
CHASE_MIN_SYNC_Z = 5.0


class MarkKeyError(Exception):
    pass


# ----------------------------------------------------------------------------- keys & patterns

def _configured_key() -> bytes | None:
    key = getattr(settings, "FORENSIC_MARK_KEY", None)
    return hashlib.sha256(b"canvico-forensic-mark/key/" + key.encode()).digest() if key else None


def _fallback_key() -> bytes:
    return hashlib.sha256(b"canvico-forensic-mark/derived/" + settings.SECRET_KEY.encode()).digest()


def embed_key() -> bytes:
    """Key for new marks: FORENSIC_MARK_KEY when set, else derived from SECRET_KEY."""
    return _configured_key() or _fallback_key()


def detect_keys() -> list[bytes]:
    """Keys tried when verifying: the dedicated key first, then the SECRET_KEY-derived one, so
    images marked before FORENSIC_MARK_KEY was introduced still verify."""
    keys = [k for k in (_configured_key(), _fallback_key()) if k]
    return list(dict.fromkeys(keys))


def key_fingerprint(key: bytes) -> str:
    """Short public label of a key (for the evidence file), not reversible to the key."""
    return hashlib.sha256(b"label/" + key).hexdigest()[:8]


def _normals(seed: bytes, n: int) -> np.ndarray:
    raw = hashlib.shake_256(seed).digest(8 * n)
    u = np.frombuffer(raw, dtype="<u4").astype(np.float64)
    u1, u2 = (u[0::2] + 0.5) / 2**32, (u[1::2] + 0.5) / 2**32
    return np.sqrt(-2.0 * np.log(u1)) * np.cos(2.0 * np.pi * u2)


def _band_frequencies() -> list[tuple[int, int]]:
    out = []
    half = TILE // 2
    for ky in range(0, half + 1):
        for kx in range(-half, half + 1):
            if ky == 0 and kx <= 0:
                continue
            if BAND[0] <= math.hypot(kx, ky) / TILE <= BAND[1]:
                out.append((kx, ky))
    return out


@dataclass(frozen=True)
class Patterns:
    sync: np.ndarray  # (TILE, TILE) float32, unit energy
    bits: np.ndarray  # (N_BITS, TILE*TILE) float32, unit energy rows
    sync_fft_conj: np.ndarray


@lru_cache(maxsize=4)
def patterns_for(key: bytes) -> Patterns:
    freqs = _band_frequencies()
    dims = 2 * len(freqs)
    count = N_BITS + 1
    raw = _normals(hashlib.sha256(b"patterns/v1/" + key).digest(), dims * count).reshape(dims, count)
    # modified Gram-Schmidt in float64: orthonormal columns, sign fixed by construction
    q = np.empty_like(raw)
    for j in range(count):
        v = raw[:, j].copy()
        for i in range(j):
            v -= np.dot(q[:, i], v) * q[:, i]
        v -= sum(np.dot(q[:, i], v) * q[:, i] for i in range(j))  # second pass: re-orthogonalise
        q[:, j] = v / np.linalg.norm(v)
    kx = np.array([f[0] for f in freqs])
    ky = np.array([f[1] for f in freqs])
    tiles = np.empty((count, TILE * TILE), dtype=np.float32)
    for j in range(count):
        spectrum = np.zeros((TILE, TILE), dtype=np.complex128)
        z = q[0::2, j] + 1j * q[1::2, j]
        spectrum[ky % TILE, kx % TILE] = z
        spectrum[(-ky) % TILE, (-kx) % TILE] = np.conj(z)
        tile = np.fft.ifft2(spectrum).real
        tiles[j] = (tile / np.linalg.norm(tile)).ravel()
    sync = tiles[0].reshape(TILE, TILE).copy()
    return Patterns(sync=sync, bits=tiles[1:].copy(), sync_fft_conj=np.conj(np.fft.rfft2(sync)))


# ----------------------------------------------------------------------------- payload

def new_mark_id() -> bytes:
    import secrets

    return secrets.token_bytes(MARK_ID_BYTES)


def encode_payload(mark_id: bytes) -> np.ndarray:
    """104 bits (0/1), MSB first, of version + id + Reed-Solomon parity."""
    if len(mark_id) != MARK_ID_BYTES:
        raise ValueError("mark id must be 6 bytes")
    code = rs_code.encode(bytes([SCHEME_VERSION]) + mark_id, PARITY_BYTES)
    return np.unpackbits(np.frombuffer(code, dtype=np.uint8))


def decode_payload(bits: np.ndarray) -> tuple[bytes, int] | None:
    """(mark id, corrected byte count) or None if the word is not a valid, current-version code."""
    code = np.packbits(bits.astype(np.uint8)).tobytes()
    try:
        data, corrected = rs_code.decode(code, PARITY_BYTES, MAX_CORRECTED_BYTES)
    except rs_code.RSDecodeError:
        return None
    if data[0] != SCHEME_VERSION:
        return None
    return data[1:], corrected


# ----------------------------------------------------------------------------- embedding

def _delta_tile(mark_id: bytes, key: bytes) -> np.ndarray:
    pats = patterns_for(key)
    signs = encode_payload(mark_id).astype(np.float32) * 2.0 - 1.0
    tile = (signs * BIT_AMPLITUDE) @ pats.bits + SYNC_AMPLITUDE * pats.sync.ravel()
    return tile.reshape(TILE, TILE).astype(np.float32)


MASK_BLOCK = 16
MASK_MIN, MASK_MAX = 0.4, 1.5  # strength relative to the base amplitude
MASK_OFFSET, MASK_SLOPE = 0.3, 1 / 14.0


def _strength_grid(arr: np.ndarray) -> np.ndarray:
    """Coarse map (one value per 16x16 block) of how much mark the picture can hide: flat areas
    (sky, plain backgrounds) get the least, textured areas the most. Computed from the picture
    before marking; the detector does not need it."""
    h, w = arr.shape[:2]
    gh, gw = -(-h // MASK_BLOCK), -(-w // MASK_BLOCK)
    sums = np.zeros((gh, gw), dtype=np.float64)
    squares = np.zeros((gh, gw), dtype=np.float64)
    counts = np.zeros((gh, gw), dtype=np.float64)
    for y0 in range(0, h, 256):  # a few rows at a time: no full-size float plane
        rows = arr[y0:y0 + 256, :, :3].mean(axis=2, dtype=np.float32)
        ph, pw = -(-rows.shape[0] // MASK_BLOCK) * MASK_BLOCK, gw * MASK_BLOCK
        valid = np.zeros((ph, pw), dtype=np.float32)
        valid[:rows.shape[0], :w] = 1.0
        padded = np.zeros((ph, pw), dtype=np.float32)
        padded[:rows.shape[0], :w] = rows
        by0 = y0 // MASK_BLOCK
        nb = ph // MASK_BLOCK
        view = lambda a: a.reshape(nb, MASK_BLOCK, gw, MASK_BLOCK).sum(axis=(1, 3))
        sums[by0:by0 + nb] += view(padded)
        squares[by0:by0 + nb] += view(padded * padded)
        counts[by0:by0 + nb] += view(valid)
    mean = sums / np.maximum(counts, 1)
    std = np.sqrt(np.maximum(squares / np.maximum(counts, 1) - mean * mean, 0.0))
    std = _box_axis(_box_axis(std.astype(np.float32), 1, 0), 1, 1)  # smooth between neighbours
    return np.clip(MASK_OFFSET + std * MASK_SLOPE, MASK_MIN, MASK_MAX).astype(np.float32)


def _strength_rows(grid: np.ndarray, y0: int, y1: int, width: int) -> np.ndarray:
    """Bilinear enlargement of the coarse map for rows y0..y1 (no full-size plane is built)."""
    gh, gw = grid.shape
    fy = np.clip((np.arange(y0, y1) + 0.5) / MASK_BLOCK - 0.5, 0, gh - 1)
    fx = np.clip((np.arange(width) + 0.5) / MASK_BLOCK - 0.5, 0, gw - 1)
    iy, ix = np.floor(fy).astype(int), np.floor(fx).astype(int)
    iy1, ix1 = np.minimum(iy + 1, gh - 1), np.minimum(ix + 1, gw - 1)
    wy, wx = (fy - iy)[:, None], (fx - ix)[None, :]
    top = grid[iy][:, ix] * (1 - wx) + grid[iy][:, ix1] * wx
    bottom = grid[iy1][:, ix] * (1 - wx) + grid[iy1][:, ix1] * wx
    return top * (1 - wy) + bottom * wy


def embed(
    img: Image.Image, mark_id: bytes, *, key: bytes | None = None, strength: float = 1.0, adaptive: bool = True
) -> Image.Image:
    """Returns a copy of an RGB/RGBA image carrying the mark. Works in bands of rows, so the
    extra memory is one copy of the pixels plus a few hundred KB. With `adaptive` the mark is
    weaker on flat areas and stronger on textured ones (where it is hidden by the picture)."""
    if img.mode not in ("RGB", "RGBA"):
        raise ValueError("embed needs an RGB or RGBA image")
    tile = _delta_tile(mark_id, key or embed_key()) * strength
    arr = np.array(img)
    height, width = arr.shape[:2]
    grid = _strength_grid(arr) if adaptive else None
    xs = np.arange(width) % TILE
    for y0 in range(0, height, EMBED_BAND_ROWS):
        y1 = min(height, y0 + EMBED_BAND_ROWS)
        ys = np.arange(y0, y1) % TILE
        delta = tile[ys[:, None], xs[None, :]]
        if grid is not None:
            delta = delta * _strength_rows(grid, y0, y1, width)
        delta = np.rint(delta).astype(np.int16)
        band = arr[y0:y1, :, :3].astype(np.int16)
        band += delta[:, :, None]
        np.clip(band, 0, 255, out=band)
        arr[y0:y1, :, :3] = band.astype(np.uint8)
    return Image.fromarray(arr, img.mode)


# ----------------------------------------------------------------------------- detection

@dataclass
class Detection:
    found: bool = False
    mark_id: str | None = None  # 12 hex characters
    version: int | None = None
    sync_score: float = 0.0  # z-score of the best synchronisation peak (higher = surer)
    corrected_bytes: int = 0  # Reed-Solomon corrections needed (0 = clean read)
    scale: float | None = None  # suspect size / embedded size, as estimated
    offset: tuple[int, int] | None = None  # circular shift of the tile (crop), pixels
    mirrored: bool = False
    bit_agreement: float = 0.0  # share of the 104 raw bits equal to the corrected codeword
    evaluations: int = 0
    reason: str = ""


def _box_axis(a: np.ndarray, r: int, axis: int) -> np.ndarray:
    n = a.shape[axis]
    pad = [(0, 0), (0, 0)]
    pad[axis] = (r, r)
    c = np.cumsum(np.pad(a, pad, mode="edge"), axis=axis, dtype=np.float64)
    zero_shape = list(c.shape)
    zero_shape[axis] = 1
    c = np.concatenate([np.zeros(zero_shape), c], axis=axis)
    size = 2 * r + 1
    hi = [slice(None), slice(None)]
    lo = [slice(None), slice(None)]
    hi[axis], lo[axis] = slice(size, size + n), slice(0, n)
    return ((c[tuple(hi)] - c[tuple(lo)]) / size).astype(np.float32)


def _highpass(a: np.ndarray) -> np.ndarray:
    """a minus its smooth background. The background is a box blur computed on an 8x reduced copy
    and enlarged again, which is about 20x cheaper than blurring at full size."""
    h, w = a.shape
    ph, pw = -(-h // 8) * 8, -(-w // 8) * 8
    padded = np.pad(a, ((0, ph - h), (0, pw - w)), mode="edge") if (ph, pw) != (h, w) else a
    coarse = padded.reshape(ph // 8, 8, pw // 8, 8).mean(axis=(1, 3), dtype=np.float32)
    coarse = _box_axis(_box_axis(coarse, 2, 0), 2, 1)
    background = Image.fromarray(coarse, "F").resize((pw, ph), Image.Resampling.BILINEAR)
    return a - np.asarray(background, dtype=np.float32)[:h, :w]


def _fold(a: np.ndarray) -> np.ndarray:
    h, w = a.shape
    ph, pw = -(-h // TILE) * TILE, -(-w // TILE) * TILE
    buf = np.zeros((ph, pw), dtype=np.float32)
    buf[:h, :w] = a
    tile = buf.reshape(ph // TILE, TILE, pw // TILE, TILE).sum(axis=(0, 2))
    cy = np.bincount(np.arange(h) % TILE, minlength=TILE).astype(np.float32)
    cx = np.bincount(np.arange(w) % TILE, minlength=TILE).astype(np.float32)
    return tile / np.maximum(np.outer(cy, cx), 1.0)


def _smooth_last_axis(p: np.ndarray, width: int) -> np.ndarray:
    c = np.cumsum(np.pad(p, ((0, 0), (width, width)), mode="edge"), axis=1, dtype=np.float64)
    c = np.concatenate([np.zeros((p.shape[0], 1)), c], axis=1)
    n = p.shape[1]
    return (c[:, 2 * width + 1:2 * width + 1 + n] - c[:, :n]) / (2 * width + 1)


def _period_candidates(highpassed: np.ndarray) -> list[float]:
    """Scales (suspect px per embedded px) suggested by repeats in the high-passed image.

    The spectrum of every row is whitened (divided by its own local average) before the
    autocorrelation is taken: otherwise the artwork's own low-frequency structure drowns the
    faint periodic mark. Peaks at a multiple of the period are tried at the fractions too."""
    lag_max = int(TILE * SCALE_RANGE[1]) + 20
    acc = np.zeros(lag_max + 1)
    for arr in (highpassed, highpassed.T):
        rows, cols = arr.shape
        nfft = 1 << int(math.ceil(math.log2(cols + lag_max)))
        power = np.zeros(nfft // 2 + 1)
        for r0 in range(0, rows, 128):
            f = np.fft.rfft(arr[r0:r0 + 128], n=nfft, axis=1)
            p = f.real ** 2 + f.imag ** 2
            power += (p / (_smooth_last_axis(p, nfft // 128) + 1e-6)).sum(axis=0)
        ac = np.fft.irfft(power, n=nfft)[: lag_max + 1]
        acc += ac / np.maximum(cols - np.arange(lag_max + 1), 1) / max(ac[0] / cols, 1e-9)
    lo = int(TILE * SCALE_RANGE[0])
    smooth = np.convolve(acc, np.ones(31) / 31, mode="same")
    detrended = (acc - smooth)[lo:lag_max - 10]
    sigma = 1.4826 * np.median(np.abs(detrended - np.median(detrended))) or 1e-9
    z = detrended / sigma
    peaks = [i for i in range(1, len(z) - 1) if z[i] >= MIN_PERIOD_Z and z[i] >= z[i - 1] and z[i] >= z[i + 1]]
    peaks.sort(key=lambda i: -z[i])
    chosen: list[int] = []
    for i in peaks:
        if all(abs(i - j) > 3 for j in chosen):
            chosen.append(i)
        if len(chosen) >= MAX_SCALE_CANDIDATES:
            break
    out: list[float] = []
    for i in chosen:
        y0, y1, y2 = z[i - 1], z[i], z[i + 1]
        denom = y0 - 2 * y1 + y2
        sub = 0.5 * (y0 - y2) / denom if denom else 0.0
        lag = lo + i + float(np.clip(sub, -1, 1))
        for divisor in (1, 2, 3):
            scale = lag / (TILE * divisor)
            if SCALE_RANGE[0] <= scale <= SCALE_RANGE[1] and all(abs(scale / o - 1) > 0.01 for o in out):
                out.append(scale)
    return out


class _Analysis:
    """One suspect image prepared for repeated scale tests."""

    def __init__(self, gray: Image.Image):
        self.gray = gray.convert("F")

    def resampled(self, scale: float) -> np.ndarray | None:
        w, h = self.gray.size
        nw, nh = max(1, round(w / scale)), max(1, round(h / scale))
        if min(nw, nh) < MIN_ANALYSIS_EDGE:
            return None
        img = self.gray if (nw, nh) == (w, h) else self.gray.resize((nw, nh), Image.Resampling.BICUBIC)
        return np.asarray(img, dtype=np.float32)


def _sync_peaks(folded: np.ndarray, pats: Patterns, count: int = 3) -> tuple[float, list[tuple[int, int]]]:
    surface = np.fft.irfft2(np.fft.rfft2(folded) * pats.sync_fft_conj, s=(TILE, TILE))
    z = (surface - surface.mean()) / (surface.std() or 1e-9)
    flat = z.ravel()
    order = np.argsort(flat)[::-1][:40]
    peaks: list[tuple[int, int]] = []
    for idx in order:
        dy, dx = divmod(int(idx), TILE)
        if all(min((dy - py) % TILE, (py - dy) % TILE) > 4 or min((dx - px) % TILE, (px - dx) % TILE) > 4
               for py, px in peaks):
            peaks.append((dy, dx))
        if len(peaks) >= count:
            break
    return float(flat[order[0]]), peaks


def _read_bits(coeffs: np.ndarray, soft: bool) -> tuple[bytes, int, np.ndarray] | None:
    """Payload from the 104 correlation values. If the plain read fails and `soft`, flips of the
    least reliable bits (smallest |correlation|) are tried, fewest flips first: a cheap form of
    soft-decision decoding that rescues faint marks. Every candidate still has to pass the
    Reed-Solomon check."""
    bits = (coeffs > 0).astype(np.uint8)
    decoded = decode_payload(bits)
    if decoded is not None or not soft:
        return (*decoded, bits) if decoded else None
    weak = np.argsort(np.abs(coeffs))[:CHASE_BITS]
    for flips in range(1, CHASE_MAX_FLIPS + 1):
        for combo in itertools.combinations(weak, flips):
            trial = bits.copy()
            trial[list(combo)] ^= 1
            decoded = decode_payload(trial)
            if decoded is not None:
                return (*decoded, bits)
    return None


def _try_decode(folded: np.ndarray, pats: Patterns, peaks, soft: bool = False) -> tuple[bytes, int, float, tuple[int, int]] | None:
    for dy, dx in peaks:
        aligned = np.roll(folded, (-dy, -dx), axis=(0, 1)).ravel()
        read = _read_bits(pats.bits @ aligned, soft)
        if read is None:
            continue
        mark_id, corrected, raw_bits = read
        clean = np.unpackbits(np.frombuffer(
            rs_code.encode(bytes([SCHEME_VERSION]) + mark_id, PARITY_BYTES), dtype=np.uint8))
        return mark_id, corrected, float((clean == raw_bits).mean()), (dy, dx)
    return None


def _evaluate(analysis: _Analysis, scale: float, pats: Patterns, state: Detection):
    arr = analysis.resampled(scale)
    state.evaluations += 1
    if arr is None:
        return None
    folded = _fold(_highpass(arr))
    z, peaks = _sync_peaks(folded, pats)
    state.sync_score = max(state.sync_score, z)
    if z < MIN_SYNC_Z:
        return None
    hit = _try_decode(folded, pats, peaks, soft=z >= CHASE_MIN_SYNC_Z)
    if hit is None:
        return None
    mark_id, corrected, agreement, offset = hit
    state.found, state.mark_id, state.version = True, mark_id.hex(), SCHEME_VERSION
    state.sync_score, state.corrected_bytes, state.bit_agreement = z, corrected, agreement
    state.scale, state.offset = scale, offset
    return state


def _prepare(img: Image.Image) -> Image.Image:
    gray = img.convert("L")
    long_edge = max(gray.size)
    if long_edge > MAX_ANALYSIS_EDGE:
        gray = gray.resize(
            (max(1, round(gray.width * MAX_ANALYSIS_EDGE / long_edge)),
             max(1, round(gray.height * MAX_ANALYSIS_EDGE / long_edge))),
            Image.Resampling.BICUBIC,
        )
    return gray


def detect(img: Image.Image, *, keys: list[bytes] | None = None, mirrored: bool = True) -> Detection:
    """Looks for the mark. Never modifies the image. Returns Detection(found=False, ...) when
    nothing valid is there."""
    result = Detection()
    gray = _prepare(img)
    if min(gray.size) < MIN_ANALYSIS_EDGE:
        result.reason = f"The image is too small to carry a readable mark (minimum {MIN_ANALYSIS_EDGE}px on each side)."
        return result
    orientations = [(False, gray)]
    if mirrored:
        orientations.append((True, gray.transpose(Image.Transpose.FLIP_LEFT_RIGHT)))
    candidates: list[float] | None = None
    for key in keys or detect_keys():
        pats = patterns_for(key)
        for flipped, g in orientations:
            analysis = _Analysis(g)
            if _evaluate(analysis, 1.0, pats, result):
                result.mirrored = flipped
                return result
            if candidates is None:
                base = analysis.resampled(1.0)
                candidates = _period_candidates(_highpass(base)) if base is not None else []
            for cand in candidates:
                for step in FINE_STEPS:
                    if _evaluate(analysis, cand * (1.0 + step * FINE_STEP), pats, result):
                        result.mirrored = flipped
                        return result
    result.reason = "No Canvico mark was found."
    return result
