// Runs the GENERATED renderer-side contract files under Node, in a vm context
// that stands in for a page, and prints what they did as JSON on stdout for
// tests/test_aio_core_contract.py (test_platform_*). Plan: android-shared-ui
// §16.1 / §16.7 (P4 S1).
//
// Scenarios:
//   android   assets/aio/android-transport.js over a fake WebMessageListener
//             object, then electron/aio-api.gen.js over the transport it made:
//             the wire messages, the allow-lists, replies, events, fileUrl, and
//             which electronAPI members exist.
//   desktop   aio-api.gen.js over a preload-shaped transport WITH platform.
//   legacy    aio-api.gen.js over a transport WITHOUT platform (reads desktop).
//   nobridge  android-transport.js on a page without the bridge object.
// The fake bridge records posts; the script answers them itself where a reply
// is needed, the way the Kotlin bridge (web/UiBridge.kt) does.
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const REPO = path.resolve(__dirname, "..", "..");
const TRANSPORT = fs.readFileSync(path.join(REPO, "android/app/src/main/assets/aio/android-transport.js"), "utf8");
const ADAPTER = fs.readFileSync(path.join(REPO, "UI-source/electron/aio-api.gen.js"), "utf8");

function page(extra) {
  const window = { console, ...extra };
  window.window = window;
  return vm.createContext(window);
}

function fakeBridge() {
  const posted = [];
  let listener = null;
  return {
    posted,
    deliver: (msg) => listener({ data: JSON.stringify(msg) }),
    obj: {
      postMessage: (s) => posted.push(JSON.parse(s)),
      addEventListener: (type, fn) => {
        if (type === "message") listener = fn;
      },
    },
  };
}

const flush = () => new Promise((r) => setImmediate(r));
const settle = (p) => p.then((v) => ({ ok: true, v }), (e) => ({ ok: false, e: String(e.message) }));

async function android() {
  const b = fakeBridge();
  const ctx = page({ aioBridge: b.obj });
  vm.runInContext(TRANSPORT, ctx);
  const out = { firstPost: b.posted[0], transportPlatform: ctx.__aioTransport.platform };
  const t = ctx.__aioTransport;

  // invoke → one post; a reply resolves, an error reply rejects.
  const p1 = settle(t.invoke("pick-file", [{ name: "Images", extensions: ["jpg"] }]));
  const inv = b.posted[b.posted.length - 1];
  b.deliver({ t: "reply", id: inv.id, ok: true, value: "/x/y.jpg" });
  const p2 = settle(t.invoke("open-file", "/nope"));
  const inv2 = b.posted[b.posted.length - 1];
  b.deliver({ t: "reply", id: inv2.id, ok: false, error: "no app" });
  b.deliver({ t: "reply", id: 9999, ok: true, value: 1 }); // unknown id: ignored
  out.invokeMsg = inv;
  out.reply = await p1;
  out.errorReply = await p2;
  const before = b.posted.length;
  out.refused = await settle(t.invoke("sync:get-state", {}));
  out.refusedPosted = b.posted.length - before;

  // events: args spread; unsubscribe stops delivery; unknown channel throws.
  const got = [];
  const off = t.on("downloads-changed", (a, c) => got.push([a, c]));
  b.deliver({ t: "event", channel: "downloads-changed", args: [{ seq: 1 }, "two"] });
  off();
  b.deliver({ t: "event", channel: "downloads-changed", args: [{ seq: 2 }] });
  b.deliver("not json at all");
  out.events = got;
  try {
    t.on("sync-event", () => {});
    out.onRefused = false;
  } catch (e) {
    out.onRefused = true;
  }
  out.fileUrl = [t.fileUrl("/storage/emulated/0/Documents/A #1?/c.jpg"), t.fileUrl("C:\\x\\y z.png")];

  // electronAPI over it: members, platform, and a held call (aio:ready first).
  vm.runInContext(ADAPTER, ctx);
  const api = ctx.electronAPI;
  out.members = Object.keys(api).sort();
  out.platform = api.platform;
  const n0 = b.posted.length;
  const s = settle(api.getSettings());
  await flush();
  const ready = b.posted[n0];
  b.deliver({ t: "reply", id: ready.id, ok: true, value: { ok: true } });
  await flush();
  await flush();
  const gs = b.posted[n0 + 1];
  b.deliver({ t: "reply", id: gs.id, ok: true, value: { theme: "dark" } });
  out.heldCall = { first: ready.channel, second: gs && gs.channel, result: await s };
  return out;
}

function adapterOver(platform) {
  const ctx = page({
    __aioTransport: {
      ...(platform ? { platform } : {}),
      invoke: () => Promise.resolve(null),
      on: () => () => {},
    },
  });
  vm.runInContext(ADAPTER, ctx);
  return { members: Object.keys(ctx.electronAPI).sort(), platform: ctx.electronAPI.platform };
}

(async () => {
  const nob = page({});
  vm.runInContext(TRANSPORT, nob);
  const result = {
    android: await android(),
    desktop: adapterOver({ name: "desktop", caps: { deviceSync: true } }),
    legacy: adapterOver(null),
    nobridge: { transport: typeof nob.__aioTransport },
  };
  process.stdout.write(JSON.stringify(result));
})().catch((e) => {
  console.error(e && e.stack ? e.stack : e);
  process.exit(1);
});
