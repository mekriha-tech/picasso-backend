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
from functools import lru_cache
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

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
FULL_MARK_OPACITY = 0.12  # faint diagonal repeat on the full image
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


def _full_watermark(img: Image.Image, label: str) -> Image.Image:
    """Repeated diagonal text over the whole image. Light fill with a dark outline, so it shows
    on both light and dark art, at low opacity so the artwork is not blurred or hidden.

    Drawn as two single-channel masks (glyphs, and their outline) instead of RGBA layers, which
    keeps the peak memory per upload to a few tens of MB."""
    w, h = img.size
    size = max(18, round(max(w, h) / 30))
    font = _font(size)
    stroke = max(1, size // 16)
    tw = math.ceil(font.getlength(label))
    cell_w, cell_h = tw + size * 3, size * 5
    side = math.ceil(math.hypot(w, h))
    glyphs = Image.new("L", (side, side), 0)
    outline = Image.new("L", (side, side), 0)
    draw_glyphs, draw_outline = ImageDraw.Draw(glyphs), ImageDraw.Draw(outline)
    alpha = round(255 * FULL_MARK_OPACITY)
    row = 0
    for y in range(-cell_h, side + cell_h, cell_h):
        offset = (row % 2) * cell_w // 2  # stagger rows so no column of gaps survives a crop
        for x in range(-cell_w + offset, side + cell_w, cell_w):
            draw_glyphs.text((x, y), label, font=font, anchor="la", fill=alpha)
            draw_outline.text(
                (x, y), label, font=font, anchor="la", fill=alpha, stroke_width=stroke, stroke_fill=alpha
            )
        row += 1
    left, top = (side - w) // 2, (side - h) // 2
    box = (left, top, left + w, top + h)
    glyphs = glyphs.rotate(FULL_MARK_ANGLE, resample=Image.Resampling.BICUBIC).crop(box)
    outline = outline.rotate(FULL_MARK_ANGLE, resample=Image.Resampling.BICUBIC).crop(box)
    ring = ImageChops.subtract(outline, glyphs)  # outline only, so the glyph interior stays light
    out = img.convert("RGBA")
    out.paste(Image.new("RGBA", (w, h), (0, 0, 0, 255)), (0, 0), ring)
    out.paste(Image.new("RGBA", (w, h), (255, 255, 255, 255)), (0, 0), glyphs)
    return out.convert(img.mode if img.mode in ("RGB", "RGBA") else "RGB")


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
    data: bytes, artist_name: str | None = "", *, protect: bool = True, mark_id: bytes | None = None
) -> ProcessedImage:
    """Protected by default: watermark, copyright tag, invisible mark and perceptual hash, using
    `artist_name` (blank reads "Artist"). Only an explicit `protect=False` (avatars) skips all of
    them, so a caller that forgets the arguments cannot publish an unmarked artwork.
    `mark_id` (6 bytes) is random unless the caller supplies one."""
    img, icc_profile = load_image(data)

    label = watermark_label(artist_name) if protect else None
    if protect and mark_id is None:
        mark_id = forensic_mark.new_mark_id()
    if not protect:
        mark_id = None
    full, size, fingerprint = _encode(
        img, FULL_MAX_EDGE, FULL_QUALITY, icc_profile, label, _full_watermark, mark_id, want_hash=protect
    )
    preview, _, _ = _encode(
        img, PREVIEW_MAX_EDGE, PREVIEW_QUALITY, icc_profile, label, _preview_watermark, mark_id
    )
    return ProcessedImage(
        full=full, preview=preview, width=size[0], height=size[1],
        mark_id=mark_id.hex() if mark_id else None, phash=fingerprint,
    )
