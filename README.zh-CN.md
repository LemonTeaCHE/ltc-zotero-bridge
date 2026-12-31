# Zotero Bridge

[English](./README.md) | 简体中文

## 简介

无 UI 的 Zotero 7+ 桥接插件（`Zotero Bridge`）与 4 工具通用 MCP Server（`zotero-bridge-mcp`），让任意支持 MCP 的 Agent 自动感知你当前正在看的文献、页码与划词（支持多设备自动跟随最近活跃端），并支持原文高亮跳转与插图笔记。文献检索、全文阅读与批注管理配合 `zotero-cli` 使用。

### 与其他 Zotero AI 方案的区别

| 方案类型 | 代表项目 | 特点 | 局限 |
|---|---|---|---|
| **外部库级 MCP** | `zotero-mcp`、`ZotSeek` 等 | 通过本地数据库 / API 提供完整的文献检索与读写工具 | 无法感知 Zotero 当前打开的 PDF、页码与未批注划词；挂几十个工具较占上下文 |
| **Zotero 侧边栏插件** | `Zotero Agent`、Zotero GPT、PapersGPT 等 | 直接在 Zotero 侧边栏内对话，原生感知当前阅读页 | 绑定 Zotero 窄侧边栏界面，难以与外部 ADE（如 Codex、Claude Code、Cursor、Orca、T3 Code）或本地写作/代码工作区联动 |
| **插件内嵌全套 MCP** | `cookjohn/zotero-mcp` 等 | 在插件内部暴露整套库读写 MCP | 主要面向单机本机场景，缺少跨设备推送与多端活跃仲裁 |
| **本项目（`ltc-zotero-bridge`）** | `Zotero Bridge` + `zotero-bridge-mcp` + `zotero-cli` | 无 UI 插件 + 4 工具轻量 MCP 专注实时焦点、划词与原文高亮跳转，检索与批注配合 `zotero-cli`；支持远程 ADE + 本地 Zotero 跨设备阅读并自动跟随活跃端 | 不内置聊天界面，需配合支持 MCP 与 Shell 的外部 Agent 使用 |

## 前置依赖

- **Zotero 7+**：在「设置 → 高级」勾选「允许此计算机上的其他应用程序与 Zotero 通信」。
- **Python 3.11+** 与 [`uv`](https://docs.astral.sh/uv/)。
- **`zotero-cli`**（来自 [`zotero-mcp-server`](https://github.com/54yyyu/zotero-mcp)）：

  ```bash
  uv tool install "zotero-mcp-server[pdf]"
  ```

  本项目**只依赖其中的 `zotero-cli`**，其附带的外部 MCP 服务（`zotero-mcp serve`）**无需启用、可彻底关闭**；Agent 只需挂载本仓库自带的 `zotero-bridge-mcp`。

  若需本地写入（批注/笔记/标签），首次执行一次 `zotero-mcp authorize-local`（一次性授权命令，不启动 MCP 服务）。

## 快速开始（本机使用）

### 复制给 Agent 一键配置

```text
请先定位仓库 https://github.com/LemonTeaCHE/ltc-zotero-bridge.git，并完整阅读其中的 README.zh-CN.md。
请按 README 的「快速开始（本机使用）」路径帮我完成本机安装，并在需要我手动操作时清晰引导我：
1. 安装依赖与 `zotero-cli`（注意：只使用 `zotero-cli`，不要注册或挂载上游 MCP 服务），并按 README 配置好 `zotero-bridge-mcp` 与仓库内技能（必要时提醒我重启客户端）。
2. 引导我在 Zotero 7+ 中开启本地 API，并安装仓库插件（xpi）。
3. 按 README 验证插件健康检查，并调用 `zotero_get_live_context` 实测能读取我当前打开的文献与页码，通过后告诉我配置完成。
```
### 手动安装

1. **安装插件**

   在 Zotero 中打开「工具 → 插件 → 齿轮 → 从文件安装附加组件」，选择 `dist/zotero-bridge.xpi`。
   终端执行 `curl http://127.0.0.1:23119/zotero-bridge/health`（Windows PowerShell 可用 `Invoke-RestMethod http://127.0.0.1:23119/zotero-bridge/health`），返回包含 `ok: true` 即生效（Zotero 11 本地服务器默认拦截浏览器直访）。

2. **安装桥接 MCP**

   ```bash
   cd mcp-server && uv sync
   ```

3. **在 Agent 中配置 `zotero-bridge-mcp`**

   将下面配置加入客户端的 `mcpServers`（把 `command` 换成仓库实际路径；本机使用保持 `ZOTERO_BRIDGE_BIND: "off"`，不监听额外端口）：

   - Windows：`D:\path\to\ltc-zotero-bridge\mcp-server\.venv\Scripts\zotero-bridge-mcp.exe`
   - macOS：`/path/to/ltc-zotero-bridge/mcp-server/.venv/bin/zotero-bridge-mcp`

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

4. **安装技能**

   将 `skills/zotero-bridge` 复制到你的 Agent 技能目录。在仓库根目录执行一行命令：

   macOS / Linux：

   ```bash
   mkdir -p ~/.agents/skills && cp -R skills/zotero-bridge ~/.agents/skills/
   ```

   Windows PowerShell：`New-Item -ItemType Directory -Force "$HOME/.agents/skills" | Out-Null; Copy-Item -Recurse -Force skills/zotero-bridge "$HOME/.agents/skills/"`


## 跨设备同步（如 Mac 阅读 → Windows 宿主机）

应用场景：在通过 Codex 等官方应用程序，或 Orca、T3 Code 等第三方 ADE 远程控制另一台宿主机（如 Windows）的同时，又在当前本地电脑（如 Mac）的 Zotero 中阅读同步论文，让宿主机上的 Agent 自动实时感知你正在看哪篇、哪页及划选内容。

### 复制给 Agent 一键配置

```text
请先定位仓库 https://github.com/LemonTeaCHE/ltc-zotero-bridge.git，并完整阅读其中的 README.zh-CN.md。
请先判断你当前运行在【宿主机】还是【阅读端】（不确定就问我），按 README 的「跨设备同步」Tailscale 路径配置你这一侧（按需完成依赖、`zotero-cli`、MCP 与技能、接收端口/防火墙放行，只挂载 `zotero-bridge-mcp` 不挂载上游 MCP），需要另一端配合的步骤请明确告诉我。
引导我完成两端 Tailscale 登录与网段代理绕过（直连），以及 Zotero 插件安装、本地 API 开启和推送设置，并点击 **Test Push** 确认成功。
最后调用 `zotero_get_live_context(device="auto")` 实测能自动读取阅读端实时页码与划词（可让我翻页或选中一句话再验证一次），全部通过后告诉我跨设备链路已打通。
```
### 手动配置

默认走 **Tailscale 直连推送**，3 步跑通：

1. **两端登录同一 Tailscale 账号**，记下宿主机的 Tailscale IP（`100.x.x.x`）。
   若开启了代理 TUN（如 Clash/Mihomo），将 `100.64.0.0/10` 加入排除/直连规则。

2. **宿主机开启接收端口**：将 MCP 配置中的 `ZOTERO_BRIDGE_BIND` 改为 `"0.0.0.0:23125"`，重启 MCP 客户端生效。
   并用管理员 PowerShell 放行防火墙 TCP `23125`：

   ```powershell
   New-NetFirewallRule -DisplayName "Zotero Bridge MCP Receiver" -Direction Inbound -Protocol TCP -LocalPort 23125 -Action Allow
   ```

3. **阅读端填写推送**：在 Mac 的 Zotero 打开「设置 → Zotero Bridge」，填写三项：
   - `Device name`：设备名，如 `Mac`
   - `Remote push URL`：`http://<宿主机Tailscale-IP>:23125/context`
   - `Remote Bearer token`：宿主机 `~/.zotero-bridge/token` 文件里的内容

   点 **Test Push**（会自动保存并去空格/去除多余 `Bearer ` 前缀），状态显示 `Connected` 即完成。之后 `device="auto"` 会按真实翻页/划词时间自动跟随当前活跃设备。

如不使用 Tailscale，也可按需改用 `relay/`（Cloudflare Worker 中继）或同步目录 JSON（插件 `Sync file path` + 宿主机环境变量 `ZOTERO_BRIDGE_SYNC_FILES`）。

## MCP 工具与开发命令

| 工具 | 说明 |
|---|---|
| `zotero_get_live_context` | 获取当前文献、页码、划词、选中批注与页面文本，支持 `device` 指定或自动跟随设备。 |
| `zotero_navigate_quote` | 跳转到指定页码并精确高亮原文引文，返回 `zotero://` 链接。 |
| `zotero_save_rich_note` | 创建富文本/Markdown 笔记，支持表格与 base64 PNG 插图。 |
| `zotero_bridge_status` | 检查本地插件连通性、HTTP 接收器状态与已知设备。 |

```bash
# 打包插件，输出 dist/zotero-bridge.xpi
python plugin/build.py

# 运行插件与中继测试
node tests/test_bridge_vm.js
node tests/test_relay.mjs

# 运行 MCP 测试与静态检查
cd mcp-server && uv run --no-sync python -m unittest discover -s tests -v
uvx ruff check mcp-server/src mcp-server/tests
```

## License

[MIT](LICENSE)
