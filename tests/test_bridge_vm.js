#!/usr/bin/env node
/* Node VM smoke test for plugin/bridge.js lastActivityAt tracking (no Zotero required).
 * Run: node tests/test_bridge_vm.js
 */

"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function makeEmitterTarget() {
  const map = new Map();
  return {
    addEventListener(type, fn) {
      if (!map.has(type)) map.set(type, new Set());
      map.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      map.get(type)?.delete(fn);
    },
    dispatch(type) {
      for (const fn of Array.from(map.get(type) || [])) fn({ type });
    },
    count(type) {
      return map.get(type)?.size || 0;
    },
    totalCount() {
      let n = 0;
      for (const set of map.values()) n += set.size;
      return n;
    },
  };
}

function makeHarness() {
  const prefs = Object.create(null);
  const intervals = new Set();
  let clockOffset = 0;

  const itemsTree = makeEmitterTarget();
  const collsTree = makeEmitterTarget();
  const winEvents = makeEmitterTarget();

  const stats = { pageIndex: 0, pageLabel: "1", pagesCount: 12 };
  const attachment = {
    id: 101,
    key: "ATTKEY01",
    libraryID: 1,
    attachmentContentType: "application/pdf",
    isAttachment: () => true,
    parentItem: {
      key: "PARENT01",
      getDisplayTitle: () => "Sample Paper",
      getField: () => "",
    },
    getAnnotations: () => [],
  };
  const reader = {
    type: "pdf",
    itemID: 101,
    _item: attachment,
    _internalReader: {
      _state: {
        primaryViewStats: stats,
        selectedAnnotationIDs: [],
      },
    },
    navigate: async ({ pageIndex }) => {
      stats.pageIndex = pageIndex;
      stats.pageLabel = String(pageIndex + 1);
    },
  };

  const fetchCalls = [];
  const win = {
    ...winEvents,
    setTimeout,
    clearTimeout,
    setInterval: (fn, ms) => {
      const id = setInterval(fn, ms);
      intervals.add(id);
      return id;
    },
    clearInterval: (id) => {
      clearInterval(id);
      intervals.delete(id);
    },
    document: {
      getElementById(id) {
        if (id === "zotero-items-tree") return itemsTree;
        if (id === "zotero-collections-tree") return collsTree;
        return null;
      },
    },
    Zotero_Tabs: {
      selectedID: "tab-1",
      selectedType: "reader",
      select(id) {
        this.selectedType = id === "zotero-pane" ? "library" : "reader";
      },
    },
    ZoteroPane: {
      getSelectedItems: () => [],
      getSelectedCollections: () => [],
    },
    fetch: async (url, opts) => {
      fetchCalls.push({ url, body: JSON.parse(opts.body) });
      return { ok: true, status: 200 };
    },
    AbortController,
  };

  const readerListeners = {};
  let notifierObserver = null;
  let notifierUnregistered = null;
  const errors = [];

  const Zotero = {
    isMac: false,
    isWin: true,
    isLinux: false,
    Prefs: {
      get: (key) => prefs[key],
      set: (key, val) => {
        prefs[key] = val;
      },
    },
    Server: { port: 23119, Endpoints: {}, init: async () => {} },
    getMainWindow: () => win,
    getMainWindows: () => [win],
    Reader: {
      _readers: [reader],
      getByTabID: (id) => (id === "tab-1" ? reader : null),
      registerEventListener: (name, fn) => {
        readerListeners[name] = fn;
      },
      unregisterEventListener: (name, fn) => {
        if (readerListeners[name] === fn) delete readerListeners[name];
      },
      open: async () => reader,
    },
    Notifier: {
      registerObserver: (obs) => {
        notifierObserver = obs;
        return "notifier-1";
      },
      unregisterObserver: (id) => {
        notifierUnregistered = id;
        notifierObserver = null;
      },
    },
    Libraries: { userLibraryID: 1, get: () => ({ groupID: null }), getAll: () => [] },
    Items: {
      getByLibraryAndKey: (libID, key) => (key === "ATTKEY01" ? attachment : null),
      get: () => null,
    },
    Collections: { getByLibraryAndKey: () => null },
    ItemTypes: { getName: () => "journalArticle" },
    PreferencePanes: { register: async () => {}, unregister: async () => {} },
    logError: (e) => errors.push(e),
    debug: () => {},
  };

  const Services = {
    obs: { addObserver: () => {}, removeObserver: () => {} },
    io: { getProtocolHandler: () => ({ wrappedJSObject: { _extensions: {} } }) },
  };

  const sandbox = {
    Zotero,
    Services,
    ChromeUtils: {},
    IOUtils: {},
    PathUtils: {},
    Components: {},
    Cc: {},
    Ci: {},
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    URLSearchParams,
    AbortController,
    Uint8Array,
    Blob,
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    __now: () => Date.now() + clockOffset,
  };
  vm.createContext(sandbox);
  vm.runInContext("Date.now = () => globalThis.__now();", sandbox);
  const code = fs.readFileSync(path.join(__dirname, "..", "plugin", "bridge.js"), "utf8");
  vm.runInContext(code, sandbox, { filename: "bridge.js" });

  return {
    sandbox,
    bridge: sandbox.ZoteroBridge.createBridge({
      id: "zotero-bridge@zotero-agent",
      version: "0.3.1",
      rootURI: "file:///plugin/",
    }),
    win,
    stats,
    reader,
    readerListeners,
    prefs,
    intervals,
    fetchCalls,
    errors,
    advance(ms) {
      clockOffset += ms;
    },
    get notifier() {
      return notifierObserver;
    },
    get notifierUnregistered() {
      return notifierUnregistered;
    },
    itemsTree,
    collsTree,
  };
}

async function getContext(h, query = "includePageText=false") {
  const Ctor = h.sandbox.Zotero.Server.Endpoints["/zotero-bridge/context"];
  const ep = new Ctor();
  const [code, , body] = await ep.init({ searchParams: new URLSearchParams(query) });
  assert.equal(code, 200, `GET /context returned ${code}: ${body}`);
  return JSON.parse(body);
}

async function main() {
  const h = makeHarness();
  await h.bridge.startup();

  // Local-only mode: ZERO background polling timers
  assert.equal(h.bridge.hasRemoteTarget(), false);
  assert.equal(h.bridge.pollTimer, null);
  assert.equal(h.intervals.size, 0, "No setInterval timers in local-only mode");

  // Initial passive GET establishes baseline signature and returns lastActivityAt fields
  h.advance(1000);
  const c1 = await getContext(h);
  assert.ok(Number.isInteger(c1.lastActivityAtMs), "lastActivityAtMs must be integer");
  assert.equal(c1.updatedAtMs, c1.lastActivityAtMs);
  assert.equal(c1.updatedAt, c1.lastActivityAt);
  assert.ok(c1.fetchedAt, "fetchedAt diagnostic field present");

  // 1. Two consecutive passive GETs separated by a delay return EXACT same lastActivityAtMs/updatedAtMs
  h.advance(30_000);
  const c2 = await getContext(h);
  assert.equal(c2.lastActivityAtMs, c1.lastActivityAtMs, "Passive GET must not bump lastActivityAtMs");
  assert.equal(c2.updatedAtMs, c1.updatedAtMs, "Passive GET must not bump updatedAtMs");
  assert.notEqual(c2.fetchedAt, c1.fetchedAt, "fetchedAt reflects diagnostic fetch time");

  // 2. Changing pageIndex bumps lastActivityAtMs
  h.advance(10_000);
  h.stats.pageIndex = 4;
  h.stats.pageLabel = "5";
  const c3 = await getContext(h);
  assert.equal(c3.pageIndex, 4);
  assert.ok(c3.lastActivityAtMs > c2.lastActivityAtMs, "pageIndex change must bump lastActivityAtMs");

  // Passive re-read with unchanged signature (even with selectionAgeSeconds aging) does NOT bump
  h.advance(5_000);
  const c4 = await getContext(h);
  assert.equal(c4.lastActivityAtMs, c3.lastActivityAtMs);

  // 3. Text selection via renderTextSelectionPopup bumps lastActivityAtMs
  h.advance(10_000);
  h.readerListeners.renderTextSelectionPopup({
    params: { annotation: { text: "key finding in paper", position: { pageIndex: 4 } }, pageLabel: "5" },
    reader: h.reader,
  });
  const c5 = await getContext(h);
  assert.ok(c5.lastActivityAtMs > c4.lastActivityAtMs, "Text selection must bump lastActivityAtMs");
  assert.equal(c5.selectionText, "key finding in paper");
  h.advance(5_000);
  const c5b = await getContext(h);
  assert.equal(c5b.lastActivityAtMs, c5.lastActivityAtMs, "Passive read after selection must not bump");

  // 4. Window interaction listeners (pointerup, focus, keydown) bump activity, throttled to 1/sec
  h.advance(10_000);
  h.win.dispatch("pointerup");
  const afterPointer = h.bridge.lastActivityAtMs;
  assert.ok(afterPointer > c5.lastActivityAtMs, "pointerup must bump lastActivityAtMs");

  h.advance(300); // within 1000ms throttle window
  h.win.dispatch("focus");
  assert.equal(h.bridge.lastActivityAtMs, afterPointer, "Rapid repeat window event must be throttled");

  h.advance(1_500); // past throttle window
  h.win.dispatch("focus");
  assert.ok(h.bridge.lastActivityAtMs > afterPointer, "focus after throttle window must bump");

  h.advance(2_000);
  h.win.dispatch("keydown");
  const afterKey = h.bridge.lastActivityAtMs;
  assert.ok(afterKey > afterPointer);
  const cWin = await getContext(h);
  assert.equal(cWin.lastActivityAtMs, afterKey, "GET returns interaction-bumped lastActivityAtMs");

  // 5. Notifier: background item modify does NOT bump; tab/select and tree select DO bump
  h.advance(10_000);
  h.notifier.notify("modify", "item", [1], {});
  assert.equal(h.bridge.lastActivityAtMs, afterKey, "Background item modify must NOT bump activity");

  h.advance(10_000);
  h.notifier.notify("select", "tab", ["tab-1"]);
  assert.ok(h.bridge.lastActivityAtMs > afterKey, "Tab notifier event must bump activity");
  const afterTab = h.bridge.lastActivityAtMs;

  h.advance(10_000);
  h.itemsTree.dispatch("select");
  assert.ok(h.bridge.lastActivityAtMs > afterTab, "Tree select event must bump activity");

  // 6. Explicit navigate() bumps activity even in local-only mode
  h.advance(10_000);
  const navRes = await h.bridge.navigate({ attachmentKey: "ATTKEY01", page: 7 });
  assert.equal(navRes.ok, true, JSON.stringify(navRes));
  assert.equal(h.stats.pageIndex, 6);
  assert.ok(h.bridge.lastActivityAtMs > afterTab, "navigate() must bump activity");
  const afterNav = h.bridge.lastActivityAtMs;

  // 7. Test Push (testPush) touches activity before pushing
  h.advance(10_000);
  h.prefs["extensions.zotero-bridge.remotePushUrl"] = "http://remote.example/context";
  const pushRes = await h.bridge.testPush();
  assert.equal(pushRes.ok, true, JSON.stringify(pushRes));
  assert.equal(h.fetchCalls.length, 1);
  assert.ok(h.bridge.lastActivityAtMs > afterNav, "testPush must bump lastActivityAtMs");
  assert.equal(h.fetchCalls[0].body.lastActivityAtMs, h.bridge.lastActivityAtMs);
  assert.equal(h.fetchCalls[0].body.updatedAtMs, h.bridge.lastActivityAtMs);

  // 8. shutdown() cleanly removes all window interaction listeners and subscriptions
  assert.equal(h.win.count("focus"), 1);
  assert.equal(h.win.count("pointerup"), 1);
  assert.equal(h.win.count("keydown"), 1);
  assert.equal(h.itemsTree.count("select"), 1);
  assert.equal(h.collsTree.count("select"), 1);

  await h.bridge.shutdown();

  assert.equal(h.win.count("focus"), 0, "focus listener removed on shutdown");
  assert.equal(h.win.count("pointerup"), 0, "pointerup listener removed on shutdown");
  assert.equal(h.win.count("keydown"), 0, "keydown listener removed on shutdown");
  assert.equal(h.win.totalCount(), 0, "No window listeners remain after shutdown");
  assert.equal(h.itemsTree.count("select"), 0);
  assert.equal(h.collsTree.count("select"), 0);
  assert.equal(h.readerListeners.renderTextSelectionPopup, undefined);
  assert.equal(h.notifier, null);
  assert.equal(h.notifierUnregistered, "notifier-1");
  assert.equal(h.bridge.pollTimer, null);
  assert.equal(h.sandbox.Zotero.Server.Endpoints["/zotero-bridge/context"], undefined);

  const frozen = h.bridge.lastActivityAtMs;
  h.advance(60_000);
  h.win.dispatch("focus");
  h.win.dispatch("pointerup");
  h.win.dispatch("keydown");
  assert.equal(h.bridge.lastActivityAtMs, frozen, "Post-shutdown events cannot mutate activity");
  assert.deepEqual(h.errors, [], "Zotero.logError was never called");

  console.log("PASS: all bridge.js VM smoke assertions passed");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
