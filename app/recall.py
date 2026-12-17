"""陪玩历史记录：持久归档 + 让 AI 派任务翻旧账的规则。

数据来源（只读本机文件，不联网）：
  - app/chat_history.jsonl：对话窗正本（进/退游戏会清空）
  - app/recall_history.jsonl：本模块每次对话追加的持久归档（清空后仍在）
  - app/autoshots/history.json：陪玩记录页，跨天保留（最多 KEEP 条）

这里不做关键词检索、也不自动往提示词里塞旧记录；没有开关。用户让 AI
回忆以前聊过什么时，AI 自己用 <dsh> 派子代理去读上面这些文件再回报。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ARCHIVE = APP_DIR / "recall_history.jsonl"
DIALOG_ROLES = ("我", "AI")


def append_archive(role: str, text: str, stamp: str | None = None,
                   source: str | None = None, *, path=None) -> None:
    """把一条对话追加进持久归档；只记「我」「AI」，其它（表情/音乐提示等）不记。"""
    role = str(role or "")
    text = " ".join(str(text or "").split())
    if role not in DIALOG_ROLES or not text:
        return
    item: dict = {
        "time": stamp or time.strftime("%Y-%m-%d %H:%M:%S"),
        "role": role,
        "text": text,
    }
    if source:
        item["source"] = str(source)
    target = Path(path or ARCHIVE)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as f:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    except OSError:
        pass


def dispatch_rule() -> str:
    """给 BuddyBrain 的 [翻旧记录] 规则：用户让 AI 回忆时自己派 <dsh> 去查。

    没有开关、没有关键词触发；AI 想翻旧账时自己决定派任务，子代理直接读
    本机历史文件后回报，再由陪玩 AI 口语转述。
    """
    return (
        "\n\n[翻旧记录] 用户让你回忆以前的聊天、翻旧账，或你想找过去聊过的话题时，"
        "直接把这件事写成 <dsh>任务描述</dsh> 派给 DeepSeek Harness，"
        "让子代理自己去翻，不要自己猜。它可以直接读本机 "
        "E:/code/game-buddy/app/chat_history.jsonl、"
        "E:/code/game-buddy/app/recall_history.jsonl 和 "
        "E:/code/game-buddy/app/autoshots/history.json；"
        "任务里说清要找什么，让它挑出相关的事并带上时间和原文摘要回来。"
        "比如 <dsh>翻看 E:/code/game-buddy/app 下的历史聊天记录，"
        "找出主人以前聊过的一件具体的事，说明时间、内容和现在适合提起的点</dsh>。"
        "标签不显示也不朗读；DSH 回报后用口语自然带出，别逐字念文件。"
    )
