"""Originals over the provider's per-file limit are compressed before storing. Fakes only."""
import io
import json
import random

import pytest
from PIL import Image, ImageCms

from app.main import app
from app.services import artist_applications, image_processing, originals
from app.services.storage import CloudinaryStorage, R2Storage, S3Storage
from tests.test_originals import (  # noqa: F401  (fixtures)
    add, client, draft_application, login, mk_user, original_url, rows, setup_artwork, store,
    upload_work, with_application,
)
from app.models.application_work import ApplicationWork
from app.models.artist_application import ApplicationStatus
from app.models.artwork_image import ArtworkImage

LIMIT = 200_000
ICC = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def noise(mode="RGB", size=(600, 400), seed=1):
    bands = len(Image.new(mode, (1, 1)).getbands())
    data = random.Random(seed).randbytes(size[0] * size[1] * bands)
    return Image.frombytes(mode, size, data)


def encode(img, fmt, **kw):
    buf = io.BytesIO()
    img.save(buf, format=fmt, **kw)
    return buf.getvalue()


def big_jpeg(size=(900, 600), orientation=None, gps=False, icc=ICC):
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    if gps:
        exif[0x8825] = {1: "N", 2: (12.0, 34.0, 56.0)}
    data = encode(noise(size=size), "JPEG", quality=100, subsampling=0, exif=exif.tobytes(), icc_profile=icc)
    assert len(data) > LIMIT
    return data


def opened(data):
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


def test_only_cloudinary_has_a_per_file_limit():
    assert CloudinaryStorage.private_max_bytes == 10 * 1024 * 1024
    assert S3Storage.private_max_bytes is None and R2Storage.private_max_bytes is None


@pytest.mark.parametrize("limit", [None, 10 * 1024 * 1024])
def test_a_file_within_the_limit_is_untouched(limit):
    data = big_jpeg()
    out = originals.prepare(data, limit)
    assert out.data == data and out.compressed_from is None


def test_large_jpeg_keeps_dimensions_and_profile():
    data = big_jpeg()
    out = originals.prepare(data, len(data) // 2)
    assert len(out.data) <= len(data) // 2 * originals.LIMIT_MARGIN
    assert (out.ext, out.content_type) == ("jpg", "image/jpeg")
    assert (out.width, out.height) == (900, 600)
    assert opened(out.data).info["icc_profile"] == ICC
    assert out.compressed_from == len(data)


def test_downscales_only_when_quality_alone_is_not_enough():
    out = originals.prepare(big_jpeg(), 60_000)
    assert len(out.data) <= 60_000
    img = opened(out.data)
    assert img.size == (out.width, out.height) and img.width < 900
    assert abs(img.width / img.height - 1.5) < 0.02


def test_orientation_is_applied_and_gps_is_gone():
    out = originals.prepare(big_jpeg(orientation=6, gps=True), LIMIT)
    img = opened(out.data)
    assert img.size == (out.width, out.height) and img.height > img.width
    assert img.getexif().get(0x0112, 1) == 1
    assert not img.getexif().get_ifd(0x8825)


def test_transparent_png_becomes_webp_and_keeps_alpha():
    img = noise("RGBA")
    img.putalpha(Image.linear_gradient("L").resize(img.size))
    data = encode(img, "PNG", icc_profile=ICC)
    out = originals.prepare(data, len(data) // 2)
    result = opened(out.data)
    assert (out.ext, out.content_type, result.format) == ("webp", "image/webp", "WEBP")
    assert result.mode == "RGBA" and result.getchannel("A").getextrema()[0] < 10
    assert result.info["icc_profile"] == ICC and len(out.data) <= len(data) // 2


def test_a_very_large_transparent_picture_is_capped_to_bound_memory(monkeypatch):
    monkeypatch.setattr(originals, "_WEBP_MAX_PIXELS", 60_000)
    img = noise("RGBA")
    data = encode(img, "PNG")
    out = originals.prepare(data, len(data) // 2)
    assert (out.width, out.height) == (300, 200)


def test_opaque_png_becomes_jpeg():
    img = noise("RGBA")
    img.putalpha(255)
    data = encode(img, "PNG")
    out = originals.prepare(data, len(data) // 2)
    assert (out.ext, opened(out.data).mode) == ("jpg", "RGB")


@pytest.mark.parametrize("mode,expected", [("L", "L"), ("CMYK", "CMYK")])
def test_greyscale_and_cmyk_keep_their_colour_mode(mode, expected):
    data = encode(noise(mode), "JPEG", quality=100)
    out = originals.prepare(data, len(data) // 2)
    assert opened(out.data).mode == expected


def test_sixteen_bit_greyscale_is_scaled_not_clipped():
    img = Image.new("I;16", (600, 400), 30000)
    img.paste(noise("L", (600, 200)).convert("I").point(lambda v: v * 256).convert("I;16"), (0, 0))
    data = encode(img, "PNG")
    out = originals.prepare(data, len(data) // 2)
    result = opened(out.data)
    assert result.mode == "L" and abs(result.getpixel((result.width // 2, result.height * 3 // 4)) - 117) <= 2


def test_upload_stores_the_compressed_copy_and_marks_it(harness, store):
    store.private_max_bytes = store.private_limit = LIMIT
    aid = setup_artwork(harness)
    data = big_jpeg()
    img = add(harness, store, aid, data)
    [(stored, content_type)] = store.private_objects.values()
    assert len(stored) <= LIMIT and content_type == "image/jpeg"
    assert img.original_size_bytes == len(stored)
    assert img.original_compressed_from_bytes == len(data)
    assert img.original_storage_key.endswith(".jpg")


def test_display_copies_and_fingerprint_come_from_the_uploaded_file(harness, store, monkeypatch):
    seen = []
    real = image_processing.process_image
    monkeypatch.setattr(
        image_processing, "process_image", lambda data, *a: seen.append(data) or real(data, *a)
    )
    store.private_max_bytes = 60_000
    data = big_jpeg()
    img = add(harness, store, setup_artwork(harness), data)
    # everything public (and the mark and hash) is made from the upload, not the shrunken copy
    assert seen == [data] and img.original_compressed_from_bytes
    assert img.original_width_px < 900 and (img.width_px, img.height_px) == (900, 600)


def test_application_photo_and_its_approved_copy_are_marked(harness, store):
    store.private_max_bytes = LIMIT
    app_id = draft_application(harness)
    data = big_jpeg()
    work = with_application(
        harness, app_id,
        lambda s, a: artist_applications.upload_application_work_image(s, store, a, 0, data),
    )
    assert work.original_compressed_from_bytes == len(data)
    admin = mk_user(harness, is_admin=True)

    async def approve(s, a):
        a.status = ApplicationStatus.submitted
        await s.commit()
        await artist_applications.approve_application(s, a, admin)

    with_application(harness, app_id, approve)
    [image] = rows(harness, ArtworkImage)
    assert image.original_compressed_from_bytes == len(data)
    assert rows(harness, ApplicationWork)[0].original_compressed_from_bytes == len(data)


def test_admin_sees_the_marker_and_the_filename_prefix(harness, store, client):
    store.private_max_bytes = LIMIT
    aid = setup_artwork(harness)
    data = big_jpeg()
    img = add(harness, store, aid, data)
    mk_user(harness, is_admin=True)
    login(client)
    page = client.get(f"/admin/artworks/{aid}/edit").text
    assert f"Original compressed (was {len(data) / 1048576:.1f} MB)" in page
    r = client.get(original_url(aid, img.id))
    assert f'filename="compressed-original-{img.id}.jpg"' in r.headers["content-disposition"]
    assert "compressed" not in json.dumps(app.openapi()).lower()


def test_an_untouched_original_has_no_marker(harness, store, client):
    aid = setup_artwork(harness)
    img = add(harness, store, aid)
    mk_user(harness, is_admin=True)
    login(client)
    assert "Original compressed" not in client.get(f"/admin/artworks/{aid}/edit").text
    r = client.get(original_url(aid, img.id))
    assert "compressed-" not in r.headers["content-disposition"]
