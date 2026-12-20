# Agents Board

本地 Claude Code Agent 状态看板：浏览本机所有 agent（交互式 / 后台 / 看板托管）的状态与输出，并可通过看板下发命令。

## 启动

```bash
cd /root/agents-board
python3 server.py
```

默认只监听 `127.0.0.1:8787`，API 需要访问 token（首次启动自动生成在
`data/board_token.txt`）。打开看板：

```bash
TOK=$(cat /root/agents-board/data/board_token.txt)
echo "http://127.0.0.1:8787/?token=$TOK"
```

也可以把页面打开后再按提示输入 token（会存到浏览器 localStorage）。

### 通过宿主机的静态预览服务访问（例如 `http://127.0.0.1:5502/agents-board/index.html`）

当前会话的 board server 在 Docker 容器里，而 `:5502` 是宿主机上的静态文件服务（只支持 GET/HEAD）。
页面会自动探测实时 API（`127.0.0.1:8787`、`localhost:8787`、本机 IP:8787、`172.17.0.2:8787`）：

- 任一 API 地址可连通：实时模式，完整只读 + 下发命令 + 新建/停止 managed agent。
- 全部不可连通：自动降级为 **静态快照模式**，读取同目录 `data/public/agents.json` 和
  `data/public/out/*.json`（server 每 1.5s 自动导出）。状态、输出正常显示并自动刷新，
  但只能查看，不能下发命令/新建 agent。
- 想通过 `:5502` 页面下发命令，需要在浏览器侧让 8787 可访问，例如：
  `ssh -L 8787:172.17.0.2:8787 <user>@<宿主机>`，或宿主机做端口映射，
  然后打开 `http://127.0.0.1:8787/?token=<token>`。

可选环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `AGENTS_BOARD_HOST` | `127.0.0.1` | 监听地址；改成 `0.0.0.0` 可局域网访问（请配合 token） |
| `AGENTS_BOARD_PORT` | `8787` | 端口 |
| `AGENTS_BOARD_TOKEN` | 自动生成 | 覆盖 `data/board_token.txt` 中的 token |
| `AGENTS_BOARD_CLAUDE_HOME` | `/root/.claude` | Claude Code 配置/会话目录 |
| `AGENTS_BOARD_ALLOW_PROC_TOKENS` | 关闭 | 见下文「给已有 session 下发命令」 |

## 页面功能

- **状态总览**：统计全部 agent 数、活跃 / 空闲 / 等待阻塞 / Managed / Background。
- **左侧列表**：每个 agent 一张卡片（状态灯、名字、类型、模型/pid、最近输出、cwd、更新时间），支持搜索与过滤。
- **右侧详情**：元数据、状态详情、后台任务 timeline、转录消息（User / Agent / 工具调用摘要）、自动刷新与自动滚动。
- **下发命令**：底部输入框，`Enter` 发送，`Shift+Enter` 换行（兼容中文输入法组合状态，不会误发送）。
- **附件/图片**：支持点击 📎、拖拽文件到页面、或在输入框粘贴图片。文件上传到 `data/uploads/`（上限 25MB），随消息发送：
  - managed agent：图片作为 base64 image content block 发送，同时附带文件路径文本
  - 已有 interactive session：把 `[附件] 文件名: 路径` 拼进消息文本，由 agent 用文件工具读取
  - 上传需要页面能访问 8787 API；上传的图片可在对话气泡中显示缩略图
  - 发送文本超过约 4KB（或预览日志通道编码后超限）会自动保存为 `message-<时间>.md` 附件，消息正文改为提示 agent 读取该文件
- **关闭 Agent**：详情页右上角可关闭 agent（managed 停止进程；interactive 向进程发送 SIGTERM；background 调用 `claude stop` / `claude rm`），点击前有确认框。
- **中断当前回复**：managed agent 运行中可点「⏸ 中断」，通过 stream-json `control_request`（`subtype: interrupt`）停止当前回合但保留进程；已有 interactive session 的 messaging socket 不支持中断，请用「关闭 Agent」或在终端按 Esc。
- **权限确认**：managed agent 在 manual 等模式下触发工具授权时，CLI 会发出 `control_request / can_use_tool`；看板在卡片与详情区显示待授权工具和输入，点「允许」/「拒绝」后通过 stdin `control_response` 回复并继续推进。已有交互式 session 的终端权限弹窗仍需要在终端选择。
- **/btw 监工**：详情页点「💬 监工」打开侧边只读对话面板；为每个 agent 维护独立 `claude-oc` 监工进程（上下文取主对话最近可见文本，仅开放 Read/Grep/Glob 只读工具），不会修改主 agent transcript，也不会给主 agent 发消息。监工记录持久化到 `data/btw/<hash>.json`，支持清空；5502 静态预览通过 `data/public/btw/*.json` 和预览日志通道工作。
- **新建 Agent**（右上角）：启动一个由看板托管的 Claude Code stream-json 会话，可多轮对话、查看输出、停止进程。
- **Board 总览**：点击左上角 logo 回到全部 agent 最近输出列表。

## Agent 类型与命令通道

1. **managed（看板托管）**
   - 由「新建 Agent」创建，统一通过 `/usr/local/bin/claude-oc` 启动：
     `claude-oc -p --input-format stream-json --output-format stream-json --verbose --permission-mode <mode>`
     （即 OpenCode Go + 默认 `deepseek-v4.1-flash`；也可在表单里填其它 OpenCode Go 模型）。
   - 会话启动环境会去掉 `CLAUDE_CODE_*` 会话变量，避免混入当前 server 所属 session。
   - 命令直接写入 stdin，支持多轮对话。
   - 权限模式可选：`auto`（默认）、`acceptEdits`、`manual`、`dontAsk`、`plan`。
   - 输出与消息日志保存在 `data/managed/<id>.jsonl`。

2. **interactive / background（已有 session，默认只读）**
   - 状态来自 `claude agents --json --all`，并结合 `/root/.claude/sessions/*.json` 与 `/root/.claude/jobs/*/` 的 state/timeline。
   - 输出通过读取该 session 的转录文件尾部（按文件大小/mtime 缓存），不会修改 session。
   - **给已有 session 下发命令**需要该 session 的本地 Claude Code messaging socket 认证：
     - 方式 A：在 `data/tokens.json` 中填写 `{"<pid>": "<peerToken>", "<sessionId>": "<peerToken>"}`（建议 `chmod 600`）。
     - 方式 B（当前已启用）：`AGENTS_BOARD_ALLOW_PROC_TOKENS=1` 启动 server 时，server 会读取
       `~/.claude/sessions/<pid>.<hash>.key` 中的 `peerToken`（认证 messaging socket），
       并保留 `/proc/<pid>/environ` 的 `CLAUDE_CODE_MESSAGING_TOKEN` 作为备选。
     - 发送协议：UDS 上依次发送 `{"type":"auth","token":...}` 与
       `{"type":"user","message":{"role":"user","content":"<text>"}}`。
     - 拿到 token 且 session 的 messaging socket 存活时，看板通过 UDS 发送
       `{"type":"auth","token":...}` + `{"type":"user","message":...}`。
   - 不满足条件时看板仍可正常查看该 session，发送按钮禁用并在输入框下方说明原因。

## HTTP API

所有 `/api/*`（除 `/api/health`）都需要请求头 `X-Board-Token: <token>` 或 `?token=<token>`。

- `GET /api/agents` — 全部 agent 列表（含状态、最近输出摘要、`canSend`/`sendHint`）。
- `GET /api/agent?key=<key>&limit=160` — 指定 agent 的消息与 timeline。
- `POST /api/agents/send` — `{"key": "...", "text": "..."}` 下发命令。
- `POST /api/agents/spawn` — `{"name","cwd","model","permissionMode","prompt"}` 新建 managed agent。
- `POST /api/agents/stop` — `{"key": "managed:..."}` 停止 managed agent。
- `POST /api/board/post` — `{"source","text"}` 按行追加到 `data/feed.jsonl`。
- `GET /api/health` — 健康检查（无需 token）。

## 安全说明

- 默认只绑定 loopback 且强制 token；服务以 root 运行（读取 `/root/.claude` 需要），board 文件属主为 `marshalji`。
- 不提供 `bypassPermissions` 选项；managed agent 使用所选权限模式（默认 `auto`）。
- 默认不会读取其他进程的 `/proc/<pid>/environ`，只有显式设置 `AGENTS_BOARD_ALLOW_PROC_TOKENS=1` 才会这样做。
