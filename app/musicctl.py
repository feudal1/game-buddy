"""B 站听歌房控制：经工作助手 chat-proxy(8787) 的 /api/music-room/*。

播放实体是浏览器里的听歌房页（常驻 <video>）；这里只做「命令通道 + 状态查询」：
- cmd(action)      → POST /api/music-room/cmd 入队，听歌房页约 1.5s 轮询取走执行
- now_playing()    → GET /api/music-room/state 读服务器记的当前播放
- bili_search(q)   → GET /api/music-room/bili-search 点歌前先搜

Ctrl+Alt+G 对话窗的「现在在放什么歌」和 BuddyBrain 回复里的「歌：」指令都走这里；
ZCode 会话侧另有 skill/music-room/SKILL.md 与 gb_mcp_server 的 music_* 工具。
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request

CHAT_PROXY = "http://127.0.0.1:8787"
TIMEOUT_SEC = 3.0

# now_playing 短缓存：BuddyBrain 每轮对话都可能查，5s 内复用
_np_cache: dict = {"ts": 0.0, "data": None}

_CMD_LABELS = {
    "skip": "已切歌", "pause": "已暂停", "resume": "已继续", "toggle": "已切换暂停",
    "stop": "已停止", "pick": "AI 正在选歌", "play": "已放歌",
}

# 「歌：」行内容 → 命令。值是 action 名；play_query 表示先搜歌再播。
_MUSIC_ACTIONS = {
    "下一首": "skip", "切歌": "skip", "换一首": "skip", "换首": "skip",
    "skip": "skip", "next": "skip",
    "暂停": "pause", "pause": "pause",
    "继续": "resume", "resume": "resume",
    "停止": "stop", "别放了": "stop", "stop": "stop",
    "选一首": "pick", "挑一首": "pick", "pick": "pick",
}
# 点歌前缀（长的在前，先匹配「放一首」再轮到「放」）
_PLAY_PREFIXES = ("来一首", "放一首", "播放", "来首", "放")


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


def room_state() -> dict | None:
    """GET /api/music-room/state 原文；chat-proxy 不在线/超时返回 None。"""
    try:
        return _request("GET", "/api/music-room/state")
    except Exception:  # noqa: BLE001
        return None


def now_playing(force: bool = False) -> dict | None:
    """当前在播的歌（服务器 state.nowPlaying 原始字段）；服务不在线/没在放返回 None。"""
    now = time.monotonic()
    if not force and now - _np_cache["ts"] < 5.0:
        return _np_cache["data"]
    data = room_state()
    np = ((data or {}).get("state") or {}).get("nowPlaying") or None
    _np_cache["ts"] = now
    _np_cache["data"] = np
    return np


def now_playing_brief() -> str:
    """一句话版当前播放：歌名（UP主）；没在放/服务不在线返回 ""。"""
    np = now_playing()
    if not np:
        return ""
    name = str(np.get("songName") or np.get("title") or "").strip()
    if not name:
        return ""
    author = str(np.get("author") or "").strip()
    return f"{name}（{author}）" if author else name


def bili_search(q: str) -> list[dict]:
    """B 站搜歌，返回视频列表（bvid/title/author/durationSec/cover）。"""
    data = _request("GET", "/api/music-room/bili-search?q=" + urllib.parse.quote(str(q)[:80]))
    return data.get("list") or []


def choose_music(list_items: list[dict]) -> dict | None:
    """从搜索结果挑适合「听」的一条：和服务端 chooseMusicVideo 同规则
    （时长 45s~25min、避开直播/录播/回放，歌曲区间 1~10 分钟优先——
    不然「放《降温》」会挑到 20 分钟的歌词解读视频）。"""
    ok = [v for v in list_items if 45 <= int(v.get("durationSec") or 0) <= 1500]
    nice = [v for v in ok
            if not any(k in str(v.get("title") or "") for k in ("直播", "录播", "回放"))]
    songlike = [v for v in nice if 60 <= int(v.get("durationSec") or 0) <= 600]
    pool = songlike or nice or ok or list_items
    return pool[0] if pool else None


def cmd(action: str, song: dict | None = None, by: str = "game-buddy") -> dict:
    """发一条播放命令给听歌房页：skip/pause/resume/toggle/stop/pick/play。"""
    body: dict = {"action": action, "by": by}
    if song is not None:
        body["song"] = song
    return _request("POST", "/api/music-room/cmd", body)


def _parse_music_line(body: str) -> dict | None:
    """「歌：」行内容 → {"action": ...} 或 {"action":"play_query","q":...}；不认识返回 None。"""
    key = body.strip()
    if not key:
        return None
    for word, action in _MUSIC_ACTIONS.items():
        if key == word or key.startswith(word):
            return {"action": action}
    for prefix in _PLAY_PREFIXES:
        if key.startswith(prefix):
            q = key[len(prefix):].strip(" 《》")
            # 「歌：放一首」没带歌名 → 让 AI 自己挑一首
            return {"action": "play_query", "q": q[:80]} if q else {"action": "pick"}
    return None


def extract_music_cmd(reply: str) -> tuple[str, dict | None]:
    """抽出回复里的「歌：动作」行 → (剩余回复, action_dict)；没有返回 (reply, None)。

    和 aiped 的「动：」「等：」行同一协议：不显示、不朗读，只执行。
    支持：「歌：下一首/切歌/暂停/继续/停止/选一首/放《歌名或歌手》」。
    """
    kept: list[str] = []
    action = None
    for ln in (reply or "").splitlines():
        s = ln.strip()
        if s.startswith(("歌：", "歌:")):
            if action is None:
                action = _parse_music_line(s[2:])
            continue
        kept.append(ln)
    return "\n".join(kept).strip(), action


def run_music_action(action: dict | None) -> str | None:
    """执行 extract_music_cmd 抽出的动作，返回给日志/提示的一句话；失败返回 None。"""
    if not action:
        return None
    act = str(action.get("action") or "")
    try:
        if act == "play_query":
            q = str(action.get("q") or "").strip()
            if not q:
                return None
            hits = bili_search(q)
            song = choose_music(hits)
            if not song:
                return f"B站没搜到《{q}》"
            res = cmd("play", song=song)
            if res.get("ok"):
                return f"已放《{song.get('songName') or song.get('title') or q}》"
            return None
        res = cmd(act)
        if res.get("ok"):
            return _CMD_LABELS.get(act, act)
        return None
    except Exception:  # noqa: BLE001 - chat-proxy 不在线等，调用方只记日志
        return None
