---
name: opencode-dispatch
description: 把开发/查仓库/跑命令类任务派给本机 OpenCode（opencode-dashboard 8819 里进程内跑的真 OpenCode 会话）并取回中文总结。当用户说「让 OpenCode 去做 / 派给 OpenCode / 交给 OpenCode 跑 / 用 OpenCode 看看这个问题 / 开个 OpenCode 会话改这个」等，或当前代理不适合自己动手、需要换一个干净上下文的编程代理时使用。
---

# 调用本机 OpenCode

OpenCode 的宿主是 `E:\code\opencode-dashboard`（`@opencode/sdk` 在进程内托管 OpenCode，端口 **8819**）。
在 8819 建的会话是**真的 OpenCode 会话**：会读工作目录的 `AGENTS.md` 和技能，也能在
工作助手「OpenCode」页里看到、续聊、看 tok/s 与成本。

## 0. 先确认服务在线

```bash
curl -s --max-time 3 http://127.0.0.1:8819/api/health
# {"ok":true,...,"defaultDirectory":"E:\\code","defaultModel":""}
```

没起就拉（工作助手 chat-proxy 的同一入口，会自己等它就绪）：

```bash
curl -s -X POST http://127.0.0.1:8787/api/opencode-dashboard
```

chat-proxy 也没起时直接后台起：`node E:/code/opencode-dashboard/server.mjs`
（工作目录 `E:/code/opencode-dashboard`，日志 `.local/opencode-dashboard.log`）。

## 1. 建会话并发任务（一步）

```bash
curl -s -X POST http://127.0.0.1:8819/api/sessions \
  -H "Content-Type: application/json" \
  -d '{"directory":"E:/code","title":"陪玩派遣：查 xxx","text":"<自包含的任务全文>"}'
```

- `directory` = 任务仓库/主仓库路径（默认 `E:/code`，它按那里的 AGENTS.md 干活）。
- `text` 会立刻作为首条提示发出去，接口 1~2 秒就返回（不等做完）。
- 返回 `{"session":{"id":"ses_..."},"accepted":{...}}`，记下 `session.id`。
- 想指定模型就加 `"model":"opencode-go/deepseek-v4.1-flash"`（`供应商/模型`，与页面同一套 key）；
  不传 = dashboard 默认模型。
- `agent` 可省略；权限按本机 OpenCode 配置走。

## 2. 轮询到本轮结束

```bash
curl -s http://127.0.0.1:8819/api/sessions/<sessionID>
```

- 跑的时候 `status == "working"`；结束时 `status` 变 `ended`/`failed`/`interrupted`，
  且顶层出现 `outcome`（`succeeded`/`failed`/`interrupted`）或消息里出现 `kind:"idle"`。
  **刚建完那一瞬间 `status` 可能还是 `ended`**——要等 `outcome`/`idle` 才说明真跑完了。
- 正文在 `messages` 里最后一条 `role=="assistant"` 的 `parts`，取 `type=="text"` 的 `text` 拼起来；
  `parts` 里还有 `tool`/`reasoning`，别当正文念。
- 超时或用户叫停：`curl -s -X POST http://127.0.0.1:8819/api/sessions/<sessionID>/cancel`。

## 3. 不想自己写轮询

- 任意 MCP 客户端：gamebuddy MCP 工具 **`opencode_task`**
  （`{"task":"自包含任务","cwd":"E:/code","timeout_sec":600}`，同步等结果返回中文总结）。
- 陪玩 AI（game-buddy 的 BuddyBrain）：在回复末尾写 `<opencode>任务描述</opencode>`，
  后台跑完会收到（OpenCode回报）再用口语转述；标签不显示不朗读。

## 注意

- **每次都是全新干净会话**，看不到调用方的对话——任务必须自包含：用户原话、仓库路径、现象、目标。
- 一句话说清结果：让它最后写「做了什么/结果/要不要后续」的中文口语总结，方便直接转述。
- 8819 只绑 `127.0.0.1`，只给本机代理用；远程/手机请走工作助手的 `/opencode-dashboard-proxy/`，别直连。
- 并发别开太多（陪玩侧上限 2 个），长任务优先检查是不是卡在权限或等输入。
