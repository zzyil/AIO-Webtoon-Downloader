"""Platform defaults (plan sync-temp/plans/android-shared-ui.md §16.8, P4 S6).

Android's default format is CBZ, desktop's stays PDF (D-5, user 2026-12-09).
The table is aio_core/store/settings_schema.py PLATFORM_DEFAULTS; it reaches
every builder through the RESOLVED settings, so the check that matters is the
sweep below: every way a download gets its args, on an Android core with
nothing saved, must say cbz, and the same sweep on desktop must still say pdf.
"""

from __future__ import annotations

import json
import os

import pytest

from aio_core import argv as A
from aio_core import recipe as R
from aio_core.store import settings_schema
from aio_core.store.settings import SettingsStore

URL = "https://mangadex.org/title/00000000-0000-0000-0000-000000000000"

# One recipe of every kind the queue stores, each built the way its UI builds
# it with nothing edited (lib/queueRecipe.js and the components that call it).
RECIPES = {
    "defaultsPlus": {"kind": "defaultsPlus", "input": {"jobArgs": {}}},
    "library": {"kind": "library", "input": {"meta": {"site": "mangadex", "language": "en"},
                                             "chapters": "5", "folderPath": "/lib/X"}},
    "library-volume": {"kind": "library", "input": {"meta": {}, "chapters": "1", "folderPath": "/lib/X",
                                                    "kind": "volume"}},
    "search": {"kind": "search", "input": {"searchArgs": {"site": "mangadex"}, "dialogEdits": {},
                                           "extraArgs": {}}},
    "newTab": {"kind": "newTab", "input": {"formEdits": {}, "urlCount": 1}},
}


def _resolved(tmp_path, platform, stored=None):
    if stored is not None:
        (tmp_path / "settings.json").write_text(json.dumps(stored), "utf-8")
    return SettingsStore(str(tmp_path), platform).resolved()


def _format_flag(argv):
    return argv[argv.index("--format") + 1]


@pytest.mark.parametrize("platform,expect", [("android", "cbz"), ("desktop", "pdf")])
@pytest.mark.parametrize("name", sorted(RECIPES))
def test_every_recipe_starts_in_the_platform_format_with_nothing_saved(tmp_path, platform, expect, name):
    s = _resolved(tmp_path, platform)
    args = R.final_args(RECIPES[name], s)
    argv = A.build_engine_argv(args, URL, s)
    if platform == "desktop" and name == "defaultsPlus":
        # Unchanged desktop behaviour: Sync's recipe adds no format of its own,
        # so with nothing saved the ENGINE's default applies (aio-dl.py
        # --format default="epub"). Sync is desktop-only.
        assert "format" not in args and "--format" not in argv
        return
    assert args["format"] == expect
    assert _format_flag(argv) == expect


@pytest.mark.parametrize("platform,expect", [("android", "cbz"), ("desktop", "pdf")])
def test_forms_and_fallbacks_show_the_platform_format(tmp_path, platform, expect):
    s = _resolved(tmp_path, platform)
    assert R.form_defaults(s)["format"] == expect
    assert R.search_dialog_initial(s, False)["format"] == expect
    # A saved `defaults` without a format, and one with an empty format: the
    # builders' own fallbacks (not only the merge) give the platform's.
    for stored_defaults in ({"quality": 90}, {"format": ""}):
        d = {**s, "defaults": stored_defaults}
        assert R.build_library_download_args({}, stored_defaults, "1", True, None, s=d)["format"] == expect
        assert R.search_dialog_initial(d, False)["format"] == expect
    # A resume whose folder names no format anywhere.
    work = tmp_path / "tmp_abc"
    work.mkdir()
    assert A.resume_format(str(work), s) == expect
    argv = A.build_resume_argv(url=URL, tmp_dir=str(work), kind="chapter", fmt=None, epub_layout=None, settings=s)
    assert _format_flag(argv) == expect


def test_a_saved_format_wins_over_the_platform(tmp_path):
    s = _resolved(tmp_path, "android", {"defaults": {"format": "pdf", "quality": 90}})
    assert s["defaults"] == {"format": "pdf", "quality": 90}
    for name in ("defaultsPlus", "newTab", "search"):
        assert R.final_args(RECIPES[name], s)["format"] == "pdf", name
    # The series' own format (its ledger) wins over both.
    lib = {"kind": "library", "input": {"meta": {"format": "epub"}, "chapters": "1", "folderPath": "/x"}}
    assert R.final_args(lib, s)["format"] == "epub"


def test_desktop_reads_are_the_old_rules_plus_an_empty_platform_table(tmp_path):
    for stored in ({}, {"defaults": None}, {"defaults": {"format": "cbz"}, "verboseAlways": False}):
        out = settings_schema.resolve_for_renderer(stored)
        assert out.pop("platformDefaults") == {}
        old = dict(stored)
        old["defaults"] = stored.get("defaults") or {}
        old["verboseAlways"] = stored.get("verboseAlways") is not False
        old["appAutoUpdate"] = True
        old["logUpdateInterval"] = 100
        assert out == old


def test_save_drops_every_read_only_key_and_the_file_never_holds_one(tmp_path):
    store = SettingsStore(str(tmp_path), "android")
    draft = {**store.resolved(), "isPackaged": True, "libraryDirDefault": "/sdcard/Android/data/x/files/manga",
             "libraryDir": "/storage/emulated/0/Documents"}
    stored, _seq = store.save(draft)
    on_disk = json.loads((tmp_path / "settings.json").read_text("utf-8"))
    for key in settings_schema.HOST_READ_ONLY_KEYS:
        assert key not in stored and key not in on_disk, key
    assert on_disk["libraryDir"] == "/storage/emulated/0/Documents"
    # What the user saw is what got saved: the draft's format was the platform's.
    assert on_disk["defaults"]["format"] == "cbz"
    # A store built later reads the same thing back.
    assert SettingsStore(str(tmp_path), "android").resolved()["platformDefaults"] == {"defaults": {"format": "cbz"}}


def test_resolved_reads_are_copies(tmp_path):
    store = SettingsStore(str(tmp_path), "android")
    a = store.resolved()
    a["platformDefaults"]["defaults"]["format"] = "epub"
    a["defaults"]["format"] = "epub"
    b = store.resolved()
    assert b["defaults"]["format"] == "cbz"
    assert settings_schema.PLATFORM_DEFAULTS["android"]["defaults"]["format"] == "cbz"


def test_an_unknown_platform_is_refused(tmp_path):
    with pytest.raises(ValueError):
        SettingsStore(str(tmp_path), "ios")
    assert not os.path.exists(tmp_path / "settings.json")
