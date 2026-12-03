"""陪玩 AI 的话题台账：跨上下文重置持久记住「还在进行的事」。

背景：BuddyBrain 每小时重置上下文，用户交代的大事（修 bug、盯训练、调查结果）
聊完就忘。这个文件台账 = AI 的长期记忆——进行中的话题每轮 system 都注入，
AI 自己判断什么时候开/停/续/结，没有分类器、没有小模型，判断全交给主模型。

指令协议与「歌：」「动：」同风格，一行一条，不显示不朗读：
  题：开 标题          —— 用户交代了需要跟进的事，新开话题
  题：结 编号或标题     —— 事情了了，归档不用再管
  题：停 编号或标题     —— 卡住/要等人解决，挂起（可在「记」里写明等什么）
  题：续 编号或标题     —— 人回来了/条件齐了，恢复跟进
  题：记 编号或标题 备注 —— 追加一条进展/ blocking 原因

存储 app/topics.json（gitignored 运行态）；gb_mcp_server 等外进程也能只读这份文件。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

STORE = Path(__file__).parent / "topics.json"
MAX_ACTIVE_IN_PROMPT = 12

_STATUS_CN = {"active": "进行中", "paused": "挂起", "done": "已了结"}


def _load() -> list[dict]:
    try:
        data = json.loads(STORE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _save(topics: list[dict]) -> None:
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(topics, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        tmp.replace(STORE)
    except OSError:
        STORE.write_text(json.dumps(topics, ensure_ascii=False, indent=1), encoding="utf-8")


def _next_id(topics: list[dict]) -> int:
    return max((int(t.get("id") or 0) for t in topics), default=0) + 1


def _find(topics: list[dict], key: str) -> dict | None:
    key = (key or "").strip().strip("#号")
    if not key:
        return None
    if key.isdigit():
        for t in topics:
            if int(t.get("id") or 0) == int(key):
                return t
    keylower = key.lower()
    # 先精确后包含，优先没了结的
    pool = sorted(topics, key=lambda t: 0 if t.get("status") != "done" else 1)
    for t in pool:
        if str(t.get("title") or "").strip().lower() == keylower:
            return t
    for t in pool:
        if keylower in str(t.get("title") or "").lower():
            return t
    return None


def open_topic(title: str, note: str = "") -> dict:
    topics = _load()
    title = (title or "").strip()[:60] or "未命名话题"
    dup = _find([t for t in topics if t.get("status") != "done"], title)
    if dup and str(dup.get("title")) == title:
        return dup
    t = {"id": _next_id(topics), "title": title, "status": "active",
         "created_at": time.time(), "updated_at": time.time(),
         "notes": ([note[:200]] if note else [])}
    topics.append(t)
    _save(topics)
    return t


def set_status(key: str, status: str, note: str = "") -> dict | None:
    topics = _load()
    t = _find(topics, key)
    if not t:
        return None
    t["status"] = status
    t["updated_at"] = time.time()
    if note:
        t.setdefault("notes", []).append(note[:200])
        t["notes"] = t["notes"][-20:]
    _save(topics)
    return t


def add_note(key: str, note: str) -> dict | None:
    topics = _load()
    t = _find(topics, key)
    if not t or not note.strip():
        return None
    t.setdefault("notes", []).append(note.strip()[:200])
    t["notes"] = t["notes"][-20:]
    t["updated_at"] = time.time()
    _save(topics)
    return t


def list_topics(include_done: bool = False) -> list[dict]:
    topics = _load()
    if include_done:
        return topics
    return [t for t in topics if t.get("status") != "done"]


def format_for_prompt() -> str:
    """注入 system 的台账摘要；没有进行中/挂起话题时返回空串。"""
    rows = list_topics()
    if not rows:
        return ""
    rows = rows[-MAX_ACTIVE_IN_PROMPT:]
    lines = []
    for t in rows:
        st = _STATUS_CN.get(str(t.get("status")), "?")
        notes = t.get("notes") or []
        last = f"；最近：{notes[-1][:60]}" if notes else ""
        lines.append(f"{t.get('id')}. {t.get('title')}（{st}{last}）")
    return "；".join(lines)


def extract_topic_cmds(reply: str) -> tuple[str, list[str]]:
    """抽出「题：」指令行 → (干净回复, 执行结果提示列表)。不显示不朗读。"""
    kept: list[str] = []
    results: list[str] = []
    for ln in (reply or "").splitlines():
        s = ln.strip()
        if not s.startswith(("题：", "题:")):
            kept.append(ln)
            continue
        body = s[2:].strip()
        op, rest = (body[:1], body[1:].strip()) if body else ("", "")
        if op == "开" and rest:
            t = open_topic(rest)
            results.append(f"话题 {t['id']}「{t['title']}」已开")
        elif op in ("结", "停", "续") and rest:
            key, _, note = rest.partition(" ")
            status = {"结": "done", "停": "paused", "续": "active"}[op]
            t = set_status(key, status, note)
            if t:
                results.append(f"话题 {t['id']}「{t['title']}」{_STATUS_CN[status]}")
            else:  # 编号和标题中间可能没空格，整条当 key 再试一次
                t = set_status(rest, status)
                if t:
                    results.append(f"话题 {t['id']}「{t['title']}」{_STATUS_CN[status]}")
        elif op == "记" and rest:
            key, _, note = rest.partition(" ")
            t = add_note(key, note)
            if not t:
                t = add_note(rest, note) if note else None
            if t:
                results.append(f"话题 {t['id']} 已记")
        # 无法解析的题行静默丢弃（不进字幕）
    return "\n".join(kept).strip(), results
