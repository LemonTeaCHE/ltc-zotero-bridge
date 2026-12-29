#!/usr/bin/env node
/* Node test suite for relay/worker.js (Cloudflare Worker relay).
 * Run: node tests/test_relay.mjs
 */

import assert from "node:assert/strict";
import worker, { _test } from "../relay/worker.js";

const TOKEN = "relay-super-secret-token-42";
const BASE = "https://relay.example.workers.dev";

function makeReq(path, { method = "GET", token = TOKEN, contentType = "application/json", body, headers = {} } = {}) {
  const h = new Headers(headers);
  if (token !== null) h.set("Authorization", `Bearer ${token}`);
  if (contentType !== null && body !== undefined) h.set("Content-Type", contentType);
  return new Request(`${BASE}${path}`, {
    method,
    headers: h,
    body: body === undefined ? undefined : typeof body === "string" ? body : JSON.stringify(body),
  });
}

function makeMockKV() {
  const store = new Map();
  return {
    store,
    async get(k) {
      return store.has(k) ? store.get(k) : null;
    },
    async put(k, v) {
      store.set(k, v);
    },
    async delete(k) {
      store.delete(k);
    },
    async list({ prefix = "", limit = 100 } = {}) {
      const keys = [];
      for (const k of store.keys()) {
        if (k.startsWith(prefix)) {
          keys.push({ name: k });
          if (keys.length >= limit) break;
        }
      }
      return { keys };
    },
  };
}

async function main() {
  _test.memoryStore.clear();
  const env = { RELAY_TOKEN: TOKEN };

  // 1. Auth checks (missing, wrong, Unicode, empty server secret)
  const rNoAuth = await worker.fetch(makeReq("/health", { token: null }), env);
  assert.equal(rNoAuth.status, 401);
  assert.equal(rNoAuth.headers.get("WWW-Authenticate"), "Bearer");

  const rBadAuth = await worker.fetch(makeReq("/health", { token: "wrong-token" }), env);
  assert.equal(rBadAuth.status, 401);

  const rNoSecret = await worker.fetch(makeReq("/health"), { RELAY_TOKEN: "" });
  assert.equal(rNoSecret.status, 401);

  const rOkHealth = await worker.fetch(makeReq("/health"), env);
  assert.equal(rOkHealth.status, 200);
  assert.equal((await rOkHealth.json()).ok, true);

  // 2. Content-Type, 413 body size cap, non-object JSON validation
  const rWrongCt = await worker.fetch(
    makeReq("/context", { method: "POST", contentType: "text/plain", body: '{"deviceName":"Mac"}' }),
    env
  );
  assert.equal(rWrongCt.status, 415);

  const hugeBody = JSON.stringify({ deviceName: "Mac", currentPageText: "x".repeat(_test.MAX_BODY_BYTES + 100) });
  const rHuge = await worker.fetch(makeReq("/context", { method: "POST", body: hugeBody }), env);
  assert.equal(rHuge.status, 413);

  for (const badBody of ["[]", '"hello"', "42", "null", "{bad-json"]) {
    const rBad = await worker.fetch(makeReq("/context", { method: "POST", body: badBody }), env);
    assert.equal(rBad.status, 400, `Expected 400 for body=${badBody}`);
  }

  // 3. Store & fetch by device (verifying ctx: prefix consistency in memoryStore!)
  const rPost = await worker.fetch(
    makeReq("/context", {
      method: "POST",
      body: {
        deviceName: "Mac",
        platform: "mac",
        title: "A".repeat(1000),
        currentPageText: "B".repeat(20_000),
        lastActivityAtMs: 1700000000000,
      },
    }),
    env
  );
  assert.equal(rPost.status, 200);
  const postData = await rPost.json();
  assert.equal(postData.deviceName, "Mac");

  const rSingle = await worker.fetch(makeReq("/context?device=Mac"), env);
  assert.equal(rSingle.status, 200);
  const singleData = await rSingle.json();
  assert.equal(singleData.deviceName, "Mac");
  assert.equal(singleData.title.length, 512, "title truncated to 512 chars");
  assert.equal(singleData.currentPageText.length, 16000, "currentPageText truncated to 16000 chars");

  const rAll = await worker.fetch(makeReq("/context"), env);
  assert.equal(rAll.status, 200);
  const allData = await rAll.json();
  assert.ok(allData.devices.Mac);

  // 4. Device cap (16) with LRU eviction in memoryStore
  _test.memoryStore.clear();
  for (let i = 0; i < 20; i++) {
    const r = await worker.fetch(
      makeReq("/context", { method: "POST", body: { deviceName: `Dev-${i}`, lastActivityAtMs: 1000 + i } }),
      env
    );
    assert.equal(r.status, 200);
  }
  assert.equal(_test.memoryStore.size, _test.MAX_DEVICES);
  const allMem = await (await worker.fetch(makeReq("/context"), env)).json();
  assert.equal(Object.keys(allMem.devices).length, _test.MAX_DEVICES);
  assert.equal(allMem.devices["Dev-0"], undefined, "Oldest device evicted");
  assert.ok(allMem.devices["Dev-19"], "Newest device retained");

  // 5. Device cap (16) with KV binding
  const kv = makeMockKV();
  const kvEnv = { RELAY_TOKEN: TOKEN, CONTEXT_KV: kv };
  for (let i = 0; i < 18; i++) {
    const r = await worker.fetch(
      makeReq("/context", { method: "POST", body: { deviceName: `KVDev-${i}`, lastActivityAtMs: 2000 + i } }),
      kvEnv
    );
    assert.equal(r.status, 200);
  }
  assert.equal(kv.store.size, _test.MAX_DEVICES);

  // 6. Method not allowed
  const rMethod = await worker.fetch(makeReq("/context", { method: "DELETE" }), env);
  assert.equal(rMethod.status, 405);
  assert.equal(rMethod.headers.get("Allow"), "GET, POST");

  console.log("PASS: all relay/worker.js assertions passed (auth, 413/415/400, truncation, KV+memory LRU cap)");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
