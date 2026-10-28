# game-buddy — 游戏陪玩字幕（L4D2 + 怪猎世界，无 Electron）

双游戏桌面陪玩：
- **求生之路2**：SourceMod 插件把杀敌/血量/章节等实时状态写成 JSON（事件级，精确）
- **怪猎世界（MHW）**：ctypes 只读进程内存（无注入），特征码来自 HunterPie/longinus，
  实时读大型怪物血量/耐力/讨伐数；游戏开着自动连接
- AI（GLM-5.3-Flash，经工作助手 chat-proxy）每段回复**中文字幕 + 日语朗读**（天津风
  GPT-SoVITS 微调，配方同 phil_video/tts_batch.py），**语音读完字幕才关**，读完自动读
  最新战况继续聊（连麦模式）

```
L4D2 本地服 ──(SourceMod 插件, 每2s+事件)──▶ game_buddy_state.json ─┐
                                                                   │+ MHW 进程内存(只读)
                                                                   ▼
                 app/main.py ──▶ chat-proxy /api/chat (provider=zcode → GLM-5.3-Flash)
                  │  字幕条: 中文行, 可拖动, 读完才关                  ↳ 两行输出: 中文+日：
                  │  Ctrl+Alt+G 文字对话（被占用自动换键）              ↓
                  │  Ctrl+Alt+B 框选截图直接问图(多模态)          app/tts_gsv_worker.py
                  └─ app/tts.py ────────────────────────────▶ (py -3.12, 天津风 GSV)
                     winsound/GSV-lite/api_role/SAPI 自动兜底    读完→voice_done→继续
```

## 安装（一次性）

1. 装 L4D2 数据源：仓库根目录 `python install_l4d2.py`
   （自动扫 Steam 库找到游戏，装 MetaMod:Source + SourceMod，编译插件，
   把状态文件路径写进 `app/config.json`；重跑安全，`--force` 强制重装）
2. 确认工作助手在跑（chat-proxy 8787）；开机随 ts-assistant `t.ps1` 自动拉起本应用，
   或双击 `start_game_buddy.bat`。

游戏内验证：控制台 `meta list` / `sm plugins list` 能看到 GameBuddyState；
`sm_gbstate` 打印当前计数。**只在单人/本地服加载，打官方匹配不加载，无 VAC 风险。**

## 使用

| 操作 | 效果 |
|------|------|
| Ctrl+Alt+G | 呼出输入窗，Enter 发给小悠（主动对话，AI 离线时等恢复后自动重试） |
| Ctrl+Alt+S | 框选屏幕区域，松开即直接让 AI 分析（想先配文字改 `snip_ask_text: true`） |
| 拖动字幕 | 移动位置（自动记忆） |
| 右键字幕 | 收起本条 |
| 输入 /quit | 退出应用 |

- 进入单人战役/本地服后小悠自动开播（连麦模式）；退出游戏自动停。
- 上下文每小时重置；战况数字每次现拼进 system，重置后依然"记得"今晚杀敌数。
- 游戏请用**无边框窗口化**，否则全屏独占时字幕显示不出来。

## 配置 `app/config.json`（不在 git 里，`app/config.py` 是默认值）

- `ai_provider`：`zcode`（默认）= 智谱 GLM-5.3-Flash，key 在工作助手「AI 模型 Key 设置」页填
- `hotkeys.input/snip`：两个热键（ctrl/alt/shift/key）
- `snip_ask_text`：`false`=框选后直接分析；`true`=先弹配文窗
- `tts.provider`：`auto`(默认) / `gsv`(8790 lite) / `gsvrole`(9880 api_role) / `sapi` / `off`
- `speak_loop.mode`：`always`=读完接着聊（默认）；`off`=只在战况事件时说话
- `min_auto_interval_sec`：事件吐槽最小间隔；`context_reset_minutes`：上下文重置周期

外部程序推字幕：往 `127.0.0.1:8796` 发 UTF-8，纯文本或 `{"cmd":"show","text":"..."}`。

## 开发自测

```bash
cd app && python selftest.py     # 无头：假状态文件 + 假 chat-proxy 全管线
```

依赖：Python 3.10+（tkinter/winsound 标准库）+ Pillow（仅截图用）。
TTS 与视觉共用工作助手侧的模型与密钥，本仓库不含任何密钥。

## 已知边界

- 战况事件里特感击杀（special_down）只计数不触发说话（太频繁），里程碑/坦克/女妖/倒地等才说。
- chat-proxy 不在线时字幕提示一次，之后每 30s 自动重试，恢复后自动继续。
- MHW/老滚5/辐射4/生化危机4 的数据源是后续计划（见仓库 issue/README 更新）。
