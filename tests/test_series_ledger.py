"""series_ledger: per-kind namespaces in .aio_series.json and the locked write.

Covered here:
  - A legacy (chapter-only) ledger reads as chapters and needs no migration.
  - Neither kind's write touches the other's namespace. In particular a volume
    run never rewrites the top-level `format`/`language`, which chapter updates
    replay.
  - tracked_kinds for every combination, including the self-heal for a
    volume block that an older build dropped.
  - The read-modify-write re-reads under the lock, so a stale snapshot cannot
    erase a peer's labels (checked in-process and across two processes).
  - The shared fixture, which the app core's JS-exact reader
    (aio_core/library/ledger_view.py) must also satisfy, so the engine and the
    Library tab agree on what a ledger tracks.
"""
from __future__ import annotations

import json
import multiprocessing
import os
from pathlib import Path

import pytest

import series_ledger as sl
from item_kinds import CHAPTER, VOLUME

FIXTURE = Path(__file__).parent / "fixtures" / "series_ledger_cases.json"

LEGACY = {
    "url": "https://mangafire.to/title/dkw-one-piece",
    "hid": "dkw",
    "title": "One Piece",
    "site": "mangafire",
    "format": "pdf",
    "language": "en",
    "download_volumes": False,
    "chapters_downloaded": ["1", "2", "3"],
    "chapters_ignored": ["4"],
}


def _write(folder, meta):
    (Path(folder) / sl.SERIES_META_FILE).write_text(json.dumps(meta), encoding="utf-8")


def test_legacy_ledger_reads_as_chapters_only():
    assert sl.tracked_kinds(LEGACY) == {CHAPTER}
    view = sl.kind_view(LEGACY, CHAPTER)
    assert view["downloaded"] == ["1", "2", "3"]
    assert view["ignored"] == ["4"]
    assert view["format"] == "pdf"
    assert sl.kind_view(LEGACY, VOLUME)["downloaded"] == []


def test_volume_run_leaves_the_chapter_namespace_byte_for_byte():
    out = sl.merge_volume_run(
        LEGACY, shared={"title": "One Piece", "status": "Ongoing"},
        downloaded=["1", "2.0"], fmt="cbz", language="en", total_available=117,
        now="2026-11-06T00:00:00Z",
    )
    for key, value in LEGACY.items():
        assert out[key] == value, key
    assert out["status"] == "Ongoing"
    assert out["volumes"] == {
        "schema": 1, "downloaded": ["1", "2"], "format": "cbz", "language": "en",
        "total_available_at_download": 117, "last_downloaded_at": "2026-11-06T00:00:00Z",
    }
    assert sl.tracked_kinds(out) == {CHAPTER, VOLUME}


def test_volume_run_refuses_chapter_keys_in_shared():
    with pytest.raises(ValueError):
        sl.merge_volume_run(LEGACY, shared={"format": "cbz"}, downloaded=[],
                            fmt="cbz", language="en", total_available=None)


def test_volume_run_unions_and_clears_cross_outs_it_now_has():
    first = sl.merge_volume_run({}, shared={}, downloaded=["1"], fmt="cbz",
                                language="en", total_available=3)
    first["volumes"]["ignored"] = ["2", "3"]
    second = sl.merge_volume_run(first, shared={}, downloaded=["2"], fmt="cbz",
                                 language="en", total_available=3)
    assert second["volumes"]["downloaded"] == ["1", "2"]
    assert second["volumes"]["ignored"] == ["3"]


def test_chapter_writer_carries_the_volume_block_through_a_rebuild():
    existing = sl.merge_volume_run(LEGACY, shared={}, downloaded=["5"], fmt="cbz",
                                   language="en", total_available=10)
    rebuilt = {"url": "u", "chapters_downloaded": ["1"]}
    out = sl.carry_other_namespaces(existing, rebuilt)
    assert out["volumes"] == existing["volumes"]
    # A chapter-only ledger gains no key, so its bytes match the old writer's.
    assert "volumes" not in sl.carry_other_namespaces(LEGACY, {"url": "u"})


@pytest.mark.parametrize(
    "meta,files,expected",
    [
        ({}, False, {CHAPTER}),
        ({"chapters_downloaded": ["1"]}, False, {CHAPTER}),
        ({"volumes": {"downloaded": ["1"]}}, False, {VOLUME}),
        ({"chapters_downloaded": ["1"], "volumes": {"downloaded": []}}, False, {CHAPTER, VOLUME}),
        # An empty volume block still means the user chose volumes here.
        ({"volumes": {"downloaded": []}}, False, {VOLUME}),
        # Self-heal: an old build dropped the block, but volume files remain.
        ({"chapters_downloaded": []}, True, {VOLUME}),
        ({"chapters_downloaded": ["1"]}, True, {CHAPTER, VOLUME}),
    ],
)
def test_tracked_kinds(meta, files, expected):
    assert sl.tracked_kinds(meta, volume_files_present=files) == expected


def test_update_rereads_under_the_lock(tmp_path):
    _write(tmp_path, LEGACY)
    stale = sl.load_series_meta(str(tmp_path))
    # A peer volume run lands after `stale` was read...
    sl.update_series_meta(str(tmp_path), lambda m: sl.merge_volume_run(
        m, shared={}, downloaded=["1"], fmt="cbz", language="en", total_available=1))
    # ...and this chapter run's mutate gets the CURRENT ledger, not `stale`.
    seen = {}

    def chapter_mutate(current):
        seen["had_volumes"] = "volumes" in current
        rebuilt = dict(stale)
        rebuilt["chapters_downloaded"] = ["1", "2", "3", "4"]
        return sl.carry_other_namespaces(current, rebuilt)

    sl.update_series_meta(str(tmp_path), chapter_mutate)
    final = sl.load_series_meta(str(tmp_path))
    assert seen["had_volumes"]
    assert final["volumes"]["downloaded"] == ["1"]
    assert final["chapters_downloaded"] == ["1", "2", "3", "4"]


def test_update_returning_none_writes_nothing(tmp_path):
    _write(tmp_path, LEGACY)
    before = (tmp_path / sl.SERIES_META_FILE).read_bytes()
    assert sl.update_series_meta(str(tmp_path), lambda m: None) == LEGACY
    assert (tmp_path / sl.SERIES_META_FILE).read_bytes() == before


def test_update_writes_the_same_bytes_as_json_dump_indent_2(tmp_path):
    # The old writer used json.dump(meta, f, indent=2). A chapter-only ledger
    # must come out byte-identical through the new path.
    sl.update_series_meta(str(tmp_path), lambda m: dict(LEGACY))
    assert (tmp_path / sl.SERIES_META_FILE).read_text(encoding="utf-8") == json.dumps(LEGACY, indent=2)
    # Nothing but the ledger lands in the series folder: no temp file and no
    # lock file. The folder merge (aio_core/library/merge.py) would read a lock
    # file as a leftover and refuse to remove a merged folder.
    assert sorted(p.name for p in tmp_path.iterdir()) == [sl.SERIES_META_FILE]


def _append_labels(folder, kind, labels, barrier):
    import series_ledger as sl_child

    barrier.wait()
    for label in labels:
        if kind == "chapter":
            def mutate(m, label=label):
                m["chapters_downloaded"] = sl_child.sorted_labels(
                    list(m.get("chapters_downloaded") or []) + [label])
                return m
        else:
            def mutate(m, label=label):
                return sl_child.merge_volume_run(
                    m, shared={}, downloaded=[label], fmt="cbz", language="en",
                    total_available=None)
        sl_child.update_series_meta(folder, mutate)


def test_two_processes_writing_both_kinds_lose_nothing(tmp_path):
    _write(tmp_path, {"chapters_downloaded": []})
    labels = [str(i) for i in range(1, 16)]
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    procs = [
        ctx.Process(target=_append_labels, args=(str(tmp_path), "chapter", labels, barrier)),
        ctx.Process(target=_append_labels, args=(str(tmp_path), "volume", labels, barrier)),
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(120)
        assert p.exitcode == 0
    final = sl.load_series_meta(str(tmp_path))
    assert final["chapters_downloaded"] == sl.sorted_labels(labels)
    assert final["volumes"]["downloaded"] == sl.sorted_labels(labels)


@pytest.mark.parametrize("impl", ["series_ledger", "ledger_view"])
def test_shared_fixture_cases(impl):
    """The engine's ledger rules (series_ledger.py) and the app core's JS-exact
    port of the old Electron reader (aio_core/library/ledger_view.py, which the
    library scan and update check use) on the same cases."""
    if impl == "series_ledger":
        tracked, view = sl.tracked_kinds, sl.kind_view
    else:
        from aio_core.library import ledger_view as lv
        tracked, view = lv.tracked_kinds, lv.kind_view
    cases = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert cases["tracked_kinds"], "fixture must not be empty"
    for case in cases["tracked_kinds"]:
        got = tracked(case["meta"], volume_files_present=case.get("volume_files_present", False))
        assert sorted(got) == sorted(case["expected"]), case["name"]
    for case in cases["kind_view"]:
        got = view(case["meta"], case["kind"])
        for key, value in case["expected"].items():
            assert got[key] == value, (case["name"], key)


# ── In-process exclusion and strict loads (the app core writes ledgers from
#    worker threads; plan §15.5) ──

def test_threads_of_one_process_do_not_interleave_a_write(tmp_path):
    """The OS lock is reentrant per PROCESS, so without the thread lock two
    threads both 'hold' it and the second write erases the first. 8 threads ×
    25 increments must all land."""
    import threading
    import time

    folder = str(tmp_path)
    sl.update_series_meta(folder, lambda m: {**m, "n": 0})

    def bump(meta):
        n = meta["n"]
        time.sleep(0.0005)  # widen the read→write window
        return {**meta, "n": n + 1}

    def worker():
        for _ in range(25):
            sl.update_series_meta(folder, bump)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sl.load_series_meta(folder)["n"] == 200
    import atomic_io
    assert not [f for f in os.listdir(folder) if atomic_io.is_temp_name(f) or f.endswith(".tmp")]


@pytest.mark.parametrize("content,code", [(None, "no_metadata"), ("{not json", "invalid_metadata"),
                                          ("[1, 2]", "invalid_metadata")])
def test_strict_update_refuses_and_leaves_the_file_alone(tmp_path, content, code):
    path = tmp_path / ".aio_series.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(sl.LedgerError) as e:
        sl.update_series_meta(str(tmp_path), lambda m: {**m, "chapters_ignored": ["1"]}, strict=True)
    assert e.value.code == code
    assert (path.read_text(encoding="utf-8") if path.exists() else None) == content
    # The lenient default keeps its old meaning: absent/corrupt reads as {}.
    assert sl.load_series_meta(str(tmp_path)) == {}


def _hold_ledger_lock(folder, ready, release):
    import series_ledger as child

    def mutate(meta):
        ready.set()
        release.wait(10)
        return {**meta, "child": True}

    child.update_series_meta(folder, mutate)


def test_a_second_process_waits_on_the_same_lock_file(tmp_path):
    """Same lock identity across processes and import paths: a writer in
    another process (as aio-dl.py) holds the lock; this process's write waits
    for it and then sees the child's key (it re-reads under the lock)."""
    import time

    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    folder = str(tmp_path)
    proc = ctx.Process(target=_hold_ledger_lock, args=(folder, ready, release))
    proc.start()
    try:
        assert ready.wait(30)
        t0 = time.monotonic()
        import threading
        threading.Timer(0.6, release.set).start()
        out = sl.update_series_meta(folder, lambda m: {**m, "parent": True})
        assert time.monotonic() - t0 >= 0.5
        assert out == {"child": True, "parent": True}
    finally:
        release.set()
        proc.join(10)


def test_core_and_engine_import_paths_share_one_lock_registry():
    import file_lock
    from sites import profile_lock

    assert profile_lock is file_lock
    assert sl._lock_for("X") is file_lock.get(os.path.join(sl._lock_dir(), sl._lock_for("X").path.split(os.sep)[-1][:-5]))
