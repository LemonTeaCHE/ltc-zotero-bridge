"""Core state, multi-device context aggregation, HTTP receiver, and Zotero bridge client.

Only Python standard library is used here so the module is fast, testable, and portable
on both Windows and macOS.
"""

from __future__ import annotations

import errno
import hmac
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

if sys.platform == "win32":
    import msvcrt  # type: ignore
else:
    import fcntl  # type: ignore

DEFAULT_LOCAL_URL = "http://127.0.0.1:23119"
DEFAULT_BIND = "0.0.0.0:23125"
CONTEXTS_FILENAME = "remote-contexts.json"
TOKEN_FILENAME = "token"
LOCK_FILENAME = "remote-contexts.lock"
MAX_BODY_BYTES = 10 * 1024 * 1024

_ORIGIN_PRIORITY = {"local": 4, "push": 3, "relay": 2, "sync-file": 1}
_PLATFORM_ALIASES = {
    "mac": {"mac", "macos", "osx"},
    "win": {"win", "windows"},
    "linux": {"linux"},
}


def _coerce_timestamp_ms(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)) and val > 0:
        return int(val if val > 1e11 else val * 1000)
    if isinstance(val, str) and val.strip():
        s = val.strip()
        try:
            num = float(s)
            if num > 0:
                return int(num if num > 1e11 else num * 1000)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def _extract_timestamp_ms(ctx: dict[str, Any]) -> int:
    """Extract real user-activity epoch ms for arbitration.

    Prioritizes lastActivityAtMs / lastActivityAt, then falls back to updatedAtMs / updatedAt.
    Never uses fetchedAt (passive fetch time) or time.time() when a real timestamp exists.
    Future timestamps are clamped to now + 5000ms to tolerate slight clock skew.
    """
    if not isinstance(ctx, dict):
        return 0
    for key in (
        "lastActivityAtMs",
        "lastActivityAt",
        "updatedAtMs",
        "updatedAtEpochMs",
        "timestampMs",
        "updatedAt",
        "timestamp",
        "createdAt",
    ):
        ms = _coerce_timestamp_ms(ctx.get(key))
        if ms and ms > 0:
            now_ms = int(time.time() * 1000)
            return min(ms, now_ms + 5000)
    recv = ctx.get("_receivedAtMs")
    if isinstance(recv, (int, float)) and not isinstance(recv, bool) and recv > 0:
        return int(recv)
    return 0


def context_timestamp_ms(ctx: dict[str, Any]) -> int:
    """Extract real user-activity epoch milliseconds from a context payload."""
    return _extract_timestamp_ms(ctx)


@contextmanager
def interprocess_lock(lock_path: Path, timeout: float = 3.0) -> Iterator[None]:
    """Cross-process file lock (POSIX flock / Windows msvcrt.locking)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock_path, "a+b")
    locked = False
    deadline = time.monotonic() + timeout
    try:
        if sys.platform == "win32":
            while time.monotonic() < deadline:
                try:
                    os.lseek(f.fileno(), 0, os.SEEK_SET)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    time.sleep(0.02)
            if not locked:
                raise TimeoutError(f"Timed out acquiring lock on {lock_path}")
        else:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            locked = True
        yield
    finally:
        try:
            if sys.platform == "win32" and locked:
                os.lseek(f.fileno(), 0, os.SEEK_SET)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            elif locked and sys.platform != "win32":
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        f.close()


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(min(0.05, 0.015 * (1.5 ** attempt)))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def parse_bind_address(bind: str) -> tuple[str, int]:
    s = (bind or DEFAULT_BIND).strip()
    if s.startswith("["):
        host, _, rest = s[1:].partition("]")
        port = int(rest[1:]) if rest.startswith(":") else 23125
        return host, port
    if ":" in s:
        host, _, port_s = s.rpartition(":")
        return host, int(port_s)
    return s, 23125


def clean_context(ctx: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in ctx.items() if not str(k).startswith("_")}


def extract_context_entries(payload: Any, fallback_name: str = "") -> list[tuple[str, dict[str, Any]]]:
    """Accept a single context dict, a list, or {devices: {...}} / {contexts: [...]} wrappers."""
    entries: list[tuple[str, dict[str, Any]]] = []
    if isinstance(payload, list):
        for item in payload:
            entries.extend(extract_context_entries(item, fallback_name))
        return entries
    if not isinstance(payload, dict):
        return entries

    is_single = any(
        k in payload
        for k in ("deviceName", "platform", "attachmentKey", "pdf", "selectionText", "activeTabType")
    )
    if is_single:
        name = str(payload.get("deviceName") or fallback_name or "unknown")
        entries.append((name, payload))
        return entries

    devices = payload.get("devices")
    if isinstance(devices, dict):
        for k, v in devices.items():
            if isinstance(v, dict):
                name = str(v.get("deviceName") or k or "unknown")
                merged = dict(v)
                merged.setdefault("deviceName", name)
                entries.append((name, merged))
        return entries

    contexts = payload.get("contexts")
    if isinstance(contexts, list):
        for item in contexts:
            entries.extend(extract_context_entries(item, fallback_name))
    return entries


class ReceiverHTTPServer(ThreadingHTTPServer):
    # allow_reuse_address=False is crucial on Windows: SO_REUSEADDR would otherwise let
    # a second process bind the same port instead of raising WSAEADDRINUSE (10048).
    allow_reuse_address = False
    daemon_threads = True


class BridgeCore:
    def __init__(
        self,
        state_dir: str | os.PathLike[str] | None = None,
        bind: str | None = None,
        local_url: str | None = None,
        token: str | None = None,
        relay_url: str | None = None,
        relay_token: str | None = None,
        sync_files: list[str] | None = None,
    ) -> None:
        self.state_dir = Path(
            state_dir or os.environ.get("ZOTERO_BRIDGE_STATE_DIR") or "~/.zotero-bridge"
        ).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if bind is not None:
            raw_bind = str(bind)
            bind_configured = True
        elif os.environ.get("ZOTERO_BRIDGE_BIND") is not None:
            raw_bind = str(os.environ.get("ZOTERO_BRIDGE_BIND") or "")
            bind_configured = True
        else:
            raw_bind = DEFAULT_BIND
            bind_configured = False
        self.bind = raw_bind.strip() or DEFAULT_BIND
        self.bind_enabled = (
            bind_configured
            and raw_bind.strip().lower() not in ("", "off", "none", "false", "0")
        )
        self.local_url = (local_url or os.environ.get("ZOTERO_BRIDGE_LOCAL_URL") or DEFAULT_LOCAL_URL).rstrip("/")
        self.relay_url = relay_url if relay_url is not None else (os.environ.get("ZOTERO_BRIDGE_RELAY_URL") or "").strip()
        self.relay_token = relay_token if relay_token is not None else (os.environ.get("ZOTERO_BRIDGE_RELAY_TOKEN") or "").strip()
        if sync_files is not None:
            self.sync_files = list(sync_files)
        else:
            raw_sync = os.environ.get("ZOTERO_BRIDGE_SYNC_FILES") or ""
            self.sync_files = [p.strip() for p in raw_sync.split(",") if p.strip()]

        self.token_path = self.state_dir / TOKEN_FILENAME
        self.contexts_path = self.state_dir / CONTEXTS_FILENAME
        self.lock_path = self.state_dir / LOCK_FILENAME
        self.token = self._resolve_token(token)

        self._local_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._relay_error: str | None = None
        self._last_relay_ok_at: float | None = None
        self._last_local_error: str | None = None
        self._contexts_cache: tuple[int, int, dict[str, Any]] | None = None

        self.receiver_httpd: ReceiverHTTPServer | None = None
        self.receiver_thread: threading.Thread | None = None
        self.receiver_bound = False
        self.receiver_address: str | None = None
        self.receiver_bind_error: str | None = None

    # ---- Token & shared persistence ----

    def _resolve_token(self, explicit: str | None) -> str:
        env_tok = (explicit if explicit is not None else os.environ.get("ZOTERO_BRIDGE_TOKEN", "")).strip()
        if env_tok:
            return env_tok
        if self.token_path.is_file():
            existing = self.token_path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        new_tok = secrets.token_urlsafe(32)
        try:
            with open(self.token_path, "x", encoding="utf-8") as f:
                f.write(new_tok + "\n")
            try:
                os.chmod(self.token_path, 0o600)
            except OSError:
                pass
            return new_tok
        except FileExistsError:
            for _ in range(25):
                val = self.token_path.read_text(encoding="utf-8").strip()
                if val:
                    return val
                time.sleep(0.02)
            with interprocess_lock(self.lock_path):
                val = self.token_path.read_text(encoding="utf-8").strip() if self.token_path.exists() else ""
                if not val:
                    val = new_tok
                    self.token_path.write_text(val + "\n", encoding="utf-8")
                return val

    def token_preview(self) -> str:
        t = self.token
        if len(t) <= 8:
            return "***"
        return f"{t[:4]}...{t[-4:]} (len={len(t)})"

    def _read_contexts_file_unlocked(self) -> dict[str, Any]:
        if not self.contexts_path.exists():
            return {"version": 1, "devices": {}}
        try:
            data = json.loads(self.contexts_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("devices"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"version": 1, "devices": {}}

    def read_contexts_file(self) -> dict[str, Any]:
        if not self.contexts_path.exists():
            self._contexts_cache = None
            return {"version": 1, "devices": {}}
        try:
            st = self.contexts_path.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return {"version": 1, "devices": {}}
        cached = self._contexts_cache
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]
        try:
            with interprocess_lock(self.lock_path):
                data = self._read_contexts_file_unlocked()
                try:
                    st2 = self.contexts_path.stat()
                    self._contexts_cache = (st2.st_mtime_ns, st2.st_size, data)
                except OSError:
                    self._contexts_cache = (mtime_ns, size, data)
                return data
        except (OSError, TimeoutError):
            return self._read_contexts_file_unlocked()

    def store_remote_context(self, ctx: dict[str, Any], origin: str = "push") -> tuple[str, bool]:
        now_ms = int(time.time() * 1000)
        entries = extract_context_entries(ctx)
        stored_name = ""
        stored_any = False
        with interprocess_lock(self.lock_path):
            data = self._read_contexts_file_unlocked()
            devices = data["devices"]
            for name, body in entries or [(str(ctx.get("deviceName") or "unknown"), ctx)]:
                cname = str(body.get("deviceName") or name or "unknown")
                incoming = dict(body)
                incoming["deviceName"] = cname
                incoming_ts = context_timestamp_ms(incoming)
                existing = devices.get(cname)
                existing_ts = context_timestamp_ms(existing) if isinstance(existing, dict) else -1
                # Avoid clobbering a newer context with an older delayed push
                if existing is None or incoming_ts >= existing_ts:
                    stored = dict(incoming)
                    # Preserve pushed activity timestamps (clamping future clock skew) and
                    # record arrival time separately from real activity time.
                    max_activity_ms = now_ms + 5000
                    for ts_key in ("lastActivityAtMs", "updatedAtMs", "updatedAtEpochMs"):
                        v = stored.get(ts_key)
                        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > max_activity_ms:
                            stored[ts_key] = max_activity_ms
                    stored["_receivedAtMs"] = now_ms
                    stored["_origin"] = origin
                    devices[cname] = stored
                    stored_any = True
                    stored_name = cname
                else:
                    stored_name = cname
            if stored_any:
                data["updatedAtMs"] = now_ms
                atomic_write_json(self.contexts_path, data)
                self._contexts_cache = None
        return stored_name, stored_any

    # ---- HTTP client helpers ----

    def _http_json(
        self,
        method: str,
        url: str,
        body: Any = None,
        timeout: float = 2.0,
        bearer: str | None = None,
        use_local_opener: bool = True,
    ) -> tuple[int, dict[str, Any] | None, str | None]:
        headers = {"Accept": "application/json"}
        data_bytes = None
        if body is not None:
            data_bytes = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        opener = self._local_opener if use_local_opener else urllib.request.build_opener()
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                code = resp.getcode() or 200
                try:
                    parsed = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    return code, None, f"Non-JSON response (HTTP {code})"
                return code, parsed if isinstance(parsed, dict) else {"data": parsed}, None
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                raw = e.read()
                try:
                    j = json.loads(raw.decode("utf-8"))
                    detail = str(j.get("error") or j) if isinstance(j, dict) else str(j)
                except ValueError:
                    detail = raw.decode("utf-8", errors="replace").strip()[:300]
            except Exception:
                pass
            return e.code, None, f"HTTP {e.code}: {detail}" if detail else f"HTTP {e.code}"
        except urllib.error.URLError as e:
            reason = e.reason
            reason_str = str(reason)
            if (
                isinstance(reason, (TimeoutError, socket.timeout))
                or "timed out" in reason_str.lower()
                or "timeout" in reason_str.lower()
            ):
                return 0, None, f"Timeout: {reason_str}"
            if (
                isinstance(reason, ConnectionRefusedError)
                or getattr(reason, "winerror", None) == 10061
                or getattr(reason, "errno", None) in (61, 111, 10061)
                or "10061" in reason_str
                or "actively refused" in reason_str.lower()
                or "connection refused" in reason_str.lower()
            ):
                return 0, None, "ConnectionRefused: Zotero not running or bridge unreachable"
            return 0, None, f"{type(reason).__name__}: {reason_str}"
        except (TimeoutError, socket.timeout) as e:
            return 0, None, f"Timeout: {e}"
        except ConnectionRefusedError:
            return 0, None, "ConnectionRefused: Zotero not running or bridge unreachable"
        except Exception as e:
            return 0, None, f"{type(e).__name__}: {e}"

    # ---- Receiver lifecycle ----

    def start_receiver(self) -> bool:
        """Bind and start the background HTTP receiver when configured, or share state on EADDRINUSE."""
        if self.receiver_bound and self.receiver_httpd is not None:
            return True
        if not self.bind_enabled:
            self.receiver_bound = False
            self.receiver_bind_error = None
            return False
        host, port = parse_bind_address(self.bind)
        core = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "ZoteroBridgeReceiver/0.1"

            def setup(self) -> None:
                super().setup()
                try:
                    self.request.settimeout(10.0)
                except OSError:
                    pass

            def log_message(self, fmt: str, *args: Any) -> None:
                # Never write to stdout (reserved for MCP stdio).
                return

            def _send(self, code: int, obj: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _authed(self) -> bool:
                auth = self.headers.get("Authorization", "")
                expected = f"Bearer {core.token}"
                if not hmac.compare_digest(auth, expected):
                    self._send(
                        401,
                        {"ok": False, "error": "Unauthorized: missing or invalid Bearer token"},
                        {"WWW-Authenticate": "Bearer"},
                    )
                    return False
                return True

            def do_GET(self) -> None:
                path = urllib.parse.urlsplit(self.path).path
                if path == "/health":
                    if not self._authed():
                        return
                    data = core.read_contexts_file()
                    self._send(
                        200,
                        {
                            "ok": True,
                            "service": "zotero-bridge-receiver",
                            "devices": sorted(data.get("devices", {}).keys()),
                        },
                    )
                    return
                if path == "/context":
                    if not self._authed():
                        return
                    self._send(200, core.read_contexts_file())
                    return
                self._send(404, {"ok": False, "error": "Not found"})

            def do_POST(self) -> None:
                path = urllib.parse.urlsplit(self.path).path
                if path != "/context":
                    self._send(404, {"ok": False, "error": "Not found"})
                    return
                if not self._authed():
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_BODY_BYTES:
                    self._send(413, {"ok": False, "error": "Invalid or oversized Content-Length"})
                    return
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._send(400, {"ok": False, "error": "Invalid JSON body"})
                    return
                if not isinstance(payload, dict) and not isinstance(payload, list):
                    self._send(400, {"ok": False, "error": "Expected JSON object or array"})
                    return
                try:
                    if isinstance(payload, list):
                        names = [core.store_remote_context(p) for p in payload if isinstance(p, dict)]
                        self._send(200, {"ok": True, "stored": len(names), "devices": [n[0] for n in names]})
                    else:
                        name, changed = core.store_remote_context(payload, origin="push")
                        self._send(200, {"ok": True, "deviceName": name, "stored": changed})
                except Exception as e:
                    self._send(500, {"ok": False, "error": str(e)})

        try:
            httpd = ReceiverHTTPServer((host, port), Handler)
        except OSError as e:
            is_addr_in_use = (
                getattr(e, "errno", None) == errno.EADDRINUSE
                or getattr(e, "winerror", None) == 10048
                or getattr(e, "errno", None) in (48, 98, 10048)
            )
            self.receiver_bound = False
            self.receiver_bind_error = f"{'EADDRINUSE' if is_addr_in_use else 'bind failed'}: {e}"
            return False

        self.receiver_httpd = httpd
        actual_host, actual_port = httpd.server_address[0], httpd.server_address[1]
        display_host = host if host not in ("0.0.0.0", "") else "0.0.0.0"
        self.receiver_address = f"{display_host}:{actual_port}"
        self.receiver_bound = True
        self.receiver_bind_error = None
        self.receiver_thread = threading.Thread(
            target=httpd.serve_forever,
            name="zotero-bridge-receiver",
            daemon=True,
        )
        self.receiver_thread.start()
        return True

    def stop_receiver(self) -> None:
        if self.receiver_httpd is not None:
            try:
                self.receiver_httpd.shutdown()
            except Exception:
                pass
            try:
                self.receiver_httpd.server_close()
            except Exception:
                pass
            self.receiver_httpd = None
        self.receiver_bound = False

    # ---- Context sources & arbitration ----

    _extract_timestamp_ms = staticmethod(_extract_timestamp_ms)

    @staticmethod
    def _clamp_page_chars(value: Any) -> int:
        if isinstance(value, bool):
            return 4000
        try:
            n = int(value)
        except (TypeError, ValueError):
            return 4000
        return max(0, min(16000, n))

    @staticmethod
    def _format_local_error(code: int, err: str | None) -> str:
        if code == 404:
            return f"404 plugin not installed ({err or 'HTTP 404'})"
        if err:
            return err
        return f"HTTP {code}" if code else "ConnectionRefused / Zotero not running"

    def _fetch_local_context(
        self, include_page_text: bool = True, max_page_chars: int = 4000
    ) -> dict[str, Any] | None:
        qs = urllib.parse.urlencode(
            {
                "includePageText": "true" if include_page_text else "false",
                "maxChars": self._clamp_page_chars(max_page_chars),
            }
        )
        url = f"{self.local_url}/zotero-bridge/context?{qs}"
        code, data, err = self._http_json("GET", url, timeout=1.5)
        if code == 200 and data and isinstance(data.get("context"), dict) and "deviceName" not in data:
            data = data["context"]
        if code == 200 and data:
            self._last_local_error = None
            return data
        self._last_local_error = self._format_local_error(code, err)
        return None

    def _fetch_local_health(self) -> dict[str, Any] | None:
        code, data, err = self._http_json("GET", f"{self.local_url}/zotero-bridge/health", timeout=1.5)
        if code == 200 and data:
            self._last_local_error = None
            return data
        self._last_local_error = self._format_local_error(code, err)
        return None

    def _relay_endpoint(self) -> str:
        u = self.relay_url.rstrip("/")
        if u.endswith("/context"):
            return u
        return u + "/context"

    def _pull_relay_into_store(self) -> int:
        if not self.relay_url:
            return 0
        code, data, err = self._http_json(
            "GET",
            self._relay_endpoint(),
            timeout=2.5,
            bearer=(self.relay_token or self.token),
            use_local_opener=False,
        )
        if code != 200 or data is None:
            self._relay_error = err or f"Relay returned HTTP {code}"
            return 0
        self._relay_error = None
        self._last_relay_ok_at = time.time()
        entries = extract_context_entries(data)
        count = 0
        for name, body in entries:
            merged = dict(body)
            merged.setdefault("deviceName", name)
            self.store_remote_context(merged, origin="relay")
            count += 1
        return count

    def _collect_candidates(
        self,
        include_page_text: bool = True,
        pull_relay: bool = True,
        probe_local: bool = True,
        max_page_chars: int = 4000,
    ) -> dict[str, dict[str, Any]]:
        candidates: dict[str, dict[str, Any]] = {}

        def add(ctx: dict[str, Any], origin: str, received_ms: int | None = None) -> None:
            if not isinstance(ctx, dict):
                return
            name = str(ctx.get("deviceName") or ctx.get("device") or "unknown")
            key = name.lower()
            ts = context_timestamp_ms(ctx)
            prio = _ORIGIN_PRIORITY.get(origin, 0)
            cur = candidates.get(key)
            if cur is not None:
                cur_ts = cur.get("_ts", 0)
                cur_prio = _ORIGIN_PRIORITY.get(cur.get("_origin", ""), 0)
                if ts < cur_ts or (ts == cur_ts and prio <= cur_prio):
                    return
            clean = clean_context(ctx)
            clean["deviceName"] = name
            candidates[key] = {
                "ctx": clean,
                "origin": origin,
                "_ts": ts,
                "_received_ms": received_ms or ts,
            }

        file_data = self.read_contexts_file()
        for name, body in file_data.get("devices", {}).items():
            if isinstance(body, dict):
                origin = str(body.get("_origin") or "push")
                if origin not in _ORIGIN_PRIORITY:
                    origin = "push"
                add(body, origin, body.get("_receivedAtMs"))

        for path in self.sync_files:
            try:
                if os.path.exists(path):
                    raw = json.loads(Path(path).read_text(encoding="utf-8"))
                    for name, body in extract_context_entries(raw, Path(path).stem):
                        merged = dict(body)
                        merged.setdefault("deviceName", name)
                        add(merged, "sync-file", None)
            except Exception:
                # Non-blocking best-effort fallback
                continue

        if pull_relay and self.relay_url:
            self._pull_relay_into_store()
            # Reload file to pick up relay contexts written just now
            file_data = self.read_contexts_file()
            for name, body in file_data.get("devices", {}).items():
                if isinstance(body, dict):
                    origin = str(body.get("_origin") or "push")
                    if origin not in _ORIGIN_PRIORITY:
                        origin = "push"
                    add(body, origin, body.get("_receivedAtMs"))

        if probe_local:
            local = self._fetch_local_context(
                include_page_text=include_page_text, max_page_chars=max_page_chars
            )
            if local is not None:
                if "deviceName" not in local:
                    local["deviceName"] = local.get("platform") or "local"
                add(local, "local", int(time.time() * 1000))

        return candidates

    @staticmethod
    def _device_matches(cand: dict[str, Any], wanted: str) -> bool:
        w = wanted.strip().lower()
        name = str(cand["ctx"].get("deviceName") or "").lower()
        if w == "local":
            return cand.get("origin") == "local"
        if name == w:
            return True
        plat = str(cand["ctx"].get("platform") or "").lower()
        for canon, aliases in _PLATFORM_ALIASES.items():
            if w in aliases and (plat == canon or plat in aliases or name in aliases):
                return True
        return False

    def _device_summary(self, key: str, cand: dict[str, Any]) -> dict[str, Any]:
        ctx = cand["ctx"]
        now_ms = int(time.time() * 1000)
        ts = cand.get("_ts", 0)
        pdf = ctx.get("pdf") or {}
        title = ctx.get("title") or pdf.get("title") or ""
        sel = ctx.get("selectionText") or ""
        recv_ms = cand.get("_received_ms") or ts
        return {
            "deviceName": ctx.get("deviceName") or key,
            "platform": ctx.get("platform"),
            "origin": cand["origin"],
            "updatedAt": ctx.get("updatedAt"),
            "updatedAtMs": ts,
            "ageSeconds": round(max(0, now_ms - ts) / 1000.0, 1) if ts else None,
            "lastSeenAgeSeconds": round(max(0, now_ms - recv_ms) / 1000.0, 1) if recv_ms else None,
            "activeTitle": title or None,
            "pageLabel": ctx.get("pageLabel") or pdf.get("pageLabel"),
            "selectionPreview": (sel[:120] + "…") if len(sel) > 120 else (sel or None),
        }

    def get_live_context(
        self,
        device: str = "auto",
        include_page_text: bool = True,
        max_page_chars: int = 4000,
    ) -> dict[str, Any]:
        max_chars = self._clamp_page_chars(max_page_chars)
        candidates = self._collect_candidates(
            include_page_text=include_page_text, max_page_chars=max_chars
        )
        summaries = [
            self._device_summary(k, c)
            for k, c in sorted(candidates.items(), key=lambda kv: kv[1].get("_ts", 0), reverse=True)
        ]

        chosen_key = None
        dev = (device or "auto").strip().lower()
        if dev and dev != "auto":
            for k, c in candidates.items():
                if self._device_matches(c, dev):
                    if chosen_key is None or c.get("_ts", 0) > candidates[chosen_key].get("_ts", 0):
                        chosen_key = k
            if chosen_key is None:
                return {
                    "ok": False,
                    "error": f"Device '{device}' was not found among known Zotero devices. Check device=auto or see devices list.",
                    "requestedDevice": device,
                    "devices": summaries,
                }
        else:
            for k, c in candidates.items():
                if chosen_key is None or (c.get("_ts", 0), _ORIGIN_PRIORITY.get(c["origin"], 0)) > (
                    candidates[chosen_key].get("_ts", 0),
                    _ORIGIN_PRIORITY.get(candidates[chosen_key]["origin"], 0),
                ):
                    chosen_key = k

        if chosen_key is None:
            return {
                "ok": False,
                "error": (
                    "No Zotero contexts available. Ensure local Zotero 7+ has dist/zotero-bridge.xpi installed "
                    "or configure a remote push URL / relay / ZOTERO_BRIDGE_SYNC_FILES."
                ),
                "devices": [],
            }

        cand = candidates[chosen_key]
        clean = dict(cand["ctx"])
        pdf = clean.get("pdf")
        if isinstance(pdf, dict):
            for k, v in pdf.items():
                if k not in clean or clean[k] is None:
                    clean[k] = v
        for redundant in (
            "context", "pdf", "updatedAtEpochMs", "updatedAtMs", "updatedAt",
            "deviceName", "platform", "selectionPage", "selectionUpdatedAt",
            "selectedDevice",
        ):
            clean.pop(redundant, None)

        if include_page_text:
            cpt = clean.get("currentPageText")
            if isinstance(cpt, str) and cpt:
                clean["currentPageText"] = cpt[:max_chars]
            else:
                clean.pop("currentPageText", None)
        else:
            clean.pop("currentPageText", None)

        optional_drop_if_empty = (
            "selectionText", "selectedAnnotations", "selectedItems", "selectedCollection",
            "selectionPageIndex", "selectionPageLabel", "selectionAgeSeconds", "readerType",
            "libraryID", "groupID", "itemKey", "attachmentKey", "title", "pageLabel",
        )
        for k in optional_drop_if_empty:
            if k in clean and (clean[k] is None or clean[k] == "" or clean[k] == [] or clean[k] == {}):
                clean.pop(k, None)

        page_index = clean.get("pageIndex")
        if clean.get("pageNumber") is None:
            if isinstance(page_index, int):
                clean["pageNumber"] = page_index + 1
            else:
                clean.pop("pageNumber", None)

        origin = cand["origin"]
        via_map = {"local": "local-http", "push": "remote-push", "relay": "relay", "sync-file": "sync-file"}
        source_info = {
            "deviceName": cand["ctx"].get("deviceName"),
            "platform": cand["ctx"].get("platform"),
            "via": via_map.get(origin, origin),
            "updatedAt": cand["ctx"].get("updatedAt"),
        }
        result = dict(clean)
        result["ok"] = True
        result["source"] = source_info
        if len(summaries) > 1:
            result["devices"] = summaries
        return result

    # ---- MCP tool operations ----

    def navigate_quote(
        self,
        attachment_key: str,
        page: int,
        quote: str = "",
        device: str = "auto",
        group_id: str | int | None = None,
    ) -> dict[str, Any]:
        attachment_key = str(attachment_key or "").strip().upper()
        if not attachment_key:
            return {"ok": False, "error": "attachment_key must not be empty"}
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            return {"ok": False, "error": f"page must be an integer >= 1 (got {page!r})"}
        page_num = page
        quote = str(quote or "")
        gid = str(group_id).strip() if group_id is not None else ""
        lib_part = f"groups/{gid}" if gid.isdigit() else "library"
        base_link = f"zotero://open-pdf/{lib_part}/items/{attachment_key}?page={page_num}"
        quote_link = f"{base_link}&quote={urllib.parse.quote(quote, safe='')}" if quote else base_link

        target_arg = (device or "auto").strip()
        t_arg_low = target_arg.lower()
        is_local_only = (
            not self.contexts_path.exists()
            and not self.sync_files
            and not self.relay_url
        )
        fast_local = (t_arg_low == "auto" and is_local_only) or t_arg_low in ("local", "windows")

        def do_local_post(target_label: str) -> dict[str, Any]:
            code, resp, err = self._http_json(
                "POST",
                f"{self.local_url}/zotero-bridge/navigate",
                body={"attachmentKey": attachment_key, "page": page_num, "quote": quote},
                timeout=15.0,
            )
            page_index = page_num - 1
            highlighted = False
            rect_count = 0
            if code in (200, 201) and resp is not None:
                if isinstance(resp.get("pageIndex"), int):
                    page_index = resp["pageIndex"]
                highlighted = bool(resp.get("highlighted", False))
                if isinstance(resp.get("rectCount"), int):
                    rect_count = resp["rectCount"]
                elif isinstance(resp.get("rects"), list):
                    rect_count = len(resp["rects"])
                out = {
                    "ok": True,
                    "attachmentKey": attachment_key,
                    "page": page_num,
                    "pageIndex": page_index,
                    "highlighted": highlighted,
                    "rectCount": rect_count,
                    "navigatedLocal": True,
                    "targetDevice": target_label,
                    "link": base_link,
                    "quoteLink": quote_link,
                }
                if quote and not highlighted:
                    out["note"] = "Local Zotero opened the page, but could not find an exact rect match for quote."
                return out
            return {
                "ok": True,
                "attachmentKey": attachment_key,
                "page": page_num,
                "pageIndex": page_index,
                "highlighted": False,
                "rectCount": 0,
                "navigatedLocal": False,
                "targetDevice": target_label,
                "link": base_link,
                "quoteLink": quote_link,
                "localError": err or f"Local /zotero-bridge/navigate returned HTTP {code}",
                "note": "Local navigation did not complete; click link to open on this machine.",
            }

        if fast_local:
            return do_local_post("local" if t_arg_low == "auto" else target_arg)

        local_health = self._fetch_local_health()
        local_device_name = (local_health or {}).get("deviceName")
        local_platform = (local_health or {}).get("platform")

        target_device = target_arg
        if target_device.lower() == "auto":
            live = self.get_live_context(device="auto", include_page_text=False)
            if live.get("ok"):
                target_device = str((live.get("source") or {}).get("deviceName") or local_device_name or "local")
            elif local_device_name:
                target_device = str(local_device_name)
            else:
                target_device = "local"

        t_low = target_device.lower()
        is_local_target = t_low == "local"
        if local_device_name and t_low == str(local_device_name).lower():
            is_local_target = True
        if local_platform and t_low == str(local_platform).lower():
            is_local_target = True
        if local_platform and self._device_matches(
            {"ctx": {"deviceName": local_device_name or "", "platform": local_platform}, "origin": "local"},
            target_device,
        ):
            is_local_target = True

        if is_local_target:
            return do_local_post(target_device)

        return {
            "ok": True,
            "attachmentKey": attachment_key,
            "page": page_num,
            "pageIndex": page_num - 1,
            "highlighted": False,
            "rectCount": 0,
            "navigatedLocal": False,
            "targetDevice": target_device,
            "link": base_link,
            "quoteLink": quote_link,
        }

    def save_rich_note(
        self,
        html_or_markdown: str,
        parent_item_key: str = "",
        collection_key: str = "",
        images: list | None = None,
    ) -> dict[str, Any]:
        body = {
            "content": html_or_markdown,
            "parentItemKey": parent_item_key or "",
            "collectionKey": collection_key or "",
            "images": list(images or []),
        }
        code, resp, err = self._http_json(
            "POST",
            f"{self.local_url}/zotero-bridge/note",
            body=body,
            timeout=30.0,
        )
        if code in (200, 201) and resp is not None:
            out = dict(resp)
            out.setdefault("ok", True)
            return out
        msg = err or f"Local Zotero /zotero-bridge/note failed (HTTP {code})"
        if code == 0:
            msg = (
                f"Local Zotero bridge plugin not reachable at {self.local_url}. "
                f"Ensure Zotero 7+ is running with dist/zotero-bridge.xpi installed and enabled. Detail: {err}"
            )
        return {"ok": False, "error": msg, "statusCode": code}

    def status(self) -> dict[str, Any]:
        health = self._fetch_local_health()
        local_error = self._last_local_error
        candidates = self._collect_candidates(
            include_page_text=False, pull_relay=False, probe_local=health is not None
        )
        devices = []
        now_ms = int(time.time() * 1000)
        for k, c in candidates.items():
            s = self._device_summary(k, c)
            recv_ms = c.get("_received_ms") or c.get("_ts") or 0
            s["lastSeenAgeSeconds"] = round(max(0, now_ms - recv_ms) / 1000.0, 1) if recv_ms else None
            devices.append(s)
        devices.sort(key=lambda d: d.get("updatedAtMs") or 0, reverse=True)

        sync_info = []
        for p in self.sync_files:
            exists = os.path.exists(p)
            sync_info.append(
                {
                    "path": p,
                    "exists": exists,
                    "ageSeconds": round(max(0.0, time.time() - os.path.getmtime(p)), 1) if exists else None,
                }
            )

        local_zotero: dict[str, Any] = {
            "url": self.local_url,
            "reachable": health is not None,
            "health": health,
        }
        if health is None:
            local_zotero["error"] = local_error or "ConnectionRefused / Zotero not running"

        return {
            "ok": True,
            "localZotero": local_zotero,
            "receiver": {
                "configuredBind": self.bind if self.bind_enabled else "off",
                "enabled": self.bind_enabled,
                "boundByThisInstance": self.receiver_bound,
                "boundAddress": self.receiver_address,
                "bindError": self.receiver_bind_error,
                "stateDir": str(self.state_dir),
                "contextsFile": str(self.contexts_path),
            },
            "auth": {
                "tokenFile": str(self.token_path),
                "tokenPreview": self.token_preview(),
                "fromEnv": bool(os.environ.get("ZOTERO_BRIDGE_TOKEN")),
            },
            "relay": {
                "configured": bool(self.relay_url),
                "url": self.relay_url or None,
                "lastError": self._relay_error,
                "lastOkAt": self._last_relay_ok_at,
            },
            "syncFiles": sync_info,
            "devices": devices,
            "pid": os.getpid(),
        }
