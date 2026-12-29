#!/usr/bin/env python3
"""Build dist/zotero-bridge.xpi from plugin/ using only the Python standard library.

- Validates manifest.json against Zotero's extension install checks (including the
  Zotero 11 parseManifest rules: applications.zotero.id, update_url, strict_max_version).
- Runs `node --check` on every .js file when Node.js is installed.
- Writes the XPI with files at the archive root (not inside a plugin/ folder).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PLUGIN_DIR.parent
OUTPUT_XPI = PROJECT_ROOT / "dist" / "zotero-bridge.xpi"

REQUIRED_FILES = [
    "manifest.json",
    "bootstrap.js",
    "bridge.js",
    "prefpane.xhtml",
    "prefpane.js",
    "icon.svg",
]
EXCLUDE_NAMES = {"build.py", "__pycache__", ".DS_Store", "__MACOSX"}
EXTENSION_ID_RE = re.compile(
    r"(?i)^\{[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\}$|^[a-z0-9-._]*@[a-z0-9-._]+$"
)


def fail(msg: str) -> int:
    print(f"[build] ERROR: {msg}", file=sys.stderr)
    return 1


def validate_manifest(manifest: dict) -> list[str]:
    errors: list[str] = []
    if manifest.get("manifest_version") not in (2, 3):
        errors.append("manifest_version must be 2 or 3")
    for key in ("name", "version"):
        if not manifest.get(key) or not isinstance(manifest.get(key), str):
            errors.append(f"manifest.{key} is required")
    for icon_rel in (manifest.get("icons") or {}).values():
        icon_path = (PLUGIN_DIR / str(icon_rel)).resolve()
        if PLUGIN_DIR.resolve() not in icon_path.parents or not icon_path.is_file():
            errors.append(f"icon file not found inside plugin/: {icon_rel}")

    # Zotero 11 Extension.sys.mjs parseManifest() requires these under applications.zotero
    # (not browser_specific_settings.gecko, which is folded in too late for these checks).
    zotero_app = (manifest.get("applications") or {}).get("zotero") or {}
    for field in ("id", "update_url", "strict_max_version"):
        if not zotero_app.get(field):
            errors.append(f"applications.zotero.{field} not provided (required by Zotero manifest validation)")

    pid = zotero_app.get("id") or manifest.get("id")
    if pid != "zotero-bridge@ltc-zotero-bridge":
        errors.append(f"unexpected plugin id: {pid}")
    for candidate in {zotero_app.get("id"), manifest.get("id")} - {None}:
        if not EXTENSION_ID_RE.match(str(candidate)):
            errors.append(f"invalid extension id pattern: {candidate}")

    smin = zotero_app.get("strict_min_version")
    if smin and "*" in str(smin).split("."):
        errors.append("strict_min_version may not contain '*'")

    for label, url_val in (
        ("homepage_url", manifest.get("homepage_url")),
        ("applications.zotero.update_url", zotero_app.get("update_url")),
    ):
        if url_val and "example.com" in str(url_val).lower():
            errors.append(f"{label} still contains placeholder example.com: {url_val}")

    updates_path = PROJECT_ROOT / "updates.json"
    if updates_path.is_file():
        try:
            updates_doc = json.loads(updates_path.read_text(encoding="utf-8"))
            addon_entry = (updates_doc.get("addons") or {}).get(pid)
            if not addon_entry or not addon_entry.get("updates"):
                errors.append(f"updates.json missing addons['{pid}'].updates entry")
            elif addon_entry["updates"][-1].get("version") != manifest.get("version"):
                errors.append(
                    f"updates.json latest version ({addon_entry['updates'][-1].get('version')}) "
                    f"does not match manifest.json ({manifest.get('version')})"
                )
        except (OSError, ValueError) as e:
            errors.append(f"updates.json invalid: {e}")
    return errors


def main() -> int:
    missing = [name for name in REQUIRED_FILES if not (PLUGIN_DIR / name).is_file()]
    if missing:
        return fail(f"Missing required plugin files: {missing}")

    manifest_path = PLUGIN_DIR / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    errors = validate_manifest(manifest)
    if errors:
        for e in errors:
            print(f"[build] {e}", file=sys.stderr)
        return 1

    node = shutil.which("node")
    if node:
        js_files = sorted(p for p in PLUGIN_DIR.glob("*.js") if p.is_file())
        for js in js_files:
            proc = subprocess.run(
                [node, "--check", str(js)],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                return fail(f"Syntax check failed for {js.name}:\n{proc.stderr}")
            print(f"[build] node --check OK: {js.name}")
    else:
        print("[build] WARNING: node not found on PATH; skipping JS syntax check")

    OUTPUT_XPI.parent.mkdir(parents=True, exist_ok=True)
    if OUTPUT_XPI.exists():
        OUTPUT_XPI.unlink()

    files = sorted(
        p
        for p in PLUGIN_DIR.rglob("*")
        if p.is_file() and not (set(p.relative_to(PLUGIN_DIR).parts) & EXCLUDE_NAMES) and p.suffix != ".pyc"
    )

    with zipfile.ZipFile(OUTPUT_XPI, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            arcname = f.relative_to(PLUGIN_DIR).as_posix()
            zf.write(f, arcname)

    with zipfile.ZipFile(OUTPUT_XPI, "r") as zf:
        bad = zf.testzip()
        if bad:
            return fail(f"Corrupt zip entry: {bad}")
        names = set(zf.namelist())
        for req in REQUIRED_FILES:
            if req not in names:
                return fail(f"Archive missing {req}")
        packed_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        packed_errors = validate_manifest(packed_manifest)
        if packed_errors:
            return fail(f"Packed manifest invalid: {packed_errors}")

    print(f"[build] Wrote {OUTPUT_XPI} ({OUTPUT_XPI.stat().st_size:,} bytes, {len(files)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
