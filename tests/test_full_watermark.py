"""The visible watermark on the full-size image is faint, adaptive and sparse (issue: subtler mark)."""
import numpy as np
import pytest
from PIL import Image, ImageDraw

from app.services import image_processing as ip

LABEL = ip.watermark_label("Ana Rao")


def solid(level, size=(1600, 1067)):
    return Image.new("RGB", size, (level, level, level))


def delta(level, size=(1600, 1067)):
    src = solid(level, size)
    out = ip._full_watermark(src, LABEL)
    return np.asarray(out, dtype=np.int16) - np.asarray(src, dtype=np.int16)


def blobs(mask: np.ndarray, cell=40) -> int:
    """Number of separate marked areas, on a coarse grid (cells grown by one so a line of text is one blob)."""
    h, w = mask.shape
    grid = mask[: h // cell * cell, : w // cell * cell].reshape(h // cell, cell, w // cell, cell).any(axis=(1, 3))
    grid = grid.copy()
    seen = np.zeros_like(grid)
    count = 0
    for sy, sx in zip(*np.nonzero(grid)):
        if seen[sy, sx]:
            continue
        count += 1
        stack = [(sy, sx)]
        while stack:
            y, x = stack.pop()
            for yy in range(max(0, y - 1), min(grid.shape[0], y + 2)):
                for xx in range(max(0, x - 1), min(grid.shape[1], x + 2)):
                    if grid[yy, xx] and not seen[yy, xx]:
                        seen[yy, xx] = True
                        stack.append((yy, xx))
    return count


def test_strength_is_one_named_constant_and_subtle():
    assert ip.FULL_MARK_OPACITY == 0.06
    assert ip.FULL_MARK_OPACITY < 0.12


@pytest.mark.parametrize("level", [4, 60, 128, 200, 250])
def test_change_is_small_and_equally_faint_on_dark_grey_and_light(level):
    d = delta(level)
    assert np.abs(d).max() <= 10
    assert np.abs(d).max() >= 5  # still there


def test_dark_is_lightened_and_light_is_darkened_and_no_dark_outline():
    dark, light = delta(10), delta(245)
    assert dark.min() >= 0 and dark.max() > 0
    assert light.max() <= 0 and light.min() < 0
    mid = delta(128)  # one direction only: no light fill with a dark outline
    assert mid.min() >= 0 or mid.max() <= 0


def test_far_fewer_marks_about_three_and_none_in_the_centre():
    d = np.abs(delta(128)).max(axis=2) > 0
    assert 3 <= blobs(d) <= 4
    h, w = d.shape
    assert d.mean() < 0.04  # was a dense grid covering most of the picture
    assert not d[int(h * 0.38): int(h * 0.62), int(w * 0.38): int(w * 0.62)].any()


def test_a_half_crop_keeps_a_mark_on_every_side():
    d = np.abs(delta(128)).max(axis=2) > 0
    h, w = d.shape
    for part in (d[:, : w // 2], d[:, w // 2:], d[: h // 2], d[h // 2:]):
        assert part.any()


def test_local_brightness_decides_the_direction_inside_one_picture():
    img = Image.new("RGB", (1600, 1067), (230, 230, 230))
    ImageDraw.Draw(img).rectangle((0, 0, 800, 1067), fill=(15, 15, 15))
    out = np.asarray(ip._full_watermark(img, LABEL), dtype=np.int16) - np.asarray(img, dtype=np.int16)
    assert out[:, :700].min() >= 0 and out[:, :700].max() > 0
    assert out[:, 900:].max() <= 0 and out[:, 900:].min() < 0


def test_alpha_channel_and_mode_are_kept():
    img = Image.new("RGBA", (800, 600), (100, 100, 100, 77))
    out = ip._full_watermark(img, LABEL)
    assert out.mode == "RGBA"
    assert set(np.unique(np.asarray(out)[..., 3])) == {77}
