# game-buddy — 游戏陪玩字幕（L4D2 + 怪猎世界 + GTA5，无 Electron）

三游戏桌面陪玩。**默认模式（ai_mode=buddy）**：热键/文字唤起先进陪玩 AI
（BuddyBrain supervisor，chat-proxy 回退链）；仓库开发/监控类任务由它自行用 `<devin>` 标签
派给后台 Devin CLI 子代理，完成后再用人设口语转述：
- **Ctrl+Alt+G**：统一文字对话入口，窗口内可滚动、复制双方历史，发送后保持打开，Esc 收起。历史保存在本机 `app/chat_history.jsonl`（不提交），重启加载最近 1000 条；从本版本起开始记录。FiveM 陪玩人物在线时，文字随下一次心跳交给人物，支持上车/跟随等动作，回复显示字幕并朗读；否则沿用普通陪聊入口。
- FiveM 人物每次回复会自行选择下次主动发言的等待时间（30～3600 秒，无有效值时默认 180 秒）；主动对话不受等待时间限制。F9 游戏内输入仍可使用。
- FiveM 用户对话（Ctrl+Alt+G/F9）默认附带新截图；自主发言距上次回复超过 180 秒时也附图，较短间隔不重复截图。截屏失败时继续文字对话。
- GTA5 剧情模式使用 `E:\code\game-dev\gta5-story` 的 ScriptHookV ASI，同样接入上述对话/截图/语音/唤醒链路；单机用 Ctrl+Alt+G，F10 生成人物/归队、F11 开关人物。
- **Ctrl+Alt+B**：框选截图 → 连图一起发给陪玩 AI 分析；长文字输入也会自动附当前画面

游戏监控照常（L4D2 事件文件 / MHW 只读内存 / GTA5 .asi 状态文件）。需要连麦循环时
把 `speak_loop.mode` 改 `always`。`ai_mode=zcode/swe` 是 legacy 直连 CLI 模式，
会绕过陪玩 AI supervisor，因此不会触发 `<devin>` 派遣。

```
L4D2 本地服 ──(SourceMod 插件)──▶ game_buddy_state.json ─┐
GTA5 故事模式 ─(SHV .asi 插件)──▶ game_buddy_state_gta5.json ─┤
                                                        │+ MHW 进程内存(只读)
                                                        ▼
Ctrl+Alt+G/B ──▶ app/main.py ──[ai_mode=buddy]─▶ BuddyBrain / chat-proxy 回退链
                                                  （中文字幕+日：）→ 天津风 GSV 朗读
                                                  └─<devin>任务</devin>─▶ devin.exe acp 后台执行
legacy: ai_mode=zcode ─▶ node zcode.cjs；ai_mode=swe ─▶ devin.exe acp（绕过 supervisor）
游戏在线时 ─(游戏里巡视)─▶ 全屏截图 + 摄像头拍座位 ─▶ GLM 视觉 → 字幕+朗读，第三行「人：有/无」
游戏离线时 ─(闲时看一眼)─▶ 转头摄像头 192.168.1.50:8080/snap ─▶ GLM 视觉 → 字幕+朗读+记录页
          两条共用一条自适应间隔：看到你 ÷2（最快 1 分钟）、没看到 ×2（最慢 12 小时）、
          第一次变化回 20 分钟、你主动说话 = 看到；任务栏「活跃度」显示当前多少分钟一次
任务栏「AI陪玩 开/关」─▶ chat-proxy ─▶ 8796 {"cmd":"ai_buddy"}：关掉后上面两条都停，热键照常
右上角「AI陪玩 M:SS」常驻小窗（overlay/）：游戏在跑且 AI陪玩开着时置顶显示刷新倒计时，退游戏自动隐藏
```

## 安装（一次性）

1. 装 L4D2 数据源：仓库根目录 `python install_l4d2.py`
   （自动扫 Steam 库找到游戏，装 MetaMod:Source + SourceMod，编译插件，
   把状态文件路径写进 `app/config.json`；重跑安全，`--force` 强制重装）
2. 装 GTA5 数据源（可选）：仓库根目录 `python install_gta5.py`
   （自动找 GTA V 增强版，装 ScriptHookV 本体+SDK，编译 `plugin/gta5_game_state.cpp`
   为 .asi 放游戏根目录，状态路径写进 `gta5.state_file`；`--uninstall` 一键还原）
3. 工作助手（chat-proxy 8787）可选；游戏陪玩**不依赖工作助手开机启动**，需要这台电脑自动陪玩时，注册独立任务：
   `powershell -ExecutionPolicy Bypass -File register-boot-task.ps1`
   （试跑加 `-Test`；不想这台电脑启动陪玩就不要注册，已注册则用 `-Unregister` 取消）。
   也可以随时双击 `start_game_buddy.bat` 手动启动。独立任务会同时拉起 game-buddy 和 gsv-lite TTS。

游戏内验证：控制台 `meta list` / `sm plugins list` 能看到 GameBuddyState；
`sm_gbstate` 打印当前计数。**只在单人/本地服加载，打官方匹配不加载，无 VAC 风险。**
GTA5：进故事模式后游戏根目录出现 `game_buddy_state_gta5.json` 且每秒刷新即通了；
**仅故事模式可用**（args.txt 关 BattlEye，进 GTA Online 会被 ScriptHookV 直接关游戏），
想上线上先 `python install_gta5.py --uninstall` 再重新打开 BattlEye。

## 使用

| 操作 | 效果 |
|------|------|
| Ctrl+Alt+G | 呼出输入窗，Enter 发给AI（主动对话，AI 离线时等恢复后自动重试） |
| Ctrl+Alt+S | 框选屏幕区域，松开即直接让 AI 分析（想先配文字改 `snip_ask_text: true`） |
| 拖动字幕 | 移动位置（自动记忆） |
| 右键字幕 | 收起本条 |
| 输入 /quit | 退出应用 |

- 进入单人战役/本地服后AI自动开播（连麦模式）；退出游戏自动停。
- 上下文每小时重置；战况数字每次现拼进 system，重置后依然"记得"今晚杀敌数。
- 游戏请用**无边框窗口化**，否则全屏独占时字幕显示不出来。

## 配置 `app/config.json`（不在 git 里，`app/config.py` 是默认值）

- `ai_mode`：`buddy`（默认）= 陪玩 AI supervisor，开发/监控任务由它派 Devin；`zcode`/`swe` = legacy 直连 CLI（不会走派遣）；`proxy` = buddy 旧名
- `ai_provider`：`zcode`（默认）= 智谱 GLM-5.3-Flash，key 在工作助手「AI 模型 Key 设置」页填
- `hotkeys.input/snip`：两个热键（ctrl/alt/shift/key）
- `snip_ask_text`：`false`=框选后直接分析；`true`=先弹配文窗
- `tts.provider`：`auto`(默认) / `gsv`(8790 lite) / `gsvrole`(9880 api_role) / `sapi` / `off`
- `speak_loop.mode`：`always`=读完接着聊（默认）；`off`=只在战况事件时说话
- `min_auto_interval_sec`：事件吐槽最小间隔；`context_reset_minutes`：上下文重置周期
- `ai_buddy`：AI陪玩总开关（默认 `true`）。`false` = AI 不主动说话（自动巡视 + 闲时看一眼都停），热键照常。
  工作助手任务栏「AI陪玩」按钮切换，切换后只回写 config.json 的这一个键（重启保持）
- `auto_chat_minutes`：游戏里巡视——游戏在线时全屏截图看一眼 + 主动说一句（0=关，>0=开；**数值不再表示周期**，周期由 `buddy_cadence` 统一自适应；主视觉模型先用智谱 GLM，额度耗尽才尝试备用模型）。每轮顺带拍用户座位，并明确要求视觉模型只标本人：椅背衣服、枕头、被子、背包不算人。标签独立于台词，只接受「人：有/无/不确定」；不确定不调频。游戏台词说到“衣服”或“没人”不作为训练标签。带摄像头图和明确标签（含来源/模型 ID）保存到陪玩记录。
- `buddy_cadence`：AI陪玩统一节奏（`app/cadence.py`，游戏里巡视和闲时看一眼共用一条间隔）：摄像头看到用户间隔 ÷2、没看到 ×2（2 的幂步伐），`min_gap_sec`=60（最快 1 分钟一次）/ `max_gap_sec`=43200（最慢 12 小时一次）/ `pivot_sec`=1200（「第一次」变化——看到↔没看到、开机首次——直接回到 20 分钟；也是开机起始间隔）。用户主动说话 = 看到。陪玩记录页 `GET http://127.0.0.1:8797/api/person-labels` 提供按模型的人/无人标签数、待复核数；每类 200 条才标记训练就绪。
- `fallback_api`：主视觉 GLM 明确返回额度/余额耗尽（含 429 的 5 小时使用上限）才使用备用端点；鉴权错误、网络错误和模型不可用都不冒充额度耗尽。密钥仅存 gitignored 的 `app/config.json`。Wawazz `gpt-6.1-luna` 当前实测返回“该组没有 Luna 渠道”，备用暂不可用；恢复渠道后会自动切换。
- `idle_cam`：闲时看一眼——**游戏离线时**到点用 ts-assistant 的转头摄像头（简易机器人板，`url` 默认 `http://192.168.1.50:8080`，接口清单看 `<url>/info`）拍一张，看看用户在干嘛 + 主动说一句；`angle` 设 0~180 则拍前先以 `speed` °/s（默认 5，慢转）转到该角度（null=镜头停哪拍哪）。同游戏里巡视一条链路、一条 `buddy_cadence` 间隔，记录页标签「闲时·摄像头」。启动后先等满一个间隔再拍；板子被工作助手页面推流占住（503 busy）2 分钟后重试一次。`minutes` 0=关、>0=开（**数值不再表示周期**）。**手动触发**：往 8796 发 `{"cmd":"idle_look"}`（不管游戏在不在线都拍）

外部程序推字幕：往 `127.0.0.1:8796` 发 UTF-8，纯文本或 `{"cmd":"show","text":"..."}`；`{"cmd":"idle_look"}` = 立刻用摄像头看一眼（看完重新计时）；`{"cmd":"ai_buddy","on":true|false}` = AI陪玩开/关（不带 on = 反转）。
AI陪玩状态：`GET http://127.0.0.1:8797/api/idle-cam` → `{ai_buddy, game_online, busy, patrol_enabled, idle_enabled, gap_sec, activity, next_at, last_seen, person_labels}`（放开跨域）。`gap_sec` = 当前多少秒主动看一次（两种模式共用），`next_at` = 下次到点 epoch（当前状态不会主动看时为 null），`activity` = `high`(≤5 分钟)/`medium`(≤40 分钟)/`low`/`off` 给任务栏配色。工作助手任务栏条右侧「AI陪玩」开关、「活跃度」（显示 gap 换算的分钟/小时）和「AI看摄像头」倒计时读它。

## 开发自测

```bash
cd app && python selftest.py     # 无头：假状态文件 + 假 chat-proxy 全管线
```

依赖：Python 3.10+（tkinter/winsound 标准库）+ Pillow（仅截图用）。
TTS 与视觉共用工作助手侧的模型与密钥，本仓库不含任何密钥。

## 已知边界

- 战况事件里特感击杀（special_down）只计数不触发说话（太频繁），里程碑/坦克/女妖/倒地等才说。
- chat-proxy 不在线时字幕提示一次，之后每 30s 自动重试，恢复后自动继续。
- GTA5 数据源仅故事模式；SHV 与游戏版本强绑定（本机 1.0.1158.16 vs SHV 官方 1158.13），
  游戏大补丁后若 `ScriptHookV.log` 报 unsupported，等 dev-c.com 更新 SHV 即可，插件不用改。
- 老滚5/辐射4/生化危机4 的数据源是后续计划（见仓库 issue/README 更新）。
