"""process_image gives every protected image an invisible mark and a perceptual hash (issue #111)."""
import io

from PIL import Image

from app.services import forensic_mark as fm
from app.services import image_processing as ip
from app.services import perceptual_hash as ph
from tests.mark_helpers import textured, to_bytes


def decode(blob):
    return Image.open(io.BytesIO(blob)).convert("RGB")


def test_protected_output_carries_the_mark_in_full_and_preview():
    out = ip.process_image(to_bytes(textured(1200, 800)), "Ana Rao")
    assert out.mark_id and len(out.mark_id) == 12 and out.phash and len(out.phash) == 16
    for blob in (out.full, out.preview):
        d = fm.detect(decode(blob))
        assert d.found and d.mark_id == out.mark_id


def test_the_hash_describes_the_stored_full_image():
    out = ip.process_image(to_bytes(textured(1200, 800)), "Ana Rao")
    assert ph.distance(ph.from_hex(out.phash), ph.phash(decode(out.full))) <= 4


def test_a_supplied_mark_id_is_used_and_default_ids_are_random():
    src = to_bytes(textured(900, 600))
    fixed = ip.process_image(src, "A", mark_id=bytes.fromhex("0a0b0c0d0e0f"))
    assert fixed.mark_id == "0a0b0c0d0e0f"
    assert ip.process_image(src, "A").mark_id != ip.process_image(src, "A").mark_id


def test_avatars_get_no_mark_and_no_hash():
    out = ip.process_image(to_bytes(textured(600, 600)), protect=False)
    assert out.mark_id is None and out.phash is None
    assert not fm.detect(decode(out.full)).found


def test_the_payload_holds_no_artist_name_or_other_readable_data():
    out = ip.process_image(to_bytes(textured(900, 600)), "Ana Rao Unique Name")
    pixels = decode(out.full).tobytes()
    assert b"Ana" not in pixels and b"Rao" not in pixels and out.mark_id.encode() not in pixels


def test_load_image_applies_the_upload_checks():
    import pytest

    with pytest.raises(ip.InvalidImageError):
        ip.load_image(b"not an image")
    with pytest.raises(ip.ImageTooLargeError):
        ip.load_image(b"x" * (ip.MAX_UPLOAD_BYTES + 1))
