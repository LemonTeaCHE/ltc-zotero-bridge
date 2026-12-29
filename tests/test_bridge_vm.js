#!/usr/bin/env node
/* Node VM test suite for plugin/bridge.js (no Zotero runtime required).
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
    dispatch(type, event = {}) {
      for (const fn of Array.from(map.get(type) || [])) fn({ type, ...event });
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

function makeChars(text, { y = 100 } = {}) {
  const out = [];
  let x = 10;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === "\n") {
      if (out.length) out[out.length - 1].lineBreakAfter = true;
      y += 14;
      x = 10;
      continue;
    }
    if (ch === " ") {
      if (out.length) out[out.length - 1].spaceAfter = true;
      x += 5;
      continue;
    }
    out.push({
      c: ch,
      rect: [x, y, x + 7, y + 10],
      lineBreakAfter: false,
      spaceAfter: false,
    });
    x += 7;
  }
  return out;
}

function makeHarness({ fetchImpl } = {}) {
  const prefs = Object.create(null);
  const intervals = new Set();
  let clockOffset = 0;

  const itemsTree = makeEmitterTarget();
  const collsTree = makeEmitterTarget();
  const winEvents = makeEmitterTarget();

  const stats = { pageIndex: 0, pageLabel: "1", pagesCount: 12 };
  const pdfPages = {
    0: { chars: makeChars("Page zero intro text.") },
    1: { chars: makeChars("This describes micro-\nmechanics in porous media.") },
    2: { chars: makeChars("中文文献中的核心实验结论与误差分析。") },
    3: { chars: makeChars("Cross-page quote sits on page four.") },
  };
  const view = {
    _numPages: 12,
    _pageLabels: null,
    _pdfPages: pdfPages,
    _ensureBasicPageData: async () => {},
    initializedPromise: Promise.resolve(),
  };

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

  const navigations = [];
  const reader = {
    type: "pdf",
    itemID: 101,
    tabID: "tab-1",
    _item: attachment,
    _initPromise: Promise.resolve(),
    _internalReader: {
      _lastView: view,
      _primaryView: view,
      _state: {
        primaryViewStats: stats,
        selectedAnnotationIDs: [],
      },
    },
    navigate: async (arg) => {
      navigations.push(arg);
      const idx = arg?.position?.pageIndex ?? arg?.pageIndex;
      if (Number.isInteger(idx)) {
        stats.pageIndex = idx;
        stats.pageLabel = String(idx + 1);
      }
    },
  };

  const fetchCalls = [];
  const savedNotes = [];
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
      fetchCalls.push({ url, headers: opts.headers, body: JSON.parse(opts.body) });
      if (fetchImpl) return fetchImpl(url, opts);
      return { ok: true, status: 200, text: async () => '{"ok":true}' };
    },
    AbortController,
  };

  const readerListeners = {};
  let notifierObserver = null;
  let notifierUnregistered = null;
  const errors = [];
  let noteCounter = 1;

  class MockItem {
    constructor(type) {
      this.type = type;
      this.libraryID = 1;
      this.parentID = null;
      this.id = 0;
      this.key = "";
      this._note = "";
    }
    addToCollection(id) {
      this.collectionID = id;
    }
    setNote(html) {
      this._note = html;
    }
    async saveTx() {
      if (!this.id) {
        this.id = 900 + noteCounter;
        this.key = `NOTE000${noteCounter++}`;
      }
      savedNotes.push(this);
    }
    async eraseTx() {}
  }

  let openImpl = async () => reader;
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
    Server: {
      port: 23119,
      responseCodes: { 200: "OK", 201: "Created", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 500: "Internal Server Error" },
      Endpoints: {},
      init: async () => {},
    },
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
      open: (...args) => openImpl(...args),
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
    Libraries: { userLibraryID: 1, get: () => ({ groupID: null, editable: true }), getAll: () => [] },
    Groups: { getLibraryIDFromGroupID: (gid) => 100 + gid },
    Items: {
      getByLibraryAndKey: (libID, key) => (key === "ATTKEY01" ? attachment : null),
      get: () => null,
    },
    Item: MockItem,
    Attachments: {
      importEmbeddedImage: async () => ({ key: "IMGKEY01" }),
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
    URL,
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
    testApi: sandbox.ZoteroBridge._test,
    bridge: sandbox.ZoteroBridge.createBridge({
      id: "zotero-bridge@ltc-zotero-bridge",
      version: "0.4.0",
      rootURI: "file:///plugin/",
    }),
    win,
    stats,
    view,
    reader,
    readerListeners,
    prefs,
    intervals,
    fetchCalls,
    navigations,
    savedNotes,
    errors,
    setOpenImpl(fn) {
      openImpl = fn;
    },
    setFetchImpl(fn) {
      fetchImpl = fn;
    },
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

async function callEndpoint(h, route, req = {}) {
  const Ctor = h.sandbox.Zotero.Server.Endpoints[route];
  assert.ok(Ctor, `Endpoint ${route} must be registered`);
  const ep = new Ctor();
  const [code, headers, body] = await ep.init(req);
  return { code, headers, body: JSON.parse(body) };
}

async function getContext(h, query = "includePageText=false", headers = { host: "127.0.0.1:23119" }) {
  const res = await callEndpoint(h, "/zotero-bridge/context", {
    searchParams: new URLSearchParams(query),
    headers,
  });
  assert.equal(res.code, 200, `GET /context returned ${res.code}: ${JSON.stringify(res.body)}`);
  return res.body;
}

function makeFakeElement(attrs = {}) {
  const em = makeEmitterTarget();
  return {
    ...em,
    type: attrs.type || "text",
    value: attrs.value || "",
    textContent: "",
    disabled: false,
    open: false,
    isConnected: true,
    style: {},
    getAttribute: (k) => attrs[k] ?? null,
  };
}

async function testActivityAndLifecycle() {
  const h = makeHarness();
  await h.bridge.startup();

  // Local-only mode: ZERO background polling timers
  assert.equal(h.bridge.hasRemoteTarget(), false);
  assert.equal(h.bridge.pollTimer, null);
  assert.equal(h.intervals.size, 0, "No setInterval timers in local-only mode");

  h.advance(1000);
  const c1 = await getContext(h);
  assert.ok(Number.isInteger(c1.lastActivityAtMs), "lastActivityAtMs must be integer");
  assert.ok(c1.lastActivityAt, "lastActivityAt ISO present");
  assert.equal(c1.updatedAtMs, undefined, "redundant updatedAtMs removed");
  assert.equal(c1.fetchedAt, undefined, "redundant fetchedAt removed");

  // Consecutive passive GETs return exact same lastActivityAtMs
  h.advance(30_000);
  const c2 = await getContext(h);
  assert.equal(c2.lastActivityAtMs, c1.lastActivityAtMs, "Passive GET must not bump lastActivityAtMs");

  // Changing pageIndex bumps lastActivityAtMs
  h.advance(10_000);
  h.stats.pageIndex = 4;
  h.stats.pageLabel = "5";
  const c3 = await getContext(h);
  assert.equal(c3.pageIndex, 4);
  assert.ok(c3.lastActivityAtMs > c2.lastActivityAtMs, "pageIndex change must bump lastActivityAtMs");

  // Passive re-read does not bump
  h.advance(5_000);
  const c4 = await getContext(h);
  assert.equal(c4.lastActivityAtMs, c3.lastActivityAtMs);

  // Text selection bumps lastActivityAtMs and sanitizes "-" pageLabel
  h.advance(10_000);
  h.readerListeners.renderTextSelectionPopup({
    params: { annotation: { text: "key finding in paper", position: { pageIndex: 4 }, pageLabel: "-" } },
    reader: h.reader,
  });
  const c5 = await getContext(h);
  assert.ok(c5.lastActivityAtMs > c4.lastActivityAtMs, "Text selection must bump lastActivityAtMs");
  assert.equal(c5.selectionText, "key finding in paper");
  assert.equal(c5.selectionPageLabel, "5", "Dash selectionPageLabel must fall back to 1-based page");

  // Window interactions bump activity with 1s throttle
  h.advance(10_000);
  h.win.dispatch("pointerup");
  const afterPointer = h.bridge.lastActivityAtMs;
  assert.ok(afterPointer > c5.lastActivityAtMs);
  h.advance(300);
  h.win.dispatch("focus");
  assert.equal(h.bridge.lastActivityAtMs, afterPointer);
  h.advance(1_500);
  h.win.dispatch("focus");
  assert.ok(h.bridge.lastActivityAtMs > afterPointer);

  // Background item modify does NOT bump; tab select DOES
  const beforeMod = h.bridge.lastActivityAtMs;
  h.advance(10_000);
  h.notifier.notify("modify", "item", [1], {});
  assert.equal(h.bridge.lastActivityAtMs, beforeMod);
  h.notifier.notify("select", "tab", ["tab-1"]);
  assert.ok(h.bridge.lastActivityAtMs > beforeMod);

  // Clean shutdown + reload cycle
  await h.bridge.shutdown();
  assert.equal(h.win.totalCount(), 0);
  assert.equal(h.itemsTree.count("select"), 0);
  assert.equal(h.collsTree.count("select"), 0);
  assert.equal(h.readerListeners.renderTextSelectionPopup, undefined);
  assert.equal(h.notifier, null);
  assert.equal(h.notifierUnregistered, "notifier-1");
  assert.equal(h.sandbox.Zotero.Server.Endpoints["/zotero-bridge/context"], undefined);

  // Reload cleanly
  await h.bridge.startup();
  assert.ok(h.sandbox.Zotero.Server.Endpoints["/zotero-bridge/context"]);
  assert.equal(h.win.count("focus"), 1);
  await h.bridge.shutdown();
  assert.equal(h.win.totalCount(), 0);
  assert.deepEqual(h.errors, []);
}

async function testSecurityGuards() {
  const h = makeHarness();
  await h.bridge.startup();

  // CSRF: reject non-empty Origin on ALL endpoints
  for (const route of ["/zotero-bridge/health", "/zotero-bridge/context", "/zotero-bridge/navigate", "/zotero-bridge/note"]) {
    const res = await callEndpoint(h, route, {
      headers: { host: "127.0.0.1:23119", origin: "https://evil.example" },
      searchParams: new URLSearchParams(),
      data: {},
    });
    assert.equal(res.code, 403, `${route} must reject Origin header`);
    assert.equal(res.body.ok, false);
  }

  // CSRF: reject cross-site Sec-Fetch-Site
  const sfs = await callEndpoint(h, "/zotero-bridge/context", {
    headers: { host: "127.0.0.1:23119", "sec-fetch-site": "cross-site" },
    searchParams: new URLSearchParams(),
  });
  assert.equal(sfs.code, 403);

  // DNS rebinding: reject non-loopback Host
  const badHost = await callEndpoint(h, "/zotero-bridge/health", {
    headers: { host: "rebind.attacker.example:23119" },
  });
  assert.equal(badHost.code, 403);

  // Valid loopback hosts succeed
  for (const host of ["127.0.0.1:23119", "localhost:23119", "[::1]:23119"]) {
    const okRes = await callEndpoint(h, "/zotero-bridge/health", { headers: { host } });
    assert.equal(okRes.code, 200, `Expected 200 for host ${host}`);
  }

  // Payload size cap on /navigate (> 16 KB)
  const bigNav = await callEndpoint(h, "/zotero-bridge/navigate", {
    headers: { host: "127.0.0.1:23119" },
    data: { attachmentKey: "ATTKEY01", page: 1, quote: "a".repeat(20_000) },
  });
  assert.equal(bigNav.code, 400);
  assert.match(bigNav.body.error, /Payload too large/i);

  // Non-object JSON rejected cleanly on /navigate and /note
  const arrNav = await callEndpoint(h, "/zotero-bridge/navigate", {
    headers: { host: "127.0.0.1:23119" },
    data: "[]",
  });
  assert.equal(arrNav.code, 400);
  assert.match(arrNav.body.error, /Expected JSON object/i);

  // Too many images rejected on /note
  const manyImgs = await callEndpoint(h, "/zotero-bridge/note", {
    headers: { host: "127.0.0.1:23119" },
    data: { content: "hi", images: Array.from({ length: 21 }, () => "aGVsbG8=") },
  });
  assert.equal(manyImgs.code, 400);
  assert.match(manyImgs.body.error, /Too many images/i);

  await h.bridge.shutdown();
}

async function testXssAndMarkdown() {
  const h = makeHarness();
  await h.bridge.startup();
  const { sanitizeNoteHtml, markdownToHtml } = h.testApi;

  const evilHtml = [
    '<div><script>alert(1)</script>',
    '<iframe src="https://evil.example"></iframe>',
    '<svg onload="alert(2)"><circle/></svg>',
    '<img src=x/onerror=alert(3)>',
    '<a href="java&#x09;script:alert(4)">bad</a>',
    '<a href="data:text/html,<script>alert(5)</script>">bad2</a>',
    '<p style="width:expression(alert(6))">styled</p>',
    '<a href="zotero://open-pdf/library/items/ATTKEY01?page=2&amp;quote=ok">good</a>',
    '<a href="mailto:research@example.org">mail</a></div>',
  ].join("");

  const clean = sanitizeNoteHtml(evilHtml);
  assert.ok(!/<script/i.test(clean), "script stripped");
  assert.ok(!/<iframe/i.test(clean), "iframe stripped");
  assert.ok(!/<svg/i.test(clean), "svg stripped");
  assert.ok(!/onerror/i.test(clean), "slash-delimited onerror stripped");
  assert.ok(!/javascript:/i.test(clean), "entity-obfuscated javascript: stripped");
  assert.ok(!/data:text\/html/i.test(clean), "data:text/html stripped");
  assert.ok(!/expression\s*\(/i.test(clean), "CSS expression stripped");
  assert.ok(clean.includes('href="zotero://open-pdf/library/items/ATTKEY01?page=2&amp;quote=ok"'), "zotero:// preserved");
  assert.ok(clean.includes('href="mailto:research@example.org"'), "mailto: preserved");

  // End-to-end /note endpoint runs sanitizer and guards width/height NaN
  const noteRes = await callEndpoint(h, "/zotero-bridge/note", {
    headers: { host: "127.0.0.1:23119" },
    data: {
      content: '<div><p>Safe</p><img src=x/onerror=alert(1)><script>evil()</script></div>',
      images: [{ data: "aGVsbG8=", width: "NaN", height: 240 }],
    },
  });
  assert.equal(noteRes.code, 201);
  const noteHtml = h.savedNotes[h.savedNotes.length - 1]._note;
  assert.ok(!/onerror|script/i.test(noteHtml));
  assert.ok(!noteHtml.includes("NaN"));
  assert.ok(noteHtml.includes('height="240"'));

  // Markdown code fences containing #, |, <script>, and ~~~ fences
  const md = [
    "```python",
    "# not a heading",
    "| not | a table |",
    "<script>alert(1)</script>",
    "```",
    "~~~",
    "## also literal",
    "~~~",
    "[Email](mailto:user@example.org) and [Bad](javascript:alert(1))",
  ].join("\n");
  const mdHtml = markdownToHtml(md);
  assert.ok(!mdHtml.includes("<h1>"));
  assert.ok(!mdHtml.includes("<table>"));
  assert.ok(mdHtml.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
  assert.ok(mdHtml.includes("## also literal"));
  assert.ok(mdHtml.includes('href="mailto:user@example.org"'));
  assert.ok(!mdHtml.includes("javascript:"));

  await h.bridge.shutdown();
}

async function testPageLabelSanitization() {
  const h = makeHarness();
  await h.bridge.startup();
  const { sanitizePageLabel } = h.testApi;

  // Direct unit tests for dash/placeholder pageLabel fallback
  assert.equal(sanitizePageLabel("-", 3, null), "4");
  assert.equal(sanitizePageLabel("—", 0, null), "1");
  assert.equal(sanitizePageLabel("   ", 5, null), "6");
  assert.equal(sanitizePageLabel("-", 3, ["i", "ii", "1", "14"]), "14");
  assert.equal(sanitizePageLabel("13", 0, null), "13");
  assert.equal(sanitizePageLabel("xiv", 2, null), "xiv");
  assert.equal(sanitizePageLabel("A-3", 5, null), "A-3");
  assert.equal(sanitizePageLabel("-", null, null), null);

  // Live getContext integration: Mac stats.pageLabel = "-" at pageIndex 3 -> "4"
  h.stats.pageIndex = 3;
  h.stats.pageLabel = "-";
  h.view._pageLabels = null;
  const ctx1 = await getContext(h);
  assert.equal(ctx1.pageIndex, 3);
  assert.equal(ctx1.pageNumber, 4);
  assert.equal(ctx1.pageLabel, "4");

  // When view._pageLabels has a real label, prefer it over "-"
  h.view._pageLabels = ["13", "14", "15", "16"];
  const ctx2 = await getContext(h);
  assert.equal(ctx2.pageLabel, "16");

  await h.bridge.shutdown();
}

async function testPrefpaneUx() {
  const h = makeHarness();
  await h.bridge.startup();

  const deviceInput = makeFakeElement({ "data-pref": "deviceName" });
  const urlInput = makeFakeElement({ "data-pref": "remotePushUrl" });
  const tokenInput = makeFakeElement({ "data-pref": "remoteToken", type: "password" });
  const syncInput = makeFakeElement({ "data-pref": "syncFilePath" });
  const saveBtn = makeFakeElement();
  const testBtn = makeFakeElement();
  const copyBtn = makeFakeElement();
  const toggleBtn = makeFakeElement();
  const statusCard = makeFakeElement();
  const statusEl = makeFakeElement();
  const detailWrap = makeFakeElement();
  const detailEl = makeFakeElement();
  const summaryEl = makeFakeElement();

  const bySelector = {
    "#zotero-bridge-status-card": statusCard,
    "#zotero-bridge-status": statusEl,
    "#zotero-bridge-detail-wrap": detailWrap,
    "#zotero-bridge-detail": detailEl,
    "#zotero-bridge-context-summary": summaryEl,
    "#zotero-bridge-save": saveBtn,
    "#zotero-bridge-test-push": testBtn,
    "#zotero-bridge-copy-health": copyBtn,
    "#zotero-bridge-toggle-token": toggleBtn,
    '[data-pref="remoteToken"]': tokenInput,
  };
  const root = {
    isConnected: true,
    querySelector: (s) => bySelector[s] || null,
    querySelectorAll: (s) => (s === "[data-pref]" ? [deviceInput, urlInput, tokenInput, syncInput] : []),
  };
  const paneWin = {
    ...makeEmitterTarget(),
    setInterval: h.win.setInterval,
    clearInterval: h.win.clearInterval,
  };

  h.bridge.mountPrefPane(root, paneWin);

  // Toggle show/hide token
  assert.equal(tokenInput.type, "password");
  toggleBtn.dispatch("click");
  assert.equal(tokenInput.type, "text");
  assert.equal(toggleBtn.textContent, "Hide");
  toggleBtn.dispatch("click");
  assert.equal(tokenInput.type, "password");

  // Paste whitespace + accidental leading "Bearer " and click Test Push WITHOUT clicking Save first
  deviceInput.value = "  MacBook  ";
  urlInput.value = "  http://100.64.0.2:23125/context  ";
  tokenInput.value = "  Bearer   secret-tok-999  \n";

  // Trigger click and flush promises
  testBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 30));

  assert.equal(h.prefs["extensions.zotero-bridge.deviceName"], "MacBook");
  assert.equal(h.prefs["extensions.zotero-bridge.remotePushUrl"], "http://100.64.0.2:23125/context");
  assert.equal(h.prefs["extensions.zotero-bridge.remoteToken"], "secret-tok-999");
  assert.equal(tokenInput.value, "secret-tok-999", "Input value cleaned in place");
  assert.equal(h.fetchCalls.length, 1);
  assert.equal(h.fetchCalls[0].headers.Authorization, "Bearer secret-tok-999", "No double Bearer prefix");
  assert.match(statusEl.textContent, /^Connected \(200 OK, \d+ ms\)$/);
  assert.ok(!statusEl.textContent.includes("{"), "Status must NOT dump raw JSON");
  assert.equal(detailWrap.style.display, "none");

  // 401 response shows concise human-readable hint + collapsible detail
  h.setFetchImpl(async () => ({
    ok: false,
    status: 401,
    text: async () => '{"ok":false,"error":"Unauthorized"}',
  }));
  testBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 30));
  assert.match(statusEl.textContent, /401 Unauthorized — check Remote Bearer token/);
  assert.equal(detailWrap.style.display, "block");
  assert.ok(detailEl.textContent.includes("Unauthorized"));

  // Invalid URL without scheme is caught before fetch
  urlInput.value = "100.64.0.2:23125/context";
  const beforeCalls = h.fetchCalls.length;
  testBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(h.fetchCalls.length, beforeCalls);
  assert.match(statusEl.textContent, /http:\/\/ or https:\/\//);

  paneWin.dispatch("unload");
  await h.bridge.shutdown();
}

async function testQuoteMatchingEdgeCases() {
  const h = makeHarness();
  await h.bridge.startup();

  // 1. Hyphenated line-break matching (page 2 -> pageIndex 1)
  const rHyphen = await h.bridge.navigate({
    attachmentKey: "ATTKEY01",
    page: 2,
    quote: "micromechanics in porous media",
  });
  assert.equal(rHyphen.ok, true);
  assert.equal(rHyphen.highlighted, true);
  assert.equal(rHyphen.pageIndex, 1);
  assert.ok(rHyphen.rectCount >= 2, "Multi-line hyphenated match produces >=2 line rects");

  // 2. CJK matching (4+ chars on page 3 -> pageIndex 2)
  const rCjk = await h.bridge.navigate({
    attachmentKey: "ATTKEY01",
    page: 3,
    quote: "核心实验结论",
  });
  assert.equal(rCjk.ok, true);
  assert.equal(rCjk.highlighted, true);
  assert.equal(rCjk.pageIndex, 2);

  // 3. Cross-page matching (pageHint = 3, quote actually on page 4 -> pageIndex 3)
  const rCross = await h.bridge.navigate({
    attachmentKey: "ATTKEY01",
    page: 3,
    quote: "Cross-page quote sits on page four",
  });
  assert.equal(rCross.ok, true);
  assert.equal(rCross.highlighted, true);
  assert.equal(rCross.pageIndex, 3);

  // 4. Cold-open: Reader.open returns null, reader becomes ready asynchronously in _readers
  h.sandbox.Zotero.Reader._readers = [];
  h.setOpenImpl(async () => {
    setTimeout(() => {
      h.sandbox.Zotero.Reader._readers.push(h.reader);
    }, 30);
    return null;
  });
  const rCold = await h.bridge.navigate({
    attachmentKey: "ATTKEY01",
    page: 1,
    quote: "Page zero intro text",
  });
  assert.equal(rCold.ok, true);
  assert.equal(rCold.highlighted, true);
  assert.equal(rCold.pageIndex, 0);

  await h.bridge.shutdown();
}

async function main() {
  await testActivityAndLifecycle();
  await testSecurityGuards();
  await testXssAndMarkdown();
  await testPageLabelSanitization();
  await testPrefpaneUx();
  await testQuoteMatchingEdgeCases();
  console.log("PASS: all bridge.js VM assertions passed (activity, security/CSRF, XSS, pageLabel, prefpane, quote-matching)");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
