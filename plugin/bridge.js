/*
 * Zotero Bridge (headless)
 * Loaded as a subscript with scope { Zotero, Services, ChromeUtils, IOUtils, PathUtils, Components, Cc, Ci }.
 * Exposes /zotero-bridge/* on Zotero's built-in 127.0.0.1:23119 HTTP server, tracks live reading context,
 * supports quote-rect navigation, creates rich notes with embedded images, and pushes context to peers.
 */

var ZoteroBridge = (() => {
  "use strict";

  const PREF_BRANCH = "extensions.zotero-bridge.";
  const PANE_TOPIC = "zotero-bridge:prefpane";
  const PANE_ELEMENT_ID = "zotero-bridge-prefs";
  const MAX_PAGE_TEXT_CHARS = 8192;
  const MAX_CACHE_TEXT_CHARS = 16000;
  const MAX_CACHE_PAGES = 50;
  const MAX_SELECTION_RECORDS = 50;
  const SELECTION_TTL_MS = 5 * 60 * 1000;
  const CJK_RE = /\p{Script=Han}|\p{Script=Hiragana}|\p{Script=Katakana}|\p{Script=Hangul}/u;
  const PUSH_DEBOUNCE_MS = 500;
  const POLL_INTERVAL_MS = 900;
  const MAX_SELECTIONS = 5;
  const HEALTH_URL = "http://127.0.0.1:23119/zotero-bridge/health";
  const ENDPOINT_PATHS = [
    "/zotero-bridge/health",
    "/zotero-bridge/context",
    "/zotero-bridge/navigate",
    "/zotero-bridge/note",
  ];

  const PLATFORM = Zotero.isMac ? "mac" : Zotero.isWin ? "win" : "linux";
  const DEFAULT_DEVICE_NAME = PLATFORM === "mac" ? "Mac" : PLATFORM === "win" ? "Windows" : "Linux";

  function prefGet(name) {
    const val = Zotero.Prefs.get(PREF_BRANCH + name, true);
    return typeof val === "string" ? val : val == null ? "" : String(val);
  }

  function prefSet(name, value) {
    Zotero.Prefs.set(PREF_BRANCH + name, String(value ?? ""), true);
  }

  function deviceName() {
    return prefGet("deviceName").trim() || DEFAULT_DEVICE_NAME;
  }

  function mainWindow() {
    try {
      return Zotero.getMainWindow() || null;
    } catch (e) {
      return null;
    }
  }

  function delay(ms) {
    return new Promise((resolve) => {
      const w = mainWindow();
      if (w && w.setTimeout) w.setTimeout(resolve, ms);
      else setTimeout(resolve, ms);
    });
  }

  function localISO(epochMs) {
    return new Date(epochMs).toISOString();
  }

  function firstCreator(item) {
    try {
      return (item.firstCreator || "").replace(/[\u200e\u200f\u2066-\u2069]/g, "");
    } catch (e) {
      return "";
    }
  }

  function itemYear(item) {
    try {
      const m = String(item.getField("date", true, true) || "").match(/\b(1[5-9]\d{2}|20\d{2}|21\d{2})\b/);
      return m ? m[1] : "";
    } catch (e) {
      return "";
    }
  }

  function itemCitekey(item) {
    try {
      const ck = item.getField("citationKey", true, true);
      if (ck) return String(ck);
    } catch (e) {}
    try {
      const extra = String(item.getField("extra") || "");
      const m = extra.match(/(?:^|\n)Citation Key:\s*(\S+)/i);
      if (m) return m[1];
    } catch (e) {}
    return "";
  }

  function displayTitle(item) {
    try {
      return item.getDisplayTitle ? item.getDisplayTitle() : item.getField("title") || "";
    } catch (e) {
      return "";
    }
  }

  // ---- Quote matching (ported cleanly from zotero-agent's proven character-stream matcher) ----

  function normalizeToken(str) {
    return String(str || "")
      .normalize("NFKD")
      .toLowerCase()
      .replace(/[^\p{L}\p{N}]/gu, "");
  }

  function findQuoteCharRange(chars, quote) {
    if (!chars || !chars.length) return null;
    const parts = [];
    const charIndices = [];
    for (let i = 0; i < chars.length; i++) {
      const ch = chars[i];
      if (!ch || ch.ignorable) continue;
      const piece = normalizeToken(ch.c || "");
      if (!piece) continue;
      parts.push(piece);
      for (let k = 0; k < piece.length; k++) charIndices.push(i);
    }
    const haystack = parts.join("");
    if (!haystack) return null;

    const quoteStr = String(quote || "");
    const words = quoteStr.split(/\s+/).filter((w) => normalizeToken(w));
    const attempts = [
      words.join(""),
      words.slice(0, 12).join(""),
      words.slice(0, 8).join(""),
      words.slice(-8).join(""),
      words.slice(0, 5).join(""),
      words.slice(0, 4).join(""),
    ];
    const seen = new Set();
    for (const raw of attempts) {
      const needle = normalizeToken(raw);
      const minLen = CJK_RE.test(raw) || CJK_RE.test(needle) ? 4 : 6;
      if (needle.length < minLen || seen.has(needle)) continue;
      seen.add(needle);
      const pos = haystack.indexOf(needle);
      if (pos >= 0) return [charIndices[pos], charIndices[pos + needle.length - 1]];
    }
    return null;
  }

  function normalizeRect(rect) {
    return [Math.min(rect[0], rect[2]), Math.min(rect[1], rect[3]), Math.max(rect[0], rect[2]), Math.max(rect[1], rect[3])];
  }

  function charRangeToRects(chars, start, end) {
    const rects = [];
    let box = null;
    const flush = () => {
      if (box) {
        rects.push(box.map((v) => Math.round(v * 1000) / 1000));
        box = null;
      }
    };
    if (!chars || !chars.length || !Number.isInteger(start) || !Number.isInteger(end)) return rects;
    const s0 = Math.max(0, start);
    const e0 = Math.min(chars.length - 1, end);
    for (let s = s0; s <= e0; s++) {
      const ch = chars[s];
      if (!ch) continue;
      if (ch.rect && ch.rect.length >= 4) {
        const r = normalizeRect(ch.rect);
        if (!box) box = r.slice();
        else {
          box[0] = Math.min(box[0], r[0]);
          box[1] = Math.min(box[1], r[1]);
          box[2] = Math.max(box[2], r[2]);
          box[3] = Math.max(box[3], r[3]);
        }
      }
      if (ch.lineBreakAfter || s === e0) flush();
    }
    return rects;
  }

  function charsToPlainText(chars, maxChars = MAX_PAGE_TEXT_CHARS) {
    const n = Number(maxChars);
    const cap = Number.isFinite(n) ? Math.min(Math.max(0, Math.floor(n)), MAX_CACHE_TEXT_CHARS) : MAX_PAGE_TEXT_CHARS;
    if (!chars || !chars.length || cap <= 0) return "";
    const parts = [];
    let len = 0;
    for (let i = 0; i < chars.length; i++) {
      const ch = chars[i];
      if (!ch || ch.ignorable) continue;
      const c = ch.c;
      if (c) {
        parts.push(c);
        len += c.length;
      }
      if (ch.paragraphBreakAfter) {
        parts.push("\n\n");
        len += 2;
      } else if (ch.lineBreakAfter) {
        parts.push("\n");
        len += 1;
      } else if (ch.spaceAfter) {
        parts.push(" ");
        len += 1;
      }
      if (len >= cap) break;
    }
    let out = parts.join("").replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
    if (out.length > cap) out = out.slice(0, cap);
    return out;
  }

  // ---- Minimal Markdown / HTML handling for notes ----

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function sanitizeNoteHtml(html) {
    return String(html || "")
      .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, "")
      .replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, "")
      .replace(/\son[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, "")
      .replace(/javascript:/gi, "");
  }

  function inlineMarkdown(text) {
    let s = escapeHtml(text);
    const codeSpans = [];
    s = s.replace(/`([^`]+)`/g, (m, code) => {
      codeSpans.push(`<code>${code}</code>`);
      return `\u0000CODE${codeSpans.length - 1}\u0000`;
    });
    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g, (m, label, href) => {
      const cleanHref = String(href).replace(/&amp;/g, "&");
      if (!/^(https?:|zotero:)/i.test(cleanHref)) return label;
      return `<a href="${escapeHtml(cleanHref)}">${label}</a>`;
    });
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/__([^_]+)__/g, "<strong>$1</strong>");
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    s = s.replace(/\u0000CODE(\d+)\u0000/g, (m, i) => codeSpans[Number(i)] || "");
    return s;
  }

  function looksLikeHtml(text) {
    const stripped = String(text || "")
      .replace(/```[\s\S]*?```/g, "")
      .replace(/~~~[\s\S]*?~~~/g, "")
      .replace(/`[^`\n]*`/g, "")
      .trim();
    return /^<(?:div|p|h[1-6]|ul|ol|li|table|thead|tbody|tr|blockquote|pre|section|article|figure)\b/i.test(stripped);
  }

  function splitTableRow(row) {
    const s = String(row || "").trim().replace(/^\|/, "").replace(/\|$/, "");
    const cells = [];
    let cur = "";
    for (let i = 0; i < s.length; i++) {
      if (s[i] === "\\" && s[i + 1] === "|") {
        cur += "|";
        i++;
      } else if (s[i] === "|") {
        cells.push(cur.trim());
        cur = "";
      } else {
        cur += s[i];
      }
    }
    cells.push(cur.trim());
    return cells;
  }

  function isTableDelimiter(line) {
    if (!line || line.indexOf("|") === -1) return false;
    const cells = splitTableRow(line);
    return cells.length >= 2 && cells.every((c) => /^:?-{3,}:?$/.test(c.replace(/\s+/g, "")));
  }

  function markdownToHtml(md) {
    const lines = String(md || "").replace(/\r\n?/g, "\n").split("\n");
    const out = [];
    let inCode = false;
    let codeBuf = [];
    let listType = null;

    const closeList = () => {
      if (listType) {
        out.push(listType === "ul" ? "</ul>" : "</ol>");
        listType = null;
      }
    };

    for (let lineIdx = 0; lineIdx < lines.length; lineIdx++) {
      const line = lines[lineIdx];
      if (/^\s*```/.test(line)) {
        if (inCode) {
          out.push(`<pre>${escapeHtml(codeBuf.join("\n"))}</pre>`);
          codeBuf = [];
          inCode = false;
        } else {
          closeList();
          inCode = true;
        }
        continue;
      }
      if (inCode) {
        codeBuf.push(line);
        continue;
      }

      if (/^\s*$/.test(line)) {
        closeList();
        continue;
      }

      const imgOnly = line.match(/^\s*!\[[^\]]*\]\(([^)]+)\)\s*$/);
      if (imgOnly) {
        closeList();
        const ref = imgOnly[1].trim();
        const idxMatch = ref.match(/^(?:image:|img:)?(\d+)$/i);
        if (idxMatch) {
          out.push(`<p>{{image:${Number(idxMatch[1])}}}</p>`);
        } else {
          out.push(`<p>${escapeHtml(ref)}</p>`);
        }
        continue;
      }

      if (line.indexOf("|") !== -1 && isTableDelimiter(lines[lineIdx + 1])) {
        closeList();
        const headers = splitTableRow(line);
        const aligns = splitTableRow(lines[lineIdx + 1]).map((c) => {
          const t = c.replace(/\s+/g, "");
          const left = t.startsWith(":");
          const right = t.endsWith(":");
          return left && right ? "center" : right ? "right" : left ? "left" : "";
        });
        lineIdx += 2;
        const rows = [];
        while (lineIdx < lines.length) {
          const l = lines[lineIdx];
          if (!l.trim() || l.indexOf("|") === -1 || /^\s*```/.test(l)) break;
          rows.push(splitTableRow(l));
          lineIdx++;
        }
        lineIdx--;
        const alignAttr = (i) => (aligns[i] ? ` style="text-align: ${aligns[i]};"` : "");
        const thead = `<thead><tr>${headers.map((c, i) => `<th${alignAttr(i)}>${inlineMarkdown(c)}</th>`).join("")}</tr></thead>`;
        const tbody = `<tbody>${rows
          .map((r) => `<tr>${headers.map((_, i) => `<td${alignAttr(i)}>${inlineMarkdown(r[i] || "")}</td>`).join("")}</tr>`)
          .join("")}</tbody>`;
        out.push(`<table>${thead}${tbody}</table>`);
        continue;
      }

      const h = line.match(/^(#{1,6})\s+(.*)$/);
      if (h) {
        closeList();
        const level = h[1].length;
        out.push(`<h${level}>${inlineMarkdown(h[2])}</h${level}>`);
        continue;
      }

      const ul = line.match(/^\s*[-*+]\s+(.*)$/);
      if (ul) {
        if (listType !== "ul") {
          closeList();
          out.push("<ul>");
          listType = "ul";
        }
        out.push(`<li>${inlineMarkdown(ul[1])}</li>`);
        continue;
      }

      const ol = line.match(/^\s*\d+\.\s+(.*)$/);
      if (ol) {
        if (listType !== "ol") {
          closeList();
          out.push("<ol>");
          listType = "ol";
        }
        out.push(`<li>${inlineMarkdown(ol[1])}</li>`);
        continue;
      }

      const bq = line.match(/^\s*&gt;\s?(.*)$/) || line.match(/^\s*>\s?(.*)$/);
      if (bq) {
        closeList();
        out.push(`<blockquote><p>${inlineMarkdown(bq[1])}</p></blockquote>`);
        continue;
      }

      if (/^\s*(---+|\*\*\*+)\s*$/.test(line)) {
        closeList();
        out.push("<hr>");
        continue;
      }

      closeList();
      out.push(`<p>${inlineMarkdown(line)}</p>`);
    }
    if (inCode) out.push(`<pre>${escapeHtml(codeBuf.join("\n"))}</pre>`);
    closeList();
    return out.join("\n");
  }

  function parsePagePosition(annotationItem) {
    try {
      const pos = JSON.parse(annotationItem.annotationPosition || "{}");
      if (Number.isInteger(pos.pageIndex)) return pos.pageIndex;
    } catch (e) {}
    return null;
  }

  // ---- Plugin class ----

  class Bridge {
    constructor(init) {
      this.id = init.id;
      this.version = init.version || "0.3.1";
      this.rootURI = init.rootURI || "";
      this.windows = new Map(); // window -> { treeListeners, interactionListeners, origLoadURI, wrappedLoadURI }
      this.selections = new Map(); // reader itemID -> { text, pageIndex, pageLabel, updatedAtMs }
      this.pageTextCache = new Map(); // `${itemID}:${pageIndex}` -> string (LRU, max 50)
      this.annotationCountCache = new Map(); // `${itemID}:${annCount}:${pageIndex}` -> count
      this.lastSig = "";
      this.lastSelectionUpdateMs = 0;
      this.notifierID = null;
      this.pollTimer = null;
      this.pollWin = null;
      this.pushTimer = null;
      this.pushTimerWin = null;
      this.pushInFlight = false;
      this.pushQueued = false;
      this.lastPushStatus = null;
      this.origProtocolActions = [];
      this.paneObserver = null;
      this.paneCleanups = new Set();
      this.shuttingDown = false;
      this._starting = false;
      this.lastActivityAtMs = Date.now();
      this.lastObservedSignature = null;
      this.lastInteractionTouchMs = 0;
    }

    // ---- Lifecycle ----

    hasRemoteTarget() {
      try {
        return Boolean(prefGet("remotePushUrl").trim() || prefGet("syncFilePath").trim());
      } catch (e) {
        return false;
      }
    }

    async startup() {
      this.shuttingDown = false;
      this._starting = true;
      this.lastActivityAtMs = Date.now();
      this.lastObservedSignature = null;
      this.lastInteractionTouchMs = 0;
      try {
        this.registerEndpoints();
        await this.ensureLocalServer();
        this.registerLinkHooks();
        this.registerContextListeners();
        this.registerPrefPane();

        for (const win of Zotero.getMainWindows ? Zotero.getMainWindows() : []) {
          this.onMainWindowLoad(win);
        }
        if (this.hasRemoteTarget()) {
          this.lastSig = this.computeSignature();
        }
        this.syncPollingState();
      } finally {
        this._starting = false;
      }
    }

    async shutdown() {
      this.shuttingDown = true;
      for (const win of Array.from(this.windows.keys())) {
        this.onMainWindowUnload(win);
      }
      if (this.notifierID) {
        try {
          Zotero.Notifier.unregisterObserver(this.notifierID);
        } catch (e) {}
        this.notifierID = null;
      }
      try {
        Zotero.Reader.unregisterEventListener("renderTextSelectionPopup", this.onPopup);
      } catch (e) {}
      this.stopPolling();
      this.pollWin = null;
      this.clearPushTimer();
      this.selections.clear();
      this.pageTextCache.clear();
      this.annotationCountCache.clear();

      for (const { ext, orig } of this.origProtocolActions.splice(0)) {
        try {
          ext.doAction = orig;
          delete ext.__zoteroBridgeWrapped;
        } catch (e) {}
      }
      if (this.paneObserver) {
        try {
          Services.obs.removeObserver(this.paneObserver, PANE_TOPIC);
        } catch (e) {}
        this.paneObserver = null;
      }
      for (const fn of Array.from(this.paneCleanups)) {
        try {
          fn();
        } catch (e) {}
      }
      this.paneCleanups.clear();
      try {
        const res = Zotero.PreferencePanes.unregister?.("zotero-bridge-prefpane");
        if (res && typeof res.catch === "function") res.catch(() => {});
      } catch (e) {}
      for (const p of ENDPOINT_PATHS) {
        if (Zotero.Server.Endpoints[p] && Zotero.Server.Endpoints[p].__zoteroBridge) {
          delete Zotero.Server.Endpoints[p];
        }
      }
    }

    startPollingOn(win) {
      if (this.pollTimer || !win || this.shuttingDown || !this.hasRemoteTarget()) return;
      try {
        this.pollWin = win;
        this.pollTimer = win.setInterval(() => {
          try {
            if (this.shuttingDown || !this.hasRemoteTarget()) {
              this.stopPolling();
              return;
            }
            const sig = this.computeSignature();
            if (sig !== this.lastSig) {
              this.lastSig = sig;
              this.onContextSignal(false, sig);
            }
          } catch (e) {}
        }, POLL_INTERVAL_MS);
      } catch (e) {
        this.pollTimer = null;
        this.pollWin = null;
      }
    }

    stopPolling() {
      if (this.pollTimer !== null) {
        try {
          if (this.pollWin) this.pollWin.clearInterval(this.pollTimer);
        } catch (e) {}
      }
      this.pollTimer = null;
      this.pollWin = null;
    }

    syncPollingState() {
      if (this.shuttingDown || !this.hasRemoteTarget()) {
        this.stopPolling();
        return;
      }
      if (this.pollTimer !== null) return;
      const win = this.windows.keys().next().value || null;
      this.startPollingOn(win);
    }

    touchActivity(ts = Date.now()) {
      if (this.shuttingDown) return;
      const n = Number(ts);
      if (Number.isFinite(n) && n > 0) {
        this.lastActivityAtMs = Math.max(this.lastActivityAtMs || 0, n);
      }
    }

    touchInteractionActivity() {
      const now = Date.now();
      if (now - (this.lastInteractionTouchMs || 0) < 1000) return;
      this.lastInteractionTouchMs = now;
      this.touchActivity(now);
    }

    onMainWindowLoad(win) {
      if (!win || this.shuttingDown || this.windows.has(win)) return;
      const treeListeners = [];
      for (const id of ["zotero-items-tree", "zotero-collections-tree"]) {
        const tree = win.document && win.document.getElementById(id);
        if (tree) {
          const fn = () => {
            this.touchActivity();
            this.onContextSignal(true);
          };
          tree.addEventListener("select", fn);
          treeListeners.push(() => tree.removeEventListener("select", fn));
        }
      }

      const interactionListeners = [];
      const onInteract = () => this.touchInteractionActivity();
      for (const type of ["focus", "pointerup", "keydown"]) {
        try {
          win.addEventListener(type, onInteract, { passive: true });
          interactionListeners.push(() => {
            try {
              win.removeEventListener(type, onInteract, false);
            } catch (e) {}
          });
        } catch (e) {}
      }

      let origLoadURI = null;
      let wrappedLoadURI = null;
      if (win.ZoteroPane && typeof win.ZoteroPane.loadURI === "function") {
        origLoadURI = win.ZoteroPane.loadURI;
        const self = this;
        wrappedLoadURI = function (uris, event) {
          if (self.shuttingDown) return origLoadURI.apply(this, arguments);
          const list = typeof uris === "string" ? [uris] : Array.isArray(uris) ? uris : [];
          const remaining = [];
          for (const uri of list) {
            if (!(typeof uri === "string" && self.tryHandleIncomingLink(uri))) remaining.push(uri);
          }
          if (!remaining.length) return undefined;
          return origLoadURI.call(this, typeof uris === "string" ? remaining[0] : remaining, event);
        };
        win.ZoteroPane.loadURI = wrappedLoadURI;
      }
      this.windows.set(win, { treeListeners, interactionListeners, origLoadURI, wrappedLoadURI });
      this.syncPollingState();
    }

    onMainWindowUnload(win) {
      const rec = this.windows.get(win);
      if (!rec) {
        this.syncPollingState();
        return;
      }
      for (const off of (rec.interactionListeners || []).splice(0)) {
        try {
          off();
        } catch (e) {}
      }
      for (const off of rec.treeListeners.splice(0)) {
        try {
          off();
        } catch (e) {}
      }
      if (rec.origLoadURI && win.ZoteroPane) {
        try {
          if (!rec.wrappedLoadURI || win.ZoteroPane.loadURI === rec.wrappedLoadURI) {
            win.ZoteroPane.loadURI = rec.origLoadURI;
          }
        } catch (e) {}
      }
      this.windows.delete(win);
      if (this.pollWin === win) this.stopPolling();
      if (!this.shuttingDown && this.hasRemoteTarget()) {
        try {
          this.syncPollingState();
        } catch (e) {}
      }
    }

    computeSignature() {
      try {
        const win = mainWindow();
        if (!win || !win.Zotero_Tabs) return "nowin";
        const tabs = win.Zotero_Tabs;
        const parts = [tabs.selectedID || "", tabs.selectedType || ""];
        const reader = this.getActiveReader(win);
        if (reader) {
          const ir = reader._internalReader;
          const stats = ir?._state?.primaryViewStats;
          parts.push(ir?._state?.selectedAnnotationIDs?.join(",") || "");
          parts.push(String(stats?.pageIndex ?? ""), String(stats?.pageLabel ?? ""));
          parts.push(reader._item?.id || "");
        } else {
          const items = win.ZoteroPane?.getSelectedItems?.() || [];
          parts.push(items.map((i) => i.key).join(","));
          const colls = win.ZoteroPane?.getSelectedCollections?.() || [];
          parts.push(colls.map((c) => c.key).join(","));
        }
        return parts.join("|");
      } catch (e) {
        return "err";
      }
    }

    getActiveReader(win) {
      try {
        win = win || mainWindow();
        const tabs = win && win.Zotero_Tabs;
        if (!tabs || tabs.selectedType !== "reader") return null;
        let r = Zotero.Reader.getByTabID(tabs.selectedID);
        if (!r) {
          r = (Zotero.Reader._readers || []).find((x) => x.tabID === tabs.selectedID && !x._isTabClosed);
        }
        return r && r._item ? r : null;
      } catch (e) {
        return null;
      }
    }

    onPopup = (event) => {
      try {
        this.touchActivity();
        const ann = event.params?.annotation;
        const text = ann?.text?.trim();
        const item = event.reader?._item;
        if (!text || !item) return;
        const pageIndex = ann.position?.pageIndex ?? null;
        const pageLabel = ann.pageLabel ?? (pageIndex != null ? String(pageIndex + 1) : null);
        const now = Date.now();
        if (this.selections.has(item.id)) this.selections.delete(item.id);
        this.selections.set(item.id, {
          text,
          pageIndex,
          pageLabel,
          updatedAtMs: now,
        });
        while (this.selections.size > MAX_SELECTION_RECORDS) {
          this.selections.delete(this.selections.keys().next().value);
        }
        this.lastSelectionUpdateMs = now;
        this.onContextSignal(true);
      } catch (e) {
        Zotero.logError(e);
      }
    };

    registerContextListeners() {
      Zotero.Reader.registerEventListener("renderTextSelectionPopup", this.onPopup, this.id);
      this.notifierID = Zotero.Notifier.registerObserver(
        {
          notify: (event, type) => {
            // Only real user tab/selection events count as reading activity; background
            // library sync emits item/collection modify/add/delete which must NOT bump activity.
            if (type === "tab" || event === "select") {
              this.touchActivity();
            }
            if (event === "select" || type === "tab" || type === "item" || type === "collection") {
              this.onContextSignal(type === "item" && event !== "add");
            }
          },
        },
        ["tab", "item", "collection"],
        "zotero-bridge-ctx"
      );
    }

    onContextSignal(debounce, alreadyComputedSig) {
      if (this.shuttingDown || !this.hasRemoteTarget()) return;
      this.lastSig = alreadyComputedSig !== undefined ? alreadyComputedSig : this.computeSignature();
      this.schedulePush();
    }

    // ---- HTTP Endpoints on Zotero's 127.0.0.1:23119 server ----

    registerEndpoints() {
      const self = this;
      const makeEndpoint = (methods, initFn) => {
        const Endpoint = function () {
          this.supportedMethods = methods;
          this.init = initFn;
        };
        Endpoint.__zoteroBridge = true;
        return Endpoint;
      };
      const jsonReply = (code, body) => [code, { "Content-Type": "application/json" }, JSON.stringify(body)];

      Zotero.Server.Endpoints["/zotero-bridge/health"] = makeEndpoint(["GET"], async ({ method }) => {
        return jsonReply(200, {
          ok: true,
          version: self.version,
          deviceName: deviceName(),
          platform: PLATFORM,
          lastPushStatus: self.lastPushStatus,
        });
      });

      Zotero.Server.Endpoints["/zotero-bridge/context"] = makeEndpoint(["GET"], async ({ searchParams }) => {
        try {
          const getParam = (k) => {
            try {
              return searchParams && typeof searchParams.get === "function" ? searchParams.get(k) : null;
            } catch (e) {
              return null;
            }
          };
          const rawInclude = getParam("includePageText") ?? getParam("include_page_text");
          const incVal = rawInclude == null ? "" : String(rawInclude).toLowerCase();
          const includePageText = !(incVal === "false" || incVal === "0");
          const rawMax = getParam("maxChars") ?? getParam("max_chars");
          let maxChars;
          if (rawMax != null && String(rawMax).trim() !== "") {
            const n = Number(rawMax);
            if (Number.isFinite(n)) maxChars = Math.min(MAX_CACHE_TEXT_CHARS, Math.max(0, Math.floor(n)));
          }
          const ctx = await self.getContext({ includePageText, maxChars });
          return jsonReply(200, ctx);
        } catch (e) {
          return jsonReply(500, { ok: false, error: String(e?.message || e) });
        }
      });

      Zotero.Server.Endpoints["/zotero-bridge/navigate"] = makeEndpoint(["POST"], async ({ data }) => {
        let body;
        try {
          body = typeof data === "string" ? JSON.parse(data || "{}") : data || {};
        } catch (e) {
          return jsonReply(400, { ok: false, error: "Invalid JSON body" });
        }
        try {
          const res = await self.navigate(body);
          return jsonReply(res.ok ? 200 : res.statusCode || 400, res);
        } catch (e) {
          Zotero.logError(e);
          return jsonReply(500, { ok: false, error: String(e?.message || e) });
        }
      });

      Zotero.Server.Endpoints["/zotero-bridge/note"] = makeEndpoint(["POST"], async ({ data }) => {
        let body;
        try {
          body = typeof data === "string" ? JSON.parse(data || "{}") : data || {};
        } catch (e) {
          return jsonReply(400, { ok: false, error: "Invalid JSON body" });
        }
        try {
          const res = await self.createNote(body);
          return jsonReply(res.ok ? 201 : res.statusCode || 400, res);
        } catch (e) {
          Zotero.logError(e);
          return jsonReply(500, { ok: false, error: String(e?.message || e) });
        }
      });
    }

    async ensureLocalServer() {
      try {
        const port = Zotero.Server.port;
        if (!port) await Zotero.Server.init();
      } catch (e) {
        try {
          await Zotero.Server.init();
        } catch (err) {
          Zotero.logError(err);
        }
      }
    }

    // ---- Live Context ----

    async getContext({ includePageText = true, maxChars, includeSelectedItems = false } = {}) {
      const now = Date.now();
      const win = mainWindow();
      const tabs = win?.Zotero_Tabs;
      const activeReader = this.getActiveReader(win);
      const activeTabType = tabs?.selectedType || "unknown";
      const ctx = {
        ok: true,
        deviceName: deviceName(),
        platform: PLATFORM,
        updatedAt: localISO(now),
        updatedAtMs: now,
        activeTabType,
        readerType: null,
        itemKey: null,
        attachmentKey: null,
        libraryID: null,
        title: null,
        pageIndex: null,
        pageNumber: null,
        pageLabel: null,
        totalPages: null,
        annotationCount: 0,
        currentPageAnnotationCount: 0,
      };

      if (activeReader?._item) {
        const att = activeReader._item;
        const parent = att.parentItem || att;
        const ir = activeReader._internalReader;
        const rawType = activeReader.type || (att.attachmentContentType === "application/pdf" ? "pdf" : "other");
        const readerType = rawType === "pdf" ? "pdf" : rawType === "epub" ? "epub" : rawType === "snapshot" || rawType === "html" ? "snapshot" : "other";
        const stats = ir?._state?.primaryViewStats;
        const pageIndex = readerType === "pdf" && Number.isInteger(stats?.pageIndex) ? stats.pageIndex : null;
        const pageLabel = stats?.pageLabel != null ? String(stats.pageLabel) : pageIndex !== null ? String(pageIndex + 1) : null;
        const totalPages = stats?.pagesCount ?? ir?._lastView?._numPages ?? ir?._primaryView?._numPages ?? null;
        const libraryID = att.libraryID ?? null;
        let groupID = null;
        if (libraryID != null && libraryID !== Zotero.Libraries.userLibraryID) {
          try {
            groupID = Zotero.Libraries.get(libraryID)?.groupID || null;
          } catch (e) {}
        }

        let annotationCount = 0;
        let currentPageAnnotationCount = 0;
        if (readerType === "pdf") {
          try {
            const anns = (att.getAnnotations?.() || [])
              .map((a) => (typeof a === "number" ? Zotero.Items.get(a) : a))
              .filter(Boolean);
            annotationCount = anns.length;
            if (pageIndex !== null && anns.length) {
              const cacheKey = `${att.id}:${anns.length}:${pageIndex}`;
              const cached = this.annotationCountCache.get(cacheKey);
              if (cached !== undefined) {
                currentPageAnnotationCount = cached;
              } else {
                currentPageAnnotationCount = anns.filter((a) => parsePagePosition(a) === pageIndex).length;
                if (this.annotationCountCache.size >= 200) {
                  this.annotationCountCache.delete(this.annotationCountCache.keys().next().value);
                }
                this.annotationCountCache.set(cacheKey, currentPageAnnotationCount);
              }
            }
          } catch (e) {}
        }

        ctx.readerType = readerType;
        ctx.itemKey = parent.key;
        ctx.attachmentKey = att.key;
        ctx.libraryID = libraryID;
        if (groupID) ctx.groupID = groupID;
        ctx.title = displayTitle(parent);
        ctx.pageIndex = pageIndex;
        ctx.pageNumber = pageIndex !== null ? pageIndex + 1 : null;
        ctx.pageLabel = pageLabel;
        ctx.totalPages = totalPages;
        ctx.annotationCount = annotationCount;
        ctx.currentPageAnnotationCount = currentPageAnnotationCount;

        const sel = this.selections.get(att.id);
        if (sel) {
          const age = now - sel.updatedAtMs;
          const pageChanged = sel.pageIndex !== null && pageIndex !== null && sel.pageIndex !== pageIndex;
          let clearlyCollapsed = false;
          try {
            const view = ir?._lastView || ir?._primaryView;
            if (view && view._selectionPopup === null && "_selectionPopup" in view) clearlyCollapsed = true;
            const domSel = typeof view?._iframeWindow?.getSelection === "function" ? view._iframeWindow.getSelection() : null;
            if (domSel && domSel.isCollapsed === true && !view?._selectionPopup) clearlyCollapsed = true;
          } catch (e) {}
          if (age < SELECTION_TTL_MS && !pageChanged && !clearlyCollapsed) {
            ctx.selectionText = sel.text;
            ctx.selectionPageIndex = sel.pageIndex;
            ctx.selectionPageLabel = sel.pageLabel;
            ctx.selectionAgeSeconds = Math.round(age / 1000);
            ctx.selectionUpdatedAt = localISO(sel.updatedAtMs);
          } else if (pageChanged || age >= SELECTION_TTL_MS) {
            this.selections.delete(att.id);
          }
        }

        const selIds = Array.from(ir?._state?.selectedAnnotationIDs || []).slice(0, MAX_SELECTIONS);
        const selectedAnnotations = selIds
          .map((k) => {
            try {
              const a = Zotero.Items.getByLibraryAndKey(att.libraryID, String(k));
              if (!a || !a.isAnnotation?.()) return null;
              const aPageIndex = parsePagePosition(a);
              return {
                key: a.key,
                type: a.annotationType || "highlight",
                text: a.annotationText || "",
                comment: a.annotationComment || "",
                pageLabel: a.annotationPageLabel || (aPageIndex != null ? String(aPageIndex + 1) : ""),
                pageIndex: aPageIndex,
                color: a.annotationColor || "",
              };
            } catch (e) {
              return null;
            }
          })
          .filter(Boolean);
        if (selectedAnnotations.length) ctx.selectedAnnotations = selectedAnnotations;

        if (includePageText && readerType === "pdf" && pageIndex !== null) {
          ctx.currentPageText = await this.extractCurrentPageText(activeReader, pageIndex, maxChars);
        }
      }

      try {
        const zp = win?.ZoteroPane;
        if (activeTabType !== "reader" || includeSelectedItems) {
          const selectedItems = zp?.getSelectedItems?.() || [];
          if (selectedItems.length) {
            ctx.selectedItems = selectedItems.slice(0, MAX_SELECTIONS).map((it) => {
              const regular = it.isAttachment?.() && it.parentItem ? it.parentItem : it;
              return {
                key: it.key,
                itemKey: regular.key,
                parentKey: it.parentItem?.key || null,
                title: displayTitle(regular) || displayTitle(it),
                itemType: (() => {
                  try {
                    return Zotero.ItemTypes.getName(it.itemTypeID);
                  } catch (e) {
                    return String(it.itemTypeID || "");
                  }
                })(),
                citekey: itemCitekey(regular),
                year: itemYear(regular),
                creators: firstCreator(regular),
              };
            });
            const first = ctx.selectedItems[0];
            if (first && !ctx.attachmentKey) {
              ctx.itemKey = first.key;
              ctx.title = first.title;
            }
          }
          const colls = zp?.getSelectedCollections?.() || [];
          if (colls[0]) {
            ctx.selectedCollection = { key: colls[0].key, name: colls[0].name, libraryID: colls[0].libraryID };
          }
        }
      } catch (e) {}

      // Lightweight state signature: silent reader scroll/page changes that never emit
      // window or notifier events are still caught here. Passive re-reads with identical
      // state NEVER bump lastActivityAtMs.
      let selectedAnnKeys = "";
      let selectedItemKeys = "";
      let selectedCollKey = "";
      try {
        const zp = win?.ZoteroPane;
        if (activeTabType === "reader" && activeReader) {
          selectedAnnKeys = Array.from(activeReader._internalReader?._state?.selectedAnnotationIDs || []).join(",");
        } else {
          selectedAnnKeys = (ctx.selectedAnnotations || []).map((a) => a.key).join(",");
        }
        selectedItemKeys = (zp?.getSelectedItems?.() || []).map((it) => it.key).join(",");
        selectedCollKey = (zp?.getSelectedCollections?.() || []).map((c) => c.key).join(",");
      } catch (e) {}

      const observedSig = [
        activeTabType,
        ctx.itemKey || "",
        ctx.attachmentKey || "",
        ctx.pageIndex ?? "",
        ctx.selectionUpdatedAt || "",
        selectedAnnKeys,
        selectedItemKeys,
        selectedCollKey,
      ].join("|");
      if (this.lastObservedSignature !== null && observedSig !== this.lastObservedSignature) {
        this.touchActivity();
      }
      this.lastObservedSignature = observedSig;

      const fetchedNow = Date.now();
      const activityMs = this.lastActivityAtMs || fetchedNow;
      ctx.lastActivityAt = localISO(activityMs);
      ctx.lastActivityAtMs = activityMs;
      ctx.updatedAt = localISO(activityMs);
      ctx.updatedAtMs = activityMs;
      ctx.fetchedAt = localISO(fetchedNow);

      return ctx;
    }

    async extractCurrentPageText(reader, pageIndex, maxChars) {
      const itemID = reader?.itemID || reader?._item?.id;
      const cacheKey = `${itemID}:${pageIndex}`;
      const numMax = Number(maxChars);
      const sliceCap = maxChars !== undefined && Number.isFinite(numMax)
        ? Math.min(MAX_CACHE_TEXT_CHARS, Math.max(0, Math.floor(numMax)))
        : MAX_PAGE_TEXT_CHARS;
      if (sliceCap <= 0) return "";

      const cached = this.pageTextCache.get(cacheKey);
      if (cached !== undefined) {
        // Refresh LRU position
        this.pageTextCache.delete(cacheKey);
        this.pageTextCache.set(cacheKey, cached);
        return cached.slice(0, sliceCap);
      }

      const view = reader?._internalReader?._lastView || reader?._internalReader?._primaryView;
      if (!view || !Number.isInteger(pageIndex)) return "";

      let timerId = null;
      const w = mainWindow();
      try {
        const work = (async () => {
          if (!view._pdfPages?.[pageIndex]?.chars && typeof view._ensureBasicPageData === "function") {
            await view._ensureBasicPageData(pageIndex);
          }
          const chars = view._pdfPages?.[pageIndex]?.chars;
          if (chars && chars.length) {
            return charsToPlainText(chars, MAX_CACHE_TEXT_CHARS);
          }
          return "";
        })();
        const timeoutPromise = new Promise((resolve) => {
          const setT = w?.setTimeout || setTimeout;
          timerId = setT(() => resolve(""), 700);
        });
        const text = await Promise.race([work, timeoutPromise]);
        const full = text || "";
        if (full) {
          while (this.pageTextCache.size >= MAX_CACHE_PAGES) {
            this.pageTextCache.delete(this.pageTextCache.keys().next().value);
          }
          this.pageTextCache.set(cacheKey, full);
          return full.slice(0, sliceCap);
        }
      } catch (e) {
      } finally {
        if (timerId !== null) {
          try {
            const clearT = w?.clearTimeout || clearTimeout;
            clearT(timerId);
          } catch (e) {}
        }
      }
      return (this.pageTextCache.get(cacheKey) || "").slice(0, sliceCap);
    }

    // ---- Navigation & quote highlighting ----

    async navigate(body) {
      this.touchActivity();
      if (body.itemKey && !body.attachmentKey) {
        const libraryID = body.libraryID || Zotero.Libraries.userLibraryID;
        const item = Zotero.Items.getByLibraryAndKey(libraryID, String(body.itemKey).toUpperCase());
        if (!item) return { ok: false, error: `Item not found: ${body.itemKey}` };
        const win = mainWindow();
        win?.Zotero_Tabs?.select("zotero-pane");
        await win.ZoteroPane.selectItem(item.id);
        this.onContextSignal(false);
        return { ok: true, action: "select-item", itemKey: item.key };
      }
      if (body.collectionKey) {
        const libraryID = body.libraryID || Zotero.Libraries.userLibraryID;
        const coll = Zotero.Collections.getByLibraryAndKey(libraryID, String(body.collectionKey).toUpperCase());
        if (!coll) return { ok: false, error: `Collection not found: ${body.collectionKey}` };
        const win = mainWindow();
        win?.Zotero_Tabs?.select("zotero-pane");
        await win.ZoteroPane.collectionsView.selectCollection(coll.id);
        this.onContextSignal(false);
        return { ok: true, action: "select-collection", collectionKey: coll.key };
      }

      const requestedKey = String(body.attachmentKey || "").trim().toUpperCase();
      if (!requestedKey) {
        return { ok: false, statusCode: 400, error: "Provide attachmentKey, itemKey, or collectionKey" };
      }
      const libraryID = body.libraryID || Zotero.Libraries.userLibraryID;
      let item = Zotero.Items.getByLibraryAndKey(libraryID, requestedKey);
      if (!item) {
        for (const lib of Zotero.Libraries.getAll?.() || []) {
          item = Zotero.Items.getByLibraryAndKey(lib.libraryID, requestedKey);
          if (item) break;
        }
      }
      if (!item) return { ok: false, statusCode: 404, error: `Attachment not found: ${requestedKey}` };

      if (!item.isAttachment?.()) {
        // Regular parent item: auto-resolve best PDF attachment instead of failing inside Reader.open
        let best = null;
        try {
          best = item.getBestAttachment ? await item.getBestAttachment() : null;
        } catch (e) {}
        if (!best || !best.isAttachment?.()) {
          try {
            const ids = item.getAttachments?.() || [];
            for (const id of ids) {
              const cand = Zotero.Items.get(id);
              if (cand && cand.attachmentContentType === "application/pdf") {
                best = cand;
                break;
              }
            }
          } catch (e) {}
        }
        if (!best || !best.isAttachment?.()) {
          return { ok: false, statusCode: 400, error: `Item is not a PDF attachment: ${item.key}` };
        }
        item = best;
      }
      const attachmentKey = item.key;
      const itemLibraryID = item.libraryID;
      let groupID = null;
      if (itemLibraryID != null && itemLibraryID !== Zotero.Libraries.userLibraryID) {
        try {
          groupID = Zotero.Libraries.get(itemLibraryID)?.groupID || null;
        } catch (e) {}
      }

      const quote = String(body.quote || "").trim().slice(0, 600);
      const findOpen = () =>
        (Zotero.Reader._readers || []).find((r) => r.itemID === item.id && !r._isTabClosed);

      let initialPageNumber = null;
      if (body.page != null && String(body.page).trim() !== "" && !Number.isNaN(Number(body.page))) {
        initialPageNumber = Math.max(1, Math.floor(Number(body.page)));
      }
      const location = initialPageNumber != null ? { pageIndex: initialPageNumber - 1 } : undefined;

      const alreadyOpen = findOpen();
      let reader = await Zotero.Reader.open(item.id, alreadyOpen ? undefined : location);
      for (let i = 0; !reader && i < 20; i++) {
        await delay(100);
        reader = findOpen();
      }
      if (!reader) reader = findOpen();
      if (!reader) return { ok: false, statusCode: 400, error: `Could not open reader for ${attachmentKey}` };

      try {
        if (reader._initPromise) await reader._initPromise;
      } catch (e) {}
      try {
        const view = reader._internalReader?._lastView || reader._internalReader?._primaryView;
        if (view?.initializedPromise) await view.initializedPromise;
      } catch (e) {}

      let targetPageIndex = await this.resolvePageIndex(reader, body);
      let matched = false;
      let usedPageIndex = targetPageIndex;
      let rects = [];

      if (quote) {
        const result = await this.highlightQuoteOnReader(reader, targetPageIndex, quote);
        matched = result.matched;
        usedPageIndex = result.pageIndex;
        rects = result.rects;
      } else if (Number.isInteger(targetPageIndex)) {
        try {
          await reader.navigate({ pageIndex: targetPageIndex });
        } catch (e) {}
      }

      this.onContextSignal(false);
      const pageNumber = usedPageIndex != null ? usedPageIndex + 1 : initialPageNumber || 1;
      return {
        ok: true,
        action: "open-pdf",
        attachmentKey: item.key,
        itemKey: item.parentItem?.key || null,
        libraryID: itemLibraryID,
        ...(groupID ? { groupID } : {}),
        pageIndex: usedPageIndex,
        pageNumber,
        quote: quote || null,
        highlighted: matched,
        rectCount: rects.length,
        link: this.openPdfLink(item.key, pageNumber, quote, groupID),
      };
    }

    async resolvePageIndex(reader, body) {
      const ir = reader._internalReader;
      const view = ir?._lastView || ir?._primaryView;
      try {
        if (view?.initializedPromise) await view.initializedPromise;
      } catch (e) {}
      const numPages =
        view?._iframeWindow?.PDFViewerApplication?.pdfDocument?.numPages ||
        view?._numPages ||
        ir?._state?.primaryViewStats?.pagesCount ||
        null;

      if (body.pageIndex != null && !Number.isNaN(Number(body.pageIndex))) {
        const idx = Math.max(0, Math.floor(Number(body.pageIndex)));
        return numPages ? Math.min(idx, numPages - 1) : idx;
      }
      if (body.page != null && String(body.page).trim() !== "") {
        const s = String(body.page).trim();
        if (/^\d+$/.test(s)) {
          const idx = Math.max(0, parseInt(s, 10) - 1);
          return numPages ? Math.min(idx, numPages - 1) : idx;
        }
        try {
          if (view?._pageLabelsPromise) await view._pageLabelsPromise;
          const labels = Array.from(view?._pageLabels || []);
          const i = labels.indexOf(s);
          if (i >= 0) return i;
        } catch (e) {}
        const n = Number(s);
        if (Number.isFinite(n) && n > 0) return Math.floor(n) - 1;
      }
      const cur = ir?._state?.primaryViewStats?.pageIndex;
      return Number.isInteger(cur) ? cur : 0;
    }

    async highlightQuoteOnReader(reader, pageHint, quote) {
      pageHint = Number.isInteger(pageHint) ? pageHint : 0;
      try {
        if (reader._initPromise) await reader._initPromise;
        const view = reader._internalReader?._lastView || reader._internalReader?._primaryView;
        if (!view) return { matched: false, pageIndex: pageHint, rects: [] };
        if (view.initializedPromise) await view.initializedPromise;
        if (!view._pdfPages || typeof view._ensureBasicPageData !== "function") {
          return { matched: false, pageIndex: pageHint, rects: [] };
        }
        try {
          if (view._pageLabelsPromise) await view._pageLabelsPromise;
        } catch (e) {}
        const labels = Array.from(view._pageLabels || []);
        const numPages =
          view._iframeWindow?.PDFViewerApplication?.pdfDocument?.numPages || labels.length || pageHint + 1;
        const candidates = [pageHint, pageHint - 1, pageHint + 1];

        for (const o of candidates) {
          if (o < 0 || o >= numPages) continue;
          try {
            await view._ensureBasicPageData(o);
            const chars = view._pdfPages?.[o]?.chars || [];
            const span = findQuoteCharRange(chars, quote);
            if (span) {
              const rects = charRangeToRects(chars, span[0], span[1]);
              await reader.navigate({ position: { pageIndex: o, rects } });
              return { matched: true, pageIndex: o, rects };
            }
          } catch (e) {
            Zotero.debug("Zotero Bridge quote search page error: " + e);
          }
        }
        // Fallback: navigate to requested page even when quote text could not be matched
        try {
          await reader.navigate({ pageIndex: pageHint });
        } catch (e) {}
        return { matched: false, pageIndex: pageHint, rects: [] };
      } catch (e) {
        Zotero.logError(e);
        return { matched: false, pageIndex: pageHint, rects: [] };
      }
    }

    openPdfLink(attachmentKey, pageNumber, quote, groupID) {
      const libPart = groupID ? `groups/${groupID}` : "library";
      let url = `zotero://open-pdf/${libPart}/items/${attachmentKey}?page=${encodeURIComponent(pageNumber)}`;
      if (quote) url += `&quote=${encodeURIComponent(quote)}`;
      return url;
    }

    // ---- Incoming zotero:// link hooks ----

    parseIncomingLink(spec) {
      if (typeof spec !== "string") return null;
      const s = spec.trim();
      let m = s.match(/^zotero:\/\/open-pdf\/(library|groups\/(\d+))\/items\/([A-Za-z0-9]{8})(?:\?(.*))?$/i);
      if (m) {
        const params = new URLSearchParams(m[4] || "");
        const quote = (params.get("quote") || "").trim();
        if (!quote) return null; // Plain page links handled natively and reliably by Zotero
        const libraryID = m[2] ? Zotero.Groups.getLibraryIDFromGroupID(Number(m[2])) : Zotero.Libraries.userLibraryID;
        return { attachmentKey: m[3].toUpperCase(), libraryID, page: params.get("page") || undefined, quote };
      }
      m = s.match(/^zotero:\/\/zotero-bridge\/open(?:\?(.*))?$/i);
      if (m) {
        const params = new URLSearchParams(m[1] || "");
        return {
          attachmentKey: params.get("attachmentKey") || params.get("attachment") || undefined,
          itemKey: params.get("itemKey") || undefined,
          collectionKey: params.get("collectionKey") || undefined,
          libraryID: params.get("libraryID") ? Number(params.get("libraryID")) : undefined,
          page: params.get("page") || undefined,
          quote: (params.get("quote") || "").trim() || undefined,
        };
      }
      return null;
    }

    tryHandleIncomingLink(spec) {
      let parsed = null;
      try {
        parsed = this.parseIncomingLink(spec);
      } catch (e) {
        return false;
      }
      if (!parsed) return false;
      this.navigate(parsed)
        .then(() => this.schedulePush())
        .catch((e) => Zotero.logError(e));
      return true;
    }

    registerLinkHooks() {
      try {
        const handler = Services.io.getProtocolHandler("zotero").wrappedJSObject;
        for (const key of ["zotero://open-pdf", "zotero://open"]) {
          const ext = handler?._extensions?.[key];
          if (ext && typeof ext.doAction === "function" && !ext.__zoteroBridgeWrapped) {
            const orig = ext.doAction;
            const self = this;
            const wrapped = function (uri) {
              if (self.shuttingDown) return orig.apply(this, arguments);
              const spec = uri?.spec || String(uri || "");
              if (self.tryHandleIncomingLink(spec)) return undefined;
              return orig.apply(this, arguments);
            };
            ext.doAction = wrapped;
            ext.__zoteroBridgeWrapped = true;
            this.origProtocolActions.push({ ext, orig, wrapped });
          }
        }
      } catch (e) {
        Zotero.logError(e);
      }
    }

    // ---- Rich Notes ----

    decodeBase64(base64) {
      const clean = String(base64 || "").replace(/^data:[^;]+;base64,/, "").replace(/\s+/g, "");
      if (!clean || !/^[A-Za-z0-9+/]*={0,2}$/.test(clean) || clean.length % 4 === 1) {
        throw new Error("Invalid base64 string");
      }
      const decoder = typeof atob === "function" ? atob : mainWindow()?.atob?.bind(mainWindow());
      if (!decoder) throw new Error("Base64 decoder unavailable");
      const bin = decoder(clean);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      return bytes;
    }

    async createNote(body) {
      const content =
        body.html || body.markdown || body.content || body.html_or_markdown || body.text || "";
      if (!String(content).trim() && !(body.images || []).length) {
        return { ok: false, statusCode: 400, error: "Empty note content" };
      }

      const parentItemKey = String(body.parentItemKey || body.parent_item_key || "").trim();
      const collectionKey = String(body.collectionKey || body.collection_key || "").trim();
      let libraryID = body.libraryID || null;
      let parentItem = null;
      let collection = null;

      if (parentItemKey) {
        parentItem = Zotero.Items.getByLibraryAndKey(libraryID || Zotero.Libraries.userLibraryID, parentItemKey.toUpperCase());
        if (!parentItem) {
          for (const lib of Zotero.Libraries.getAll?.() || []) {
            parentItem = Zotero.Items.getByLibraryAndKey(lib.libraryID, parentItemKey.toUpperCase());
            if (parentItem) break;
          }
        }
        if (!parentItem) return { ok: false, statusCode: 400, error: `parentItemKey not found: ${parentItemKey}` };
        libraryID = parentItem.libraryID;
      } else if (collectionKey) {
        collection = Zotero.Collections.getByLibraryAndKey(libraryID || Zotero.Libraries.userLibraryID, collectionKey.toUpperCase());
        if (!collection) {
          for (const lib of Zotero.Libraries.getAll?.() || []) {
            collection = Zotero.Collections.getByLibraryAndKey(lib.libraryID, collectionKey.toUpperCase());
            if (collection) break;
          }
        }
        if (!collection) {
          return { ok: false, statusCode: 404, error: `collectionKey not found: ${collectionKey}` };
        }
        libraryID = collection.libraryID;
      }
      libraryID = libraryID || Zotero.Libraries.userLibraryID;

      const lib = Zotero.Libraries.get(libraryID);
      if (!lib || lib.editable === false) {
        return { ok: false, statusCode: 400, error: `Library ${libraryID} is not editable` };
      }

      const images = Array.isArray(body.images) ? body.images.slice() : [];
      let text = String(content);
      const dataRe = /!\[([^\]]*)\]\(data:image\/(png|jpeg|jpg);base64,([A-Za-z0-9+/=\s]+)\)/g;
      text = text.replace(dataRe, (full, alt, ext, b64) => {
        const idx = images.length;
        images.push({ data: b64.replace(/\s+/g, ""), mimeType: ext === "png" ? "image/png" : "image/jpeg" });
        return `{{image:${idx}}}`;
      });
      text = text.replace(/!\[[^\]]*\]\((?:image:|img:)(\d+)\)/g, (full, n) => `{{image:${n}}}`);

      const rawBody = looksLikeHtml(text) && !body.forceMarkdown ? sanitizeNoteHtml(text) : markdownToHtml(text);
      const innerHasSchema = /data-schema-version=/.test(rawBody);

      const noteWin = mainWindow();
      const BlobCtor = (typeof Blob !== "undefined" && Blob) || noteWin?.Blob;
      const prepared = [];
      try {
        for (let i = 0; i < images.length; i++) {
          const raw = images[i];
          const b64 = typeof raw === "string" ? raw : raw?.data || raw?.base64 || "";
          if (!b64 || !String(b64).trim()) continue;
          const mime = (typeof raw === "object" && (raw.mimeType || raw.contentType)) || "image/png";
          const bytes = this.decodeBase64(b64);
          if (!BlobCtor) throw new Error("Blob constructor unavailable");
          const blob = new BlobCtor([bytes], { type: mime });
          const attrs = [];
          if (raw && typeof raw === "object" && raw.width) attrs.push(`width="${Number(raw.width)}"`);
          if (raw && typeof raw === "object" && raw.height) attrs.push(`height="${Number(raw.height)}"`);
          prepared.push({ origIndex: i, blob, extraAttrs: attrs.length ? " " + attrs.join(" ") : "" });
        }
      } catch (e) {
        return { ok: false, statusCode: 400, error: `Invalid image payload: ${e?.message || e}` };
      }

      const note = new Zotero.Item("note");
      note.libraryID = libraryID;
      if (parentItem) note.parentID = parentItem.id;
      else if (collection) note.addToCollection(collection.id);

      const importedKeys = [];
      try {
        if (prepared.length) await note.saveTx();

        const imgTags = [];
        for (const p of prepared) {
          const att = await Zotero.Attachments.importEmbeddedImage({
            blob: p.blob,
            parentItemID: note.id,
          });
          importedKeys.push(att.key);
          imgTags.push({
            origIndex: p.origIndex,
            key: att.key,
            tag: `<img data-attachment-key="${att.key}"${p.extraAttrs}>`,
          });
        }

        let htmlBody = rawBody;
        const placedKeys = new Set();
        for (const entry of imgTags) {
          const tokenRe = new RegExp(`\\{\\{\\s*image:${entry.origIndex}\\s*\\}\\}`, "g");
          if (tokenRe.test(htmlBody)) {
            htmlBody = htmlBody.replace(tokenRe, entry.tag);
            placedKeys.add(entry.key);
          }
        }
        htmlBody = htmlBody
          .replace(/<p>\s*\{\{\s*image:\d+\s*\}\}\s*<\/p>/g, "")
          .replace(/\{\{\s*image:\d+\s*\}\}/g, "");

        for (const entry of imgTags) {
          if (!placedKeys.has(entry.key)) {
            htmlBody += `<p>${entry.tag}</p>`;
          }
        }

        if (body.title) {
          htmlBody = `<h1>${escapeHtml(String(body.title).trim())}</h1>` + htmlBody;
        }
        const finalHtml = innerHasSchema
          ? htmlBody
          : `<div data-schema-version="9">${htmlBody}</div>`;
        note.setNote(finalHtml);
        await note.saveTx();
      } catch (e) {
        if (note.id) {
          try {
            await note.eraseTx();
          } catch (err) {}
        }
        throw e;
      }

      this.onContextSignal(false);
      const libPrefix = libraryID === Zotero.Libraries.userLibraryID ? "library" : `groups/${Zotero.Libraries.get(libraryID).groupID}`;
      return {
        ok: true,
        noteKey: note.key,
        noteID: note.id,
        parentItemKey: parentItem?.key || null,
        collectionKey: collection?.key || null,
        embeddedImageKeys: importedKeys,
        uri: `zotero://select/${libPrefix}/items/${note.key}`,
      };
    }

    // ---- Cross-device push & sync file ----

    schedulePush() {
      const url = prefGet("remotePushUrl").trim();
      const syncPath = prefGet("syncFilePath").trim();
      if ((!url && !syncPath) || this.shuttingDown) return;
      const w = mainWindow();
      if (!w) return;
      if (this.pushTimer !== null && this.pushTimerWin) {
        this.pushTimerWin.clearTimeout(this.pushTimer);
      }
      this.pushTimerWin = w;
      this.pushTimer = w.setTimeout(() => {
        this.pushTimer = null;
        this.pushNow().catch((e) => Zotero.debug("Zotero Bridge push error: " + e));
      }, PUSH_DEBOUNCE_MS);
    }

    clearPushTimer() {
      if (this.pushTimer !== null && this.pushTimerWin) {
        this.pushTimerWin.clearTimeout(this.pushTimer);
      }
      this.pushTimer = null;
      this.pushTimerWin = null;
    }

    async writeSyncFile(ctx) {
      const filePath = prefGet("syncFilePath").trim();
      if (!filePath) return { ok: false, skipped: true };
      const tmpPath = filePath + ".tmp." + Date.now();
      const json = JSON.stringify(ctx, null, 2);
      try {
        await IOUtils.writeUTF8(tmpPath, json);
        if (typeof IOUtils.move === "function") {
          await IOUtils.move(tmpPath, filePath, { overwrite: true });
        } else {
          await IOUtils.writeUTF8(filePath, json);
          try {
            await IOUtils.remove(tmpPath, { force: true });
          } catch (e) {}
        }
        return { ok: true, path: filePath };
      } catch (e) {
        try {
          await IOUtils.writeUTF8(filePath, json);
          try {
            await IOUtils.remove(tmpPath, { force: true });
          } catch (e2) {}
          return { ok: true, path: filePath };
        } catch (e2) {
          return { ok: false, error: String(e2?.message || e2) };
        }
      }
    }

    async pushNow() {
      const url = prefGet("remotePushUrl").trim();
      const token = prefGet("remoteToken").trim();
      const syncPath = prefGet("syncFilePath").trim();
      if (!url && !syncPath) {
        return { ok: false, error: "remotePushUrl is not configured" };
      }

      if (this.pushInFlight) {
        this.pushQueued = true;
        return { ok: false, queued: true };
      }
      this.pushInFlight = true;

      try {
        const ctx = await this.getContext({ includePageText: true });
        const results = {};
        if (syncPath) {
          results.syncFile = await this.writeSyncFile(ctx);
        }
        if (url) {
          const w = mainWindow();
          const headers = { "Content-Type": "application/json" };
          if (token) headers["Authorization"] = `Bearer ${token}`;
          let controller = null;
          let timeoutId = null;
          if (w.AbortController) {
            controller = new w.AbortController();
            timeoutId = w.setTimeout(() => {
              try {
                controller.abort();
              } catch (e) {}
            }, 8000);
          }
          try {
            const res = await w.fetch(url, {
              method: "POST",
              headers,
              body: JSON.stringify(ctx),
              signal: controller ? controller.signal : undefined,
            });
            results.remote = { ok: res.ok, status: res.status, url };
            this.lastPushStatus = { ok: res.ok, status: res.status, at: localISO(Date.now()) };
          } catch (e) {
            results.remote = { ok: false, url, error: String(e?.message || e) };
            this.lastPushStatus = { ok: false, error: String(e?.message || e), at: localISO(Date.now()) };
          } finally {
            if (timeoutId) w.clearTimeout(timeoutId);
          }
        }
        const allOk =
          (results.remote ? results.remote.ok : true) && (results.syncFile ? results.syncFile.ok : true);
        return { ok: allOk, results, deviceName: ctx.deviceName, pushedAt: ctx.updatedAt };
      } finally {
        this.pushInFlight = false;
        if (this.pushQueued) {
          this.pushQueued = false;
          this.schedulePush();
        }
      }
    }

    async testPush() {
      this.touchActivity();
      return this.pushNow();
    }

    // ---- Preferences pane ----

    registerPrefPane() {
      try {
        Zotero.PreferencePanes.register({
          pluginID: this.id,
          id: "zotero-bridge-prefpane",
          label: "Zotero Bridge",
          image: this.rootURI + "icon.svg",
          src: this.rootURI + "prefpane.xhtml",
          scripts: [this.rootURI + "prefpane.js"],
        }).catch((e) => Zotero.logError(e));
      } catch (e) {
        Zotero.logError(e);
      }

      this.paneObserver = {
        observe: (subject) => {
          try {
            const { root, win } = subject.wrappedJSObject;
            this.mountPrefPane(root, win);
          } catch (e) {
            Zotero.logError(e);
          }
        },
      };
      Services.obs.addObserver(this.paneObserver, PANE_TOPIC);
    }

    mountPrefPane(root, win) {
      if (!root || !win) return;
      const doc = root.ownerDocument || win.document;
      const htmlNS = "http://www.w3.org/1999/xhtml";
      const statusEl = root.querySelector("#zotero-bridge-status");
      const summaryEl = root.querySelector("#zotero-bridge-context-summary");
      const setStatus = (msg) => {
        if (statusEl) statusEl.textContent = msg;
      };

      const inputs = Array.from(root.querySelectorAll("[data-pref]"));
      for (const input of inputs) {
        input.value = prefGet(input.getAttribute("data-pref"));
      }

      const saveAll = () => {
        for (const input of inputs) {
          prefSet(input.getAttribute("data-pref"), input.value || "");
        }
      };

      const onChangeHandlers = [];
      for (const input of inputs) {
        const onChange = () => {
          prefSet(input.getAttribute("data-pref"), input.value || "");
          this.syncPollingState();
        };
        input.addEventListener("change", onChange);
        onChangeHandlers.push([input, onChange]);
      }

      const onSave = () => {
        saveAll();
        this.syncPollingState();
        setStatus(`Saved. Local health: ${HEALTH_URL}\nDevice: ${deviceName()} (${PLATFORM})`);
      };
      const onTestPush = async () => {
        saveAll();
        setStatus("Testing push (and sync file if set)...");
        try {
          const res = await this.testPush();
          setStatus(`Test push result:\n${JSON.stringify(res, null, 2)}`);
        } catch (e) {
          setStatus(`Test push failed: ${e?.message || e}`);
        }
      };
      const onCopyHealth = () => {
        try {
          win.navigator.clipboard
            .writeText(HEALTH_URL)
            .then(() => setStatus(`Copied: ${HEALTH_URL}`))
            .catch(() => {
              Cc["@mozilla.org/widget/clipboardhelper;1"]
                .getService(Ci.nsIClipboardHelper)
                .copyString(HEALTH_URL);
              setStatus(`Copied: ${HEALTH_URL}`);
            });
        } catch (e) {
          try {
            Cc["@mozilla.org/widget/clipboardhelper;1"]
              .getService(Ci.nsIClipboardHelper)
              .copyString(HEALTH_URL);
            setStatus(`Copied: ${HEALTH_URL}`);
          } catch (e2) {
            setStatus(`Health URL (copy manually): ${HEALTH_URL}`);
          }
        }
      };

      const saveBtn = root.querySelector("#zotero-bridge-save");
      const testBtn = root.querySelector("#zotero-bridge-test-push");
      const copyBtn = root.querySelector("#zotero-bridge-copy-health");
      saveBtn?.addEventListener("click", onSave);
      testBtn?.addEventListener("click", onTestPush);
      copyBtn?.addEventListener("click", onCopyHealth);

      this.getContext({ includePageText: false })
        .then((ctx) => {
          if (summaryEl) {
            const summary = ctx.attachmentKey
              ? `Active PDF: ${ctx.title}\nattachmentKey=${ctx.attachmentKey}  page=${ctx.pageLabel} (pageIndex=${ctx.pageIndex}/${ctx.totalPages})\nselectionText=${ctx.selectionText ? ctx.selectionText.slice(0, 120) : "(none)"}`
              : `Active context: library view\nselectedItems=${(ctx.selectedItems || []).map((i) => i.key).join(", ") || "(none)"}\nselectedCollection=${ctx.selectedCollection ? ctx.selectedCollection.name : "(none)"}`;
            summaryEl.textContent = summary;
          }
          setStatus(`Bridge ready. Local health URL: ${HEALTH_URL}\nDevice name: ${deviceName()}  Platform: ${PLATFORM}`);
        })
        .catch(() => {});

      const refreshTimer = win.setInterval(() => {
        if (!root.isConnected) {
          win.clearInterval(refreshTimer);
          return;
        }
        if (summaryEl) {
          summaryEl.textContent =
            (summaryEl.textContent || "").split("\nLast push:")[0] +
            (this.lastPushStatus ? `\nLast push: ${JSON.stringify(this.lastPushStatus)}` : "");
        }
      }, 3000);

      const cleanup = () => {
        win.clearInterval(refreshTimer);
        try {
          win.removeEventListener("unload", cleanup);
        } catch (e) {}
        for (const [el, fn] of onChangeHandlers) {
          try {
            el.removeEventListener("change", fn);
          } catch (e) {}
        }
        try {
          saveBtn?.removeEventListener("click", onSave);
          testBtn?.removeEventListener("click", onTestPush);
          copyBtn?.removeEventListener("click", onCopyHealth);
        } catch (e) {}
        this.paneCleanups.delete(cleanup);
      };
      win.addEventListener("unload", cleanup, { once: true });
      this.paneCleanups.add(cleanup);
    }
  }

  return {
    createBridge(init) {
      return new Bridge(init);
    },
    _test: {
      charsToPlainText,
      findQuoteCharRange,
      charRangeToRects,
      markdownToHtml,
      looksLikeHtml,
    },
  };
})();
