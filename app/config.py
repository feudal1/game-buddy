"""game-buddy 配置：默认值 + app/config.json 合并。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from characters import DEFAULT_CHARACTER, card as _character_card

CONFIG_PATH = Path(__file__).with_name("config.json")

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    # ai_mode：buddy = 默认 supervisor——用户对话先进陪玩 AI，由它决定是否派 Devin；
    #          proxy = 同 buddy 的旧名（走工作助手 chat-proxy 回退链）；
    #          zcode/swe = legacy 直连模式，唤起绕过陪玩 AI 直接进对应 CLI 新会话
    "ai_mode": "buddy",
    "zcode": {
        "cli": "D:/zcode/resources/glm/zcode.cjs",
        "cwd": "E:/code",  # ZCode 会话工作目录（主仓库，按它的 AGENTS.md 干活）
        "timeout_sec": 600,
    },
    "swe": {
        "cli": "D:/Devin/resources/app/extensions/windsurf/devin/bin/devin.exe",
        "cwd": "E:/code",  # Devin 会话工作目录（主仓库，读 AGENTS.md/.mcp.json）
        "model": "swe",
        "timeout_sec": 600,
    },
    # Devin/四足爬楼看守（app/devinwatch.py）：低频读 Devin sessions.db +
    # quadruped-stairs 训练日志/进程；停了先等 stop_grace_sec 排除换轮空档，
    # 再呼叫一次 Devin(SWE) 去检查并后台续训，Devin 失败时本地直接续跑兜底。
    # 冷却/每日上限防止烧额度；ts-assistant 也会常驻拉起独立看守进程。
    # 陪玩 AI 每轮 system 是否注入 Devin 看守近况 + 派遣规则，并解析 <devin> 标签。
    # false = 不进上下文、不派 Devin（没订阅时关；恢复订阅后改 true 即可）。
    "devin_buddy": {
        "context": True,
    },
    # 陪玩派 Cursor Agent（<cursor> 标签）；干活走本机 agent CLI + 套餐额度，不走 wawa 中转。
    "cursor_buddy": {
        "context": False,
        "cwd": "E:/code",
        "model": "composer-2.5-fast",
        "cli": "agent",
        "timeout_sec": 1800,
        "api_key_file": "",
    },
    # 陪玩派 DeepSeek Harness（<dsh> 标签）：中转 AI 选已有话题或新建，dsh acp 执行。
    # router=false 时跳过中转直接新建会话；patch 空 = app/dsh_acp_patch.yml。
    "dsh_buddy": {
        "context": True,
        "router": True,
        "node": "",
        "dsh_bin": "E:/code/ts-assistant/node_modules/@deepseek-ai/dsh/lib/bin.js",
        "patch": "",
        "cwd": "E:/code",
        "dsh_home": "",
        "task_timeout_sec": 1800,
        "topics_limit": 30,
        "router_provider": "",
        "router_model": "",
    },
    # 伊落玛丽表情包（<表情>开心</表情> 标签 → app/maristicker.py 用本机 Krea 2 画）
    # enabled=false 时不解析标签、不注入规则；auto_start=true 时 ComfyUI 没起自动拉起（冷启动 1~2 分钟）
    "mari_sticker": {
        "enabled": True,
        "comfy_url": "http://127.0.0.1:8199",
        "comfy_dir": "H:/ai/ComfyUI",
        "comfy_python": "H:/ai/venv/Scripts/python.exe",
        "out_dir": "C:/my_data/game_buddy/stickers",
        "timeout_sec": 300,
        "steps": 8,
        "auto_start": True,
        "transparent": True,
    },
    # plainCompletion 点名模型（如 wawa 的 gpt-6.1-terra）；空 = 供应商链默认，可能回退到 sol。
    "chat_model": "",
    "devin_watch": {
        "enabled": True,
        "auto_restart": True,
        "poll_sec": 60,
        "stop_grace_sec": 180,
        "launch_cooldown_sec": 3600,
        "max_launches_per_day": 3,
        "speak_events": True,
        "permission_mode": "smart",
    },
    # ts-assistant chat-proxy（buddy/proxy supervisor 模式用）
    "chat_url": "http://127.0.0.1:8787/api/chat",
    # 异步任务结果回传来源 QQ 私聊（qqbot_bridge 本地回传口）
    "qq_push_url": "http://127.0.0.1:8795/push",
    # 模型路由：free = 免费模型优先（chat-proxy 把 :free 上游排最前，免费全挂才走付费兜底，
    # 不走 zcode/GLM）；zcode = 智谱 GLM-5.3-Flash（key 在工作助手「AI 模型 Key 设置」页填）
    "ai_provider": "free",
    # 框选截图后是否弹配文窗；false = 框完直接让 AI 分析
    "snip_ask_text": False,
    # install_l4d2.py 会写入实际路径
    "state_file": "",
    "hotkeys": {
        # Ctrl+Alt+G：文字主动对话
        "input": {"ctrl": True, "alt": True, "shift": False, "key": "G"},
        # Ctrl+Alt+X：框选截图直接问（S 被常见软件占用，注册会失败）
        "snip": {"ctrl": True, "alt": True, "shift": False, "key": "X"},
    },
    "subtitle": {
        "font_size": 22,
        "show_seconds": 15,
        "x": None,  # None = 底部居中，拖动后记忆
        "y": None,
    },
    # 事件触发的自动吐槽最小间隔（秒）；主动说话（热键）不受限
    "min_auto_interval_sec": 180,
    # AI陪玩总开关：false = 不主动说话（自动巡视 + 闲时看一眼都停），热键照常。
    # 任务栏「AI陪玩」按钮经 8796 {"cmd":"ai_buddy","on":...} 切换，切换后只回写这一个键
    "ai_buddy": False,
    # 回忆模式（app/recall.py）：默认关。开 = 主动聊天会翻过去的对话记录挑话题，
    # 想翻旧记录时由陪玩 AI 自己用 <dsh> 派任务去让子代理读历史文件（不按关键词检索），
    # 并持续归档新对话；关 = 完全不读旧记录、不写归档。对话窗「回忆模式」勾选框 / 8796
    # {"cmd":"recall_mode","on":...} 切换，只回写 recall_mode 一个键。
    "recall_mode": False,
    # 息屏/锁屏联动（app/screenwatch.py）：显示器灭（超时息屏/息屏按钮/合盖）
    # 或锁屏 = 用户不在，主动陪玩整轮暂停（巡视/闲时看一眼/朗读/连麦续说，
    # 机器人板跟着休眠）；亮屏/解锁 30 秒后先看一眼恢复。false = 不管屏幕照常跑
    "screen_pause": True,
    # 自动巡视：游戏在线时全屏截图看一眼 + 主动说一句（0=关，>0=开；数值不再表示周期，
    # 周期由 buddy_cadence 统一自适应）。直连智谱 GLM（glm_api，能看图），回复上字幕 + 天津风朗读。
    # 每轮顺带用 idle_cam 的摄像头拍一张看用户在不在，喂给 buddy_cadence
    "auto_chat_minutes": 0,
    # AI陪玩统一节奏（app/cadence.py）：游戏里巡视和闲时看一眼共用一条间隔。
    # 摄像头看到用户 ÷2 加快（最快 min_gap_sec）、没看到 ×2 放慢（最慢 max_gap_sec）；
    # 「第一次」变化（看到↔没看到、开机首次）直接回到 pivot_sec；用户主动说话 = 看到。
    # 开机起始间隔 = pivot_sec；摄像头没拍到 / 标签不确定的轮次不调频率
    "buddy_cadence": {
        "min_gap_sec": 180,
        "max_gap_sec": 43200,
        "pivot_sec": 1200,
    },
    # 活跃度挡位（任务栏「活跃度」弹窗切换，8796 {"cmd":"activity","level":...}）：
    # high = 夹 1~5 分钟；medium = 夹 10~40 分钟；low = 夹 1~12 小时。
    # 挡位只限制自适应范围，摄像头看到/没看到的 ×2÷2 照走（app/cadence.py ACTIVITY_BANDS）。
    # 2026-11-03 全距「自动」挡已移除（旧值 "auto" 按中挡处理）：摄像头第一次看到/没看到人
    # 会自动把挡位切到中挡（main._observe_presence / _user_spoke）
    "buddy_activity_level": "medium",
    # 闲时看一眼：游戏离线时用转头摄像头拍一张，看看用户在干嘛 + 主动说一句（0=关，>0=开；
    # 数值不再表示周期，周期同样由 buddy_cadence 统一自适应）。
    # 和自动巡视同一条链路（直连 GLM 视觉 → 字幕+朗读 → 8797 记录页）。
    # url = ts-assistant 简易机器人板的 HTTP 地址；angle=null 表示保持镜头当前方向。
    # game_sleep = 游戏启动时让板子休眠省电（熄屏+释放摄像头+WiFi modem sleep），游戏退出时唤醒；
    # 联动调固件 /sleep /wake（旧固件 404 = 要先更新固件）。游戏里巡视不碰摄像头
    # （2026-11-03 起调频靠对话），整场休眠到退出。
    "idle_cam": {"minutes": 0, "url": "http://192.168.1.50:8080", "angle": None, "speed": 5, "game_sleep": True},
    # 闲时看一眼（游戏离线）AI 看哪里：{"type":"screen"}=整屏，
    # {"type":"window","hwnd":N,"exe":"x.exe","title":"t"}=某个应用窗口
    # （hwnd 只在本机当前会话有效，重开按 exe 找回同进程最大窗口）。
    # 对话窗（Ctrl+Alt+G）顶部下拉框切换；默认 Edge。
    "idle_watch": {"type": "window", "exe": "msedge.exe", "title": ""},
    "glm_api": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-5.3-flash",
        "key_file": "E:/code/ts-assistant/.local/zcode-config.json",
    },
    # 用户指定的 Luna 备用视觉端点；该账户若暂时没有 Luna 渠道，额度 fallback 会给出明确失败日志。
    "fallback_api": {"base_url": "https://wawazz.xyz/v1", "model": "gpt-6.1-luna", "api_key": ""},
    # 对话上下文多久重置一次（分钟）；战况数字每次现拼，重置不影响
    "context_reset_minutes": 60,
    # TTS：见 app/tts.py。auto = 天津风GSV推理子进程 → gsv-lite(8791) → api_role(9880) → SAPI 兜底
    # gsv_infer 配方同 phil_video/tts_batch.py（GPT e10 微调 + ProPlus 底模 + 短提示防截尾）
    "tts": {
        "provider": "auto",
        "gsv_infer": {
            "python_cmd": ["py", "-3.12"],
            "gpt_model": "E:/code/python-tools/ptools/tts/amatsukaze_ckpt/amatsukaze-e10.ckpt",
            "sovits_model": "~/.cache/gsv/s2Gv2ProPlus.pth",
            "spk_audio": "E:/code/python-tools/ptools/tts/181-Intro.mp3",
            "prompt_audio": "E:/code/python-tools/ptools/tts/181-Sec1.mp3",
            "prompt_text": "いい風ね。",
        },
        "gsv_url": "http://127.0.0.1:8791",
        "gsv_role_url": "http://127.0.0.1:9880",
        "gsv_role": "mika",
        "gsv_text_lang": "zh",
        "rate": 0,
    },
    # 怪物猎人：世界（MHW）实时数据：ctypes 读内存，特征码来自 HunterPie/longinus
    "mhw": {"enabled": True, "poll_sec": 2.0},
    # GTA5 增强版（仅故事模式）：state_file 由 install_gta5.py 写入实际路径
    "gta5": {"enabled": True, "poll_sec": 1.0, "state_file": ""},
    # 生化危机4：重制版：state_file 由 install_re4.py 写入（REFramework Lua 探针写 %TEMP%）
    "re4": {"enabled": True, "poll_sec": 1.0, "state_file": ""},
    # 连麦循环（buddy/proxy supervisor 模式生效）：AI每段话读完后，读最新战况继续说
    # mode: always = 一直接着说；off = 不主动说话（默认，只回应热键唤起）
    "speak_loop": {"mode": "off", "min_gap_sec": 180},
    # 多段回复段间停顿（秒）：每念完一小句停一会再念下一句；
    # 2026-11-16 用户定 180s——一次十几段铺满半小时，省 LLM 调用
    "seg_gap_sec": 180,
    # 角色卡（app/characters.py）：voice_style 口风提示 + tts 配方（gsv_preset/gsv_infer）。
    # 换卡时 python-tools/game_buddy/config.yaml 的 gsv_* 也要同步（8791 常驻服务的模型）
    "character": DEFAULT_CHARACTER,
    "persona": (
        "你是用户耳机里的游戏陪玩搭档，你能看到实时战况数据，"
        "你的每句话都会被直接朗读出来。"
        "规矩：中文口语，像熟人连麦；每次自然说个十来段、别只回一两句；别复述数字别列清单；"
        "别用书面语、括号注释、引号和 markdown；该吐槽吐槽、该紧张紧张；"
        "用户主动说话时优先回应用户本人。"
    ),
}


def load() -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULTS))  # 深拷贝默认值
    user: dict[str, Any] = {}
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            user = {}
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    # 旧版单热键字段 → hotkeys.input
    if "hotkey" in user and "input" not in (user.get("hotkeys") or {}):
        cfg["hotkeys"]["input"] = {**DEFAULTS["hotkeys"]["input"], **user["hotkey"]}
    # 角色卡垫底合并：卡片值是默认实现，config.json 里显式写的键照压卡片
    card = _character_card(cfg.get("character"))
    if "voice_style" not in user:
        cfg["voice_style"] = str(card.get("voice_style") or "")
    for k, v in (card.get("tts") or {}).items():
        if k not in (user.get("tts") or {}):
            cfg["tts"][k] = v
    return cfg


def save(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def devin_buddy_context_enabled(cfg: dict[str, Any]) -> bool:
    """陪玩 AI 是否注入 Devin 相关 system 上下文并允许 <devin> 派遣。"""
    raw = cfg.get("devin_buddy")
    if isinstance(raw, dict):
        return bool(raw.get("context", True))
    return True


def cursor_buddy_context_enabled(cfg: dict[str, Any]) -> bool:
    """陪玩 AI 是否注入 Cursor 派遣规则并解析 <cursor> 标签。"""
    raw = cfg.get("cursor_buddy")
    if isinstance(raw, dict):
        return bool(raw.get("context", False))
    return False


def cursor_buddy_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    raw = cfg.get("cursor_buddy")
    return dict(raw) if isinstance(raw, dict) else {}


def dsh_buddy_context_enabled(cfg: dict[str, Any]) -> bool:
    """陪玩 AI 是否注入 DSH 派遣规则并解析 <dsh> 标签。"""
    raw = cfg.get("dsh_buddy")
    if isinstance(raw, dict):
        return bool(raw.get("context", True))
    return True


def dsh_buddy_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    raw = cfg.get("dsh_buddy")
    return dict(raw) if isinstance(raw, dict) else {}


def mari_sticker_enabled(cfg: dict[str, Any]) -> bool:
    """陪玩 AI 是否注入表情包规则并解析 <表情> 标签。"""
    raw = cfg.get("mari_sticker")
    if isinstance(raw, dict):
        return bool(raw.get("enabled", True))
    return True


def save_key(key: str, value: Any) -> None:
    """只改 config.json 里的一个顶层键（其余保持用户原样，不把默认值整份写进去）。

    config.json 解析不了就抛 ValueError、不写——别把用户手写坏的配置整个覆盖掉。
    """
    user: dict[str, Any] = {}
    if CONFIG_PATH.exists():
        user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(user, dict):
            raise ValueError("config.json 顶层不是对象")
    user[key] = value
    CONFIG_PATH.write_text(
        json.dumps(user, ensure_ascii=False, indent=2), encoding="utf-8"
    )
