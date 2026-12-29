/**
 * Optional Cloudflare Worker relay for Zotero Bridge (pure-internet Mac <-> Windows, no Tailscale).
 *
 * Setup:
 *   wrangler kv namespace create CONTEXT_KV
 *   # paste binding id into wrangler.toml [[kv_namespaces]], then:
 *   wrangler secret put RELAY_TOKEN
 *   wrangler deploy
 *
 * Notes:
 * - Bind CONTEXT_KV in wrangler.toml for cross-isolate persistence (entries expire after 24h).
 * - Without KV bound, falls back to an in-memory Map (per-isolate and ephemeral — testing only).
 * - All endpoints require `Authorization: Bearer <RELAY_TOKEN>`.
 */

const memoryStore = new Map();
const TTL_SECONDS = 86400; // 24 hours
const MAX_BODY_BYTES = 64 * 1024;
const MAX_DEVICES = 16;
const MAX_DEVICE_NAME_CHARS = 64;
const MAX_PAGE_TEXT_CHARS = 16000;
const MAX_SELECTION_TEXT_CHARS = 4000;
const MAX_TITLE_CHARS = 512;
const MAX_SHORT_STR_CHARS = 64;
const MAX_FIELD_STR_CHARS = 1024;
const MAX_LIST_ITEMS = 20;
const KEY_PREFIX = "ctx:";

const SHORT_STR_KEYS = [
  "platform",
  "activeTabType",
  "readerType",
  "itemKey",
  "attachmentKey",
  "pageLabel",
  "selectionPageLabel",
  "lastActivityAt",
  "updatedAt",
];

const INT_KEYS = [
  "libraryID",
  "groupID",
  "pageIndex",
  "pageNumber",
  "totalPages",
  "annotationCount",
  "currentPageAnnotationCount",
  "selectionPageIndex",
  "selectionAgeSeconds",
  "lastActivityAtMs",
  "updatedAtMs",
];

async function timingSafeEqualStr(a, b) {
  const enc = new TextEncoder();
  const [ha, hb] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(String(a))),
    crypto.subtle.digest("SHA-256", enc.encode(String(b))),
  ]);
  const va = new Uint8Array(ha);
  const vb = new Uint8Array(hb);
  if (typeof crypto.subtle.timingSafeEqual === "function") {
    return crypto.subtle.timingSafeEqual(va, vb);
  }
  let diff = 0;
  for (let i = 0; i < va.length; i++) diff |= va[i] ^ vb[i];
  return diff === 0;
}

function isJsonContentType(headerVal) {
  const mediaType = String(headerVal || "").split(";")[0].trim().toLowerCase();
  return mediaType === "application/json" || mediaType.endsWith("+json");
}

async function readBoundedText(request, maxBytes) {
  const clHeader = request.headers.get("Content-Length");
  if (clHeader !== null) {
    const cl = Number(clHeader);
    if (!Number.isFinite(cl) || cl < 0) {
      return { ok: false, status: 400, error: "Invalid Content-Length header" };
    }
    if (cl > maxBytes) {
      return { ok: false, status: 413, error: `Payload too large (max ${maxBytes} bytes)` };
    }
  }
  if (!request.body) {
    const text = await request.text();
    const bytes = new TextEncoder().encode(text).byteLength;
    if (bytes > maxBytes) {
      return { ok: false, status: 413, error: `Payload too large (max ${maxBytes} bytes)` };
    }
    return { ok: true, text };
  }
  const reader = request.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) {
        try {
          await reader.cancel();
        } catch {
          // Stream already closed.
        }
        return { ok: false, status: 413, error: `Payload too large (max ${maxBytes} bytes)` };
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { ok: true, text: new TextDecoder().decode(merged) };
}

function sanitizeFlatObject(obj, maxKeys = 12, maxStr = MAX_FIELD_STR_CHARS) {
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) return null;
  const out = {};
  let count = 0;
  for (const [k, v] of Object.entries(obj)) {
    if (count >= maxKeys) break;
    const ks = String(k).slice(0, MAX_SHORT_STR_CHARS);
    if (v === null || typeof v === "boolean" || (typeof v === "number" && Number.isFinite(v))) {
      out[ks] = v;
      count++;
    } else if (typeof v === "string") {
      out[ks] = v.slice(0, maxStr);
      count++;
    }
  }
  return out;
}

function sanitizePayload(item) {
  const name = String(item.deviceName || "unknown")
    .replace(/[\u0000-\u001f\u007f]/g, "")
    .trim()
    .slice(0, MAX_DEVICE_NAME_CHARS) || "unknown";

  const out = { deviceName: name };
  for (const k of SHORT_STR_KEYS) {
    const v = item[k];
    if (v !== undefined && v !== null && typeof v !== "object") {
      out[k] = String(v).trim().slice(0, MAX_SHORT_STR_CHARS);
    }
  }
  for (const k of INT_KEYS) {
    const v = item[k];
    if (typeof v === "number" && Number.isFinite(v)) {
      out[k] = Math.trunc(v);
    }
  }
  if (typeof item.title === "string") out.title = item.title.slice(0, MAX_TITLE_CHARS);
  if (typeof item.selectionText === "string") out.selectionText = item.selectionText.slice(0, MAX_SELECTION_TEXT_CHARS);
  if (typeof item.currentPageText === "string") out.currentPageText = item.currentPageText.slice(0, MAX_PAGE_TEXT_CHARS);

  if (Array.isArray(item.selectedAnnotations)) {
    const anns = item.selectedAnnotations
      .slice(0, MAX_LIST_ITEMS)
      .map((a) => sanitizeFlatObject(a))
      .filter(Boolean);
    if (anns.length) out.selectedAnnotations = anns;
  }
  if (Array.isArray(item.selectedItems)) {
    const items = item.selectedItems
      .slice(0, MAX_LIST_ITEMS)
      .map((it) => sanitizeFlatObject(it))
      .filter(Boolean);
    if (items.length) out.selectedItems = items;
  }
  if (item.selectedCollection && typeof item.selectedCollection === "object") {
    const coll = sanitizeFlatObject(item.selectedCollection, 6, 256);
    if (coll) out.selectedCollection = coll;
  }

  out._relayReceivedAt = Date.now();
  return out;
}

async function storeRecord(env, sanitized) {
  const key = `${KEY_PREFIX}${sanitized.deviceName}`;
  const serialized = JSON.stringify(sanitized);

  if (env.CONTEXT_KV) {
    const listed = await env.CONTEXT_KV.list({ prefix: KEY_PREFIX, limit: MAX_DEVICES + 8 });
    const exists = listed.keys.some((k) => k.name === key);
    if (!exists && listed.keys.length >= MAX_DEVICES) {
      let oldestKey = null;
      let oldestTs = Infinity;
      for (const entry of listed.keys) {
        const raw = await env.CONTEXT_KV.get(entry.name);
        let ts = 0;
        if (raw) {
          try {
            ts = Number(JSON.parse(raw)._relayReceivedAt) || 0;
          } catch {
            ts = 0;
          }
        }
        if (ts < oldestTs) {
          oldestTs = ts;
          oldestKey = entry.name;
        }
      }
      if (oldestKey) await env.CONTEXT_KV.delete(oldestKey);
    }
    await env.CONTEXT_KV.put(key, serialized, { expirationTtl: TTL_SECONDS });
    return;
  }

  if (memoryStore.has(key)) memoryStore.delete(key);
  memoryStore.set(key, serialized);
  while (memoryStore.size > MAX_DEVICES) {
    memoryStore.delete(memoryStore.keys().next().value);
  }
}

async function getKey(env, key) {
  if (env.CONTEXT_KV) return env.CONTEXT_KV.get(key);
  return memoryStore.get(key) || null;
}

function json(obj, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...extraHeaders,
    },
  });
}

export default {
  async fetch(request, env = {}) {
    const url = new URL(request.url);
    const expected = String(env.RELAY_TOKEN || "").trim();
    const auth = request.headers.get("Authorization") || "";

    if (!expected || !(await timingSafeEqualStr(auth, `Bearer ${expected}`))) {
      return json({ ok: false, error: "Unauthorized" }, 401, { "WWW-Authenticate": "Bearer" });
    }

    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return json({ ok: true, service: "zotero-bridge-relay" }, 200);
    }

    if (url.pathname !== "/context") {
      return json({ ok: false, error: "Not found (use /context)" }, 404);
    }

    if (request.method === "POST") {
      if (!isJsonContentType(request.headers.get("Content-Type"))) {
        return json({ ok: false, error: "Content-Type must be application/json" }, 415);
      }

      const readRes = await readBoundedText(request, MAX_BODY_BYTES);
      if (!readRes.ok) {
        return json({ ok: false, error: readRes.error }, readRes.status);
      }

      let body;
      try {
        body = JSON.parse(readRes.text);
      } catch {
        return json({ ok: false, error: "Invalid JSON body" }, 400);
      }
      if (!body || typeof body !== "object" || Array.isArray(body)) {
        return json({ ok: false, error: "Expected JSON object body" }, 400);
      }

      const sanitized = sanitizePayload(body);
      await storeRecord(env, sanitized);
      return json({ ok: true, deviceName: sanitized.deviceName, saved: 1 }, 200);
    }

    if (request.method === "GET") {
      const wanted = (url.searchParams.get("device") || "").trim().slice(0, MAX_DEVICE_NAME_CHARS);
      if (wanted) {
        const rec = await getKey(env, `${KEY_PREFIX}${wanted}`);
        if (!rec) return json({ ok: false, error: "Device not found" }, 404);
        try {
          return json(JSON.parse(rec), 200);
        } catch {
          return json({ ok: false, error: "Corrupt stored record" }, 500);
        }
      }

      const devices = {};
      if (env.CONTEXT_KV) {
        const listed = await env.CONTEXT_KV.list({ prefix: KEY_PREFIX, limit: MAX_DEVICES });
        for (const key of listed.keys) {
          const rec = await env.CONTEXT_KV.get(key.name);
          if (!rec) continue;
          try {
            const obj = JSON.parse(rec);
            const name = key.name.slice(KEY_PREFIX.length);
            devices[obj.deviceName || name] = obj;
          } catch {
            // Skip malformed KV entry.
          }
        }
      } else {
        for (const [k, rec] of memoryStore.entries()) {
          try {
            const obj = JSON.parse(rec);
            const name = k.startsWith(KEY_PREFIX) ? k.slice(KEY_PREFIX.length) : k;
            devices[obj.deviceName || name] = obj;
          } catch {
            // Skip malformed memory entry.
          }
        }
      }
      return json({ ok: true, devices }, 200);
    }

    return json({ ok: false, error: "Method not allowed" }, 405, { Allow: "GET, POST" });
  },
};

export const _test = {
  memoryStore,
  MAX_BODY_BYTES,
  MAX_DEVICES,
  timingSafeEqualStr,
  sanitizePayload,
};
