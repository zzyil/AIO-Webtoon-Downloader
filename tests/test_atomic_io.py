"""atomic_io: a killed or failed write never leaves a truncated destination.

Pins plan `sync-temp/plans/android-shared-ui.md` §17.6 (engine kill-safety, P5
S1): Stop is a process kill on both platforms, so every file a Stop can land
inside is written to a dot-prefixed temp beside it and swapped in with
os.replace. The headline test kills a REAL child process mid-write.

Cross-file: atomic_io.py (the helper); its users grep `atomic_io.`.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time

import pytest

import atomic_io

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _temps(folder):
    return sorted(n for n in os.listdir(folder) if atomic_io.is_temp_name(n))


def test_write_json_replaces_and_leaves_no_temp(tmp_path):
    p = tmp_path / "run_params.json"
    p.write_text("old", encoding="utf-8")
    atomic_io.write_json(str(p), {"a": 1}, indent=4)
    assert p.read_text(encoding="utf-8") == '{\n    "a": 1\n}'
    assert _temps(tmp_path) == []


def test_an_exception_mid_write_keeps_the_old_file(tmp_path):
    p = tmp_path / "Series.cbz"
    p.write_bytes(b"GOOD")
    with pytest.raises(RuntimeError):
        with atomic_io.replacing(str(p)) as tmp:
            with open(tmp, "wb") as fh:
                fh.write(b"HALF")
            raise RuntimeError("killed mid-build")
    assert p.read_bytes() == b"GOOD"
    assert _temps(tmp_path) == []


def test_unserialisable_json_touches_nothing(tmp_path):
    p = tmp_path / "x.json"
    p.write_text("{}", encoding="utf-8")
    with pytest.raises(TypeError):
        atomic_io.write_json(str(p), {"bad": object()})
    assert p.read_text(encoding="utf-8") == "{}"
    assert _temps(tmp_path) == []


def test_copy_file_lands_whole(tmp_path):
    src = tmp_path / "src.cbz"
    src.write_bytes(os.urandom(4096))
    dst = tmp_path / "out" / "Ch.1.cbz"
    dst.parent.mkdir()
    atomic_io.copy_file(str(src), str(dst))
    assert dst.read_bytes() == src.read_bytes()
    assert _temps(dst.parent) == []


def test_temp_is_beside_the_destination_dot_prefixed_and_extensionless(tmp_path):
    final = tmp_path / "Series Title.cbz"
    t = atomic_io.temp_path_for(str(final))
    assert os.path.dirname(t) == str(tmp_path)
    name = os.path.basename(t)
    assert name.startswith(".tmp_")
    assert atomic_io.is_temp_name(name)
    # No library glob (`*.cbz`, `*.epub`, `*.pdf`) may match a temp.
    assert not name.endswith((".cbz", ".epub", ".pdf", ".json"))


@pytest.mark.parametrize("length", [23, 40, 114, 150, 220])
def test_a_temp_name_is_never_longer_than_its_destination(tmp_path, length):
    # Windows without long-path support: the destination's path fits under 260
    # chars, so a temp no longer than it fits too.
    final = tmp_path / ("x" * (length - 4) + ".cbz")
    t = os.path.basename(atomic_io.temp_path_for(str(final)))
    assert len(t) <= len(final.name)


def test_short_names_keep_a_readable_stem(tmp_path):
    t = os.path.basename(atomic_io.temp_path_for(str(tmp_path / "Ch.1.cbz")))
    assert t.startswith(".tmp_Ch.1.cbz_")


def test_permission_error_retries_then_falls_back_to_in_place(tmp_path, monkeypatch):
    p = tmp_path / "Series.cbz"
    p.write_bytes(b"OLD")
    calls = []

    def always_locked(src, dst):
        calls.append((src, dst))
        raise PermissionError("held open by a reader")

    monkeypatch.setattr(atomic_io.os, "replace", always_locked)
    monkeypatch.setattr(atomic_io.time, "sleep", lambda _s: None)
    atomic_io.write_bytes(str(p), b"NEW")
    assert p.read_bytes() == b"NEW"
    assert len(calls) == len(atomic_io._REPLACE_BACKOFF_S) + 1
    assert _temps(tmp_path) == []


def test_permission_error_that_clears_uses_the_rename(tmp_path, monkeypatch):
    p = tmp_path / "Series.cbz"
    p.write_bytes(b"OLD")
    real = os.replace
    state = {"n": 0}

    def locked_twice(src, dst):
        state["n"] += 1
        if state["n"] <= 2:
            raise PermissionError("AV scanner")
        return real(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", locked_twice)
    monkeypatch.setattr(atomic_io.time, "sleep", lambda _s: None)
    monkeypatch.setattr(atomic_io.shutil, "copyfile", lambda *a: pytest.fail("fell back"))
    atomic_io.write_bytes(str(p), b"NEW")
    assert p.read_bytes() == b"NEW"
    assert state["n"] == 3


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_existing_permission_bits_survive_the_swap(tmp_path):
    p = tmp_path / "Series.cbz"
    p.write_bytes(b"OLD")
    os.chmod(p, 0o640)
    atomic_io.write_bytes(str(p), b"NEW")
    assert (os.stat(p).st_mode & 0o7777) == 0o640


def test_sweep_removes_only_stale_temps_of_the_same_destination(tmp_path, monkeypatch):
    final = tmp_path / "Series.cbz"
    other = tmp_path / "Other.cbz"
    stale = atomic_io.temp_path_for(str(final))
    fresh = atomic_io.temp_path_for(str(final))
    foreign = atomic_io.temp_path_for(str(other))
    for t in (stale, fresh, foreign):
        with open(t, "wb") as fh:
            fh.write(b"leftover")
    old = time.time() - atomic_io._STALE_TEMP_S - 60
    os.utime(stale, (old, old))
    os.utime(foreign, (old, old))
    atomic_io.write_bytes(str(final), b"NEW")
    left = set(_temps(tmp_path))
    assert os.path.basename(stale) not in left
    assert os.path.basename(fresh) in left      # may be a live writer
    assert os.path.basename(foreign) in left    # another file's business


_CHILD = textwrap.dedent(
    """
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    import atomic_io
    final = sys.argv[2]
    with atomic_io.replacing(final) as tmp:
        with open(tmp, "wb") as fh:
            fh.write(b"NEW" * 1000)
            fh.flush()
            print("WRITING", flush=True)
            time.sleep(60)   # killed here, mid-write
            fh.write(b"END")
    """
)


def test_a_real_kill_mid_write_keeps_the_old_file(tmp_path):
    final = tmp_path / "Series.cbz"
    final.write_bytes(b"GOOD ARCHIVE")
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(script), REPO, str(final)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "WRITING"
        proc.kill()   # TerminateProcess / SIGKILL: no finally, no atexit
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()
    assert final.read_bytes() == b"GOOD ARCHIVE"
    leftovers = _temps(tmp_path)
    assert len(leftovers) == 1   # the killed writer's temp, hidden by its dot
    # The next successful write of the same destination sweeps it once stale.
    t = tmp_path / leftovers[0]
    old = time.time() - atomic_io._STALE_TEMP_S - 60
    os.utime(t, (old, old))
    atomic_io.write_bytes(str(final), b"REBUILT")
    assert final.read_bytes() == b"REBUILT"
    assert _temps(tmp_path) == []


def test_copy_file_keeps_source_times_on_the_destination_not_the_temp(tmp_path, monkeypatch):
    src = tmp_path / "src.jpg"
    src.write_bytes(b"img")
    old = time.time() - 10 * atomic_io._STALE_TEMP_S
    os.utime(src, (old, old))
    seen = {}
    real_commit = atomic_io.commit

    def spy(tmp, final):
        seen["temp_mtime"] = os.stat(tmp).st_mtime
        return real_commit(tmp, final)

    monkeypatch.setattr(atomic_io, "commit", spy)
    dst = tmp_path / "out.jpg"
    assert atomic_io.copy_file(str(src), str(dst)) == str(dst)
    # A concurrent writer's sweep must see the live temp as fresh.
    assert seen["temp_mtime"] > time.time() - 60
    assert abs(os.stat(dst).st_mtime - old) < 2


def test_sweep_stale_temps_clears_a_folder_of_orphans_only(tmp_path):
    keep = tmp_path / "Ch.1.cbz"
    keep.write_bytes(b"archive")
    orphan = atomic_io.temp_path_for(str(tmp_path / "Ch.2.cbz"))
    fresh = atomic_io.temp_path_for(str(tmp_path / "Ch.3.cbz"))
    for t in (orphan, fresh):
        with open(t, "wb") as fh:
            fh.write(b"x")
    old = time.time() - atomic_io._STALE_TEMP_S - 60
    os.utime(orphan, (old, old))
    os.utime(keep, (old, old))
    (tmp_path / ".tmp_dir").mkdir()          # a directory is never swept
    os.utime(tmp_path / ".tmp_dir", (old, old))
    assert atomic_io.sweep_stale_temps(str(tmp_path)) == 1
    assert not os.path.exists(orphan)
    assert os.path.exists(fresh) and keep.exists() and (tmp_path / ".tmp_dir").is_dir()
    assert atomic_io.sweep_stale_temps(str(tmp_path / "missing")) == 0
