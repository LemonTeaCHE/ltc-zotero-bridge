---
name: zotero-research
description: Research workflow for reading, summarizing (速读/精读), hypothesizing from, or comparing Zotero papers with exact page citations using zotero-bridge-mcp and zotero-cli.
---

# Zotero Research Workflow

Use `zotero-bridge-mcp` and `zotero-cli` together; discover CLI flags via `zotero-cli --help` / `zotero-cli <cmd> --help` and pass `--json` (check `ok`).

- When the user says "this paper", "this page", or "what I selected", call `zotero_get_live_context` first; pass `include_page_text=false` for whole-paper summaries.
- Prioritize `selectionText` > `selectedAnnotations` > `currentPageText`. If `currentPageText` already answers a single-page or selection question, do not re-read that page.
- For whole-paper or cross-paper tasks, read deeper via `zotero-cli` (outline then targeted page ranges). Skip `get children` when `attachmentKey` is already known and skip `annotations list` when `annotationCount == 0`.
- For dense math, figures, or tables, render pages as images via `zotero-cli` and inspect them instead of trusting extracted text.
- Cite factual claims with clickable `[Author Year, p.N](zotero://open-pdf/library/items/<ATTKEY>?page=N)` links: `page` is `pageNumber` (1-based); use `groups/<groupID>` instead of `library` when `groupID` is present, and append `&quote=<URL_ENCODED_VERBATIM_PHRASE>` when quoting exact wording.
- Call `zotero_navigate_quote` when the user wants Zotero jumped to a passage.
- Match depth to intent without rigid filler:
  - 速读: TL;DR + 3–5 cited key points + must-read pages.
  - 精读: problem, method/equations (verified on images), cited key results, limitations, and ties to the user's highlights.
  - 提假设: 3–5 falsifiable hypotheses, each with a minimal test design and falsification criteria grounded in cited pages.
  - 跨篇对比: compact comparison table + consensus/conflicts (with citations) + research gaps.
- Only save notes or annotations (via `zotero_save_rich_note` or `zotero-cli`) when asked or after confirmation.
