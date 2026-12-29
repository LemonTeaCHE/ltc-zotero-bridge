from __future__ import annotations

import asyncio
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from zotero_bridge_mcp import __version__
from zotero_bridge_mcp import core as core_mod
from zotero_bridge_mcp.core import (
    MAX_BODY_BYTES,
    MAX_TRACKED_DEVICES,
    BridgeCore,
    atomic_write_json,
    interprocess_lock,
)
from zotero_bridge_mcp.server import build_mcp_server

EXPECTED_TOOLS = {
    "zotero_get_live_context",
    "zotero_navigate_quote",
    "zotero_save_rich_note",
    "zotero_bridge_status",
}

NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).isoformat().replace("+00:00", "Z")


def make_ctx(
    device: str = "Mac",
    platform: str = "mac",
    updated_ms: int = 1700000000000,
    title: str = "Paper A",
    attachment_key: str = "ATTACH01",
    page: int = 2,
    **extra,
) -> dict:
    iso = _iso(updated_ms)
    return {
        "deviceName": device,
        "platform": platform,
        "lastActivityAt": iso,
        "lastActivityAtMs": updated_ms,
        "attachmentKey": attachment_key,
        "itemKey": "PARENT01",
        "title": title,
        "pageIndex": page - 1,
        "pageNumber": page,
        "pageLabel": str(page),
        "totalPages": 20,
        "selectionText": "an example selection",
        "currentPageText": "full page text on " + device,
        **extra,
    }


class MockZoteroServer:
    """Simulates Zotero 7+ with the Zotero Bridge plugin endpoints."""

    def __init__(self, local_ctx: dict | None = None, health_status: int = 200) -> None:
        self.local_ctx = local_ctx or make_ctx("Windows", "win", int(time.time() * 1000))
        self.health_status = health_status
        self.navigations: list[dict] = []
        self.notes: list[dict] = []
        self.requests: list[str] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.requests.append("GET " + self.path)
                path, _, query = self.path.partition("?")
                if path == "/zotero-bridge/health":
                    if outer.health_status != 200:
                        self._send(outer.health_status, {"ok": False, "error": "not found"})
                    else:
                        self._send(
                            200,
                            {
                                "ok": True,
                                "deviceName": outer.local_ctx["deviceName"],
                                "platform": outer.local_ctx.get("platform"),
                                "version": __version__,
                            },
                        )
                elif path == "/zotero-bridge/context":
                    from urllib.parse import parse_qs

                    qs = parse_qs(query)
                    inc = qs.get("includePageText", ["true"])[0] != "false"
                    max_chars = int(qs.get("maxChars", ["4000"])[0])
                    body = dict(outer.local_ctx)
                    body.pop("pdf", None)
                    if inc and body.get("currentPageText"):
                        body["currentPageText"] = body["currentPageText"][:max_chars]
                    else:
                        body.pop("currentPageText", None)
                    self._send(200, body)
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                outer.requests.append("POST " + self.path)
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/zotero-bridge/navigate":
                    outer.navigations.append(body)
                    self._send(
                        200,
                        {
                            "ok": True,
                            "highlighted": bool(body.get("quote")),
                            "pageIndex": int(body.get("page", 1)) - 1,
                            "rectCount": 2 if body.get("quote") else 0,
                        },
                    )
                elif self.path == "/zotero-bridge/note":
                    outer.notes.append(body)
                    self._send(201, {"ok": True, "noteKey": "NOTE0001", "embeddedImageKeys": ["IMG00001"]})
                else:
                    self._send(404, {"error": "not found"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def http_request(
    method: str,
    url: str,
    body=None,
    token: str | None = None,
    timeout: float = 3.0,
    content_type: str = "application/json",
    raw_bytes: bytes | None = None,
):
    headers: dict[str, str] = {}
    if content_type:
        headers["Content-Type"] = content_type
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = raw_bytes if raw_bytes is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw.decode() or "{}")
        except ValueError:
            return e.code, {"raw": raw.decode(errors="replace")}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def dead_url() -> str:
    return f"http://127.0.0.1:{free_port()}"


class BridgeCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name) / "state"
        self._saved_env = {}
        for k in (
            "ZOTERO_BRIDGE_TOKEN",
            "ZOTERO_BRIDGE_RELAY_URL",
            "ZOTERO_BRIDGE_SYNC_FILES",
            "ZOTERO_BRIDGE_BIND",
        ):
            self._saved_env[k] = os.environ.pop(k, None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def make_core(self, **kwargs) -> BridgeCore:
        kwargs.setdefault("state_dir", self.state_dir)
        kwargs.setdefault("local_url", dead_url())
        return BridgeCore(**kwargs)

    # 1. Local Zotero mock endpoint reading + rationalized minimal schema
    def test_local_mock_endpoint_reading_lean_schema(self):
        now_ms = int(time.time() * 1000)
        raw_ctx = make_ctx(
            "Windows",
            "win",
            now_ms,
            page=4,
            pageLabel="-",  # Mac live bug regression check
            selectionText="selected words",
            selectedAnnotations=[],
            selectedItems=[{"key": "X"}],
            selectedCollection=None,
            pdf={"title": "DUP", "pageIndex": 99},
            updatedAt=_iso(now_ms),
            updatedAtMs=now_ms,
            updatedAtEpochMs=123,
            fetchedAt=_iso(now_ms),
            selectionPage="2",
        )
        mock = MockZoteroServer(raw_ctx).start()
        self.addCleanup(mock.stop)
        core = self.make_core(local_url=mock.url)
        out = core.get_live_context(device="auto")
        self.assertTrue(out["ok"])
        self.assertEqual(out["source"]["deviceName"], "Windows")
        self.assertEqual(out["source"]["via"], "local-http")
        self.assertEqual(set(out["source"].keys()), {"deviceName", "platform", "via", "lastActivityAt"})
        self.assertEqual(out["attachmentKey"], "ATTACH01")
        self.assertEqual(out["pageLabel"], "4", "Dash pageLabel must fall back to 1-based pageNumber")
        self.assertEqual(out["selectionText"], "selected words")
        for clutter in (
            "context",
            "pdf",
            "selectedDevice",
            "updatedAt",
            "updatedAtMs",
            "updatedAtEpochMs",
            "lastActivityAt",
            "lastActivityAtMs",
            "fetchedAt",
            "selectionPage",
            "selectedAnnotations",
            "selectedCollection",
            "devices",
        ):
            self.assertNotIn(clutter, out, f"Unexpected schema clutter key: {clutter}")

        out_no_text = core.get_live_context(device="auto", include_page_text=False)
        self.assertNotIn("currentPageText", out_no_text)

    # max_page_chars forwarding and clamping
    def test_max_page_chars_forwarding_and_clamping(self):
        long_text = "0123456789" * 3000  # 30,000 chars
        mock = MockZoteroServer(make_ctx("Windows", "win", currentPageText=long_text)).start()
        self.addCleanup(mock.stop)
        core = self.make_core(local_url=mock.url)

        out = core.get_live_context(max_page_chars=120)
        self.assertEqual(len(out["currentPageText"]), 120)
        self.assertIn("maxChars=120", mock.requests[-1])

        out2 = core.get_live_context(max_page_chars=999999)
        self.assertEqual(len(out2["currentPageText"]), 16000)
        self.assertIn("maxChars=16000", mock.requests[-1])

        out3 = core.get_live_context(max_page_chars=0)
        self.assertNotIn("currentPageText", out3)
        self.assertIn("maxChars=0", mock.requests[-1])

    # 2. Remote HTTP push security: Bearer auth, 413, 415, 400, chunked rejection, non-ASCII auth
    def test_remote_push_security_and_validation(self):
        core = self.make_core(bind="127.0.0.1:0", token="topsecret-token-123")
        self.assertTrue(core.start_receiver())
        self.addCleanup(core.stop_receiver)
        port = core.receiver_httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"

        # Auth checks
        code, _ = http_request("POST", base + "/context", make_ctx("Mac", updated_ms=2000))
        self.assertEqual(code, 401)
        code, _ = http_request("POST", base + "/context", make_ctx("Mac", updated_ms=2000), token="wrong-token")
        self.assertEqual(code, 401)
        code, _ = http_request("GET", base + "/health")
        self.assertEqual(code, 401)

        # Non-ASCII Authorization header must return 401 (never 500 TypeError from compare_digest)
        self.assertFalse(core_mod._auth_matches("Bearer ☃非ASCII", "topsecret-token-123"))

        # Wrong Content-Type -> 415
        code, _ = http_request(
            "POST", base + "/context", make_ctx("Mac", updated_ms=2000), token=core.token, content_type="text/plain"
        )
        self.assertEqual(code, 415)

        # Oversized body (> 64 KB) -> 413
        oversized = json.dumps({"deviceName": "Mac", "currentPageText": "x" * (MAX_BODY_BYTES + 200)}).encode()
        code, body = http_request("POST", base + "/context", token=core.token, raw_bytes=oversized)
        self.assertEqual(code, 413, body)

        # Chunked transfer-encoding -> 413
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request(
                "POST",
                "/context",
                body=b"2\r\n{}\r\n0\r\n\r\n",
                headers={
                    "Authorization": f"Bearer {core.token}",
                    "Content-Type": "application/json",
                    "Transfer-Encoding": "chunked",
                },
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 413)
        finally:
            conn.close()

        # Non-object JSON payloads & invalid JSON -> 400
        for raw in (b"{not-json", b"[]", b'"str"', b"123", b"null"):
            code, _ = http_request("POST", base + "/context", token=core.token, raw_bytes=raw)
            self.assertEqual(code, 400, f"Expected 400 for raw={raw!r}")

        # Valid health & context push
        code, body = http_request("GET", base + "/health", token=core.token)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["version"], __version__)

        code, body = http_request("POST", base + "/context", make_ctx("Mac", updated_ms=2000), token=core.token)
        self.assertEqual(code, 200)
        self.assertEqual(body["deviceName"], "Mac")

        data = json.loads(core.contexts_path.read_text(encoding="utf-8"))
        self.assertIn("Mac", data["devices"])
        self.assertFalse(list(self.state_dir.glob("*.tmp")))

    # Max 16 tracked devices LRU eviction + string field caps
    def test_max_devices_eviction_and_field_sanitization(self):
        core = self.make_core()
        now_ms = int(time.time() * 1000)
        for i in range(MAX_TRACKED_DEVICES + 5):
            core.store_remote_context(
                make_ctx(
                    device=f"Device-{i:02d}",
                    updated_ms=now_ms - (100 - i) * 1000,
                    title="T" * 900,
                    selectionText="S" * 6000,
                    currentPageText="P" * 20_000,
                    pageLabel="-",
                    page=3,
                )
            )
        devices = core.read_contexts_file()["devices"]
        self.assertEqual(len(devices), MAX_TRACKED_DEVICES)
        self.assertNotIn("Device-00", devices)
        newest = devices[f"Device-{MAX_TRACKED_DEVICES + 4:02d}"]
        self.assertEqual(len(newest["title"]), 512)
        self.assertEqual(len(newest["selectionText"]), 4000)
        self.assertEqual(len(newest["currentPageText"]), 16000)
        self.assertEqual(newest["pageLabel"], "3")

    # 3. Multi-device timestamp arbitration + explicit override
    def test_multi_device_arbitration_and_override(self):
        now_ms = int(time.time() * 1000)
        mock = MockZoteroServer(make_ctx("Windows", "win", now_ms - 60_000, title="Win Older")).start()
        self.addCleanup(mock.stop)
        core = self.make_core(local_url=mock.url, token="tok")

        mac_newer = make_ctx("Mac", "mac", now_ms - 10_000, title="Mac Newer")
        core.store_remote_context(mac_newer)
        out = core.get_live_context(device="auto")
        self.assertEqual(out["source"]["deviceName"], "Mac")
        self.assertEqual(out["title"], "Mac Newer")
        self.assertEqual(out["source"]["via"], "remote-push")
        self.assertEqual({d["deviceName"] for d in out["devices"]}, {"Windows", "Mac"})
        for d in out["devices"]:
            self.assertIn("lastActivityAt", d)
            self.assertNotIn("updatedAt", d)
            self.assertNotIn("updatedAtMs", d)

        mock.local_ctx = make_ctx("Windows", "win", now_ms, title="Win Newest")
        out2 = core.get_live_context(device="auto")
        self.assertEqual(out2["source"]["deviceName"], "Windows")
        self.assertEqual(out2["title"], "Win Newest")

        out3 = core.get_live_context(device="mac")
        self.assertEqual(out3["source"]["deviceName"], "Mac")

        out4 = core.get_live_context(device="windows")
        self.assertEqual(out4["source"]["deviceName"], "Windows")

        out5 = core.get_live_context(device="LinuxLaptop")
        self.assertFalse(out5["ok"])
        self.assertIn("devices", out5)

    def _push_via_http(self, core: BridgeCore, ctx: dict) -> None:
        self.assertTrue(core.start_receiver())
        self.addCleanup(core.stop_receiver)
        base = f"http://127.0.0.1:{core.receiver_httpd.server_address[1]}"
        code, body = http_request("POST", base + "/context", ctx, token=core.token)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])

    def test_idle_local_vs_active_mac_push_auto_selects_mac(self):
        now_ms = int(time.time() * 1000)
        local_idle_ms = now_ms - 600_000
        local_ctx = make_ctx(
            "Windows",
            "win",
            local_idle_ms,
            updatedAt=_iso(now_ms),
            updatedAtMs=now_ms,
            fetchedAt=_iso(now_ms),
        )
        mock = MockZoteroServer(local_ctx).start()
        self.addCleanup(mock.stop)
        core = self.make_core(local_url=mock.url, bind="127.0.0.1:0", token="tok-auto-1")

        mac_activity_ms = now_ms - 15_000
        mac_push = make_ctx(
            "Mac",
            "mac",
            mac_activity_ms,
            title="Mac Active Paper",
        )
        self._push_via_http(core, mac_push)

        stored = core.read_contexts_file()["devices"]["Mac"]
        self.assertEqual(stored["lastActivityAtMs"], mac_activity_ms)
        self.assertAlmostEqual(stored["_receivedAtMs"] / 1000.0, now_ms / 1000.0, delta=5.0)

        st = core.status()
        mac_summary = next(d for d in st["devices"] if d["deviceName"] == "Mac")
        self.assertAlmostEqual(mac_summary["ageSeconds"], 15.0, delta=3.0)
        self.assertLess(mac_summary["lastSeenAgeSeconds"], 5.0)

        out = core.get_live_context(device="auto")
        self.assertTrue(out["ok"])
        self.assertEqual(out["source"]["deviceName"], "Mac")
        self.assertEqual(out["source"]["via"], "remote-push")
        self.assertEqual(out["title"], "Mac Active Paper")

    def test_active_local_vs_older_mac_push_auto_selects_windows(self):
        now_ms = int(time.time() * 1000)
        local_active_ms = now_ms - 1_000
        mock = MockZoteroServer(make_ctx("Windows", "win", local_active_ms)).start()
        self.addCleanup(mock.stop)
        core = self.make_core(local_url=mock.url, bind="127.0.0.1:0", token="tok-auto-2")

        self._push_via_http(core, make_ctx("Mac", "mac", now_ms - 15_000))
        out = core.get_live_context(device="auto")
        self.assertTrue(out["ok"])
        self.assertEqual(out["source"]["deviceName"], "Windows")
        self.assertEqual(out["source"]["via"], "local-http")

    def test_repeated_passive_reads_idle_local_do_not_beat_active_mac(self):
        now_ms = int(time.time() * 1000)
        local_idle_ms = now_ms - 600_000
        base_local = make_ctx("Windows", "win", local_idle_ms)
        mock = MockZoteroServer(base_local).start()
        self.addCleanup(mock.stop)
        core = self.make_core(local_url=mock.url, bind="127.0.0.1:0", token="tok-auto-3")

        self._push_via_http(core, make_ctx("Mac", "mac", now_ms - 15_000))
        for i in range(5):
            fetch_now = int(time.time() * 1000)
            mock.local_ctx = {
                **base_local,
                "updatedAtMs": fetch_now,
                "updatedAt": _iso(fetch_now),
                "fetchedAt": _iso(fetch_now),
            }
            out = core.get_live_context(device="auto")
            self.assertEqual(out["source"]["deviceName"], "Mac", f"Passive read #{i} must not beat Mac")
            time.sleep(0.02)

    def test_timestamp_priority_and_future_skew_clamp(self):
        now_ms = int(time.time() * 1000)
        ts = core_mod.context_timestamp_ms(
            {
                "lastActivityAtMs": now_ms - 1000,
                "updatedAtMs": now_ms,
                "fetchedAt": _iso(now_ms),
            }
        )
        self.assertEqual(ts, now_ms - 1000)

        ts_iso = core_mod.context_timestamp_ms(
            {
                "lastActivityAt": _iso(now_ms - 2000),
                "updatedAtMs": now_ms,
            }
        )
        self.assertEqual(ts_iso, now_ms - 2000)

        core = self.make_core()
        future_ms = now_ms + 3_600_000
        core.store_remote_context(make_ctx("MacFuture", "mac", future_ms))
        stored = core.read_contexts_file()["devices"]["MacFuture"]
        self.assertLessEqual(stored["lastActivityAtMs"], int(time.time() * 1000) + 5000)

    # 4. Multi-instance EADDRINUSE graceful fallback sharing remote-contexts.json
    def test_eaddrinuse_fallback_shares_state(self):
        port = free_port()
        bind = f"127.0.0.1:{port}"
        c1 = self.make_core(bind=bind, token=None)
        self.assertTrue(c1.start_receiver())
        self.addCleanup(c1.stop_receiver)

        c2 = self.make_core(bind=bind, token=None)
        self.assertFalse(c2.start_receiver(), "Second instance must NOT bind the same port")
        self.assertFalse(c2.receiver_bound)
        self.assertIn("EADDRINUSE", c2.receiver_bind_error or "")
        self.assertEqual(c1.token, c2.token)
        self.assertTrue(c2.token_path.exists())

        c1_port = c1.receiver_httpd.server_address[1]
        code, _ = http_request(
            "POST",
            f"http://127.0.0.1:{c1_port}/context",
            make_ctx("MacBook", "mac", 5000),
            token=c2.token,
        )
        self.assertEqual(code, 200)

        out2 = c2.get_live_context(device="auto")
        self.assertTrue(out2["ok"])
        self.assertEqual(out2["source"]["deviceName"], "MacBook")
        self.assertEqual(c2.status()["receiver"]["boundByThisInstance"], False)

    # 5. Sync-file fallback
    def test_sync_file_fallback(self):
        sync_path = Path(self.tmp.name) / "zotero-mac.json"
        sync_path.write_text(
            json.dumps(make_ctx("MacSync", "mac", 7777, title="From Sync File")), encoding="utf-8"
        )
        core = self.make_core(sync_files=[str(sync_path)])
        out = core.get_live_context(device="auto")
        self.assertTrue(out["ok"])
        self.assertEqual(out["source"]["deviceName"], "MacSync")
        self.assertEqual(out["title"], "From Sync File")
        self.assertEqual(out["source"]["via"], "sync-file")

        core.store_remote_context(make_ctx("WinPush", "win", 1111, title="Old Push"))
        out2 = core.get_live_context(device="auto")
        self.assertEqual(out2["source"]["deviceName"], "MacSync")

        p2 = Path(self.tmp.name) / "second.json"
        p2.write_text(json.dumps(make_ctx("Second", "linux", 9999)), encoding="utf-8")
        with patch.dict(os.environ, {"ZOTERO_BRIDGE_SYNC_FILES": f"{sync_path}, {p2}"}):
            core3 = self.make_core()
            self.assertEqual(len(core3.sync_files), 2)

    # 6. Relay pull fallback
    def test_relay_pull_fallback(self):
        relay_state = {"hits": 0, "sawAuth": None}
        relay_token = "relay-secret-token"

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                relay_state["hits"] += 1
                relay_state["sawAuth"] = self.headers.get("Authorization")
                if self.headers.get("Authorization") != f"Bearer {relay_token}":
                    body = b'{"ok": false, "error": "unauthorized"}'
                    self.send_response(401)
                else:
                    payload = {"devices": {"MacRelay": make_ctx("MacRelay", "mac", 8888, title="Via Relay")}}
                    body = json.dumps(payload).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        relay_base = f"http://127.0.0.1:{httpd.server_address[1]}"

        bad = self.make_core(relay_url=relay_base, relay_token="bad-token")
        out_bad = bad.get_live_context(device="auto")
        self.assertFalse(out_bad["ok"])

        core = self.make_core(relay_url=relay_base + "/context", relay_token=relay_token)
        out = core.get_live_context(device="auto")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["source"]["deviceName"], "MacRelay")
        self.assertEqual(out["title"], "Via Relay")
        self.assertEqual(out["source"]["via"], "relay")
        self.assertEqual(relay_state["sawAuth"], f"Bearer {relay_token}")
        self.assertGreaterEqual(relay_state["hits"], 2)

    # 7. Dual-device navigate_quote targeting (zero silent mis-targeting!)
    def test_navigate_quote_link_local_and_dual_device_safety(self):
        now_ms = int(time.time() * 1000)
        mock = MockZoteroServer(make_ctx("Windows", "win", now_ms - 60_000)).start()
        self.addCleanup(mock.stop)
        core = self.make_core(local_url=mock.url)

        # Local fast path -> exactly 1 HTTP call
        res = core.navigate_quote("attach01", 7, quote="robustness check", device="local")
        self.assertTrue(res["ok"])
        self.assertEqual(res["link"], "zotero://open-pdf/library/items/ATTACH01?page=7")
        self.assertTrue(res["quoteLink"].startswith("zotero://open-pdf/library/items/ATTACH01?page=7&quote=robustness"))
        self.assertTrue(res["navigatedLocal"])
        self.assertEqual(res["pageIndex"], 6)
        self.assertEqual(res["rectCount"], 2)
        self.assertEqual(len(mock.requests), 1, "Local fast path must make exactly 1 HTTP call")
        self.assertEqual(mock.navigations[0], {"attachmentKey": "ATTACH01", "page": 7, "quote": "robustness check"})

        # Local-only auto fast path -> also 1 HTTP call
        mock.requests.clear()
        res_auto_local = core.navigate_quote("attach01", 3, quote="", device="auto")
        self.assertTrue(res_auto_local["navigatedLocal"])
        self.assertEqual(len(mock.requests), 1)

        # Group library forwards groupID
        res_grp = core.navigate_quote("abcd1234", 2, group_id="98765", device="local")
        self.assertEqual(res_grp["link"], "zotero://open-pdf/groups/98765/items/ABCD1234?page=2")
        self.assertEqual(mock.navigations[-1]["groupID"], 98765)

        # Dual-device: Mac (remote) is active, Windows (local) is idle.
        # device="auto" MUST NOT silently navigate Windows!
        core.store_remote_context(make_ctx("Mac", "mac", now_ms - 5_000, title="Mac Active"))
        nav_count_before = len(mock.navigations)
        res_auto_remote = core.navigate_quote("ABCD1234", 4, quote="key result", device="auto")
        self.assertTrue(res_auto_remote["ok"])
        self.assertFalse(res_auto_remote["navigatedLocal"], "Must NOT silently navigate local Windows when Mac is active")
        self.assertEqual(res_auto_remote["targetDevice"], "Mac")
        self.assertIn("skipped local navigation", res_auto_remote.get("note", ""))
        self.assertEqual(len(mock.navigations), nav_count_before, "Zero local POSTs when remote is active")

        # Explicitly asking for device="Mac" also skips local Windows
        res_remote = core.navigate_quote("ABCD1234", 3, device="Mac")
        self.assertFalse(res_remote["navigatedLocal"])
        self.assertEqual(len(mock.navigations), nav_count_before)

        # Local host is Mac -> device="windows" must NOT hit local Mac!
        mac_mock = MockZoteroServer(make_ctx("Mac", "mac", now_ms)).start()
        self.addCleanup(mac_mock.stop)
        mac_core = self.make_core(local_url=mac_mock.url)
        res_win_from_mac = mac_core.navigate_quote("ABCD1234", 2, device="windows")
        self.assertTrue(res_win_from_mac["ok"])
        self.assertFalse(res_win_from_mac["navigatedLocal"])
        self.assertEqual(len(mac_mock.navigations), 0, "device=windows on Mac host must not hit local Mac")

        # Offline local bridge still returns clickable link + localError
        offline = self.make_core(local_url=dead_url())
        res_off = offline.navigate_quote("ABCD1234", 4, quote="q", device="local")
        self.assertTrue(res_off["ok"])
        self.assertFalse(res_off["navigatedLocal"])
        self.assertIn("localError", res_off)

    def test_navigate_quote_invalid_page(self):
        mock = MockZoteroServer().start()
        self.addCleanup(mock.stop)
        core = self.make_core(local_url=mock.url)
        for bad in (0, -1, -10, "abc", "7", 2.5, None, True):
            res = core.navigate_quote("ATTACH01", bad)  # type: ignore[arg-type]
            self.assertFalse(res["ok"], f"Expected ok=False for page={bad!r}")
            self.assertIn("page", res["error"])
        self.assertEqual(len(mock.requests), 0)

    def test_save_rich_note_success_validation_and_fallback(self):
        mock = MockZoteroServer().start()
        self.addCleanup(mock.stop)
        core = self.make_core(local_url=mock.url)

        # Empty note rejected before HTTP
        empty_res = core.save_rich_note("   ", parent_item_key="PARENT01")
        self.assertFalse(empty_res["ok"])
        self.assertEqual(len(mock.notes), 0)

        # Too many images rejected before HTTP
        too_many = core.save_rich_note("# Hi", images=["aGVsbG8="] * 21)
        self.assertFalse(too_many["ok"])
        self.assertEqual(len(mock.notes), 0)

        out = core.save_rich_note("# Summary", parent_item_key="PARENT01", images=["aGVsbG8="])
        self.assertTrue(out["ok"])
        self.assertEqual(out["noteKey"], "NOTE0001")
        self.assertEqual(out["savedOn"], "local")
        self.assertEqual(len(mock.notes), 1)

        offline = self.make_core(local_url=dead_url())
        out2 = offline.save_rich_note("test", parent_item_key="PARENT01")
        self.assertFalse(out2["ok"])
        self.assertIn("zotero-bridge.xpi", out2["error"])

    def test_status_tool_fields_and_short_circuit(self):
        core = self.make_core(
            bind="127.0.0.1:0",
            token="status-token-abcdefgh",
            sync_files=["/nonexistent/sync.json"],
            relay_url="https://relay.example.com",
        )
        core.store_remote_context(make_ctx("Mac", "mac", 12345))
        s = core.status()
        self.assertTrue(s["ok"])
        self.assertEqual(s["version"], __version__)
        self.assertFalse(s["localZotero"]["reachable"])
        err = s["localZotero"]["error"]
        self.assertTrue("ConnectionRefused" in err or "Timeout" in err, err)
        self.assertEqual(s["receiver"]["configuredBind"], "127.0.0.1:0")
        self.assertNotIn("status-token-abcdefgh", json.dumps(s["auth"]))
        self.assertTrue(s["relay"]["configured"])
        self.assertEqual(len(s["devices"]), 1)
        self.assertIn("lastActivityAt", s["devices"][0])
        self.assertIn("lastSeenAgeSeconds", s["devices"][0])

    def test_status_404_vs_connection_refused_and_single_probe(self):
        mock404 = MockZoteroServer(health_status=404).start()
        self.addCleanup(mock404.stop)
        c404 = self.make_core(local_url=mock404.url)
        s404 = c404.status()
        self.assertFalse(s404["localZotero"]["reachable"])
        self.assertIn("404", s404["localZotero"]["error"])
        self.assertIn("plugin not installed", s404["localZotero"]["error"])
        self.assertEqual(len(mock404.requests), 1)

        cdead = self.make_core(local_url=dead_url())
        with patch.object(
            cdead._local_opener,
            "open",
            side_effect=urllib.error.URLError(ConnectionRefusedError(10061, "Target machine actively refused it")),
        ):
            sref = cdead.status()
            self.assertIn("ConnectionRefused", sref["localZotero"]["error"])

        with patch.object(cdead, "_http_json", return_value=(0, None, "Timeout: timed out")):
            sto = cdead.status()
            self.assertIn("Timeout", sto["localZotero"]["error"])

    def test_local_only_zero_lock_fast_path_and_mtime_cache(self):
        core = self.make_core()
        with patch.object(core_mod, "interprocess_lock", side_effect=AssertionError("lock must not be acquired")):
            data = core.read_contexts_file()
        self.assertEqual(data, {"version": 1, "devices": {}})
        self.assertFalse(core.lock_path.exists())

        core.store_remote_context(make_ctx("Mac", "mac", 5000))
        core.read_contexts_file()
        with patch.object(core_mod, "interprocess_lock", side_effect=AssertionError("cache hit must not lock")):
            cached = core.read_contexts_file()
        self.assertIn("Mac", cached["devices"])

        time.sleep(0.02)
        core.store_remote_context(make_ctx("LinuxBox", "linux", 6000))
        fresh = core.read_contexts_file()
        self.assertIn("LinuxBox", fresh["devices"])

    @unittest.skipUnless(sys.platform == "win32", "Windows msvcrt locking semantics")
    def test_windows_lock_timeout_raises_and_does_not_unlock(self):
        lock_path = self.state_dir / "t.lock"
        fake_msvcrt = type("FakeMsvcrt", (), {"LK_NBLCK": 1, "LK_UNLCK": 2, "calls": []})()

        def fake_locking(fd, mode, nbytes):
            fake_msvcrt.calls.append(mode)
            if mode == 1:
                raise OSError("locked")

        fake_msvcrt.locking = fake_locking
        with (
            patch.object(core_mod, "msvcrt", fake_msvcrt, create=True),
            self.assertRaises(TimeoutError),
            interprocess_lock(lock_path, timeout=0.08),
        ):
            self.fail("Should not yield unlocked")
        self.assertNotIn(fake_msvcrt.LK_UNLCK, fake_msvcrt.calls)

    def test_atomic_write_json_retries_on_permission_error(self):
        target = self.state_dir / "out.json"
        real_replace = os.replace
        attempts = {"n": 0}

        def flaky_replace(src, dst):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise PermissionError(13, "Access is denied")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=flaky_replace), patch("time.sleep", return_value=None):
            atomic_write_json(target, {"ok": True, "n": 3})
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["n"], 3)

        attempts["n"] = 0

        def always_fail(src, dst):
            attempts["n"] += 1
            raise PermissionError(32, "Sharing violation")

        with (
            patch("os.replace", side_effect=always_fail),
            patch("time.sleep", return_value=None),
            self.assertRaises(PermissionError),
        ):
            atomic_write_json(target, {"ok": False})
        self.assertEqual(attempts["n"], 5)
        self.assertFalse(list(target.parent.glob(f".{target.name}.*.tmp")))

    def test_receiver_bind_off_and_local_default(self):
        for off_val in ("off", "none", "OFF"):
            with patch.dict(os.environ, {"ZOTERO_BRIDGE_BIND": off_val}, clear=False):
                c = self.make_core()
                self.assertFalse(c.bind_enabled)
                self.assertFalse(c.start_receiver())
                self.assertFalse(c.receiver_bound)
                self.assertIsNone(c.receiver_bind_error)

        c_local = self.make_core()
        self.assertFalse(c_local.bind_enabled)
        self.assertFalse(c_local.start_receiver())

        with patch.dict(os.environ, {"ZOTERO_BRIDGE_BIND": "127.0.0.1:0"}, clear=False):
            c_explicit = self.make_core()
            self.assertTrue(c_explicit.bind_enabled)
            self.assertTrue(c_explicit.start_receiver())
            self.addCleanup(c_explicit.stop_receiver)

    def test_token_persistence_and_posix_mode(self):
        c1 = self.make_core()
        c2 = self.make_core()
        self.assertEqual(c1.token, c2.token)
        self.assertGreaterEqual(len(c1.token), 32)
        if sys.platform != "win32":
            mode = os.stat(c1.token_path).st_mode & 0o777
            self.assertEqual(mode, 0o600)

    # Concurrent multi-thread stress test on ReceiverHTTPServer + atomic_write_json
    def test_concurrent_receiver_push_and_read_stress(self):
        core = self.make_core(bind="127.0.0.1:0", token="stress-tok-123456")
        self.assertTrue(core.start_receiver())
        self.addCleanup(core.stop_receiver)
        base = f"http://127.0.0.1:{core.receiver_httpd.server_address[1]}"
        errors: list[str] = []
        now_ms = int(time.time() * 1000)

        def worker(tid: int) -> None:
            for step in range(6):
                ctx = make_ctx(
                    device=f"StressDev-{tid % 10}",
                    updated_ms=now_ms + tid * 10 + step,
                    page=step + 1,
                )
                code, body = http_request("POST", base + "/context", ctx, token=core.token, timeout=5.0)
                if code != 200 or not body.get("ok"):
                    errors.append(f"t{tid}s{step}: HTTP {code} {body}")
                if step % 2 == 0:
                    data = core.read_contexts_file()
                    if not isinstance(data.get("devices"), dict):
                        errors.append(f"t{tid}s{step}: invalid devices dict")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
            self.assertFalse(t.is_alive(), "Stress thread hung")

        self.assertEqual(errors, [], f"Concurrent stress errors: {errors[:5]}")
        final_data = json.loads(core.contexts_path.read_text(encoding="utf-8"))
        self.assertLessEqual(len(final_data["devices"]), MAX_TRACKED_DEVICES)
        self.assertEqual(len(final_data["devices"]), 10)
        self.assertFalse(list(self.state_dir.glob("*.tmp")))

    def test_mcp_server_exposes_four_tools_and_executes_them(self):
        mock = MockZoteroServer().start()
        self.addCleanup(mock.stop)
        core = self.make_core(local_url=mock.url, bind="127.0.0.1:0")
        mcp = build_mcp_server(core)

        async def run_checks():
            tools = await mcp.list_tools()
            names = {t.name for t in tools}
            self.assertTrue(EXPECTED_TOOLS.issubset(names), f"Missing tools: {EXPECTED_TOOLS - names}")
            tmap = {t.name: t for t in tools}
            get_ctx_schema = getattr(tmap["zotero_get_live_context"], "inputSchema", None) or getattr(
                tmap["zotero_get_live_context"], "input_schema", {}
            )
            self.assertIn("max_page_chars", get_ctx_schema.get("properties", {}))

            res = await mcp.call_tool("zotero_get_live_context", {"device": "auto", "max_page_chars": 50})
            text_payload = self._extract_mcp_payload(res)
            self.assertTrue(text_payload.get("ok"), text_payload)
            self.assertLessEqual(len(text_payload.get("currentPageText", "")), 50)

            res2 = await mcp.call_tool(
                "zotero_navigate_quote",
                {"attachment_key": "ATTACH01", "page": 5, "quote": "test"},
            )
            self.assertTrue(self._extract_mcp_payload(res2).get("ok"))

            res3 = await mcp.call_tool("zotero_navigate_quote", {"attachment_key": "ATTACH01", "page": 0})
            self.assertFalse(self._extract_mcp_payload(res3).get("ok"))

            res4 = await mcp.call_tool("zotero_save_rich_note", {"html_or_markdown": "# Hi"})
            self.assertTrue(self._extract_mcp_payload(res4).get("ok"))

        asyncio.run(run_checks())

    @staticmethod
    def _extract_mcp_payload(res) -> dict:
        structured = getattr(res, "structuredContent", None) or getattr(res, "structured_content", None)
        if isinstance(structured, dict):
            return structured
        content = getattr(res, "content", res)
        if isinstance(content, list):
            for block in content:
                text = getattr(block, "text", None)
                if text:
                    return json.loads(text)
        if isinstance(content, str):
            return json.loads(content)
        raise AssertionError(f"Unexpected MCP tool result shape: {type(res)} {res!r}")


class CliAndStdioTests(unittest.TestCase):
    def _subproc_env(self, state_dir: str) -> dict[str, str]:
        src_path = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(os.environ)
        env["PYTHONPATH"] = src_path + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["ZOTERO_BRIDGE_STATE_DIR"] = state_dir
        env.pop("ZOTERO_BRIDGE_TOKEN", None)
        env.pop("ZOTERO_BRIDGE_BIND", None)
        env["ZOTERO_BRIDGE_LOCAL_URL"] = dead_url()
        return env

    def test_cli_version_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, "-m", "zotero_bridge_mcp", "--version"],
                env=self._subproc_env(tmp),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(__version__, proc.stdout)

    def test_receiver_only_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            port = free_port()
            proc = subprocess.Popen(
                [sys.executable, "-m", "zotero_bridge_mcp", "--receiver-only", "--bind", f"127.0.0.1:{port}"],
                env=self._subproc_env(tmp),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                base = f"http://127.0.0.1:{port}"
                token_path = Path(tmp) / "token"
                deadline = time.time() + 10
                code = 0
                token = ""
                while time.time() < deadline:
                    if token_path.exists() and token_path.read_text().strip():
                        token = token_path.read_text().strip()
                        try:
                            code, _ = http_request("GET", base + "/health", token=token, timeout=1)
                            if code == 200:
                                break
                        except (OSError, urllib.error.URLError):
                            pass
                    time.sleep(0.1)
                self.assertEqual(code, 200, "Receiver-only subprocess never became healthy")

                code, _ = http_request(
                    "POST", base + "/context", make_ctx("RemoteBox", "mac", 123456), token=token
                )
                self.assertEqual(code, 200)

                reader = BridgeCore(state_dir=tmp, local_url=dead_url())
                out = reader.get_live_context(device="auto")
                self.assertEqual(out["source"]["deviceName"], "RemoteBox")
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                finally:
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

    def test_stdio_jsonrpc_handshake_and_tool_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.Popen(
                [sys.executable, "-m", "zotero_bridge_mcp"],
                env=self._subproc_env(tmp),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:

                def send_msg(obj: dict) -> None:
                    line = (json.dumps(obj) + "\n").encode("utf-8")
                    proc.stdin.write(line)
                    proc.stdin.flush()

                def read_msg(timeout_s: float = 10.0) -> dict:
                    result: list[str] = []

                    def _reader() -> None:
                        line = proc.stdout.readline()
                        result.append(line.decode("utf-8", errors="replace"))

                    t = threading.Thread(target=_reader, daemon=True)
                    t.start()
                    t.join(timeout=timeout_s)
                    self.assertFalse(t.is_alive(), "Timed out waiting for stdio JSON-RPC response")
                    self.assertTrue(result and result[0].strip(), "Empty response from MCP server")
                    return json.loads(result[0])

                # 1. initialize
                send_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                            "clientInfo": {"name": "audit-test", "version": "1.0"},
                        },
                    }
                )
                init_resp = read_msg()
                self.assertEqual(init_resp.get("id"), 1)
                self.assertIn("result", init_resp)

                # 2. notifications/initialized
                send_msg({"jsonrpc": "2.0", "method": "notifications/initialized"})

                # 3. tools/list
                send_msg({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                list_resp = read_msg()
                tool_names = {t["name"] for t in list_resp["result"]["tools"]}
                self.assertEqual(tool_names, EXPECTED_TOOLS)

                # 4. tools/call zotero_bridge_status
                send_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "zotero_bridge_status", "arguments": {}},
                    }
                )
                call_resp = read_msg()
                self.assertEqual(call_resp.get("id"), 3)
                content = call_resp["result"]["content"]
                status_payload = json.loads(content[0]["text"])
                self.assertTrue(status_payload["ok"])
                self.assertEqual(status_payload["version"], __version__)
            finally:
                proc.stdin.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                finally:
                    proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
