"""Core state, multi-device context aggregation, HTTP receiver, and Zotero bridge client.

Only the Python standard library is used here so the module is fast, testable, and portable
on both Windows and macOS.
"""

from __future__ import annotations

import errno
import hmac
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from zotero_bridge_mcp import __version__

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger("zotero_bridge_mcp")

DEFAULT_LOCAL_URL = "http://127.0.0.1:23119"
DEFAULT_BIND = "0.0.0.0:23125"
CONTEXTS_FILENAME = "remote-contexts.json"
TOKEN_FILENAME = "token"
LOCK_FILENAME = "remote-contexts.lock"

MAX_BODY_BYTES = 64 * 1024
MAX_TRACKED_DEVICES = 16
MAX_PAGE_TEXT_CHARS = 16_000
MAX_SELECTION_TEXT_CHARS = 4_000
MAX_TITLE_CHARS = 512
MAX_SHORT_STR_CHARS = 64
MAX_FIELD_STR_CHARS = 1024
MAX_LIST_ITEMS = 20
MAX_NOTE_IMAGES = 20

_ALNUM_RE = re.compile(r"[\w]", re.UNICODE)
_ORIGIN_PRIORITY = {"local": 4, "push": 3, "relay": 2, "sync-file": 1}
_PLATFORM_ALIASES = {
    "mac": {"mac", "macos", "osx"},
    "win": {"win", "windows"},
    "linux": {"linux"},
}
_VIA_MAP = {
    "local": "local-http",
    "push": "remote-push",
    "relay": "relay",
    "sync-file": "sync-file",
}


def _iso_from_ms(epoch_ms: int | None) -> str | None:
    if not epoch_ms or epoch_ms <= 0:
        return None
    return datetime.fromtimestamp(epoch_ms / 1000.0, tz=UTC).isoformat().replace("+00:00", "Z")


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
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def _extract_timestamp_ms(ctx: dict[str, Any]) -> int:
    """Extract real user-activity epoch ms for arbitration.

    Prioritizes lastActivityAtMs / lastActivityAt, then falls back to legacy updatedAtMs / updatedAt.
    Never uses fetchedAt (passive fetch time). Future timestamps are clamped to now + 5000ms.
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


def _sanitize_page_label(raw_label: Any, page_index: Any = None) -> str | None:
    """Reject dash-only or non-alphanumeric PDF page labels (e.g. '-') and fall back to 1-based page."""
    if raw_label is not None:
        cleaned = re.sub(r"[\x00-\x1f\x7f]", "", str(raw_label)).strip()
        if cleaned and len(cleaned) <= 32 and _ALNUM_RE.search(cleaned):
            return cleaned
    if isinstance(page_index, int) and not isinstance(page_index, bool) and page_index >= 0:
        return str(page_index + 1)
    return None


def _truncate_str(val: Any, limit: int) -> str:
    return str(val).strip()[:limit]


def _sanitize_flat_dict(obj: Any, max_keys: int = 12, max_str: int = MAX_FIELD_STR_CHARS) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    out: dict[str, Any] = {}
    for idx, (k, v) in enumerate(obj.items()):
        if idx >= max_keys:
            break
        ks = str(k)[:MAX_SHORT_STR_CHARS]
        if v is None or isinstance(v, (bool, int, float)):
            out[ks] = v
        elif isinstance(v, str):
            out[ks] = v[:max_str]
    return out


def sanitize_remote_context(body: dict[str, Any], fallback_name: str = "") -> dict[str, Any]:
    """Normalize and cap string/list lengths on ingested remote context payloads."""
    out: dict[str, Any] = {}

    raw_name = body.get("deviceName") or fallback_name or "unknown"
    out["deviceName"] = _truncate_str(raw_name, MAX_SHORT_STR_CHARS) or "unknown"

    short_str_keys = (
        "platform",
        "activeTabType",
        "readerType",
        "itemKey",
        "attachmentKey",
        "pageLabel",
        "selectionPageLabel",
        "lastActivityAt",
        "updatedAt",
    )
    for k in short_str_keys:
        v = body.get(k)
        if v is not None and not isinstance(v, (dict, list)):
            out[k] = _truncate_str(v, MAX_SHORT_STR_CHARS)

    int_keys = (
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
        "updatedAtEpochMs",
    )
    for k in int_keys:
        v = body.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = int(v)

    if isinstance(body.get("title"), str):
        out["title"] = body["title"][:MAX_TITLE_CHARS]
    if isinstance(body.get("selectionText"), str):
        out["selectionText"] = body["selectionText"][:MAX_SELECTION_TEXT_CHARS]
    if isinstance(body.get("currentPageText"), str):
        out["currentPageText"] = body["currentPageText"][:MAX_PAGE_TEXT_CHARS]

    if isinstance(body.get("selectedAnnotations"), list):
        anns = []
        for item in body["selectedAnnotations"][:MAX_LIST_ITEMS]:
            cleaned = _sanitize_flat_dict(item)
            if cleaned is not None:
                if "pageLabel" in cleaned or "pageIndex" in cleaned:
                    pl = _sanitize_page_label(cleaned.get("pageLabel"), cleaned.get("pageIndex"))
                    if pl is not None:
                        cleaned["pageLabel"] = pl
                anns.append(cleaned)
        if anns:
            out["selectedAnnotations"] = anns

    if isinstance(body.get("selectedItems"), list):
        items = []
        for item in body["selectedItems"][:MAX_LIST_ITEMS]:
            cleaned = _sanitize_flat_dict(item)
            if cleaned is not None:
                items.append(cleaned)
        if items:
            out["selectedItems"] = items

    if isinstance(body.get("selectedCollection"), dict):
        coll = _sanitize_flat_dict(body["selectedCollection"], max_keys=6, max_str=256)
        if coll:
            out["selectedCollection"] = coll

    if isinstance(body.get("pdf"), dict):
        # Backward compatibility for legacy nested pdf payload shape
        pdf = _sanitize_flat_dict(body["pdf"], max_keys=12, max_str=MAX_TITLE_CHARS)
        if pdf:
            for k, v in pdf.items():
                if k not in out or out[k] is None:
                    out[k] = v

    sanitized_label = _sanitize_page_label(out.get("pageLabel"), out.get("pageIndex"))
    if sanitized_label is not None:
        out["pageLabel"] = sanitized_label
    else:
        out.pop("pageLabel", None)

    return out


def _auth_matches(auth_header: str, expected_token: str) -> bool:
    if not expected_token:
        return False
    expected = f"Bearer {expected_token}".encode()
    actual = auth_header.encode("utf-8", errors="surrogatepass")
    return hmac.compare_digest(actual, expected)


def _is_json_content_type(header_val: str) -> bool:
    media_type = header_val.split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


@contextmanager
def interprocess_lock(lock_path: Path, timeout: float = 3.0) -> Iterator[None]:
    """Cross-process file lock (POSIX flock / Windows msvcrt.locking)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as f:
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
                time.sleep(min(0.05, 0.015 * (1.5**attempt)))
    finally:
        if tmp.exists():
            with suppress(OSError):
                tmp.unlink()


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
        self.bind_enabled = bind_configured and raw_bind.strip().lower() not in (
            "",
            "off",
            "none",
            "false",
            "0",
        )
        self.local_url = (
            local_url or os.environ.get("ZOTERO_BRIDGE_LOCAL_URL") or DEFAULT_LOCAL_URL
        ).rstrip("/")
        self.relay_url = (
            relay_url if relay_url is not None else (os.environ.get("ZOTERO_BRIDGE_RELAY_URL") or "").strip()
        )
        self.relay_token = (
            relay_token
            if relay_token is not None
            else (os.environ.get("ZOTERO_BRIDGE_RELAY_TOKEN") or "").strip()
        )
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

    @staticmethod
    def _tighten_posix_mode(path: Path) -> None:
        if sys.platform != "win32":
            with suppress(OSError):
                os.chmod(path, 0o600)

    def _resolve_token(self, explicit: str | None) -> str:
        env_tok = (explicit if explicit is not None else os.environ.get("ZOTERO_BRIDGE_TOKEN", "")).strip()
        if env_tok:
            return env_tok
        if self.token_path.is_file():
            self._tighten_posix_mode(self.token_path)
            existing = self.token_path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        new_tok = secrets.token_urlsafe(32)
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            fd = os.open(self.token_path, flags, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(new_tok + "\n")
            self._tighten_posix_mode(self.token_path)
            return new_tok
        except FileExistsError:
            for _ in range(25):
                val = self.token_path.read_text(encoding="utf-8").strip()
                if val:
                    self._tighten_posix_mode(self.token_path)
                    return val
                time.sleep(0.02)
            with interprocess_lock(self.lock_path):
                val = self.token_path.read_text(encoding="utf-8").strip() if self.token_path.exists() else ""
                if not val:
                    val = new_tok
                    self.token_path.write_text(val + "\n", encoding="utf-8")
                self._tighten_posix_mode(self.token_path)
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

    @staticmethod
    def _evict_excess_devices(devices: dict[str, Any], max_devices: int = MAX_TRACKED_DEVICES) -> None:
        while len(devices) > max_devices:
            victim = min(
                devices.keys(),
                key=lambda k: (
                    int(devices[k].get("_receivedAtMs") or 0) if isinstance(devices[k], dict) else 0,
                    context_timestamp_ms(devices[k]) if isinstance(devices[k], dict) else 0,
                ),
            )
            del devices[victim]

    def store_remote_context(self, ctx: dict[str, Any], origin: str = "push") -> tuple[str, bool]:
        now_ms = int(time.time() * 1000)
        entries = extract_context_entries(ctx)
        stored_name = ""
        stored_any = False
        with interprocess_lock(self.lock_path):
            data = self._read_contexts_file_unlocked()
            devices = data["devices"]
            for name, body in entries or [(str(ctx.get("deviceName") or "unknown"), ctx)]:
                incoming = sanitize_remote_context(body, fallback_name=name)
                cname = incoming["deviceName"]
                incoming_ts = context_timestamp_ms(incoming)
                existing = devices.get(cname)
                existing_ts = context_timestamp_ms(existing) if isinstance(existing, dict) else -1
                if existing is None or incoming_ts >= existing_ts:
                    stored = dict(incoming)
                    max_activity_ms = now_ms + 5000
                    for ts_key in ("lastActivityAtMs", "updatedAtMs", "updatedAtEpochMs"):
                        v = stored.get(ts_key)
                        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > max_activity_ms:
                            stored[ts_key] = max_activity_ms
                    stored["_receivedAtMs"] = now_ms
                    stored["_origin"] = origin
                    devices[cname] = stored
                    self._evict_excess_devices(devices)
                    stored_any = True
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
            except OSError:
                pass
            return e.code, None, f"HTTP {e.code}: {detail}" if detail else f"HTTP {e.code}"
        except urllib.error.URLError as e:
            reason = e.reason
            reason_str = str(reason)
            if (
                isinstance(reason, TimeoutError)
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
        except TimeoutError as e:
            return 0, None, f"Timeout: {e}"
        except ConnectionRefusedError:
            return 0, None, "ConnectionRefused: Zotero not running or bridge unreachable"
        except OSError as e:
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
            server_version = f"ZoteroBridgeReceiver/{__version__}"

            def setup(self) -> None:
                super().setup()
                with suppress(OSError):
                    self.request.settimeout(10.0)

            def log_message(self, fmt: str, *args: Any) -> None:
                # Never write to stdout (reserved for MCP stdio).
                return

            def _send(
                self, code: int, obj: dict[str, Any], extra_headers: dict[str, str] | None = None
            ) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _authed(self) -> bool:
                auth = self.headers.get("Authorization", "")
                if not _auth_matches(auth, core.token):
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
                            "version": __version__,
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

                te = (self.headers.get("Transfer-Encoding") or "").lower()
                if "chunked" in te:
                    self._send(413, {"ok": False, "error": "Chunked transfer encoding is not supported"})
                    return

                content_type = self.headers.get("Content-Type", "")
                if not _is_json_content_type(content_type):
                    self._send(415, {"ok": False, "error": "Content-Type must be application/json"})
                    return

                raw_cl = self.headers.get("Content-Length")
                if raw_cl is None:
                    self._send(411, {"ok": False, "error": "Content-Length header is required"})
                    return
                try:
                    length = int(raw_cl)
                except ValueError:
                    self._send(400, {"ok": False, "error": "Invalid Content-Length header"})
                    return
                if length < 0:
                    self._send(400, {"ok": False, "error": "Invalid Content-Length header"})
                    return
                if length > MAX_BODY_BYTES:
                    self._send(
                        413,
                        {"ok": False, "error": f"Payload too large (max {MAX_BODY_BYTES} bytes)"},
                    )
                    return

                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._send(400, {"ok": False, "error": "Invalid JSON body"})
                    return
                if not isinstance(payload, dict):
                    self._send(400, {"ok": False, "error": "Expected JSON object body"})
                    return
                try:
                    name, changed = core.store_remote_context(payload, origin="push")
                    self._send(200, {"ok": True, "deviceName": name, "stored": changed})
                except (OSError, TimeoutError, ValueError) as e:
                    logger.warning("Failed to store remote context: %s", e)
                    self._send(500, {"ok": False, "error": "Failed to persist context"})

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
        actual_port = httpd.server_address[1]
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
            with suppress(OSError):
                self.receiver_httpd.shutdown()
            with suppress(OSError):
                self.receiver_httpd.server_close()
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
        return max(0, min(MAX_PAGE_TEXT_CHARS, n))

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
                cur_prio = _ORIGIN_PRIORITY.get(cur.get("origin", ""), 0)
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
        for body in file_data.get("devices", {}).values():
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
            except (OSError, ValueError):
                continue

        if pull_relay and self.relay_url:
            self._pull_relay_into_store()
            file_data = self.read_contexts_file()
            for body in file_data.get("devices", {}).values():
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
        page_index = ctx.get("pageIndex") if ctx.get("pageIndex") is not None else pdf.get("pageIndex")
        page_label = _sanitize_page_label(ctx.get("pageLabel") or pdf.get("pageLabel"), page_index)
        return {
            "deviceName": ctx.get("deviceName") or key,
            "platform": ctx.get("platform"),
            "origin": cand["origin"],
            "lastActivityAt": _iso_from_ms(ts) or ctx.get("lastActivityAt") or ctx.get("updatedAt"),
            "ageSeconds": round(max(0, now_ms - ts) / 1000.0, 1) if ts else None,
            "lastSeenAgeSeconds": round(max(0, now_ms - recv_ms) / 1000.0, 1) if recv_ms else None,
            "activeTitle": title or None,
            "pageLabel": page_label,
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
        sorted_items = sorted(candidates.items(), key=lambda kv: kv[1].get("_ts", 0), reverse=True)
        summaries = [self._device_summary(k, c) for k, c in sorted_items]

        chosen_key = None
        dev = (device or "auto").strip().lower()
        if dev and dev != "auto":
            for k, c in candidates.items():
                if self._device_matches(c, dev) and (
                    chosen_key is None or c.get("_ts", 0) > candidates[chosen_key].get("_ts", 0)
                ):
                    chosen_key = k
            if chosen_key is None:
                return {
                    "ok": False,
                    "error": (
                        f"Device '{device}' was not found among known Zotero devices. "
                        "Check device='auto' or see devices list."
                    ),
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

        # Rationalize timestamps & strip redundant/legacy wire keys from agent-facing response.
        for redundant in (
            "context",
            "pdf",
            "updatedAtEpochMs",
            "updatedAtMs",
            "updatedAt",
            "lastActivityAt",
            "lastActivityAtMs",
            "fetchedAt",
            "deviceName",
            "platform",
            "selectionPage",
            "selectionUpdatedAt",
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

        page_index = clean.get("pageIndex")
        clean["pageLabel"] = _sanitize_page_label(clean.get("pageLabel"), page_index)
        if clean.get("pageNumber") is None:
            if isinstance(page_index, int) and not isinstance(page_index, bool):
                clean["pageNumber"] = page_index + 1
            else:
                clean.pop("pageNumber", None)

        optional_drop_if_empty = (
            "selectionText",
            "selectedAnnotations",
            "selectedItems",
            "selectedCollection",
            "selectionPageIndex",
            "selectionPageLabel",
            "selectionAgeSeconds",
            "readerType",
            "libraryID",
            "groupID",
            "itemKey",
            "attachmentKey",
            "title",
            "pageLabel",
        )
        for k in optional_drop_if_empty:
            if k in clean and (clean[k] is None or clean[k] == "" or clean[k] == [] or clean[k] == {}):
                clean.pop(k, None)

        origin = cand["origin"]
        ts = cand.get("_ts", 0)
        source_info = {
            "deviceName": cand["ctx"].get("deviceName"),
            "platform": cand["ctx"].get("platform"),
            "via": _VIA_MAP.get(origin, origin),
            "lastActivityAt": _iso_from_ms(ts)
            or cand["ctx"].get("lastActivityAt")
            or cand["ctx"].get("updatedAt"),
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
        is_local_only = not self.contexts_path.exists() and not self.sync_files and not self.relay_url
        fast_local = (t_arg_low == "auto" and is_local_only) or t_arg_low == "local"

        def do_local_post(target_label: str) -> dict[str, Any]:
            nav_body: dict[str, Any] = {
                "attachmentKey": attachment_key,
                "page": page_num,
                "quote": quote,
            }
            if gid.isdigit():
                nav_body["groupID"] = int(gid)
            code, resp, err = self._http_json(
                "POST",
                f"{self.local_url}/zotero-bridge/navigate",
                body=nav_body,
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
                out: dict[str, Any] = {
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
            return do_local_post("local")

        if t_arg_low == "auto":
            live = self.get_live_context(device="auto", include_page_text=False)
            if live.get("ok"):
                source = live.get("source") or {}
                target_device = str(source.get("deviceName") or "local")
                if source.get("via") == "local-http":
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
                    "note": (
                        f"Active device is remote ({target_device}); skipped local navigation. "
                        f"Click link/quoteLink on {target_device}, or pass device='local' to open locally."
                    ),
                }
            # No live context available; fall back to local Zotero if reachable.
            return do_local_post("local")

        local_health = self._fetch_local_health()
        local_device_name = (local_health or {}).get("deviceName")
        local_platform = (local_health or {}).get("platform")

        is_local_target = False
        if local_device_name and t_arg_low == str(local_device_name).lower():
            is_local_target = True
        if local_platform and self._device_matches(
            {"ctx": {"deviceName": local_device_name or "", "platform": local_platform}, "origin": "local"},
            target_arg,
        ):
            is_local_target = True

        if is_local_target:
            return do_local_post(str(local_device_name or target_arg))

        return {
            "ok": True,
            "attachmentKey": attachment_key,
            "page": page_num,
            "pageIndex": page_num - 1,
            "highlighted": False,
            "rectCount": 0,
            "navigatedLocal": False,
            "targetDevice": target_arg,
            "link": base_link,
            "quoteLink": quote_link,
            "note": (
                f"Target device '{target_arg}' is remote; skipped local navigation. "
                f"Click link/quoteLink on {target_arg}, or pass device='local' to open locally."
            ),
        }

    def save_rich_note(
        self,
        html_or_markdown: str,
        parent_item_key: str = "",
        collection_key: str = "",
        images: list[Any] | None = None,
    ) -> dict[str, Any]:
        content = str(html_or_markdown or "")
        img_list = list(images) if images is not None else []
        if not content.strip() and not img_list:
            return {"ok": False, "error": "Note content and images cannot both be empty"}
        if len(img_list) > MAX_NOTE_IMAGES:
            return {"ok": False, "error": f"Too many images (max {MAX_NOTE_IMAGES})"}

        body = {
            "content": content,
            "parentItemKey": str(parent_item_key or "").strip(),
            "collectionKey": str(collection_key or "").strip(),
            "images": img_list,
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
            out.setdefault("savedOn", "local")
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
        sorted_cands = sorted(candidates.items(), key=lambda kv: kv[1].get("_ts", 0), reverse=True)
        devices = [self._device_summary(k, c) for k, c in sorted_cands]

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
            "version": __version__,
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
