"""MCP stdio server and `--receiver-only` entry point for zotero-bridge-mcp."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from typing import Any

from zotero_bridge_mcp import __version__
from zotero_bridge_mcp.core import DEFAULT_BIND, BridgeCore

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]


def build_mcp_server(core: BridgeCore) -> MCPServer:
    server = MCPServer(
        "zotero-bridge-mcp",
        version=__version__,
        instructions=(
            "Bridge to live Zotero 7+ reading context across Windows/Mac devices (via local bridge plugin, "
            "HTTP push, relay, or synced JSON files), quote navigation links, and rich notes with embedded images. "
            "Pair with zotero-cli for library search, metadata, full-text, and annotations."
        ),
    )

    @server.tool(name="zotero_get_live_context")
    async def zotero_get_live_context(
        device: str = "auto", include_page_text: bool = True, max_page_chars: int = 4000
    ) -> dict[str, Any]:
        """Get the live Zotero reading context (open PDF, pageIndex/pageNumber/pageLabel, selectionText,
        selected annotations, current page text excerpt) from local Zotero or remote-pushed devices.

        device="auto" picks the most recently active device by lastActivityAt; pass e.g. "Mac" or
        "Windows" to override. max_page_chars caps currentPageText length (0..16000, default 4000).
        """
        return await asyncio.to_thread(
            core.get_live_context,
            device=device,
            include_page_text=include_page_text,
            max_page_chars=max_page_chars,
        )

    @server.tool(name="zotero_navigate_quote")
    async def zotero_navigate_quote(
        attachment_key: str,
        page: int,
        quote: str = "",
        device: str = "auto",
        group_id: str = "",
    ) -> dict[str, Any]:
        """Open a PDF attachment at 1-based page (optionally highlighting a verbatim quote) on local Zotero
        when target is local, and always return a clickable zotero://open-pdf link. Pass group_id for group libraries.
        """
        return await asyncio.to_thread(
            core.navigate_quote,
            attachment_key=attachment_key,
            page=page,
            quote=quote,
            device=device,
            group_id=group_id or None,
        )

    @server.tool(name="zotero_save_rich_note")
    async def zotero_save_rich_note(
        html_or_markdown: str,
        parent_item_key: str = "",
        collection_key: str = "",
        images: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Create a Zotero note in local Zotero (child of parent_item_key or in collection_key) from HTML or
        Markdown with clickable zotero:// links and optional base64 PNG images (strings or {data, width, height}).
        Use {{image:0}} in the content to position image 0 inline; otherwise images are appended at the end.
        """
        return await asyncio.to_thread(
            core.save_rich_note,
            html_or_markdown=html_or_markdown,
            parent_item_key=parent_item_key,
            collection_key=collection_key,
            images=images,
        )

    @server.tool(name="zotero_bridge_status")
    async def zotero_bridge_status() -> dict[str, Any]:
        """Report local Zotero bridge reachability, HTTP receiver bind status/address, token path (redacted),
        configured relay/sync files, and all seen devices with last-seen age.
        """
        return await asyncio.to_thread(core.status)

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Zotero Bridge MCP server and context receiver")
    parser.add_argument(
        "--version",
        action="version",
        version=f"zotero-bridge-mcp {__version__}",
    )
    parser.add_argument(
        "--receiver-only",
        action="store_true",
        help="Only run the HTTP context receiver on ZOTERO_BRIDGE_BIND (no stdio MCP server).",
    )
    parser.add_argument(
        "--bind",
        default=None,
        help=(
            "Override bind host:port (env ZOTERO_BRIDGE_BIND; 'off'/'none' disables listener; "
            "defaults to no listener in local-only mode)"
        ),
    )
    args = parser.parse_args(argv)

    # Logging must never touch stdout, which is MCP protocol traffic in stdio mode.
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    bind_arg = args.bind
    if bind_arg is None and args.receiver_only:
        bind_arg = os.environ.get("ZOTERO_BRIDGE_BIND") or DEFAULT_BIND
    core = BridgeCore(bind=bind_arg)
    bound = core.start_receiver()

    if args.receiver_only:
        if bound and core.receiver_httpd is not None:
            print(
                f"zotero-bridge receiver listening on {core.receiver_address} (state: {core.state_dir})",
                file=sys.stderr,
                flush=True,
            )
            try:
                core.receiver_httpd.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                core.stop_receiver()
            return
        print(
            f"zotero-bridge receiver port not bound ({core.receiver_bind_error or 'disabled'}); "
            f"another instance may already be serving this port and sharing {core.contexts_path}.",
            file=sys.stderr,
            flush=True,
        )
        return

    if core.bind_enabled and not bound:
        print(
            f"[zotero-bridge-mcp] HTTP receiver not bound in this process ({core.receiver_bind_error}); "
            f"sharing state via {core.contexts_path}",
            file=sys.stderr,
            flush=True,
        )

    server = build_mcp_server(core)
    try:
        server.run(transport="stdio")
    finally:
        core.stop_receiver()


if __name__ == "__main__":
    main()
