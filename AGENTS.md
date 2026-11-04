# AGENTS.md — game-buddy

- 2026-11-04：游戏人物控制正本迁至 `E:\code\game-dev`：`fivem/` 是 FiveM Lua，`gta5-story/` 是 ScriptHookV 单机 ASI。两者复用 8809 协议；`context.source=gta5-story` 标识故事模式，任务栏 wake_source 同步返回。LLM 请求期间即使心跳暂时超过 10 秒，Ctrl+Alt+G 仍交给人物，避免掉回普通陪聊。构建/原生动作及 HTTP 自测见 game-dev README。
- GTA5 剧情阅读：`app/aiped.py` 在游戏状态心跳在线时约每 10 秒做一次静默截图文字识别；去重后滚动保留最多 48 条/15 分钟，并将最近剧情流提供给正常人物对话。过场期间 game-dev ASI 保留只读心跳、移除同伴并丢弃过场动作。没有独立 OCR 引擎，使用现有视觉模型识别可见文字；不可辨认的字幕不能猜。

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
- 闲时看一眼（`idle_cam`）：游戏离线时到点用 ts-assistant 简易机器人板的转头摄像头拍一张（`app/camera.py`，板端 `http://192.168.1.50:8080`，接口正本 `<url>/info`：/snap /move /status），走和游戏里巡视同一条 `("autochat", ...)` 任务 → `_autochat_call` → 直连 GLM 视觉 → 字幕+朗读+8797 记录。周期不再固定，和游戏里巡视共用 `buddy_cadence` 一条间隔（见下）。板子单任务固件：工作助手页面推流时 /snap 503 busy，照常跳过；偶发半路断连（IncompleteRead）`snap_b64` 自带一次重试。不要改成直连板子 /stream 抓帧。
- 转头限速：固件 `/move` 的 speed 单位是 °/s（duration=span/speed，int，最小 1），**用户要求 ≤5°/s**，`camera.move` 默认 5、`idle_cam.speed` 可调，客户端超时按最坏 180° 行程算（5°/s → 46s），别用固定短超时掐断。手动触发入口 8796 `{"cmd":"idle_look"}` → `_idle_cam_look("manual")`，不看游戏在线状态；也是 ZCode skill **`look-camera`**（AI 会话里说「看摄像头/看看我在干嘛」触发）：正本在仓库 `skill/look-camera/SKILL.md`，装在 `~/.agents/skills/look-camera/`（改正本后要拷过去才生效），走 chat-proxy `POST /api/game-buddy/idle-look`、8787 没跑时直连 8796 兜底。
- 机器人省电休眠联动（2026-11-03，`idle_cam.game_sleep` 默认开）：游戏启动 → 板子休眠（熄屏+释放摄像头+WiFi modem sleep，固件 /sleep），游戏退出 → 唤醒（/wake）；独立于 AI陪玩开关（`gb-robot-sleep` 线程，main.py `_robot_sleep_loop`）：游戏状态连续 2 轮（40s）一致才动手，每 20s 拿板子 /status 的 asleep 纠偏（板子重启过/手动动过也能拉回），不通或失败退避 5 分钟、成功后缓冲 2 分钟。游戏里巡视**不碰摄像头**（2026-11-03 起调频靠对话，板子整场休眠到退出）；「看一眼」（手动/自动）都会先唤醒（`_robot_ensure_awake`），游戏里手动看一眼拍完自动睡回去；板子推流中拒绝休眠（503）等下一轮。板子掉线=状态读不到（None），只退避不刷日志。旧固件没有 /sleep（404）= 先更新固件（ts-assistant AGENTS.md「省电休眠」）。
- AI陪玩状态：`self._last_look_at / _next_look_at / _idle_busy / cadence` 在 main，`_buddy_status` 经 `autoshots.set_status_provider` 暴露为 8797 `GET /api/idle-cam`（CORS *）→ `{ai_buddy, game_online, busy, patrol_enabled, idle_enabled, gap_sec, activity, next_at, last_seen, person_labels}`；ts-assistant 任务栏条「AI陪玩」「活跃度」「AI看摄像头」三个徽章读它（经 chat-proxy `/api/game-buddy/idle-cam` 透传）。拍到就 `_last_look_at=now` + `_reschedule()`（手动看过也重计时）；busy 从拍照持续到 `_autochat_call` 回复/失败（label==IDLE_CAM_LABEL 时 finally 清）。
- 统一节奏（2026-11-02 定稿，`app/cadence.py` 纯计算 + config `buddy_cadence`）：**游戏里巡视和闲时看一眼共用 `self.cadence` 一条间隔、一个 `_buddy_loop` 线程**（到点看 `_game_online()` 决定走 `_patrol_once` 还是 `_idle_cam_look("auto")`）。规则：**挡位内**（高/中/低，config `buddy_activity_level`，默认 medium）「有」÷2、「没有」×2（仍受 `min_gap_sec`=60 / `max_gap_sec`=43200 夹逼，不出挡）、「第一次」变化（有↔没有、开机首次）直接回到 `pivot_sec`=1200=20 分钟、用户主动说话（`_user_spoke`）= 立即 `observe(True)`；不确定/没拍到 `observe(None)` 不调。**「有/没有」的来源（2026-11-03）：游戏里巡视不拍摄像头，靠对话调频——`_patrol_once` 每轮开头按 `_user_spoke_recently`（这轮间隔里 `_user_spoke` 有没有触发过，喂完即清）给 `_observe_presence(True/False)`；闲时（游戏离线）仍用转头摄像头的人在不在喂**。**2026-11-03 全距「自动」挡已移除（配置旧值 "auto" 按中挡处理）：第一次变化（游戏里=说话↔没说话，闲时=摄像头有↔没有人）时，`_observe_presence` / `_user_spoke` 用 `cadence.is_first_change` 判断并自动把挡位切到中挡**（先切挡再 observe，正好回 20 分钟；落盘 + 字幕提示），手动选的挡保留到下一次自动切换。开机起始 = pivot。`auto_chat_minutes` / `idle_cam.minutes` **数值只当开关（>0=开）**。下次到点 = `_last_look_at + cadence.gap`，由 `_observe_presence` 每次调频后 `_reschedule()` 重算（间隔一变立即生效）；闲时拍照失败第一次 `_reschedule(retry_in=120)`。
- TTS 8791（gsv-tts-lite，`python-tools/gsv_lite.bat`）由本仓库独立 `start-on-boot.ps1` 拉起；config `tts.provider=gsv` 时排查无声先 `netstat` 看 8791。
- AI陪玩总开关 `ai_buddy`（2026-11-02）：任务栏「AI陪玩」按钮 → chat-proxy `/api/game-buddy/ai-buddy` → 8796 `{"cmd":"ai_buddy","on":...}` → `_set_ai_buddy`，关 = `_buddy_loop` 整轮跳过（热键/手动 idle_look 照常）；用 `config.save_key` 只回写这一个键，**别用 `config.save(cfg)`**（会把合并后的全部默认值写进 config.json，以后改默认值不生效）。
- 人身标签喂节奏：**只有闲时看一眼拍座位照打标签**（2026-11-03 起游戏里巡视不拍摄像头，也不产标签）；提示词明确只标注用户本人、衣物不算人，`「人：有/无/不确定」` 独立标签，不从台词内容推标签；`_autochat_call_inner` 里 `split_seen_marker` 抽掉标签（不进字幕/朗读）后 `adaptive=True` 的任务（闲时看一眼）仅有/无调 `_observe_presence`；闲时先做仅标签调用判无人时直接 `_observe_presence(False)` 并跳过闲聊。摄像头原图与布尔标签、`person_label_source/model` 落 `autoshots/history.json`，`GET /api/person-labels` 按模型统计；不要拿旧台词文本回填标签，误标样本先用 GLM 重新核验并标记来源。
- 人员标签收集：离线自动 idle_cam 先做仅标签调用，判无人即跳过闲聊，但仍重置下一次 idle 时间；判有人/不确定才继续陪聊（游戏里巡视已不拍摄像头，不再产游戏内标签样本）。prompt 必须写清「椅背衣服不是人」，标签只认独立 `人：有/无/不确定` 行，绝不能从正文“衣服/椅子”推。`autoshots.record(... person_img_b64/person_present/person_label_source/person_label_model)` 保存座位原图和显式标签；不确定 source=`glm_maybe` 单列待复核；`/api/person-labels` 有人/无人计数，逐模型拆分，每类目标 200。旧 `history.json` 里仅有台词/旧图片的记录**都未标注**，不要反推回填。
- 视觉主模型额度 fallback：`DirectGLM` 只在主端点明确额度耗尽（HTTP 429 的 “5 小时使用上限” 等）时发送相同图文到 `fallback_api`。当前主模型额度恢复后优先主模型。Luna fallback 目前仅在 ignored 本机 `app/config.json` 留配置；Wawazz 当前账户实测 `gpt-6.1-luna` HTTP 404（无渠道），不往代码/文档放任何 API key。
- FiveM AI 陪玩人物口（`app/aiped.py`，2026-11-02）：HTTP `127.0.0.1:8809 /aiped/state`，fivem-ai-ped 仓库的 Lua 资源直连（协议见该仓库 AGENTS.md）。对话走 `BuddyBrain`（与手动文字对话共享人设+记忆），回复里的「动：[...]」行抽成游戏指令回传，字幕/津风朗读复用 ui+speak_q 队列（字幕 sub_id 从 1_000_000 起与 main 错开）。事件驱动节流：玩家说话必答、受伤 8s 限频、无事件由每次回复的「等：秒数」决定下次发言（30～3600 秒，缺省 180 秒），空转不调 LLM。Ctrl+Alt+G 的 manual 文字在人物心跳 10 秒内在线时入 aiped 队列，随下一次心跳走同一对话/动作回包；离线走原陪聊。8796 是无响应裸口，**别把 aiped 挂上去**；8798 被别的 pythonw 服务轮换占用，也**别用**。
- 临时测试脚本 `import main` 时 `log()` 会写真实 `app/game_buddy.log`，测完删掉测试行（或先把 `main.log` 换成空函数）。
