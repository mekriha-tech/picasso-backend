"""Invisible forensic watermark (issue #111): round trip after the edits it must survive, no false
positive on unmarked images, nothing readable in the pixels, and low memory."""
import tracemalloc

import numpy as np
import pytest
from PIL import Image

from app.services import forensic_mark as fm
from tests.mark_helpers import cropped, psnr, reencode, scaled, textured

MARK = bytes.fromhex("a1b2c3d4e5f6")


@pytest.fixture(scope="module")
def original():
    return textured(960, 640, seed=3)


@pytest.fixture(scope="module")
def marked(original):
    return fm.embed(original, MARK)


def found(img, mark=MARK.hex()):
    d = fm.detect(img)
    return d.found and d.mark_id == mark


def test_patterns_are_deterministic_orthonormal_and_in_band():
    pats = fm.patterns_for(fm.embed_key())
    again = fm.patterns_for.__wrapped__(fm.embed_key())
    assert np.array_equal(pats.bits, again.bits) and np.array_equal(pats.sync, again.sync)
    everything = np.vstack([pats.bits, pats.sync.reshape(1, -1)])
    gram = everything @ everything.T
    assert np.allclose(gram, np.eye(fm.N_BITS + 1), atol=1e-4)
    spectrum = np.abs(np.fft.fft2(pats.sync))
    fy, fx = np.meshgrid(np.fft.fftfreq(fm.TILE), np.fft.fftfreq(fm.TILE), indexing="ij")
    radius = np.hypot(fy, fx)
    outside = (radius < fm.BAND[0] - 0.01) | (radius > fm.BAND[1] + 0.01)
    assert spectrum[outside].max() < 1e-6 * spectrum.max()


def test_different_keys_give_unrelated_patterns():
    a, b = fm.patterns_for(b"k" * 32), fm.patterns_for(b"j" * 32)
    cross = np.abs(a.bits @ b.bits.T)
    assert cross.max() < 0.25


def test_pattern_golden_value_guards_against_accidental_changes():
    """Changing the pattern generation would make every already-marked image unreadable."""
    pats = fm.patterns_for(hashlib_key())
    assert pats.sync.ravel()[:4].tolist() == pytest.approx(GOLDEN_SYNC_HEAD, abs=2e-4)


def hashlib_key():
    import hashlib

    return hashlib.sha256(b"golden-test-key").digest()


GOLDEN_SYNC_HEAD = [0.007941, 0.003409, 0.000367, -0.001163]


def test_payload_round_trips_with_error_correction():
    bits = fm.encode_payload(MARK)
    assert bits.shape == (fm.N_BITS,)
    assert fm.decode_payload(bits) == (MARK, 0)
    damaged = bits.copy()
    damaged[3] ^= 1
    damaged[40] ^= 1
    assert fm.decode_payload(damaged) == (MARK, 2)
    damaged[90] ^= 1
    damaged[17] ^= 1
    damaged[60] ^= 1
    assert fm.decode_payload(damaged) is None  # too many wrong bytes: refuse rather than guess


def test_embedding_is_invisible(original, marked):
    assert psnr(original, marked) > 38
    delta = np.abs(np.asarray(original, np.int16) - np.asarray(marked, np.int16))
    assert delta.max() <= 14 and delta.mean() < 3
    # same shift in R, G and B: no colour cast
    d = np.asarray(marked, np.int16) - np.asarray(original, np.int16)
    interior = (np.asarray(original).min(axis=2) > 20) & (np.asarray(original).max(axis=2) < 235)
    assert np.array_equal(d[..., 0][interior], d[..., 1][interior])
    assert marked.size == original.size and marked.mode == original.mode


def test_nothing_readable_in_the_pixels_or_the_file(marked):
    from tests.mark_helpers import to_bytes

    blob = to_bytes(marked)
    assert MARK not in blob and MARK.hex().encode() not in blob
    assert b"Canvico" not in blob and b"artist" not in blob.lower()


def test_rgba_alpha_is_untouched():
    img = textured(400, 300).convert("RGBA")
    img.putalpha(Image.new("L", img.size, 128))
    out = fm.embed(img, MARK)
    assert out.mode == "RGBA" and np.array_equal(np.asarray(out)[..., 3], np.asarray(img)[..., 3])


def test_detects_in_a_fresh_copy(marked):
    d = fm.detect(marked)
    assert d.found and d.mark_id == MARK.hex() and d.version == 1
    assert d.corrected_bytes == 0 and d.bit_agreement == 1.0 and d.sync_score > 6


@pytest.mark.parametrize("fmt,quality", [
    ("JPEG", 90), ("JPEG", 80), ("JPEG", 70), ("WEBP", 85), ("WEBP", 70), ("PNG", None),
])
def test_survives_resave_as_jpeg_webp_png(marked, fmt, quality):
    assert found(reencode(marked, fmt, quality))


@pytest.mark.parametrize("factor", [0.9, 0.75, 0.625, 0.5])
def test_survives_downscaling_to_half(marked, factor):
    assert found(scaled(marked, factor))


def test_survives_resize_then_jpeg(marked):
    assert found(reencode(scaled(marked, 0.5), "JPEG", 75))


def test_survives_enlarging(marked):
    assert found(scaled(marked, 1.5))


@pytest.mark.parametrize("fraction", [0.9, 0.75])
def test_survives_light_crops(marked, fraction):
    assert found(cropped(marked, fraction))


def test_survives_crop_plus_jpeg(marked):
    assert found(reencode(cropped(marked, 0.75), "JPEG", 70))


def test_survives_a_screenshot_style_copy(marked):
    assert found(reencode(scaled(cropped(marked, 0.85), 0.7), "PNG"))


def test_survives_mirroring(marked):
    d = fm.detect(marked.transpose(Image.Transpose.FLIP_LEFT_RIGHT))
    assert d.found and d.mark_id == MARK.hex() and d.mirrored


def test_survives_brightness_and_grayscale(marked):
    from PIL import ImageEnhance, ImageOps

    assert found(ImageEnhance.Brightness(marked).enhance(1.15))
    assert found(ImageOps.grayscale(marked).convert("RGB"))


@pytest.mark.parametrize("seed", [11, 12])
def test_no_false_positive_on_unmarked_images(seed):
    assert not fm.detect(textured(960, 640, seed=seed)).found


def test_no_false_positive_on_unmarked_copy_of_the_same_picture(original):
    assert not fm.detect(reencode(original, "JPEG", 80)).found


def test_no_false_positive_on_flat_and_noise_images():
    assert not fm.detect(Image.new("RGB", (600, 400), (120, 120, 120))).found
    noise = np.random.default_rng(5).integers(0, 255, (500, 500, 3), dtype=np.uint8)
    assert not fm.detect(Image.fromarray(noise)).found


def test_wrong_key_reads_nothing(marked):
    assert not fm.detect(marked, keys=[b"x" * 32]).found


def test_too_small_images_say_so():
    d = fm.detect(textured(200, 150))
    assert not d.found and "too small" in d.reason


def test_two_marks_do_not_interfere(original):
    other = bytes.fromhex("0102030405ff")
    assert found(fm.embed(original, other), other.hex())


def test_dedicated_key_wins_but_the_derived_key_still_verifies(monkeypatch, original):
    derived = fm.embed(original, MARK)  # marked with the SECRET_KEY-derived key
    monkeypatch.setattr(fm.settings, "FORENSIC_MARK_KEY", "a-dedicated-secret", raising=False)
    assert fm.embed_key() != fm._fallback_key()
    assert found(derived)  # old image, verified through the fallback key
    fresh = fm.embed(original, MARK)
    assert found(fresh)
    assert not fm.detect(fresh, keys=[fm._fallback_key()]).found


def test_embedding_memory_stays_close_to_one_copy_of_the_pixels():
    img = textured(1600, 1067, seed=4)
    fm.patterns_for(fm.embed_key())  # one-off cache, measured separately
    tracemalloc.start()
    out = fm.embed(img, MARK)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    pixels = 1600 * 1067 * 3
    assert out.size == img.size
    assert peak < 3 * pixels  # copies of the array, not many full-size float planes


def test_flat_areas_get_less_mark_than_textured_areas():
    img = textured(960, 640, seed=3)
    arr = np.asarray(img).copy()
    arr[:, :480] = 128  # left half perfectly flat
    out = np.asarray(fm.embed(Image.fromarray(arr), MARK), np.int16)
    delta = out - arr.astype(np.int16)
    flat_rms = np.sqrt((delta[40:-40, 40:440] ** 2).mean())
    busy_rms = np.sqrt((delta[40:-40, 520:920] ** 2).mean())
    assert flat_rms < 0.75 * busy_rms and flat_rms > 0.4  # weaker, but not absent


def test_non_adaptive_embedding_is_uniform():
    img = Image.new("RGB", (640, 480), (128, 128, 128))
    delta = np.asarray(fm.embed(img, MARK, adaptive=False), np.int16) - 128
    assert 1.5 < delta.std() < 3.5


def test_soft_decoding_rescues_a_few_unreliable_bits():
    pats = fm.patterns_for(fm.embed_key())
    bits = fm.encode_payload(MARK).astype(np.float64) * 2 - 1
    coeffs = bits * 10.0
    for i in (4, 30, 77):  # three wrong bits, each only weakly wrong
        coeffs[i] = -coeffs[i] * 0.05
    assert fm._read_bits(coeffs, soft=False) is None
    mark_id, corrected, _ = fm._read_bits(coeffs, soft=True)
    assert mark_id == MARK
    pure_noise = np.random.default_rng(3).standard_normal(fm.N_BITS)
    assert fm._read_bits(pure_noise, soft=True) is None  # never invents a mark from noise
