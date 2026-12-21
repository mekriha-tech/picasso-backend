"""Public size cap, baked-in watermark and the minimal copyright tag (issue #108)."""
import io

import pytest
from PIL import Image, ImageChops, ImageStat

from app.services import image_processing as ip
from tests.conftest import make_image_bytes


def diff_map(a: bytes, b: bytes, threshold=0) -> Image.Image:
    """L image: 255 where the two images differ by more than `threshold` (summed channels)."""
    ia, ib = (Image.open(io.BytesIO(x)).convert("RGB") for x in (a, b))
    d = ImageChops.difference(ia, ib)
    r, g, bl = d.split()
    total = ImageChops.add(ImageChops.add(r, g), bl)
    return total.point(lambda v: 255 if v > threshold else 0)


def changed(img: Image.Image, box) -> int:
    return img.crop(box).histogram()[255]


def mean_diff(a: bytes, b: bytes) -> float:
    ia, ib = (Image.open(io.BytesIO(x)).convert("RGB") for x in (a, b))
    return sum(ImageStat.Stat(ImageChops.difference(ia, ib)).mean) / 3


def test_size_caps_are_named_constants():
    assert ip.FULL_MAX_EDGE == 1600
    assert ip.PREVIEW_MAX_EDGE == 800


def test_large_image_is_capped_to_1600_and_800():
    out = ip.process_image(make_image_bytes("JPEG", size=(3000, 2000)), "Ana Rao")
    assert Image.open(io.BytesIO(out.full)).size == (1600, 1067)
    assert Image.open(io.BytesIO(out.preview)).size == (800, 533)
    assert (out.width, out.height) == (1600, 1067)


def test_small_image_is_never_upscaled():
    out = ip.process_image(make_image_bytes("PNG", size=(500, 400)), "Ana Rao")
    assert Image.open(io.BytesIO(out.full)).size == (500, 400)
    assert Image.open(io.BytesIO(out.preview)).size == (500, 400)


def test_full_is_watermarked_everywhere_and_preview_only_in_a_corner():
    src = make_image_bytes("PNG", size=(1200, 900), color=(120, 120, 120))
    # same invisible mark id in both, so only the visible watermark differs (issue #111)
    same_mark = b"\x01" * 6
    plain = ip.process_image(src, mark_id=same_mark)
    marked = ip.process_image(src, "Ana Rao", mark_id=same_mark)

    diff = diff_map(plain.full, marked.full)
    w, h = diff.size
    # repeated: marks in all four quadrants, not one blob
    for box in ((0, 0, w // 2, h // 2), (w // 2, 0, w, h // 2), (0, h // 2, w // 2, h), (w // 2, h // 2, w, h)):
        assert changed(diff, box) > 200
    # faint: artwork stays recognisable
    assert mean_diff(plain.full, marked.full) < 12

    pdiff = diff_map(plain.preview, marked.preview)
    pw, ph = pdiff.size
    assert changed(pdiff, (pw // 2, ph // 2, pw, ph)) > 50   # bottom-right corner marked
    assert changed(pdiff, (0, 0, pw, ph // 2)) == 0          # top half untouched
    assert changed(pdiff, (0, 0, pw // 4, ph)) == 0          # left quarter untouched


def test_watermark_readable_on_light_and_dark_art():
    for colour in ((250, 250, 250), (10, 10, 10)):
        src = make_image_bytes("PNG", size=(900, 700), color=colour)
        assert changed(diff_map(ip.process_image(src).full, ip.process_image(src, 'Ana Rao').full, 6), (0, 0, 900, 700)) > 500


def test_no_artist_name_means_no_watermark_and_no_metadata():
    out = ip.process_image(make_image_bytes("JPEG", exif=True), protect=False)
    img = Image.open(io.BytesIO(out.full))
    assert not img.getexif() and "xmp" not in img.info


def test_only_a_copyright_tag_and_url_survive_and_nothing_else():
    out = ip.process_image(make_image_bytes("JPEG", exif=True), "Ana Rao")
    for blob in (out.full, out.preview):
        img = Image.open(io.BytesIO(blob))
        exif = img.getexif()
        assert dict(exif) == {0x8298: "(c) Ana Rao - Canvico"}
        assert 0x8825 not in exif and 0x010F not in exif       # no GPS, no camera data
        xmp = img.info["xmp"].decode() if isinstance(img.info["xmp"], bytes) else img.info["xmp"]
        assert "© Ana Rao · Canvico" in xmp and ip.COPYRIGHT_URL in xmp
        assert "SecretCameraMaker" not in xmp and "GPS" not in xmp


def test_name_is_escaped_and_odd_characters_do_not_break_processing():
    out = ip.process_image(make_image_bytes("PNG"), 'A <b>&"x" 画家 \x00\n ' + "z" * 200)
    img = Image.open(io.BytesIO(out.full))
    assert img.format == "WEBP"
    xmp = img.info["xmp"]
    xmp = xmp.decode() if isinstance(xmp, bytes) else xmp
    assert "<b>" not in xmp and "\x00" not in xmp


def test_default_call_is_protected():
    out = ip.process_image(make_image_bytes("JPEG"))
    assert dict(Image.open(io.BytesIO(out.full)).getexif())[0x8298] == "(c) Artist - Canvico"


def test_blank_name_falls_back_to_generic_label():
    assert ip.watermark_label("   \n ") == "© Artist · Canvico"
    assert ip.watermark_label("Ana  Rao") == "© Ana Rao · Canvico"


def test_still_rejects_bad_input_with_a_name():
    with pytest.raises(ip.InvalidImageError):
        ip.process_image(b"nope", "Ana Rao")


# ---------- wired into the upload paths ----------

from tests.test_artwork_images_service import images, setup_artwork, upload  # noqa: E402
from tests.fakes import InMemoryStorage  # noqa: E402


def test_artwork_upload_is_watermarked_with_the_artists_name(harness):
    st, aid = InMemoryStorage(), setup_artwork(harness)
    img = upload(harness, st, aid, size=(1200, 900), color=(120, 120, 120))
    assert img.protected_at is not None
    plain = ip.process_image(make_image_bytes("JPEG", size=(1200, 900), color=(120, 120, 120)))
    stored_full = st.objects[img.storage_key][0]
    assert changed(diff_map(plain.full, stored_full), (0, 0, 1200, 900)) > 1000
    exif = dict(Image.open(io.BytesIO(stored_full)).getexif())
    assert exif[0x8298].startswith("(c) Artist ") and exif[0x8298].endswith(" - Canvico")
    assert Image.open(io.BytesIO(st.objects[img.preview_storage_key][0])).getexif()


def test_avatar_is_not_watermarked():
    import asyncio

    from app.services import artist_avatar

    st = InMemoryStorage()
    up = asyncio.run(artist_avatar.upload_avatar(st, make_image_bytes("PNG", size=(400, 400))))
    img = Image.open(io.BytesIO(st.objects[up.key][0]))
    assert not img.getexif() and "xmp" not in img.info
