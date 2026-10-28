"""game-buddy 配置：默认值 + app/config.json 合并。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CONFIG_PATH = Path(__file__).with_name("config.json")

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    # ts-assistant chat-proxy（工作助手一起启动后就在）
    "chat_url": "http://127.0.0.1:8787/api/chat",
    # 模型路由：zcode = 智谱 GLM-5.3-Flash（key 在工作助手「AI 模型 Key 设置」页填）
    "ai_provider": "zcode",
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
        "show_seconds": 30,
        "x": None,  # None = 底部居中，拖动后记忆
        "y": None,
    },
    # 事件触发的自动吐槽最小间隔（秒）；主动说话（热键）不受限
    "min_auto_interval_sec": 90,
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
    # 连麦循环：小悠每段话读完后，读最新战况继续说，直到游戏下线
    # mode: always = 一直接着说；off = 只在战况事件时说话
    "speak_loop": {"mode": "always", "min_gap_sec": 18},
    "persona": (
        "你是用户耳机里的求生之路2陪玩搭档「小悠」，你能看到实时战况数据，"
        "你的每句话都会被直接朗读出来。"
        "规矩：中文口语，像熟人连麦；每次只说一两句短句；别复述数字别列清单；"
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
    return cfg


def save(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )
