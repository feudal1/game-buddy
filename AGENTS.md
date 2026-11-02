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
- TTS：`gsv-tts-lite` 8791 `/infer`（本进程播放 WAV）→ GPT-SoVITS api_role 9880 `/ttsrole` → Windows SAPI 兜底。game-buddy 独立启动脚本负责 8791；工作助手不再代启动。
- 改完必须：`cd app && python selftest.py` 全绿再算完。
- SourceMod 插件改动用 `install_l4d2.py` 重编译安装（游戏在 G 盘 SteamLibrary，路径写死在 config.json，别提交）。
- game-buddy 的开机启动与工作助手分开：本仓库 `register-boot-task.ps1` 注册计划任务「游戏陪玩-开机启动」，`-Test` 试跑，`-Unregister` 取消；不注册的电脑不会因为 ts-assistant 启动而拉起陪玩。`start-on-boot.ps1` 同时守护 8796 game-buddy 和 8791 gsv-lite；`start_game_buddy.bat` 仍是手动入口。不要再把 game-buddy 启动块放回 ts-assistant `t.ps1` 或 `start-on-boot.ps1`。
- 每小时上下文重置在 `aiclient.py`；连麦循环（读完→读战况→继续说）在 `main.py` 的 voice_done 链，别把它改成定时轮询。
- 闲时看一眼（`idle_cam`）：游戏离线时每 N 分钟用 ts-assistant 简易机器人板的转头摄像头拍一张（`app/camera.py`，板端 `http://192.168.1.50:8080`，接口正本 `<url>/info`：/snap /move /status），走和 auto_chat 同一条 `("autochat", ...)` 任务 → `_autochat_call` → 直连 GLM 视觉 → 字幕+朗读+8797 记录。板子单任务固件：工作助手页面推流时 /snap 503 busy，照常跳过；偶发半路断连（IncompleteRead）`snap_b64` 自带一次重试。不要改成直连板子 /stream 抓帧。
- 转头限速：固件 `/move` 的 speed 单位是 °/s（duration=span/speed，int，最小 1），**用户要求 ≤5°/s**，`camera.move` 默认 5、`idle_cam.speed` 可调，客户端超时按最坏 180° 行程算（5°/s → 46s），别用固定短超时掐断。手动触发入口 8796 `{"cmd":"idle_look"}` → `_idle_cam_look("manual")`，不看游戏在线状态。
- 闲时倒计时状态：`self._idle_next_at / _idle_busy / _idle_gap` 在 main，经 `autoshots.set_status_provider` 暴露为 8797 `GET /api/idle-cam`（CORS *），ts-assistant 任务栏条「AI看摄像头」徽章读它（经 chat-proxy `/api/game-buddy/idle-cam` 透传）。拍到就把 next_at 推到 now+gap（手动看过也重计时）；busy 从拍照持续到 `_autochat_call` 回复/失败（label==IDLE_CAM_LABEL 时 finally 清）。
- TTS 8791（gsv-tts-lite，`python-tools/gsv_lite.bat`）由本仓库独立 `start-on-boot.ps1` 拉起；config `tts.provider=gsv` 时排查无声先 `netstat` 看 8791。
- AI陪玩总开关 `ai_buddy`（2026-11-02）：任务栏「AI陪玩」按钮 → chat-proxy `/api/game-buddy/ai-buddy` → 8796 `{"cmd":"ai_buddy","on":...}` → `_set_ai_buddy`，关 = `_auto_chat_loop` 和 `_idle_cam_loop` 整轮跳过（热键/手动 idle_look 照常）；用 `config.save_key` 只回写这一个键，**别用 `config.save(cfg)`**（会把合并后的全部默认值写进 config.json，以后改默认值不生效）。
- 自动巡视自适应频率（`app/cadence.py` 纯计算 + `auto_chat_adaptive` 参数）：游戏内每轮截屏 + `_auto_cam_snap` 摄像头拍座位（镜头不转，6s 超时，失败冷却 `CAM_RETRY_SEC`）；提示词明确只标注用户本人、衣物不算人，`「人：有/无/不确定」` 独立标签，不从台词内容推标签；`_autochat_call_inner` 里 `split_seen_marker` 抽掉标签（不进字幕/朗读）后仅有/无调 `cadence.observe`。摄像头原图与布尔标签、`person_label_source/model` 落 `autoshots/history.json`，`GET /api/person-labels` 按模型统计；不要拿旧台词文本回填标签，误标样本先用 GLM 重新核验并标记来源。
- 人员标签收集：游戏内相机巡视将游戏截图+座位图一起送视觉 GLM；离线自动 idle_cam 先做仅标签调用，判无人即跳过闲聊，但仍重置下一次 idle 时间；判有人/不确定才继续陪聊。prompt 必须写清「椅背衣服不是人」，标签只认独立 `人：有/无/不确定` 行，绝不能从正文“衣服/椅子”推。`autoshots.record(... person_img_b64/person_present/person_label_source/person_label_model)` 保存座位原图和显式标签；不确定 source=`glm_maybe` 单列待复核；`/api/person-labels` 有人/无人计数，逐模型拆分，每类目标 200。旧 `history.json` 里仅有台词/旧图片的记录**都未标注**，不要反推回填。
- 视觉主模型额度 fallback：`DirectGLM` 只在主端点明确额度耗尽（HTTP 429 的 “5 小时使用上限” 等）时发送相同图文到 `fallback_api`。当前主模型额度恢复后优先主模型。Luna fallback 目前仅在 ignored 本机 `app/config.json` 留配置；Wawazz 当前账户实测 `gpt-6.1-luna` HTTP 404（无渠道），不往代码/文档放任何 API key。
- FiveM AI 陪玩人物口（`app/aiped.py`，2026-11-02）：HTTP `127.0.0.1:8809 /aiped/state`，fivem-ai-ped 仓库的 Lua 资源直连（协议见该仓库 AGENTS.md）。对话走 `BuddyBrain`（与手动文字对话共享人设+记忆），回复里的「动：[...]」行抽成游戏指令回传，字幕/津风朗读复用 ui+speak_q 队列（字幕 sub_id 从 1_000_000 起与 main 错开）。事件驱动节流：玩家说话必答、受伤 8s 限频、无事件 45s 自主一句，空转不调 LLM。8796 是无响应裸口，**别把 aiped 挂上去**；8798 被别的 pythonw 服务轮换占用，也**别用**。
- 临时测试脚本 `import main` 时 `log()` 会写真实 `app/game_buddy.log`，测完删掉测试行（或先把 `main.log` 换成空函数）。
