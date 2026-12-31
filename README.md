# Zotero Bridge

English | [简体中文](./README.zh-CN.md)

## Overview

A UI-less Zotero 7+ bridge plugin (`Zotero Bridge`) paired with a lightweight 4-tool MCP server (`zotero-bridge-mcp`). It lets any MCP-compatible agent automatically sense the paper, page number, and selected text you are currently reading (with multi-device support that automatically follows the most recently active device), and supports jumping to highlighted source passages and creating notes with embedded figures. Literature search, full-text reading, and annotation management are handled alongside `zotero-cli`.

### How It Compares to Other Zotero AI Solutions

| Category | Representative Projects | Strengths | Limitations |
|---|---|---|---|
| **External library-level MCP** | `zotero-mcp`, `ZotSeek`, etc. | Full literature search and read/write tools via the local database / API | Cannot sense the currently open PDF, page number, or unannotated text selection in Zotero; loading dozens of tools consumes significant context |
| **Zotero sidebar plugins** | `Zotero Agent`, Zotero GPT, PapersGPT, etc. | Chat directly inside Zotero's sidebar with native awareness of the current reading page | Tied to Zotero's narrow sidebar UI, making it hard to integrate with external ADEs (such as Codex, Claude Code, Cursor, Orca, T3 Code) or local writing/coding workspaces |
| **All-in-one embedded MCP** | `cookjohn/zotero-mcp`, etc. | Exposes a full library read/write MCP inside the plugin | Primarily designed for single-machine local use; lacks cross-device push and multi-device active-source arbitration |
| **This project (`ltc-zotero-bridge`)** | `Zotero Bridge` + `zotero-bridge-mcp` + `zotero-cli` | UI-less plugin + lightweight 4-tool MCP focused on live focus, text selection, and source highlight navigation, paired with `zotero-cli` for search and annotations; supports cross-device reading between a remote ADE and local Zotero with automatic active-device following | No built-in chat UI; requires an external agent with MCP and shell support |

## Prerequisites

- **Zotero 7+**: In **Settings → Advanced**, check "Allow other applications on this computer to communicate with Zotero".
- **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/).
- **`zotero-cli`** (from [`zotero-mcp-server`](https://github.com/54yyyu/zotero-mcp)):

  ```bash
  uv tool install "zotero-mcp-server[pdf]"
  ```

  This project **only depends on `zotero-cli`** from that package. The bundled upstream MCP server (`zotero-mcp serve`) **does not need to be enabled and can remain completely turned off**; your agent only needs to mount this repository's `zotero-bridge-mcp`.

  If you need local writes (annotations/notes/tags), run `zotero-mcp authorize-local` once beforehand (a one-time authorization command that does not start the MCP server).

## Quick Start (Local Setup)

### One-Click Setup via Agent

Copy and paste the prompt below to your agent:

```text
First locate the repository https://github.com/LemonTeaCHE/ltc-zotero-bridge.git and read its README.md in full.
Follow the "Quick Start (Local Setup)" section of the README to complete the local installation for me, and clearly guide me whenever manual steps are needed:
1. Install the dependencies and `zotero-cli` (note: use only `zotero-cli`; do not register or mount the upstream MCP server), and configure `zotero-bridge-mcp` and the repository's skill as described in the README (remind me to restart the client if necessary).
2. Guide me through enabling the local API in Zotero 7+ and installing the repository plugin (xpi).
3. Verify the plugin health check as described in the README, and call `zotero_get_live_context` to confirm it can read my currently open paper and page number. Let me know once everything passes that setup is complete.
```

### Manual Installation

1. **Install the plugin**

   In Zotero, go to **Tools → Add-ons → Gear icon → Install Add-on From File...** and select `dist/zotero-bridge.xpi`.
   Run `curl http://127.0.0.1:23119/zotero-bridge/health` in a terminal (or `Invoke-RestMethod http://127.0.0.1:23119/zotero-bridge/health` in Windows PowerShell). A response containing `ok: true` means it is working (Zotero 11's local server blocks direct browser visits by default).

2. **Install the bridge MCP**

   ```bash
   cd mcp-server && uv sync
   ```

3. **Configure `zotero-bridge-mcp` in your agent**

   Add the following configuration to your client's `mcpServers` (replace `command` with the actual path to your repository; for local use keep `ZOTERO_BRIDGE_BIND: "off"` so no extra port is listened on):

   - Windows: `D:\path\to\ltc-zotero-bridge\mcp-server\.venv\Scripts\zotero-bridge-mcp.exe`
   - macOS: `/path/to/ltc-zotero-bridge/mcp-server/.venv/bin/zotero-bridge-mcp`

   ```json
   {
     "mcpServers": {
       "zotero-bridge-mcp": {
         "command": "D:\\path\\to\\ltc-zotero-bridge\\mcp-server\\.venv\\Scripts\\zotero-bridge-mcp.exe",
         "args": [],
         "env": {
           "ZOTERO_BRIDGE_BIND": "off",
           "ZOTERO_BRIDGE_LOCAL_URL": "http://127.0.0.1:23119"
         }
       }
     }
   }
   ```

4. **Install the skill**

   Copy `skills/zotero-bridge` into your agent's skills directory. Run a one-liner from the repository root:

   macOS / Linux:

   ```bash
   mkdir -p ~/.agents/skills && cp -R skills/zotero-bridge ~/.agents/skills/
   ```

   Windows PowerShell: `New-Item -ItemType Directory -Force "$HOME/.agents/skills" | Out-Null; Copy-Item -Recurse -Force skills/zotero-bridge "$HOME/.agents/skills/"`


## Cross-Device Sync (e.g., Reading on Mac → Windows Host)

Use case: You remotely control another host machine (such as a Windows PC) through official apps like Codex or third-party ADEs like Orca or T3 Code, while reading synced papers in Zotero on your current local machine (such as a Mac). The agent on the host machine automatically senses in real time which paper, page, and selected passage you are viewing.

### One-Click Setup via Agent

Copy and paste the prompt below to your agent:

```text
First locate the repository https://github.com/LemonTeaCHE/ltc-zotero-bridge.git and read its README.md in full.
First determine whether you are currently running on the [host machine] or the [reading device] (ask me if unsure), and configure your side following the Tailscale path in the "Cross-Device Sync" section of the README (install dependencies, `zotero-cli`, MCP, and skill as needed, and open the receiver port/firewall; mount only `zotero-bridge-mcp` and not the upstream MCP). Clearly tell me which steps require action on the other machine.
Guide me through logging into Tailscale on both devices and bypassing proxy TUN for the Tailscale subnet (direct connection), as well as installing the Zotero plugin, enabling the local API, and configuring push settings, then clicking **Test Push** to confirm success.
Finally, call `zotero_get_live_context(device="auto")` to verify that it automatically reads the live page number and text selection from the reading device (you can ask me to turn a page or select a sentence to test again). Once everything passes, tell me the cross-device pipeline is working.
```

### Manual Setup

By default, **direct push over Tailscale** is used and takes 3 steps:

1. **Log both devices into the same Tailscale account**, and note the host machine's Tailscale IP (`100.x.x.x`).
   If you use a proxy TUN mode (such as Clash/Mihomo), add `100.64.0.0/10` to its bypass/direct rules.

2. **Enable the receiver port on the host machine**: Change `ZOTERO_BRIDGE_BIND` in the MCP config to `"0.0.0.0:23125"`, and restart the MCP client for it to take effect.
   Then allow inbound TCP port `23125` through the firewall using an elevated PowerShell session:

   ```powershell
   New-NetFirewallRule -DisplayName "Zotero Bridge MCP Receiver" -Direction Inbound -Protocol TCP -LocalPort 23125 -Action Allow
   ```

3. **Configure push on the reading device**: In Zotero on your Mac, open **Settings → Zotero Bridge** and fill in three fields:
   - `Device name`: A device name, e.g., `Mac`
   - `Remote push URL`: `http://<host-Tailscale-IP>:23125/context`
   - `Remote Bearer token`: The contents of `~/.zotero-bridge/token` on the host machine

   Click **Test Push** (this saves automatically and trims whitespace / strips any extra `Bearer ` prefix); it is ready once the status shows `Connected`. From then on, `device="auto"` automatically follows the currently active device based on real page-turn / text-selection timestamps.

If you do not use Tailscale, you can instead use `relay/` (Cloudflare Worker relay) or a synced-directory JSON file (the plugin's `Sync file path` setting plus the host environment variable `ZOTERO_BRIDGE_SYNC_FILES`) as needed.

## MCP Tools & Development Commands

| Tool | Description |
|---|---|
| `zotero_get_live_context` | Get the current paper, page number, text selection, selected annotations, and page text; supports specifying `device` or automatically following the active device. |
| `zotero_navigate_quote` | Jump to a specific page and precisely highlight the quoted source text, returning a `zotero://` link. |
| `zotero_save_rich_note` | Create rich-text/Markdown notes with support for tables and base64 PNG figures. |
| `zotero_bridge_status` | Check local plugin connectivity, HTTP receiver status, and known devices. |

```bash
# Package the plugin, outputting dist/zotero-bridge.xpi
python plugin/build.py

# Run plugin and relay tests
node tests/test_bridge_vm.js
node tests/test_relay.mjs

# Run MCP tests and static checks
cd mcp-server && uv run --no-sync python -m unittest discover -s tests -v
uvx ruff check mcp-server/src mcp-server/tests
```

## License

[MIT](LICENSE)
