"""工作助手「日程表」：经 chat-proxy(8787) 读写 my_data/daily_schedule/YYYY-MM-DD.json。

陪玩 AI 在回复末尾加 <schedule>JSON</schedule>（与 <devin> 同类：不显示不朗读）写入当天日程；
system 注入今日日程摘要 + 生成规则，与 ZCode「生成今天日程表」写同一份文件。
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

CHAT_PROXY = "http://127.0.0.1:8787"
TIMEOUT_SEC = 5.0
# 固定 UTC+8（Windows 上常缺 tzdata，不用 zoneinfo）
TZ = timezone(timedelta(hours=8))

TAG_RE = re.compile(r"<schedule>(.*?)</schedule>", re.S | re.I)
CATEGORIES = frozenset({"study", "exercise", "life", "fun", "other"})

_DEFAULT_SUMMARY = "学习为主，下午散步放松，晚上动漫 + 约会大作战"


def today_date_str() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def _request(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        CHAT_PROXY + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_schedule(date: str | None = None) -> dict | None:
    """GET /api/daily-schedule；失败返回 None。"""
    d = date or today_date_str()
    try:
        data = _request("GET", "/api/daily-schedule?" + urllib.parse.urlencode({"date": d}))
        if not data.get("success"):
            return None
        return data
    except Exception:  # noqa: BLE001
        return None


def fetch_schedule_goals() -> tuple[list[str], list[dict]]:
    try:
        data = _request("GET", "/api/schedule-goal")
        if not data.get("success"):
            return [], []
        goals = [str(g).strip() for g in (data.get("goals") or []) if str(g).strip()]
        links = [l for l in (data.get("links") or []) if isinstance(l, dict)]
        return goals[:10], links[:10]
    except Exception:  # noqa: BLE001
        return [], []


def _brief_items(items: list[dict], limit: int = 8) -> str:
    rows: list[str] = []
    for it in items[:limit]:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        start = str(it.get("start") or "").strip()
        end = str(it.get("end") or "").strip()
        when = f"{start}-{end}" if start and end else (start or "不限时")
        mark = "✓" if it.get("done") else "·"
        rows.append(f"{mark}{when} {title}")
    if len(items) > limit:
        rows.append(f"…共 {len(items)} 项")
    return "\n".join(rows)


def format_schedule_context() -> str:
    """注入 BuddyBrain system 的 [今日日程] 块；无数据返回空串。"""
    today = today_date_str()
    blob = fetch_schedule(today)
    goals, _links = fetch_schedule_goals()
    parts: list[str] = []
    if goals:
        parts.append("当期目标：" + "；".join(goals))
    if blob and blob.get("exists") and isinstance(blob.get("schedule"), dict):
        sch = blob["schedule"]
        summary = str(sch.get("summary") or "").strip()
        items = sch.get("items") if isinstance(sch.get("items"), list) else []
        if summary:
            parts.append(f"今日主题：{summary}")
        if items:
            parts.append("时间轴：\n" + _brief_items(items))
    elif blob:
        parts.append("今天还没有日程文件。")
    return "\n".join(parts).strip()


def schedule_rules_text() -> str:
    today = today_date_str()
    return (
        f"\n日程表：用户让你「生成今天日程表」「安排今天」「写日程」时，口语回复后必须在末尾单独放"
        f" <schedule>一整份 JSON</schedule>（标签不显示不朗读），由系统写入 my_data。"
        f" JSON 格式：{{\"date\":\"{today}\",\"summary\":\"一句话\",\"generatedBy\":\"game-buddy\","
        f"\"items\":[{{\"start\":\"HH:MM\",\"end\":\"HH:MM\",\"title\":\"\",\"category\":"
        f"\"study|exercise|life|fun|other\",\"note\":\"\"}}]}}。"
        f"不要给 items 设 done:true（用户勾选状态由页面保留）；不限时可 start 空字符串。"
        f"默认作息参考：上午线性代数+概率论，下午机器学习+散步一小时，"
        f"机械建模一块，晚上看动漫（后宫/恋爱喜剧/gal 口味）+约会大作战 galgame。"
        f"有[今日日程]就在此基础上改；有当期目标要体现进去。"
        f"generatedBy 固定写 game-buddy。"
    )


def extract_schedule_tag(reply: str) -> tuple[str, dict | None]:
    """拆出 <schedule>JSON</schedule> → (干净回复, 解析后的 dict 或 None)。"""
    raw_blocks = TAG_RE.findall(reply or "")
    clean = TAG_RE.sub("", reply or "")
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    if not raw_blocks:
        return clean, None
    text = raw_blocks[0].strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return clean, None
    return clean, data if isinstance(data, dict) else None


def _item_key(it: dict) -> tuple[str, str]:
    return (str(it.get("start") or "").strip(), str(it.get("title") or "").strip())


def merge_preserve_done(old_items: list[dict], new_items: list[dict]) -> list[dict]:
    done_map = {
        _item_key(it): bool(it.get("done"))
        for it in old_items
        if isinstance(it, dict) and _item_key(it)[1]
    }
    for it in new_items:
        key = _item_key(it)
        if key in done_map and done_map[key]:
            it["done"] = True
        else:
            it.pop("done", None)
    return new_items


def normalize_schedule(raw: dict, date: str | None = None) -> dict:
    d = str(raw.get("date") or date or today_date_str()).strip()
    items_out: list[dict] = []
    for it in raw.get("items") or []:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        cat = str(it.get("category") or "other").strip()
        if cat not in CATEGORIES:
            cat = "other"
        row: dict = {
            "start": str(it.get("start") or "").strip(),
            "title": title,
            "category": cat,
        }
        end = str(it.get("end") or "").strip()
        if end:
            row["end"] = end
        note = str(it.get("note") or "").strip()
        if note:
            row["note"] = note
        if it.get("done"):
            row["done"] = True
        items_out.append(row)
    summary = str(raw.get("summary") or "").strip() or _DEFAULT_SUMMARY
    return {
        "date": d,
        "summary": summary,
        "generatedBy": "game-buddy",
        "generatedAt": datetime.now(TZ).isoformat(timespec="seconds"),
        "items": items_out,
    }


def commit_schedule(raw: dict) -> str | None:
    """校验、合并 done、PUT；成功返回给用户的简短提示，失败返回 None。"""
    sched = normalize_schedule(raw)
    if not sched["items"]:
        return None
    existing = fetch_schedule(sched["date"])
    old_items = []
    if existing and existing.get("exists") and isinstance(existing.get("schedule"), dict):
        old_items = existing["schedule"].get("items") or []
    sched["items"] = merge_preserve_done(
        [it for it in old_items if isinstance(it, dict)],
        sched["items"],
    )
    try:
        data = _request("PUT", "/api/daily-schedule", {"schedule": sched})
        if not data.get("success"):
            return None
        n = len(sched["items"])
        return f"已写入今天日程（{n} 项），主页和日程表页会自动刷出来"
    except Exception:  # noqa: BLE001
        return None


def apply_schedule_tag(reply: str) -> tuple[str, str | None]:
    """从回复抽 schedule 标签并落盘 → (给用户看的回复, chat_note 或 None)。"""
    clean, raw = extract_schedule_tag(reply)
    if raw is None:
        return clean, None
    note = commit_schedule(raw)
    if note:
        return clean, note
    return clean, "日程没写进去：JSON 不对或 chat-proxy(8787) 没在跑"