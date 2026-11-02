# AGENTS.md — game-buddy

- 仓库职责：L4D2 实时战况陪玩字幕（SourceMod 数据源 + tkinter 桌面端 + TTS 连麦循环）。
  视觉原型在 python-tools/game_buddy（截图+VLM），本仓库是它的结构化数据继任者，**不用视觉监控游戏**。
- AI 全部走工作助手 chat-proxy `http://127.0.0.1:8787/api/chat`
  （`plainCompletion+noMemoryInject`，默认带 `provider=zcode` → 智谱 GLM-5.3-Flash，
  key 在工作助手「AI 模型 Key 设置」页填 / `.local/zcode-config.json`）。本仓库不存密钥。
- 双游戏：L4D2（SourceMod→JSON 文件）+ 怪猎世界（app/mhw_reader.py，ctypes 只读内存，
  特征码来自 HunterPie/longinus 的 monster-hunter-world.yaml，大版本更新后失配要同步该文件）。
  队友伤害等需要远程调游戏函数的项不做。
- AI 输出固定两行（中文字幕 + 「日：」日语朗读），split_reply 拆分；字幕等语音读完才关。
- 退出游戏不提示（on_offline 传 None），进游戏的开播提示保留。
- TTS：`gsv-tts-lite` 8790 `/speak`（服务端播完才返回=读完信号）→ GPT-SoVITS api_role 9880 `/ttsrole` → Windows SAPI 兜底。
- 改完必须：`cd app && python selftest.py` 全绿再算完。
- SourceMod 插件改动用 `install_l4d2.py` 重编译安装（游戏在 G 盘 SteamLibrary，路径写死在 config.json，别提交）。
- 随工作助手启动：ts-assistant `t.ps1` 末尾有拉起块（端口 8796 已占则跳过），动启动链要两边同步。
- 每小时上下文重置在 `aiclient.py`；连麦循环（读完→读战况→继续说）在 `main.py` 的 voice_done 链，别把它改成定时轮询。
- 闲时看一眼（`idle_cam`）：游戏离线时每 N 分钟用 ts-assistant 简易机器人板的转头摄像头拍一张（`app/camera.py`，板端 `http://192.168.1.50:8080`，接口正本 `<url>/info`：/snap /move /status），走和 auto_chat 同一条 `("autochat", ...)` 任务 → `_autochat_call` → 直连 GLM 视觉 → 字幕+朗读+8797 记录。板子单任务固件：工作助手页面推流时 /snap 503 busy，照常跳过；偶发半路断连（IncompleteRead）`snap_b64` 自带一次重试。不要改成直连板子 /stream 抓帧。
