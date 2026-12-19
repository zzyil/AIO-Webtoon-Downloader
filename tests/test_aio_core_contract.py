"""Contract conformance for aio_core (plan: sync-temp/plans/android-shared-ui.md §13).

Pins, statically:
- the generated JS (preload.js, aio-api.gen.js, core/contract.gen.js) matches
  aio_core/contract.py (run `python -m aio_core.codegen` after a contract change);
- every `electronAPI.X` the renderer or setup.html uses is in the contract;
- every host channel the contract routes to has a handler in main.js, or is a
  Device Sync channel registered from sync/contract.js;
- every renderer event channel is sent somewhere in electron/ (literally, or
  by main.js's forwarder of core events);
- the core's Device Sync key list equals sync-settings.js SYNC_SETTING_SPECS;
- per platform (P4, plan §16.7): the generated adapter keeps only the current
  platform's members, and Android's transport and Kotlin tables carry only
  Android's channels (tests/js/contract_platforms.js runs the generated JS).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

import pytest

from aio_core import codegen, contract
from aio_core.store import settings_schema

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(REPO, "UI-source")
ELECTRON = os.path.join(UI, "electron")
GENERATED = {"preload.js", "aio-api.gen.js", "contract.gen.js"}


def _read(*parts: str) -> str:
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


def _walk(root: str, exts: tuple[str, ...]):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ("node_modules", "dist")]
        for fn in filenames:
            if fn.endswith(exts):
                yield os.path.join(dirpath, fn)


def test_generated_files_are_current():
    r = subprocess.run([sys.executable, "-m", "aio_core.codegen", "--check"], cwd=REPO,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_codegen_is_deterministic():
    for fn in codegen.OUTPUTS.values():
        assert fn() == fn()


def test_every_renderer_member_used_is_in_the_contract():
    members = ({m.name for m in contract.RENDERER_METHODS} | {e.name for e in contract.RENDERER_EVENTS}
               | set(contract.ADAPTER_MEMBERS))
    used: dict[str, str] = {}
    sources = list(_walk(os.path.join(UI, "src"), (".js", ".jsx"))) + [os.path.join(ELECTRON, "setup.html")]
    for path in sources:
        for name in re.findall(r"electronAPI\??\.\??([A-Za-z_]\w*)", _read(path)):
            used.setdefault(name, os.path.relpath(path, REPO))
    missing = {n: where for n, where in used.items() if n not in members}
    assert not missing, f"renderer uses members the contract lacks: {missing}"


def test_every_host_channel_has_a_handler():
    main = _read(ELECTRON, "main.js")
    handled = set(re.findall(r'ipcMain\.handle\(\s*"([^"]+)"', main))
    # sync/contract.js builds CHANNELS from a names list, so ask Node for the values.
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH (needed to read sync/contract.js CHANNELS)")
    r = subprocess.run([node, "-e", "console.log(JSON.stringify(Object.values(require(process.argv[1]).CHANNELS)))",
                        os.path.join(ELECTRON, "sync", "contract.js")], capture_output=True, text=True, check=True)
    sync_channels = set(json.loads(r.stdout))
    for m in contract.renderer_methods("desktop"):
        if m.owner != "host":
            continue
        if m.target.startswith("sync:"):
            assert m.target in sync_channels, f"{m.name}: {m.target} not in sync/contract.js"
        else:
            assert m.target in handled, f"{m.name}: no ipcMain.handle(\"{m.target}\") in main.js"
    router = _read(ELECTRON, "core", "router.js")
    for ch in contract.ADAPTER_CHANNELS:
        assert f'"{ch}"' in router, f"adapter channel {ch} not handled in core/router.js"


def test_no_handler_left_for_core_owned_members():
    # A core-owned member must not also keep an old main.js channel, or two
    # writers of the same file would exist again.
    main = _read(ELECTRON, "main.js")
    for old in ("get-history", "queue:get", "queue:save"):
        assert f'ipcMain.handle("{old}"' not in main, old


def test_every_renderer_event_is_sent_by_electron():
    """A channel is sent either literally somewhere in electron/, or by main's
    forwarder of core events (contract.gen.js CORE_EVENT_CHANNELS), which must
    then really be wired in main.js."""
    text = "\n".join(_read(p) for p in _walk(ELECTRON, (".js",)) if os.path.basename(p) not in GENERATED)
    forwarded = {e.channel for e in contract.CORE_EVENTS if e.channel}
    if forwarded:
        main = _read(ELECTRON, "main.js")
        assert re.search(r"CORE_EVENT_CHANNELS\[method\]", main) and 'coreClient.on("event"' in main, \
            "main.js no longer forwards core events by CORE_EVENT_CHANNELS"
    for e in contract.renderer_events("desktop"):
        assert e.channel in forwarded or f'"{e.channel}"' in text, f"{e.name}: nothing in electron/ sends {e.channel!r}"


def test_every_android_only_event_is_sent_by_the_android_side():
    """An event only Android has is raised by the in-process transport (Python)
    or by the Kotlin host; one nobody sends would be a dead subscription."""
    inproc = _read(REPO, "aio_core", "transport_inproc.py")
    web = os.path.join(REPO, "android", "app", "src", "main", "java", "com", "aio", "downloader", "web")
    kotlin = "\n".join(_read(p) for p in _walk(web, (".kt",)) if os.path.basename(p) != "Contract.kt")
    for e in contract.RENDERER_EVENTS:
        if "desktop" in e.platforms:
            continue
        assert f'"{e.channel}"' in inproc or f'"{e.channel}"' in kotlin, f"{e.name}: nothing sends {e.channel!r}"


def test_forwarded_core_events_are_renderer_events():
    # A renderer event, or a channel the generated adapter reads itself (aio:op-done).
    renderer = {e.channel for e in contract.RENDERER_EVENTS} | set(contract.ADAPTER_EVENT_CHANNELS)
    for e in contract.CORE_EVENTS:
        if e.channel:
            assert e.channel in renderer, f"{e.name} forwards to {e.channel!r}, which no renderer event reads"


def test_adapter_reads_the_op_done_channel():
    adapter = _read(ELECTRON, "aio-api.gen.js")
    assert all(f'"{c}"' in adapter for c in contract.ADAPTER_EVENT_CHANNELS)
    assert any(m.long for m in contract.RENDERER_METHODS) and "coreLong(" in adapter


def test_sync_host_section_matches_sync_settings():
    spec = _read(ELECTRON, "sync", "sync-settings.js")
    block = spec[spec.index("const SYNC_SETTING_SPECS"):spec.index("});", spec.index("const SYNC_SETTING_SPECS"))]
    keys = set(re.findall(r"^\s*(sync\w+):", block, re.M))
    assert keys == set(settings_schema.HOST_SECTIONS["sync"])


def test_desktop_host_section_matches_host_settings_js():
    js = _read(ELECTRON, "core", "host-settings.js")
    keys = set(re.findall(r'"(\w+)"', js[js.index("const PATH_KEYS"):js.index(";", js.index("const PATH_KEYS"))]))
    assert keys == set(settings_schema.HOST_SECTIONS["desktop"])


def test_contract_hash_is_stable_and_in_generated_tables():
    assert contract.contract_hash() == contract.contract_hash()
    assert contract.contract_hash() in _read(ELECTRON, "core", "contract.gen.js")



# ── Platforms (P4 S1) ──

ANDROID_TRANSPORT = os.path.join(REPO, "android", "app", "src", "main", "assets", "aio", "android-transport.js")
KOTLIN_CONTRACT = os.path.join(REPO, "android", "app", "src", "main", "java", "com", "aio", "downloader", "web",
                               "Contract.kt")


@pytest.fixture(scope="module")
def platform_run():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH (runs the generated JS)")
    r = subprocess.run([node, os.path.join(REPO, "tests", "js", "contract_platforms.js")],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _members(platform: str) -> set[str]:
    return ({m.name for m in contract.renderer_methods(platform)} | {e.name for e in contract.renderer_events(platform)}
            | set(contract.ADAPTER_MEMBERS))


def test_platform_adapter_keeps_only_the_platforms_members(platform_run):
    assert set(platform_run["android"]["members"]) == _members("android")
    assert set(platform_run["desktop"]["members"]) == _members("desktop")
    # A transport from before platforms existed reads as desktop with no caps.
    assert set(platform_run["legacy"]["members"]) == _members("desktop")
    assert platform_run["legacy"]["platform"] == {"name": "desktop", "caps": {}}
    assert platform_run["android"]["platform"] == {"name": "android", "caps": contract.CAPABILITIES["android"]}
    # What the renderer's existing guards rely on (useDeviceSync, LibraryTab openFolder).
    assert "syncGetState" not in platform_run["android"]["members"]
    assert "openFolder" not in platform_run["android"]["members"]


def test_platform_android_transport_wire(platform_run):
    a = platform_run["android"]
    assert a["firstPost"] == {"t": "hello"}  # Kotlin's reply proxy exists only after a post
    assert a["invokeMsg"] == {"t": "invoke", "id": 1, "channel": "pick-file",
                              "args": [[{"name": "Images", "extensions": ["jpg"]}]]}
    assert a["reply"] == {"ok": True, "v": "/x/y.jpg"}
    assert a["errorReply"] == {"ok": False, "e": "no app"}
    assert a["refused"]["ok"] is False and a["refusedPosted"] == 0  # a desktop-only channel never leaves the page
    assert a["onRefused"] is True
    assert a["events"] == [[{"seq": 1}, "two"]]  # args spread; nothing after unsubscribe; bad JSON ignored
    assert a["heldCall"] == {"first": "aio:ready", "second": "get-settings",
                             "result": {"ok": True, "v": {"theme": "dark"}}}
    assert a["fileUrl"] == [
        "https://appassets.androidplatform.net/localfile/storage/emulated/0/Documents/A%20%231%3F/c.jpg",
        "https://appassets.androidplatform.net/localfile/C%3A/x/y%20z.png",
    ]
    assert platform_run["nobridge"] == {"transport": "undefined"}


def _quoted_set(text: str, start: str) -> set[str]:
    i = text.index(start)
    return set(re.findall(r'"([^"]+)"', text[i:text.index(")", i)]))


def test_platform_android_tables_hold_only_android_channels():
    desktop_only = ({m.target for m in contract.RENDERER_METHODS if m.owner == "host"}
                    - {m.target for m in contract.renderer_methods("android") if m.owner == "host"})
    assert desktop_only, "expected desktop-only host channels (Device Sync, setup, quit gate)"
    transport = _read(ANDROID_TRANSPORT)
    kt = _read(KOTLIN_CONTRACT)
    kt_invoke = _quoted_set(kt, "val INVOKE_CHANNELS")
    assert kt_invoke == set(codegen._invoke_channels("android"))
    for ch in desktop_only:
        assert f'"{ch}"' not in transport, ch
        assert ch not in kt_invoke, ch
    # Every Android host channel has a HostChannels method and a dispatch case.
    for m in contract.renderer_methods("android"):
        if m.owner == "host":
            assert f"fun {m.name}(args: JSONArray, reply: Reply)" in kt, m.name
            assert f'"{m.target}" -> host.{m.name}(args, reply)' in kt, m.name
    served = {h.name for h in contract.HOST_METHODS if h.served_by == "host"}
    assert _quoted_set(kt, "val HOST_METHODS_SERVED_BY_HOST") == served
    assert f'CONTRACT_HASH = "{contract.contract_hash()}"' in kt


def test_platform_capabilities_cover_the_same_keys():
    rows = list(contract.CAPABILITIES.values())
    assert all(set(r) == set(rows[0]) for r in rows)
    # Each desktop-only member family is switched off on Android in the caps too,
    # so a renderer reading caps and one probing members agree.
    caps = contract.CAPABILITIES["android"]
    assert not caps["deviceSync"] and not caps["setupWizard"] and not caps["quitGate"]
    assert not caps["revealFolder"] and not caps["comixLogin"]
    # The cap says what transport_inproc.py enforces: two engine ops at once.
    from aio_core.transport_inproc import OP_CAPACITY
    assert OP_CAPACITY == 2 and not caps["manyChecks"]


def test_every_member_the_page_calls_is_in_the_contract():
    """A call to a member the contract lacks is a silent no-op (`?.`) or a crash."""
    import re
    from pathlib import Path

    known = {x.name for x in (*contract.RENDERER_METHODS, *contract.RENDERER_EVENTS)} | {"platform"}
    src = Path(__file__).resolve().parent.parent / "UI-source" / "src"
    used = {}
    for path in src.rglob("*.js*"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip().startswith(("//", "*")):
                for name in re.findall(r"electronAPI\??\.(\w+)", line):
                    used.setdefault(name, path.name)
    assert len(used) > 20 and {k: v for k, v in used.items() if k not in known} == {}
