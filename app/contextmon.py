"""AI 陪玩上下文监控：记录每次 LLM 调用的消息构成，不落盘、不存图片本体。"""
from __future__ import annotations

import copy
import threading
import time
from typing import Any

KEEP = 120
TEXT_CAP = 12000
PART_TEXT_CAP = 9000
HISTORY_TEXT_CAP = 5000

_lock = threading.Lock()
_entries: list[dict] = []
_seq = 0

_CONTINUABLE_LABELS = {
    "调用方提示词",
    "自动看图提示词",
    "游戏动作与节奏规则",
    "游戏模式与能力说明",
    "OCR 任务说明",
}


def _cap(text: Any, limit: int = TEXT_CAP) -> tuple[str, bool]:
    s = str(text or "")
    if len(s) <= limit:
        return s, False
    return s[:limit] + f"\n…（截断，原文 {len(s)} 字）", True


def _image_infos(images: list[str] | None) -> list[dict]:
    out = []
    for i, b64 in enumerate(images or [], 1):
        approx = int(len(str(b64 or "")) * 3 / 4)
        out.append({"index": i, "approx_bytes": approx, "approx_kb": round(approx / 1024, 1)})
    return out


def _sanitize_content(content: Any, limit: int = TEXT_CAP) -> Any:
    if isinstance(content, str):
        return _cap(content, limit)[0]
    if not isinstance(content, list):
        return content
    result = []
    image_index = 0
    for part in content:
        if not isinstance(part, dict):
            result.append(part)
            continue
        if part.get("type") == "image_url":
            image_index += 1
            url = str((part.get("image_url") or {}).get("url") or "")
            approx = int(len(url) * 3 / 4) if url.startswith("data:") else 0
            result.append({
                "type": "image_url",
                "image_url": {"url": f"[图片 #{image_index} · 约 {round(approx / 1024, 1)}KB，base64 不进监控]"},
            })
        else:
            item = dict(part)
            if "text" in item:
                item["text"] = _cap(item.get("text"), limit)[0]
            result.append(item)
    return result


def _sanitize_messages(messages: list[dict] | None) -> list[dict]:
    rows = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        rows.append({
            "role": str(msg.get("role") or ""),
            "content": _sanitize_content(msg.get("content")),
        })
    return rows


def _classify_line(line: str) -> str:
    s = line.strip()
    if not s:
        return ""
    if s.startswith("回复格式："):
        return "输出格式近因提醒"
    if s.startswith("玩家在游戏里对你说"):
        return "玩家游戏内输入"
    if s.startswith("（用户说）"):
        return "用户热键输入"
    if s.startswith("（战况）"):
        return "本地战况事件"
    if s.startswith("（Cursor回报）"):
        return "Cursor 任务回报"
    if s.startswith("（Devin回报）"):
        return "Devin 任务回报"
    if s.startswith("（接着聊）"):
        return "连麦续说触发"
    if s.startswith("[事件]"):
        return "游戏内事件"
    if s.startswith("（玩家最近没说话"):
        return "自主活跃触发"
    if s.startswith("（观察当前游戏画面"):
        return "剧情观察触发"
    if s.startswith("[当前局势]"):
        return "游戏桥实时状态"
    if s.startswith("[你的实际上车状态]"):
        return "游戏桥状态校验"
    if s.startswith("[互动节奏]"):
        return "互动节奏约束"
    if s.startswith("[当前游戏截图]"):
        return "截图使用说明"
    if s.startswith("[最近识别到的剧情流"):
        return "GTA5 剧情 OCR"
    if s.startswith("[实时战况]"):
        return "实时战况"
    if s.startswith(("如需在游戏里做动作", "可用 action", "每次回复最后另加独立一行「等：")):
        return "游戏动作与节奏规则"
    if s.startswith(("这是 GTA5 故事模式", "这是浏览器 3D 游戏", "这是 Sifu", "这是《英雄连2》")):
        return "游戏模式与能力说明"
    if s.startswith(("你是用户的游戏陪玩搭档", "你是用户的陪玩搭档")):
        return "自动看图提示词"
    if s.startswith("识别这张"):
        return "OCR 任务说明"
    return ""


def analyze_user_parts(user_text: str, format_tail: str = "",
                       images: list[str] | None = None,
                       default_label: str = "调用方提示词") -> list[dict]:
    parts: list[dict] = []
    current: dict | None = None
    current_continuable = False

    def push(label: str, text: str) -> None:
        nonlocal current
        if not text:
            return
        if current is not None and current["label"] == label:
            current["text"] += "\n" + text
            current["chars"] = len(current["text"])
            return
        current = {"label": label, "text": text, "chars": len(text)}
        parts.append(current)

    last_label = ""
    for raw in str(user_text or "").splitlines():
        label = _classify_line(raw)
        if label:
            last_label = label
        elif last_label in _CONTINUABLE_LABELS:
            label = last_label
        else:
            label = default_label
        push(label, raw)
        current_continuable = label in _CONTINUABLE_LABELS
        if not current_continuable:
            last_label = ""
    if format_tail:
        push("输出格式近因提醒", format_tail.strip())
    infos = _image_infos(images)
    if infos:
        total = sum(x["approx_bytes"] for x in infos)
        parts.append({
            "label": "图片输入",
            "text": f"{len(infos)} 张图片，约 {round(total / 1024, 1)}KB；图片 base64 不进监控",
            "chars": 0,
            "images": infos,
        })
    for part in parts:
        text, truncated = _cap(part.get("text"), PART_TEXT_CAP)
        part["text"] = text
        part["truncated"] = truncated
    return parts


def guess_origin(user_text: str, images: list[str] | None = None, kind: str = "") -> str:
    s = str(user_text or "").lstrip()
    if s.startswith("（Cursor回报）"):
        return "Cursor回报转述"
    if s.startswith("（Devin回报）"):
        return "Devin回报转述"
    if s.startswith("（用户说）"):
        return "手动文字"
    if s.startswith("（战况）"):
        return "战况事件"
    if s.startswith("（接着聊）"):
        return "连麦续说"
    if s.startswith("玩家在游戏里对你说") or "[当前局势]" in s:
        return "游戏内人物"
    if "GTA5 对话字幕" in s or kind == "ocr":
        return "GTA5剧情OCR"
    if images and s.startswith("（截图）"):
        return "截图问话"
    if images:
        return "看图调用"
    return "文字对话"


def _part_rows(parts: list[dict] | None, cap: int = PART_TEXT_CAP) -> list[dict]:
    rows = []
    for part in parts or []:
        if not isinstance(part, dict):
            continue
        text, truncated = _cap(part.get("text"), cap)
        rows.append({
            "key": str(part.get("key") or ""),
            "label": str(part.get("label") or "未分类"),
            "text": text,
            "chars": len(str(part.get("text") or "")),
            "truncated": truncated,
        })
    return rows


def start_capture(kind: str, origin: str = "",
                  system_parts: list[dict] | None = None,
                  history: list[dict] | None = None,
                  user_text: str = "", format_tail: str = "",
                  images: list[str] | None = None,
                  messages: list[dict] | None = None,
                  meta: dict | None = None) -> int:
    global _seq
    sys_rows = _part_rows(system_parts)
    user_rows = analyze_user_parts(user_text, format_tail, images)
    hist_rows = []
    for msg in history or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            text, truncated = _cap(content, HISTORY_TEXT_CAP)
            chars = len(content)
            image_count = 0
        elif isinstance(content, list):
            texts = [str(p.get("text") or "") for p in content
                     if isinstance(p, dict) and p.get("type") == "text"]
            image_count = sum(1 for p in content
                              if isinstance(p, dict) and p.get("type") == "image_url")
            raw_text = "\n".join(t for t in texts if t)
            if image_count:
                raw_text += f"\n[历史图片 x{image_count}，base64 不进监控]"
            text, truncated = _cap(raw_text, HISTORY_TEXT_CAP)
            chars = len(raw_text)
        else:
            text, truncated = _cap(content, HISTORY_TEXT_CAP)
            chars = len(str(content or ""))
            image_count = 0
        hist_rows.append({
            "role": str(msg.get("role") or ""),
            "text": text,
            "chars": chars,
            "truncated": truncated,
            "image_count": image_count,
        })
    image_infos = _image_infos(images)
    system_chars = sum(p["chars"] for p in sys_rows)
    history_chars = sum(p["chars"] for p in hist_rows)
    user_chars = sum(p["chars"] for p in user_rows)
    entry = {
        "id": 0,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "started_at": time.time(),
        "kind": kind,
        "origin": origin or guess_origin(user_text, images, kind),
        "status": "running",
        "meta": dict(meta or {}),
        "composition": {
            "system_parts": sys_rows,
            "history": hist_rows,
            "user_parts": user_rows,
            "messages": _sanitize_messages(messages),
            "images": {
                "count": len(image_infos),
                "approx_bytes": sum(x["approx_bytes"] for x in image_infos),
                "items": image_infos,
            },
            "system_chars": system_chars,
            "history_chars": history_chars,
            "user_chars": user_chars,
            "total_chars": system_chars + history_chars + user_chars,
            "history_count": len(hist_rows),
            "message_count": len(messages or []),
        },
        "response": {"reply": "", "chars": 0, "model": "", "duration_ms": None, "error": ""},
    }
    with _lock:
        _seq += 1
        entry["id"] = _seq
        _entries.insert(0, entry)
        del _entries[KEEP:]
    return entry["id"]


def finish_capture(entry_id: int, reply: str = "", model: str = "", error: str = "") -> None:
    with _lock:
        entry = next((e for e in _entries if e.get("id") == entry_id), None)
        if entry is None:
            return
        text, truncated = _cap(reply)
        entry["status"] = "error" if error else "ok"
        entry["response"] = {
            "reply": text,
            "chars": len(str(reply or "")),
            "truncated": truncated,
            "model": str(model or ""),
            "duration_ms": round((time.time() - float(entry.get("started_at") or time.time())) * 1000),
            "error": str(error or "")[:1000],
        }


def _summary(entry: dict) -> dict:
    item = copy.deepcopy(entry)
    comp = item.get("composition") or {}
    for rows_key in ("system_parts", "user_parts"):
        for row in comp.get(rows_key) or []:
            text = str(row.pop("text", "") or "")
            row["preview"] = text[:180] + ("…" if len(text) > 180 else "")
    for row in comp.get("history") or []:
        text = str(row.pop("text", "") or "")
        row["preview"] = text[:160] + ("…" if len(text) > 160 else "")
    comp.pop("messages", None)
    resp = item.get("response") or {}
    reply = str(resp.get("reply") or "")
    resp["reply_preview"] = reply[:220] + ("…" if len(reply) > 220 else "")
    resp.pop("reply", None)
    return item


def entries(limit: int = 60) -> list[dict]:
    with _lock:
        rows = copy.deepcopy(_entries[:max(1, min(KEEP, int(limit or 60)))])
    return [_summary(e) for e in rows]


def get(entry_id: int) -> dict | None:
    with _lock:
        entry = next((e for e in _entries if e.get("id") == entry_id), None)
        return copy.deepcopy(entry) if entry else None


def stats() -> dict:
    with _lock:
        total = len(_entries)
        running = sum(e.get("status") == "running" for e in _entries)
        errors = sum(e.get("status") == "error" for e in _entries)
        latest = copy.deepcopy(_entries[0]) if _entries else None
    return {
        "count": total,
        "running": running,
        "errors": errors,
        "keep": KEEP,
        "latest_time": latest.get("time") if latest else "",
        "latest_origin": latest.get("origin") if latest else "",
        "latest_model": ((latest.get("response") or {}).get("model") if latest else ""),
    }


def clear() -> None:
    with _lock:
        _entries.clear()
