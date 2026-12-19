"""aio_core/library/root.py probe: the folder picker's verdict on a new library
folder. The happy path and its reply shape go through the connection in
tests/test_aio_core_inproc.py (test_probe_library_answers_the_folder_picker)."""

from __future__ import annotations

from aio_core.library import root


def test_a_folder_that_cannot_be_created_is_refused_in_words(tmp_path):
    """On a device this is a revoked "all files" grant: makedirs fails."""
    blocker = tmp_path / "blocker"
    blocker.write_text("a file", encoding="utf-8")
    out = root.probe(str(blocker / "child"))
    assert (out["ok"], out["code"]) == (False, "cannot_create")
    assert out["error"].startswith("The folder cannot be created")


def test_an_unwritable_folder_is_refused_by_writing_to_it(tmp_path, monkeypatch):
    """Permission bits are not asked: Android's storage layer can refuse a write
    that os.access allows."""
    real_open = open

    def refuse(path, mode="r", *args, **kwargs):
        if "w" in mode:
            raise PermissionError(1, "Operation not permitted")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(root, "open", refuse, raising=False)
    out = root.probe(str(tmp_path))
    assert (out["ok"], out["code"]) == (False, "not_writable")


def test_a_folder_without_the_series_file_is_not_counted(tmp_path):
    (tmp_path / "A").mkdir()
    (tmp_path / "A" / ".aio_series.json").write_text("{}", encoding="utf-8")
    (tmp_path / "Photos").mkdir()
    assert root.probe(str(tmp_path))["seriesCount"] == 1
