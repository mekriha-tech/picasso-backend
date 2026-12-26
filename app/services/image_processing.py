"""Validates an uploaded image and produces the stored derivatives.

Pure bytes-in / bytes-out, no storage and no database, so it is easy to test.

Rules:
- The bytes must decode as a real JPEG, PNG or WebP. The client's Content-Type and the
  filename are never consulted.
- Size and pixel-count limits are checked before the pixels are decoded (decompression bombs).
- Output is re-encoded from the decoded pixels, which drops EXIF/GPS and every other metadata
  block. Only the colour profile (ICC) is carried over so colours stay accurate.
- A full-size derivative (long edge <= 1600px) and a preview (long edge <= 800px) are produced,
  both as WebP. Images are never upscaled. 1600px is the public size cap: nobody should be able
  to download a print-quality copy from the site.
- When an artist name is given, the full image carries a faint repeated diagonal "(c) <name> .
  Canvico" mark and the preview a small corner mark, baked into the pixels, plus a minimal
  copyright tag (EXIF Copyright and an XMP rights block with a URL). Nothing else is written:
  no GPS, no camera data. Without a name (avatars) there is no mark and no metadata at all.
- Protected images also carry an invisible forensic mark in the pixels (app/services/forensic_mark.py:
  an opaque random id that survives re-saving, resizing and light crops) and the result includes a
  64-bit perceptual hash. The caller stores both in image_fingerprints (issue #111).
- The watermark font is DejaVu Sans (Bitstream Vera licence, which allows bundling and
  redistribution; see app/assets/fonts/DEJAVU-LICENSE.txt).
"""
import io
import math
import re
import unicodedata
import warnings
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps, UnidentifiedImageError

from app.services import forensic_mark, perceptual_hash

MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_PIXELS = 40_000_000
FULL_MAX_EDGE = 1600  # public full-size cap (was 2400; see issue #108)
PREVIEW_MAX_EDGE = 800
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}
OUTPUT_CONTENT_TYPE = "image/webp"
FULL_QUALITY = 85
PREVIEW_QUALITY = 80

FONT_PATH = Path(__file__).resolve().parent.parent / "assets" / "fonts" / "DejaVuSans.ttf"
COPYRIGHT_URL = "https://canvico.com"
BRAND = "Canvico"
MAX_NAME_CHARS = 60
FULL_MARK_OPACITY = 0.05  # default strength of the full-image mark (the admin may raise it per image)
# centre of each mark as (fraction of width, fraction of height); three, none in the middle
FULL_MARK_PLACEMENTS = ((0.27, 0.20), (0.73, 0.80), (0.27, 0.80))
FULL_MARK_ANGLE = 30  # degrees, rising to the right
PREVIEW_MARK_OPACITY = 0.6  # small corner mark on the preview

INVALID_IMAGE_MESSAGE = "That file is not a valid JPEG, PNG or WebP image."
TOO_LARGE_MESSAGE = "Image is too large. The maximum size is 15 MB."
TOO_MANY_PIXELS_MESSAGE = "Image dimensions are too large. The maximum is 40 megapixels."


class InvalidImageError(Exception):
    pass


class ImageTooLargeError(Exception):
    pass


@dataclass(frozen=True)
class ProcessedImage:
    full: bytes
    preview: bytes
    width: int
    height: int
    content_type: str = OUTPUT_CONTENT_TYPE
    mark_id: str | None = None  # 12 hex characters of the invisible mark; None when not protected
    phash: str | None = None  # 16 hex characters, perceptual hash of the stored full image


@lru_cache(maxsize=16)
def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_PATH), size)


@lru_cache(maxsize=None)
def _glyph(ch: str) -> bytes:
    canvas = Image.new("L", (64, 64), 0)
    ImageDraw.Draw(canvas).text((8, 8), ch, font=_font(32), fill=255)
    return canvas.tobytes()


def _supported(ch: str) -> bool:
    """True when the bundled font has a glyph for `ch` (missing ones render as the same box)."""
    return ch.isspace() or _glyph(ch) != _glyph("\U0010fffe")


def clean_name(name: str | None) -> str:
    """Printable, single-spaced, length-capped, and without characters the bundled font cannot
    draw (those would show as empty boxes). Falls back to a generic label."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", name or "")
    text = "".join(ch for ch in text if _supported(ch))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_NAME_CHARS:
        text = text[: MAX_NAME_CHARS - 1].rstrip() + "\u2026"
    return text or "Artist"


def watermark_label(name: str | None) -> str:
    return f"\u00a9 {clean_name(name)} \u00b7 {BRAND}"


def _draw_mark(layer: Image.Image, xy, text: str, font, alpha: int, anchor="la") -> None:
    stroke = max(1, font.size // 16)
    ImageDraw.Draw(layer).text(
        xy, text, font=font, anchor=anchor,
        fill=(255, 255, 255, alpha), stroke_width=stroke, stroke_fill=(0, 0, 0, alpha),
    )


def _full_watermark(img: Image.Image, label: str, strength: float | None = None) -> Image.Image:
    """A few faint diagonal marks (FULL_MARK_PLACEMENTS), not a pattern over the whole picture.

    No white-with-black-outline text: each pixel under a letter is nudged a fixed number of grey
    levels (`strength`, default FULL_MARK_OPACITY, as if laid over mid-grey) towards white where the picture is dark
    around it and towards black where it is light, so it is equally faint on dark, grey and light
    art. Which way is decided from the blurred local brightness. Memory: one single-channel mask
    plus a small low-resolution brightness map, then the pixels in 64-row bands."""
    w, h = img.size
    size = max(18, round(max(w, h) / 30))
    font = _font(size)
    tw, th = math.ceil(font.getlength(label)), size * 2
    text = Image.new("L", (tw + size, th), 0)
    ImageDraw.Draw(text).text((size // 2, th // 2), label, font=font, anchor="lm", fill=255)
    text = text.rotate(FULL_MARK_ANGLE, resample=Image.Resampling.BICUBIC, expand=True)
    mask = Image.new("L", (w, h), 0)
    for fx, fy in FULL_MARK_PLACEMENTS:
        pos = (round(w * fx - text.width / 2), round(h * fy - text.height / 2))
        mask.paste(ImageChops.lighter(mask.crop((*pos, pos[0] + text.width, pos[1] + text.height)), text), pos)

    # local brightness at 1/8 resolution, blurred over about a letter height, scaled back up
    small = img.convert("RGB").convert("L").resize((max(1, w // 8), max(1, h // 8)), Image.Resampling.BOX)
    small = small.filter(ImageFilter.GaussianBlur(max(1.0, size / 16)))
    local = np.asarray(small.resize((w, h), Image.Resampling.BILINEAR))
    step = (FULL_MARK_OPACITY if strength is None else strength) * 128  # grey levels: what that opacity of white does over mid-grey
    rgb = np.array(img.convert("RGB"))  # writable copy
    cover = np.asarray(mask)
    for y0 in range(0, h, 64):
        y1 = min(h, y0 + 64)
        c = cover[y0:y1]
        if not c.any():
            continue
        shift = np.where(local[y0:y1] < 128, 1.0, -1.0) * (c / 255.0) * step
        rgb[y0:y1] = np.clip(np.rint(rgb[y0:y1] + shift[..., None]), 0, 255).astype(np.uint8)
    out = Image.fromarray(rgb)
    if img.mode == "RGBA":
        out.putalpha(img.getchannel("A"))
    return out


def _preview_watermark(img: Image.Image, label: str) -> Image.Image:
    w, h = img.size
    size = max(11, round(min(w, h) / 28))
    font = _font(size)
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    margin = max(6, size // 2)
    _draw_mark(layer, (w - margin, h - margin), label, font, round(255 * PREVIEW_MARK_OPACITY), "rd")
    return Image.alpha_composite(img.convert("RGBA"), layer).convert(
        img.mode if img.mode in ("RGB", "RGBA") else "RGB"
    )


def _copyright_metadata(label: str) -> tuple[bytes, bytes]:
    """EXIF (Copyright only) and an XMP packet (rights text + URL only)."""
    # EXIF ASCII fields cannot hold the (c) sign or accented letters, so EXIF gets a plain-ASCII
    # form; XMP (UTF-8) carries the exact label.
    ascii_label = (
        unicodedata.normalize("NFKD", label.replace("\u00a9", "(c)").replace("\u00b7", "-"))
        .encode("ascii", "ignore").decode()
    )
    exif = Image.Exif()
    exif[0x8298] = re.sub(r"\s+", " ", ascii_label).strip()
    xmp = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:xmpRights="http://ns.adobe.com/xap/1.0/rights/" xmpRights:Marked="True" '
        f"xmpRights:WebStatement={quoteattr(COPYRIGHT_URL)}>"
        f'<dc:rights><rdf:Alt><rdf:li xml:lang="x-default">{escape(label)}</rdf:li></rdf:Alt>'
        "</dc:rights></rdf:Description></rdf:RDF></x:xmpmeta>"
    )
    return exif.tobytes(), xmp.encode("utf-8")


def _encode(
    img: Image.Image, max_edge: int, quality: int, icc_profile: bytes | None,
    label: str | None = None, mark=None, mark_id: bytes | None = None, want_hash: bool = False,
) -> tuple[bytes, tuple[int, int], str | None]:
    work = img.copy()
    work.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)  # only ever shrinks
    if label is not None:
        work = mark(work, label)
        if mark_id is not None:
            work = forensic_mark.embed(work, mark_id)  # rebinding frees the unmarked copy
    fingerprint = perceptual_hash.to_hex(perceptual_hash.phash(work)) if want_hash else None
    out = io.BytesIO()
    kwargs = {"quality": quality, "method": 4}
    if icc_profile:
        kwargs["icc_profile"] = icc_profile
    if label is not None:
        kwargs["exif"], kwargs["xmp"] = _copyright_metadata(label)
    work.save(out, format="WEBP", **kwargs)
    return out.getvalue(), work.size, fingerprint


def load_image(data: bytes) -> tuple[Image.Image, bytes | None]:
    """Validates and decodes an image (the same checks for uploads and for suspect images sent to
    the admin verifier): size, real JPEG/PNG/WebP format, pixel cap before decoding, full decode
    (so truncated or corrupt files fail), first frame only, orientation applied. Returns the
    RGB/RGBA image and its ICC profile. Raises InvalidImageError / ImageTooLargeError."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ImageTooLargeError(TOO_LARGE_MESSAGE)
    if not data:
        raise InvalidImageError(INVALID_IMAGE_MESSAGE)

    try:
        with warnings.catch_warnings():
            # Pillow warns (and raises at 2x) on very large images; we do our own explicit
            # check below and treat any bomb signal as a rejection.
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data))
            if img.format not in ALLOWED_FORMATS:
                raise InvalidImageError(INVALID_IMAGE_MESSAGE)
            width, height = img.size
            if width < 1 or height < 1:
                raise InvalidImageError(INVALID_IMAGE_MESSAGE)
            if width * height > MAX_PIXELS:
                raise ImageTooLargeError(TOO_MANY_PIXELS_MESSAGE)
            img.load()  # full decode; raises on truncated/corrupt data
            img.seek(0)  # animated images: first frame only
            icc_profile = img.info.get("icc_profile")
            img = ImageOps.exif_transpose(img)  # bake in orientation before EXIF is dropped
            if img.mode == "P" or "transparency" in img.info:
                img = img.convert("RGBA")
            elif img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
    except (InvalidImageError, ImageTooLargeError):
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ImageTooLargeError(TOO_MANY_PIXELS_MESSAGE)
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError):
        raise InvalidImageError(INVALID_IMAGE_MESSAGE)
    return img, icc_profile


def process_image(
    data: bytes, artist_name: str | None = "", *, protect: bool = True, mark_id: bytes | None = None,
    strength: float | None = None,
) -> ProcessedImage:
    """Protected by default: watermark, copyright tag, invisible mark and perceptual hash, using
    `artist_name` (blank reads "Artist"). Only an explicit `protect=False` (avatars) skips all of
    them, so a caller that forgets the arguments cannot publish an unmarked artwork.
    `mark_id` (6 bytes) is random unless the caller supplies one. `strength` is that of the full
    image's visible mark; the preview's corner mark does not depend on it."""
    img, icc_profile = load_image(data)

    label = watermark_label(artist_name) if protect else None
    if protect and mark_id is None:
        mark_id = forensic_mark.new_mark_id()
    if not protect:
        mark_id = None
    full, size, fingerprint = _encode(
        img, FULL_MAX_EDGE, FULL_QUALITY, icc_profile, label, partial(_full_watermark, strength=strength), mark_id,
        want_hash=protect
    )
    preview, _, _ = _encode(
        img, PREVIEW_MAX_EDGE, PREVIEW_QUALITY, icc_profile, label, _preview_watermark, mark_id
    )
    return ProcessedImage(
        full=full, preview=preview, width=size[0], height=size[1],
        mark_id=mark_id.hex() if mark_id else None, phash=fingerprint,
    )


def render_full_preview(data: bytes, artist_name: str | None, strength: float) -> bytes:
    """The full image as it would look at `strength`, for the admin to judge before applying.
    No invisible mark: nothing is registered for a picture that is never published."""
    img, icc_profile = load_image(data)
    full, _, _ = _encode(
        img, FULL_MAX_EDGE, FULL_QUALITY, icc_profile, watermark_label(artist_name),
        partial(_full_watermark, strength=strength),
    )
    return full
