"""aio_core/resumable.py on disk: which tmp folders the resume bar offers, and
what "discard" may delete.

Both work in the engine's working folder, which also holds the browser profiles
every site relies on. Cross-file: item_kinds.py (the folder names), aio-dl.py
(writes run_params.json, run_meta.json and the per-chapter markers). The same
scan through the core's methods: tests/test_aio_core_downloads.py.
"""

from __future__ import annotations

import json

import pytest

from aio_core import resumable


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    return folder


def tmp_dir(work, name, *, params="{}", markers=()):
    folder = work / name
    folder.mkdir(parents=True)
    if params is not None:
        (folder / "run_params.json").write_text(params, encoding="utf-8")
    for i, marker in enumerate(markers, 1):
        chapter = folder / f"ch_{i}"
        chapter.mkdir()
        if marker:
            (chapter / marker).write_text("", encoding="utf-8")
    return folder


# --- scan ------------------------------------------------------------------


def test_only_tmp_folders_with_run_params_are_offered(work):
    tmp_dir(work, "tmp_real")
    tmp_dir(work, "tmp_noparams", params=None)
    tmp_dir(work, "mangafire-profile")
    (work / "tmp_file").write_text("", encoding="utf-8")
    assert [i["hid"] for i in resumable.scan(str(work))] == ["real"]


def test_either_completion_marker_counts_a_chapter(work):
    """A --no-processing run writes .download_complete only."""
    tmp_dir(work, "tmp_a", markers=(".processed_complete", ".download_complete", None))
    assert resumable.scan(str(work))[0]["cachedChapters"] == 2


def test_an_unreadable_sidecar_does_not_hide_a_resumable_run(work):
    """It means "no information": the chapters on disk are still there."""
    folder = tmp_dir(work, "tmp_a", params=json.dumps({"format": "epub"}), markers=(".processed_complete",))
    (folder / "run_meta.json").write_text("{not json", encoding="utf-8")
    item, = resumable.scan(str(work))
    assert (item["hid"], item["url"], item["format"], item["cachedChapters"]) == ("a", None, "epub", 1)


def test_the_epub_layout_of_the_stopped_run_is_offered(work):
    tmp_dir(work, "tmp_a", params=json.dumps({"gating_hash": "x", "params": {"epub_layout": "page"}}))
    tmp_dir(work, "tmp_old")
    found = {i["hid"]: i["epubLayout"] for i in resumable.scan(str(work))}
    assert found == {"a": "page", "old": None}


def test_scan_survives_a_missing_working_folder(work):
    assert resumable.scan(str(work / "gone")) == []


# --- delete_tmp ------------------------------------------------------------


@pytest.mark.parametrize("name", ["tmp_abc", "tmpvol_abc"])
def test_discard_removes_a_tmp_folder(work, name):
    folder = tmp_dir(work, name, markers=(".processed_complete",))
    assert resumable.delete_tmp(str(work), str(folder), set()) == {"ok": True}
    assert not folder.exists() and work.is_dir()


@pytest.mark.parametrize("rel", [
    ".",                             # the working folder itself
    "mangafire-profile",             # a sibling that is not a download
    "mangafire-profile/tmp_nested",  # a tmp name, but not directly inside
    "../library/Some Series",
    "../library/tmp_series",
    "tmp_keep/../mangafire-profile",
])
def test_discard_refuses_anything_else(work, rel):
    for keep in ("mangafire-profile/tmp_nested", "tmp_keep", "../library/Some Series", "../library/tmp_series"):
        (work / keep).mkdir(parents=True)
    target = work / rel
    assert resumable.delete_tmp(str(work), str(target), set())["ok"] is False
    assert target.is_dir()


@pytest.mark.parametrize("bad", [None, "", 5])
def test_discard_refuses_no_folder(work, bad):
    assert resumable.delete_tmp(str(work), bad, set())["ok"] is False
    assert work.is_dir()


def test_discard_refuses_a_folder_a_run_is_using(work):
    folder = tmp_dir(work, "tmp_abc")
    assert resumable.delete_tmp(str(work), str(folder), {str(folder)})["ok"] is False
    assert folder.is_dir()
