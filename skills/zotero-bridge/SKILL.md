---
name: zotero-bridge
description: Use zotero-bridge-mcp and zotero-cli together to read live Zotero focus/selections, search and inspect library papers, cite exact PDF pages, navigate Zotero, and manage notes or annotations.
---

# Zotero Bridge + CLI

Combine `zotero-bridge-mcp` (live reading state, quote navigation, rich notes) with `zotero-cli` (library search, metadata, full text, page images, annotations).

- When the user refers to "this paper", "this page", or "what I selected", call `zotero_get_live_context` first (pass `include_page_text=false` if you need the whole paper rather than the current page).
- Prioritize `selectionText` > `selectedAnnotations` > `currentPageText`; do not re-read the current page via CLI if `currentPageText` already answers the question.
- For deeper reading or library queries, use `zotero-cli`: discover subcommands and flags with `zotero-cli --help` / `zotero-cli <cmd> --help`, always pass `--json`, and check `ok` before reading `data`.
- Skip `get children` when `attachmentKey` is already known, and skip `annotations list` when `annotationCount == 0`.
- For dense math, figures, or tables in PDFs, render page images via `zotero-cli read ... --format image` and inspect them instead of trusting extracted text.
- Cite PDF passages with `[Author Year, p.N](zotero://open-pdf/library/items/<ATTKEY>?page=N)` (`page` = 1-based `pageNumber`; replace `library` with `groups/<groupID>` when `groupID` is present; optionally append `&quote=<URL_ENCODED_VERBATIM_PHRASE>`). Call `zotero_navigate_quote` when the user wants Zotero jumped to a passage.
- Confirm with the user before destructive writes (`delete`, `duplicates merge`, large `batch`) and only save notes/annotations when asked or confirmed.
