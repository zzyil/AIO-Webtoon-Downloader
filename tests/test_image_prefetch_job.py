"""aio-dl.py _run_image_prefetch_job: what a killed run left in a chapter folder
must not survive into the chapter the prefetch hands over (the main thread
adopts pages by name prefix, so a leftover 5_0001.jpg beats a new 5_0001.webp)."""

from __future__ import annotations

import importlib
import os

dl = importlib.import_module("aio-dl")


class Handler:
    def get_item_images(self, chapter, scraper, make_request):
        return [{"type": "binary_image", "data": b"new page", "extension": ".webp"}]


def job(tdir, label="5"):
    return dl._ImgPrefetchJob({"chap": label}, str(tdir), None, Handler(), 1, 1, label)


def leftover(tmp_path):
    d = tmp_path / "ch_5"
    d.mkdir()
    (d / "5_0001.jpg").write_bytes(b"another site's page")
    return d


def test_leftovers_are_wiped_before_the_download(tmp_path):
    d = leftover(tmp_path)
    dl._run_image_prefetch_job(job(d))
    assert sorted(os.listdir(d)) == [".download_prefetched", "5_0001.webp"]


def test_a_folder_the_foreground_took_over_is_left_alone(tmp_path):
    d = leftover(tmp_path)
    dl._image_prefetch_abandoned.add("5")
    dl._run_image_prefetch_job(job(d))
    assert os.listdir(d) == ["5_0001.jpg"] and "5" not in dl._image_prefetch_abandoned
