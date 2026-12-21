"""64-bit perceptual hash (issue #111): matches after resize and re-save, not for unrelated images."""
import numpy as np
import pytest
from PIL import Image

from app.services import perceptual_hash as ph
from tests.mark_helpers import cropped, reencode, scaled, textured


def blobs(seed, size=(960, 640)):
    """Pictures with real large-scale structure (a hash looks at the coarse layout)."""
    rng = np.random.default_rng(seed)
    img = Image.new("RGB", size, tuple(int(v) for v in rng.integers(30, 220, 3)))
    from PIL import ImageDraw

    draw = ImageDraw.Draw(img)
    for _ in range(12):
        x, y = int(rng.integers(0, size[0])), int(rng.integers(0, size[1]))
        r = int(rng.integers(40, 220))
        draw.ellipse((x - r, y - r, x + r, y + r), fill=tuple(int(v) for v in rng.integers(0, 255, 3)))
    return img


@pytest.fixture(scope="module")
def picture():
    return blobs(1)


def test_hash_is_64_bits_and_hex_round_trips(picture):
    value = ph.phash(picture)
    assert 0 <= value < 2**64
    assert ph.from_hex(ph.to_hex(value)) == value and len(ph.to_hex(value)) == 16


def test_identical_image_distance_zero(picture):
    assert ph.distance(ph.phash(picture), ph.phash(picture.copy())) == 0


@pytest.mark.parametrize("edit", [
    lambda i: scaled(i, 0.5), lambda i: scaled(i, 0.75), lambda i: scaled(i, 1.5),
    lambda i: reencode(i, "JPEG", 70), lambda i: reencode(i, "WEBP", 70), lambda i: reencode(scaled(i, 0.6), "JPEG", 60),
])
def test_matches_after_resize_and_resave(picture, edit):
    assert ph.distance(ph.phash(picture), ph.phash(edit(picture))) <= ph.CLOSE


def test_matches_after_a_light_crop(picture):
    assert ph.distance(ph.phash(picture), ph.phash(cropped(picture, 0.92))) <= ph.POSSIBLE


def test_matches_the_marked_textured_image_after_resize():
    from app.services import forensic_mark as fm

    base = textured(960, 640, seed=2)
    marked = fm.embed(base, bytes(range(6)))
    assert ph.distance(ph.phash(base), ph.phash(scaled(marked, 0.5))) <= ph.CLOSE


def test_unrelated_images_do_not_match():
    hashes = [ph.phash(blobs(seed)) for seed in range(2, 22)]
    base = ph.phash(blobs(1))
    distances = [ph.distance(base, h) for h in hashes]
    assert min(distances) > ph.POSSIBLE
    assert 20 < sum(distances) / len(distances) < 44


def test_mirrored_and_rotated_copies_match_through_variants(picture):
    stored = ph.phash(picture)
    for op in (Image.Transpose.FLIP_LEFT_RIGHT, Image.Transpose.ROTATE_90, Image.Transpose.ROTATE_180):
        suspect = picture.transpose(op)
        assert ph.distance(stored, ph.phash(suspect)) > ph.POSSIBLE  # plain hash alone would miss it
        assert min(ph.distance(stored, v) for v in ph.variants(suspect).values()) <= ph.CLOSE


def test_descriptions():
    assert ph.describe(0) == "very close" and ph.describe(ph.POSSIBLE) == "possible" and ph.describe(40) == "no match"
