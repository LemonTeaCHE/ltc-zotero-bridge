---
name: zotero-cli
description: Use the zotero-cli shell command to search, read, and manage papers, metadata, notes, and annotations in the user's Zotero library.
---

# Zotero CLI

Use `zotero-cli` alongside `zotero-bridge-mcp` for Zotero library search, metadata, full-text, and annotation operations.

- Discover subcommands and flags with `zotero-cli --help` or `zotero-cli <cmd> --help` before using a command; never guess flags.
- Always pass `--json` when parsing output; check `ok` before reading `data`, and read `error.message` when `ok` is false.
- For dense math, figures, or tables in PDFs, render page images (`zotero-cli read ... --format image`) and inspect them instead of trusting extracted text.
- Confirm with the user before destructive operations (`delete`, `duplicates merge`, or large `batch` edits), showing what will be affected.
