"""--modernize-distance reaches the JXL encoder (aio-dl.py _jxl_quality_for_distance).

pillow_jxl ignores a `distance=` keyword without a warning, so the setting once
did nothing except at 0.
"""

from __future__ import annotations

import os

import pytest
from PIL import Image, ImageFilter

from tests.test_cli_flag_parsing import _load_aio_dl_module

aio = _load_aio_dl_module()


def _libjxl_distance(quality):
    """libjxl's JxlEncoderDistanceFromQuality, for quality < 100."""
    if quality >= 30:
        return 0.1 + (100 - quality) * 0.09
    return 53.0 / 3000.0 * quality * quality - 23.0 / 20.0 * quality + 25.0


@pytest.mark.parametrize("distance", [0.2, 0.5, 1.0, 2.0, 6.4, 6.5, 10.0, 25.0])
def test_quality_maps_back_to_the_distance_asked_for(distance):
    assert _libjxl_distance(aio._jxl_quality_for_distance(distance)) == pytest.approx(distance)


def test_the_default_is_unchanged_and_the_ends_stay_in_range():
    assert aio._jxl_quality_for_distance(1.0) == pytest.approx(90.0)  # the plugin's own default
    assert aio._jxl_quality_for_distance(0.01) < 100
    assert 0 <= aio._jxl_quality_for_distance(99.0) < 1


def test_a_larger_distance_writes_a_smaller_page(tmp_path):
    pytest.importorskip("pillow_jxl")
    noise = Image.effect_noise((400, 400), 90).filter(ImageFilter.GaussianBlur(1))
    sizes = []
    for distance in (0.5, 1.0, 4.0):
        page = tmp_path / f"{distance}.png"
        noise.save(page)
        out, = aio.recompress_chapter_images_modern(
            [str(page)], policy="jxl", gray_quality=distance, color_quality=90, min_saving=1.0)
        assert out.endswith(".jxl")
        sizes.append(os.path.getsize(out))
    assert sizes[0] > sizes[1] > sizes[2]
