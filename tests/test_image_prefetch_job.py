"""aio-dl.py _run_image_prefetch_job: the prefetch folder holds only what this job
fetched. A page is reused by its `{chapter}_{index}.` prefix, so a killed run's
5_0001.jpg would beat a new 5_0001.webp."""

from __future__ import annotations

import importlib
import os

dl = importlib.import_module("aio-dl")


class Handler:
    name = "s"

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
    j = job(d)
    dl._run_image_prefetch_job(j)
    assert sorted(os.listdir(d)) == [dl._PAGES_MANIFEST, "5_0001.webp"]
    assert j.downloading


def test_leftovers_that_cannot_be_deleted_are_never_handed_over(tmp_path, monkeypatch):
    # An antivirus scan holding a file open does this on Windows.
    d = leftover(tmp_path)
    monkeypatch.setattr(dl.shutil, "rmtree", lambda *a, **kw: None)
    j = job(d)
    dl._run_image_prefetch_job(j)
    assert os.listdir(d) == ["5_0001.jpg"] and not j.downloading


def test_a_job_stopped_during_its_page_list_downloads_nothing(tmp_path):
    d = leftover(tmp_path)
    j = job(d)
    j.stop.set()
    dl._run_image_prefetch_job(j)
    assert os.listdir(d) == ["5_0001.jpg"] and not j.downloading
