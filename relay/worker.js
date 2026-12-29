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
 * - Without KV bound, falls back to an in-memory Map (per-isolate and ephemeral — only for testing).
 * - Both endpoints require `Authorization: Bearer <RELAY_TOKEN>`.
 */

const memoryStore = new Map();
const TTL_SECONDS = 86400; // 24 hours

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const expected = env.RELAY_TOKEN || "";

    const auth = request.headers.get("Authorization") || "";
    if (!expected || auth !== `Bearer ${expected}`) {
      return json({ ok: false, error: "Unauthorized" }, 401);
    }

    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return json({ ok: true, service: "zotero-bridge-relay" }, 200);
    }

    if (url.pathname !== "/context") {
      return json({ ok: false, error: "Not found (use /context)" }, 404);
    }

    if (request.method === "POST") {
      let body;
      try {
        body = await request.json();
      } catch {
        return json({ ok: false, error: "Invalid JSON" }, 400);
      }
      const list = Array.isArray(body) ? body : [body];
      let saved = 0;
      for (const item of list) {
        if (!item || typeof item !== "object") continue;
        const deviceName = String(item.deviceName || "unknown");
        const record = JSON.stringify({ ...item, _relayReceivedAt: Date.now() });
        if (env.CONTEXT_KV) {
          await env.CONTEXT_KV.put(`ctx:${deviceName}`, record, { expirationTtl: TTL_SECONDS });
        } else {
          memoryStore.set(deviceName, record);
        }
        saved++;
      }
      return json({ ok: true, saved }, 200);
    }

    if (request.method === "GET") {
      const wanted = url.searchParams.get("device");
      if (wanted) {
        const rec = await getKey(env, `ctx:${wanted}`);
        if (!rec) return json({ ok: false, error: "Device not found" }, 404);
        return json(JSON.parse(rec), 200);
      }

      const devices = {};
      if (env.CONTEXT_KV) {
        const listed = await env.CONTEXT_KV.list({ prefix: "ctx:", limit: 100 });
        for (const key of listed.keys) {
          const rec = await env.CONTEXT_KV.get(key.name);
          if (!rec) continue;
          try {
            const obj = JSON.parse(rec);
            const name = key.name.slice(4);
            devices[obj.deviceName || name] = obj;
          } catch {}
        }
      } else {
        for (const [k, rec] of memoryStore.entries()) {
          try {
            const obj = JSON.parse(rec);
            devices[obj.deviceName || k] = obj;
          } catch {}
        }
      }
      return json({ ok: true, devices }, 200);
    }

    return json({ ok: false, error: "Method not allowed" }, 405);
  },
};

async function getKey(env, key) {
  if (env.CONTEXT_KV) return env.CONTEXT_KV.get(key);
  return memoryStore.get(key) || null;
}

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });
}
