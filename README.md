# Zotero Bridge (`zotero-bridge`)

用 **任意 MCP 兼容 Agent + 无界面 Zotero 插件 Zotero Bridge (`Zotero 7+` / `11`) + `zotero-bridge-mcp`（4 个工具）+ `zotero-cli` + 通用 Skills** 替代笨重的侧边栏聊天插件。

Replace heavy sidebar chat plugins with **any MCP-compatible agent + a tiny headless Zotero bridge plugin (`Zotero Bridge`) + `zotero-bridge-mcp` (4 tools) + `zotero-cli` + lightweight agent-agnostic skills** — no extra Zotero MCP server required.

- **通用、Agent 无关 / Universal & agent-agnostic**：适用于任何支持标准 MCP（stdio）的客户端（如 Claude Desktop、Claude Code、Codex、Cursor、Windsurf 等），不绑定特定 IDE 或 Agent 品牌。
- **单轨架构 / Single-track stack**：实时上下文与跳转/富文本笔记走 `zotero-bridge-mcp`（4 个工具），文献检索、元数据、全文、批注与写入走 `zotero-cli`。无需安装或配置任何额外的 Zotero MCP 服务。
- **本机零开销 / Local-only zero overhead**：未配置 `remotePushUrl` / `syncFilePath` 时插件不启动任何轮询定时器（0 后台轮询 CPU）；未配置 `ZOTERO_BRIDGE_BIND` 时 MCP 不绑定任何 HTTP 监听端口。
- **Cross-device live context (optional)**：另一台电脑上的 Agent 可通过 Tailscale 直连推送、Cloudflare Worker 中继或同步文件夹读取 **Mac/Windows** 上的阅读上下文（反向亦可）。跨设备能力完全保留，仅在配置后启用。
- **Quote-exact `zotero://` citations**：点击 `zotero://open-pdf/...?page=N&quote=...` 可跳到对应页并按字符流矩形精确高亮原文（支持短中文引文、群组库 `groups/<groupID>`）。
- **本仓库绝不自动修改 Zotero profile 或自动安装 XPI**；所有插件安装/升级均手动在 Zotero 插件管理器完成。

---

## 1. 目录结构 / Layout

```text
zotero-agent/
├── dist/zotero-bridge.xpi            # 构建产物（v0.3.0）/ built XPI
├── plugin/                           # 插件源码 + build.py
│   ├── manifest.json                 # name: Zotero Bridge, id: zotero-bridge@zotero-agent, MV2, Zotero >= 7.0
│   ├── bootstrap.js                  # Zotero bootstrap lifecycle
│   ├── bridge.js                     # 上下文 / 缓存 / 引文高亮 / Markdown表格与富文本笔记 / 推送
│   ├── prefpane.xhtml, prefpane.js   # Zotero Settings -> Zotero Bridge 设置面板
│   ├── icon.svg
│   └── build.py                      # stdlib Python，node --check + 打包 XPI
├── mcp-server/                       # zotero-bridge-mcp (Python, stdio MCP + --receiver-only)
│   ├── pyproject.toml, uv.lock
│   ├── src/zotero_bridge_mcp/{__init__,__main__,core,server}.py
│   └── tests/test_bridge_mcp.py
├── relay/                            # 可选 Cloudflare Worker 中继 / optional CF Worker relay
│   ├── worker.js
│   └── wrangler.toml
├── skills/
│   ├── zotero-cli/SKILL.md           # 精简行为规则（命令与参数一律查 --help）
│   └── zotero-research/SKILL.md      # 极简学术阅读工作流
└── README.md
```

## 2. 架构与端口 / Architecture & Ports

| 端口 / 路径 | 位置 | 用途 / Purpose |
|---|---|---|
| `127.0.0.1:23119/zotero-bridge/*` | Zotero 内置本地服务器（仅回环） | `GET /zotero-bridge/health`, `GET /zotero-bridge/context`（支持 `includePageText`/`maxChars`）, `POST /zotero-bridge/navigate`, `POST /zotero-bridge/note` |
| `ZOTERO_BRIDGE_BIND`（默认不监听） | `zotero-bridge-mcp` HTTP 接收器（需 Bearer token） | `POST /context` 接收远端推送，`GET /health`、`GET /context` |
| `~/.zotero-bridge/` | 共享磁盘状态目录 | `token`（自动生成持久令牌）、`remote-contexts.json`（原子写 + 有限重试） |

**本机模式（默认）**：不设置 `ZOTERO_BRIDGE_BIND`（或设为 `off` / `none`）时不启动 HTTP 接收器；插件也不启动 900ms 轮询，只在被调用时即时读取上下文，并对页文本做 50 页 LRU 缓存（英文词间空格与段落换行完整保留）。

**跨设备模式（配置了 `ZOTERO_BRIDGE_BIND` 后）**：显式设置 `ZOTERO_BRIDGE_BIND=0.0.0.0:23125`（或 `--bind`、或单独常驻运行 `zotero-bridge-mcp --receiver-only`）即可接收远端推送。多进程同时遇到 `EADDRINUSE` 时会优雅共享同一个 `remote-contexts.json`（带 mtime/size 内存缓存与零锁缺失文件快速路径）和 `token`。

---

## 3. 构建与测试 / Build & Test

前置条件 / Prerequisites:
- Python 3.10+、`uv`。
- Node.js 可选（`build.py` 检测到 `node` 时自动对所有 JS 执行 `node --check`）。
- 本机已安装 `zotero-cli` 并位于 `PATH`（`zotero-cli --help` 可正常输出即可；skill 会自动通过 `--help` 发现参数）。

```bash
# 构建 XPI 到 dist/zotero-bridge.xpi（v0.3.0）
python plugin/build.py

# 运行测试（在 mcp-server 目录下）
cd mcp-server
uv sync --python 3.11
uv run --python 3.11 python -m unittest discover -s tests -v
uv run --python 3.11 --with pytest pytest -q
```

---

## 4. 安装 / 升级 Zotero 插件 / Install the Zotero Plugin

> **升级说明（Upgrade note — 从 `v0.2.0` 升级）**：`v0.3.0` 起扩展 ID 变更为 `zotero-bridge@zotero-agent`（旧版 `v0.2.0` 使用的是带旧产品前缀的 `<legacy>-bridge@zotero-agent` 扩展 ID），且本地端点从旧前缀迁移到了 `/zotero-bridge/*`。**从 `v0.2.0` 升级的用户请务必在 Zotero Plugins 中先卸载旧扩展（或在安装 `dist/zotero-bridge.xpi` 之后立即卸载旧扩展）**，避免两个不同 ID 的插件同时挂载同名协议钩子。同时请检查 `zotero-bridge-mcp` 状态目录已切换至 `~/.zotero-bridge`（如需沿用旧的跨设备令牌或 `remote-contexts.json`，可设置 `ZOTERO_BRIDGE_STATE_DIR` 指向旧目录或手动迁移文件）。

**中文：**
1. 构建或取得 `dist/zotero-bridge.xpi`。
2. 打开 Zotero（7 至 11 均可，已在 Zotero 11.0 验证）→ **工具 (Tools) → 插件 (Plugins / Add-ons)**。
3. 点击右上角齿轮图标 → **从文件安装附加组件… (Install Add-on From File…)**，选择 `dist/zotero-bridge.xpi`。如提示重启请重启 Zotero。（若机器上存在 `v0.2.0` 旧扩展，请先卸载它。）
   > 兼容性说明：本插件 `strict_min_version: "7.0"`、`strict_max_version: "*"`。注意 Zotero 11 的 `parseManifest()` 强制要求 `applications.zotero` 下同时存在 `id`、`update_url`、`strict_max_version` 三个字段。本包 `update_url` 使用保留域名占位，不会拉取外部更新。
4. 确认 Zotero 本地 HTTP 服务已开启（`设置 → 高级 → 允许其他程序与 Zotero 通信`）。
5. 验证：`curl http://127.0.0.1:23119/zotero-bridge/health` 应返回 `{"ok": true, "version": "0.3.0", ...}`。
6. 纯本机使用到此即可，**无需在插件设置里填任何推送项**；只有跨设备同步时才打开 **Zotero 设置 → Zotero Bridge** 配置。

**English:**
1. In Zotero 7+ (including Zotero 11), go to **Tools → Plugins → ⚙️ → Install Add-on From File…** and pick `dist/zotero-bridge.xpi`. (If upgrading from `v0.2.0`, uninstall the old legacy extension in Plugins.)
2. Verify `http://127.0.0.1:23119/zotero-bridge/health` returns `{"ok": true, "version": "0.3.0", ...}`.
3. For local-only use no plugin settings are needed. For cross-device use open **Zotero Settings → Zotero Bridge** to set device name, push URL/token, and sync-file path.

---

## 5. 在任意 MCP 客户端中注册 `zotero-bridge-mcp` / Register the Bridge MCP in Any MCP Client

只需注册 **`zotero-bridge-mcp` 这一个 MCP**，再配合命令行工具 **`zotero-cli`** 即可覆盖全部场景。

- Windows 推荐命令（已 `uv sync` 后直接用 venv 可执行文件）：
  `D:\Projects\ltc-zotero-agent\zotero-agent\mcp-server\.venv\Scripts\zotero-bridge-mcp.exe`
- macOS / Linux：
  `/path/to/zotero-agent/mcp-server/.venv/bin/zotero-bridge-mcp`
- 也可用：`uv run --directory <repo>/mcp-server --python 3.11 zotero-bridge-mcp`

在任何支持标准 MCP 的客户端（Claude Desktop / Claude Code `.mcp.json`、Cursor、Windsurf 及其他兼容客户端的 MCP 设置）中，使用标准 `mcpServers` JSON 片段：

纯本机使用示例（不监听任何端口、零后台接收开销）：

```json
{
  "mcpServers": {
    "zotero-bridge-mcp": {
      "command": "D:\\Projects\\ltc-zotero-agent\\zotero-agent\\mcp-server\\.venv\\Scripts\\zotero-bridge-mcp.exe",
      "args": [],
      "env": {
        "ZOTERO_BRIDGE_LOCAL_URL": "http://127.0.0.1:23119"
      }
    }
  }
}
```

macOS / Linux 示例：

```json
{
  "mcpServers": {
    "zotero-bridge-mcp": {
      "command": "/path/to/zotero-agent/mcp-server/.venv/bin/zotero-bridge-mcp",
      "args": [],
      "env": {}
    }
  }
}
```

需要接收远端推送时加上 `"ZOTERO_BRIDGE_BIND": "0.0.0.0:23125"`（和 `"ZOTERO_BRIDGE_TOKEN"`，也可留空使用 `<state>/token` 文件里的自动生成令牌）。

TOML 风格配置的客户端（如 Codex `config.toml`）：

```toml
[mcp_servers.zotero-bridge-mcp]
command = 'D:\Projects\ltc-zotero-agent\zotero-agent\mcp-server\.venv\Scripts\zotero-bridge-mcp.exe'
args = []
```

`zotero-bridge-mcp` 提供 4 个工具（紧凑、无重复字段的扁平 JSON）：
1. `zotero_get_live_context(device="auto", include_page_text=True, max_page_chars=4000)` — 返回当前打开 PDF、页码（`pageIndex` 0-based 与 `pageNumber` 1-based）、`selectionText`（选中文本，换页/超时自动失效）、选中批注、`currentPageText`（最长 `max_page_chars` 字符，范围 0–16000）及 `source`。单设备时不附带冗余 `devices` 列表；多设备时附带 `devices` 摘要。
2. `zotero_navigate_quote(attachment_key, page, quote="", device="auto", group_id="")` — 目标为本地（或未配置远端同步的本地 `auto`）时 **1 次 HTTP 调用**直达本地跳转并高亮（`page` 必须是 `>=1` 的整数）；始终返回 `link` 和 `quoteLink`（群组库用 `group_id` 生成 `groups/<id>/...` 链接）。
3. `zotero_save_rich_note(html_or_markdown, parent_item_key="", collection_key="", images=None)` — 在本地 Zotero 创建笔记并内嵌 base64 PNG 图片（支持 `{{image:N}}` 定位与 Markdown 表格）。保存前会先校验图片 base64 与 `collectionKey` 有效性。
4. `zotero_bridge_status()` — 报告本地插件连通性（`localZotero.error` 区分 `404 plugin not installed` / `ConnectionRefused` / `Timeout`）、接收器绑定状态、令牌路径（脱敏）与已知设备。`/health` 失败时不再重复探测 `/context`。

> 页码约定：`page` / `pageNumber` / `?page=N` 都是 **1-based**；`pageIndex` 是 **0-based**；`pageLabel` 是 PDF 印刷页码标签。

---

## 6. Mac → Windows 跨设备自动同步 / Optional Mac Auto-Push Setup

原理：Mac 的 Zotero 插件在配置了 `remotePushUrl` 或 `syncFilePath` 后才会开启事件 + 轻量轮询（500ms 防抖），将实时上下文推送到接收器或原子写入共享文件。未配置时零轮询。

以下三种方式任选（也可组合）：

### 方式 1：Tailscale 直连（最快、零第三方依赖）

- **Windows**：在运行 Agent 的 `zotero-bridge-mcp` `env` 中设 `"ZOTERO_BRIDGE_BIND": "0.0.0.0:23125"`（或单独常驻运行 `zotero-bridge-mcp --receiver-only`）。防火墙放行 Tailscale 网段 TCP `23125`。
- **Mac Zotero → 设置 → Zotero Bridge**：
  - `Device name`: `Mac`
  - `Remote push URL`: `http://<Windows的Tailscale-IP>:23125/context`
  - `Remote Bearer token`: Windows 上 `~/.zotero-bridge/token` 的内容（或与 `ZOTERO_BRIDGE_TOKEN` 一致）
  - 点击 **Test Push**，返回 `status: 200` 即成功。
- Windows 端调 `zotero_get_live_context(device="auto")` 会按 `updatedAt` 仲裁最近活跃设备，也可 `device="Mac"` 显式指定。

### 方式 2：Cloudflare Worker Relay（纯公网 HTTPS）

- 部署（在 `relay/` 目录下）：
  ```bash
  cd relay
  npx wrangler kv namespace create CONTEXT_KV
  # 把输出的 id 填入 wrangler.toml 取消注释的 [[kv_namespaces]]
  npx wrangler secret put RELAY_TOKEN
  npx wrangler deploy
  ```
  不绑定 KV 时 `worker.js` 也能用内存 Map 运行，但多 isolate 内存不共享，正式使用建议绑定 KV。
- **Mac Zotero → Zotero Bridge 设置**：`Remote push URL` 填 `https://<your-worker>.workers.dev/context`，`Remote Bearer token` 填 `RELAY_TOKEN`。
- **接收端 `zotero-bridge-mcp` 的 `env` 追加**（纯拉取 relay 时无需绑定本机接收端口）：
  ```json
  {
    "ZOTERO_BRIDGE_RELAY_URL": "https://<your-worker>.workers.dev/context",
    "ZOTERO_BRIDGE_RELAY_TOKEN": "<与 RELAY_TOKEN 相同的值>"
  }
  ```

### 方式 3：同步文件夹（OneDrive / iCloud / Syncthing）

- **Mac Zotero → Zotero Bridge 设置**：`Sync file path` 填两台电脑同步目录中的绝对路径（每次上下文变化原子写入 JSON）。
- **接收端 `zotero-bridge-mcp` 的 `env` 追加**：
  `"ZOTERO_BRIDGE_SYNC_FILES": "D:/path/to/zotero-context-mac.json"`（多个文件用英文逗号分隔）。

---

## 7. 点击 `zotero://` 链接与精确高亮 / Clickable Links & Quote Highlighting

- 标准链接（任何机器原生支持）：
  `[Author 2023, p.8](zotero://open-pdf/library/items/<ATTACHMENT_KEY>?page=8)`
  群组库使用 `zotero://open-pdf/groups/<groupID>/items/<ATTACHMENT_KEY>?page=8`。
- 带精确引用高亮的链接（由本插件本地解析）：
  `zotero://open-pdf/library/items/<ATTACHMENT_KEY>?page=8&quote=...`
  本插件 hook 了 `ZoteroProtocolHandler` 的 `zotero://open-pdf`、`zotero://open` 以及主窗口 `ZoteroPane.loadURI`：带 `quote` 时在目标页 ±1 页做归一化匹配（中文 >=4 字、拉丁 >=6 字即可匹配），并用字符流包围盒并集高亮原文；匹配不到仍跳转到指定页。也支持 `zotero://zotero-bridge/open?attachmentKey=<KEY>&page=N&quote=...` 直接跳转。插件停用/热升级时会完整恢复原始 hook 与标记，重载后可再次正常挂载。

---

## 8. 安装通用 Skills / Install Agent-Agnostic Skills

本仓库只提供两个极轻量 skill（合计不到 40 行），只讲行为与判断，不枚举 CLI 参数，也不绑定特定 Agent 产品：

- `skills/zotero-cli/SKILL.md`（<=15 行）：让 agent 用 `zotero-cli --help` 自助发现命令参数，解析时加 `--json` 并检查 `ok`；公式/图表/表格用 `--format image` 看图核对；破坏性操作先确认。
- `skills/zotero-research/SKILL.md`（<=25 行）：仅使用 `zotero-bridge-mcp` + `zotero-cli` 的阅读路由（何时取上下文、何时跳过重读、页码与 quote 链接规范，以及速读/精读/提假设/跨篇对比深度指引）。

将这两个目录复制到你所用 Agent 的 skills 目录（例如通用 `~/.agents/skills/`，或客户端自己的 skills 目录）：

**Windows PowerShell**:
```powershell
$src = "D:\Projects\ltc-zotero-agent\zotero-agent\skills"
$agentsSkills = "$HOME\.agents\skills"
New-Item -ItemType Directory -Force $agentsSkills | Out-Null
Copy-Item -Recurse -Force "$src\zotero-cli" "$agentsSkills\"
Copy-Item -Recurse -Force "$src\zotero-research" "$agentsSkills\"
```

**macOS / Linux**:
```bash
SRC="/path/to/zotero-agent/skills"
mkdir -p ~/.agents/skills
cp -R "$SRC/zotero-cli" "$SRC/zotero-research" ~/.agents/skills/
```

复制后重启你的 Agent 会话，让它重新发现 skills（更新时建议先清空旧的同名 skill 目录再复制）。

---

## 9. 环境变量速查 / `zotero-bridge-mcp` Environment Variables

| 变量 | 默认值 | 说明 |
|---|---|---|
| `ZOTERO_BRIDGE_BIND` | 未设置（不监听） | HTTP 接收器监听地址；显式设为 `0.0.0.0:23125` 或 `127.0.0.1:23125` 开启；设为 `off`/`none` 强制关闭 |
| `ZOTERO_BRIDGE_TOKEN` | 自动生成并持久化到 `<state>/token` | 接收器 Bearer 认证令牌 |
| `ZOTERO_BRIDGE_STATE_DIR` | `~/.zotero-bridge` | 状态、令牌、共享 JSON 所在目录 |
| `ZOTERO_BRIDGE_LOCAL_URL` | `http://127.0.0.1:23119` | 本地 Zotero 插件端点前缀 |
| `ZOTERO_BRIDGE_RELAY_URL` | 空 | Cloudflare relay 根地址或 `.../context` 地址 |
| `ZOTERO_BRIDGE_RELAY_TOKEN` | 回退到 `ZOTERO_BRIDGE_TOKEN` | 拉取 relay 用的 Bearer 令牌 |
| `ZOTERO_BRIDGE_SYNC_FILES` | 空 | 逗号分隔的同步 JSON 文件绝对路径 |

CLI 运行模式：
- `zotero-bridge-mcp`（无参数）：启动 stdio MCP 服务器；仅当配置了 `ZOTERO_BRIDGE_BIND`（非 off）时才启动后台 HTTP 接收器。
- `zotero-bridge-mcp --receiver-only [--bind host:port]`：只在前台常驻运行 HTTP 接收器（未指定 `--bind` 和环境变量时默认绑定 `0.0.0.0:23125`）。

## 10. 安全说明 / Security Notes

- Zotero 自身的 `23119` HTTP 服务器只监听 `127.0.0.1`。
- 跨设备接收器（`23125`）默认关闭；显式开启后所有接口（含 `/health`、`/context`）均强制校验 `Authorization: Bearer <token>`，且 socket 超时为 10 秒。不要把 `23125` 直接暴露到公网（公网用 Cloudflare Worker HTTPS + token）。

## 11. English Quick Setup

1. **Build**: run `python plugin/build.py` → produces `dist/zotero-bridge.xpi` (v0.3.0). Run `cd mcp-server && uv sync --python 3.11`.
2. **Install plugin**: in Zotero 7+ (Windows/Mac) → **Tools → Plugins → ⚙️ → Install Add-on From File…** → select `dist/zotero-bridge.xpi`. If upgrading from the legacy `v0.2.0` extension, uninstall that old extension in Plugins. Check `curl http://127.0.0.1:23119/zotero-bridge/health` returns `"version": "0.3.0"`.
3. **Register `zotero-bridge-mcp` in your MCP client**: add command `mcp-server/.venv/Scripts/zotero-bridge-mcp.exe` (Windows) or `mcp-server/.venv/bin/zotero-bridge-mcp` (macOS/Linux) to your client's `mcpServers` config. For local-only use no `ZOTERO_BRIDGE_BIND` is needed (zero open ports). Use `zotero-cli` from the shell for library search/metadata/fulltext/annotations.
4. **Optional Mac → Windows sync**: set `ZOTERO_BRIDGE_BIND="0.0.0.0:23125"` on the receiving machine and `remotePushUrl` / `remoteToken` (or `syncFilePath`, or relay URL) in Mac **Zotero → Settings → Zotero Bridge**.
5. **Skills**: copy `skills/zotero-cli` and `skills/zotero-research` into `~/.agents/skills/` (or your agent's skills directory). Both skills use only `zotero-bridge-mcp` + `zotero-cli`.
6. **Verify**: `python plugin/build.py` and `cd mcp-server && uv run --python 3.11 python -m unittest discover -s tests -v`.
