"""陪玩「回忆模式」：从过去的对话记录里找话题。

数据来源（只读本机文件，不联网）：
  - app/chat_history.jsonl：对话窗正本（进/退游戏会清空）
  - app/autoshots/history.json：陪玩记录页，跨天保留（最多 KEEP 条）
  - app/recall_history.jsonl：回忆模式开启期间追加的持久归档（对话窗清空后仍在）

默认不开启；只有 main 开启回忆模式时，才会：
  - 把「过去记录摘选」塞进主动聊天的提示词（build_topic_block）
  - 陪玩 AI 想翻旧记录时自己用 <dsh> 派任务出去查（dispatch_rule 给这段规则，
    本模块不做关键词匹配/自动检索）
  - 往持久归档追加新的对话行（append_archive）
"""
from __future__ import annotations

import json
import random
import threading
import time
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
CHAT_LOG = APP_DIR / "chat_history.jsonl"
AUTOSHOTS_HISTORY = APP_DIR / "autoshots" / "history.json"
ARCHIVE = APP_DIR / "recall_history.jsonl"

DIALOG_ROLES = ("我", "AI")
MIN_AGE_SEC = 3600        # 1 小时内的不翻（还在当前上下文里）
MAX_AGE_DAYS = 90         # 太久远的记录不翻
MIN_CHARS = 8             # 太短（“好的”“在吗”）不当话题
MAX_SNIPPET_CHARS = 90    # 每段摘录上限（提示词别太长）
RECENT_KEEP = 36          # 最近用过的摘录，避免反复念同一段

_RECENT: list[str] = []
_RECENT_LOCK = threading.Lock()


def _norm(text) -> str:
    return " ".join(str(text or "").split())


def _clip(text: str, limit: int = MAX_SNIPPET_CHARS) -> str:
    text = _norm(text)
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


def _parse_ts(value) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).timestamp()
        except ValueError:
            continue
    return None


def _iter_jsonl(path) -> list[dict]:
    items: list[dict] = []
    try:
        with Path(path).open("r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    items.append(item)
    except OSError:
        pass
    return items


def clear_recent() -> None:
    """清空「最近用过的摘录」（切换开关/测试隔离用）。"""
    with _RECENT_LOCK:
        _RECENT.clear()


def append_archive(role: str, text: str, stamp: str | None = None,
                   source: str | None = None, *, path=None) -> None:
    """把一条对话追加进持久归档；只记「我」「AI」，其它（表情/音乐提示等）不记。"""
    role = str(role or "")
    text = _norm(text)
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


def _make_record(stamp, role, text, extra: dict | None = None) -> dict | None:
    role = str(role or "")
    text = _norm(text)
    if role not in DIALOG_ROLES or not text:
        return None
    rec = {"time": str(stamp or ""), "role": role, "text": text}
    if extra:
        rec.update(extra)
    return rec


def load_records() -> list[dict]:
    """合并三个来源、按 (角色, 正文) 去重，按时间从旧到新返回。

    同一句回复常常同时出现在对话窗正本和陪玩记录页（时间差几秒），
    去重只看角色+正文，避免回忆摘录里出现两条一样的话。
    """
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add(rec: dict | None) -> None:
        if not rec:
            return
        key = (rec["role"], rec["text"])
        if key in seen:
            return
        seen.add(key)
        out.append(rec)

    for item in _iter_jsonl(ARCHIVE):
        add(_make_record(item.get("time"), item.get("role"), item.get("text")))
    for item in _iter_jsonl(CHAT_LOG):
        add(_make_record(item.get("time"), item.get("role"), item.get("text")))
    try:
        hist = json.loads(Path(AUTOSHOTS_HISTORY).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        hist = []
    if isinstance(hist, list):
        for item in hist:
            if not isinstance(item, dict):
                continue
            text = item.get("zh") or item.get("ja") or ""
            add(_make_record(item.get("time"), "AI", text))
    out.sort(key=lambda r: r.get("time", ""))
    return out


def _timestamped(now: float | None = None) -> list[dict]:
    now_ts = time.time() if now is None else float(now)
    out: list[dict] = []
    for rec in load_records():
        ts = _parse_ts(rec.get("time"))
        if ts is None:
            continue
        out.append({**rec, "ts": ts})
    return out


def _candidates(now: float | None = None) -> list[dict]:
    """能当「过去话题」的记录：有长度、不是截图提示、不在最近 1 小时、90 天内。"""
    now_ts = time.time() if now is None else float(now)
    out: list[dict] = []
    for rec in _timestamped(now_ts):
        text = rec["text"]
        if len(text) < MIN_CHARS:
            continue
        if text.startswith(("（截图）", "（屏幕截图）")):
            continue
        age = now_ts - rec["ts"]
        if age < MIN_AGE_SEC or age > MAX_AGE_DAYS * 86400:
            continue
        out.append(rec)
    return out


def build_topic_block(count: int = 3, *, rng=None, now: float | None = None,
                      remember: bool = True) -> str:
    """随机挑几段过去的记录，包成主动聊天时追加的 [回忆模式] 提示块。

    没有可用记录（历史为空 / 都太新 / 太旧）时返回空串，调用方不追加任何东西。
    """
    pool = _candidates(now)
    if not pool:
        return ""
    with _RECENT_LOCK:
        used = set(_RECENT) if remember else set()
    fresh = [r for r in pool if r["text"] not in used]
    pick_pool = fresh or pool
    k = max(1, min(int(count or 1), len(pick_pool)))
    picker = rng or random
    chosen = list(picker.sample(pick_pool, k))
    chosen.sort(key=lambda r: r.get("ts", 0))
    if remember:
        with _RECENT_LOCK:
            _RECENT.extend(r["text"] for r in chosen)
            del _RECENT[:-RECENT_KEEP]
    lines = []
    for rec in chosen:
        label = "主人" if rec["role"] == "我" else "陪玩"
        lines.append(f"- {rec['time']} {label}：{_clip(rec['text'])}")
    return (
        "\n\n[回忆模式] 已开启。下面是主人过去聊过的记录摘选（不一定和现在有关）：\n"
        + "\n".join(lines) + "\n"
        "你可以从中挑一个合适的话题主动和主人聊起来（比如问问那件事后来怎么样了），"
        "像熟人一样自然带出；不要逐字念记录，也别每轮都提旧事，没有合适的就照常聊眼前的事。"
    )


def dispatch_rule() -> str:
    """回忆模式开着时给 BuddyBrain 的规则：翻旧记录交给 <dsh> 派发。

    本模块不做关键词匹配/自动检索；AI 想翻旧账时自己决定派任务，
    子代理直接读本机历史文件后回报，再由陪玩 AI 口语转述。
    """
    return (
        "\n\n[回忆模式] 已开启。需要翻过去的聊天记录找话题、或核对以前聊过的事时，"
        "直接把这件事写成 <dsh>任务描述</dsh> 派给 DeepSeek Harness，让子代理自己去翻，"
        "不要自己猜。它可以直接读本机 "
        "E:/code/game-buddy/app/chat_history.jsonl、"
        "E:/code/game-buddy/app/recall_history.jsonl（有的话）和 "
        "E:/code/game-buddy/app/autoshots/history.json；"
        "任务里说清要找什么，让它挑一件具体的事并带上时间和原文摘要回来就行。"
        "比如 <dsh>翻看 E:/code/game-buddy/app 下过去的聊天记录，"
        "找出主人以前聊过的一件具体的事，简要说明时间、内容和适合现在提起的点</dsh>。"
        "标签不显示也不朗读；DSH 回报后用口语自然带出，别逐字念文件。"
    )
