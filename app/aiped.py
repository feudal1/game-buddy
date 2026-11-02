"""FiveM AI 陪玩人物对话口（fivem-ai-ped 仓库的 aiped 资源直连本服务）。

协议：POST /aiped/state  ← {you, ped, context, events[]}（Lua 每 3s 上报）
      → {"say": 中文字幕, "commands": [{action...}]}
对话走 BuddyBrain（chat-proxy + 人设 + 滚动记忆，与手动文字对话共享上下文）；
回复里的「动：[...]」行抽成游戏指令回传；字幕/津风朗读复用 ui + speak_q 队列。
8796 是无响应的裸推送口，本同步口照 autoshots 8797 的 HTTP 模式另起 8809
（8798 上有别的 pythonw 服务轮换占用，别用）。
事件驱动节流：玩家说话必答；受伤限频；没事 AUTO_TICK_SEC 自主活跃一次。
"""
from __future__ import annotations

import itertools
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from aiclient import AIOnlineError, split_reply

AUTO_TICK_SEC = 45       # 无事件时多久自主说一句
DAMAGE_COOLDOWN_SEC = 8  # 受伤类事件的限频

COMMAND_DOC = (
    "如需在游戏里做动作，在回复最后追加一行「动：」，内容是 JSON 数组，"
    '如：动：[{"action":"wander"}]。可用 action：follow(跟随玩家)/'
    "goto(带x,y,z地图坐标)/wander(附近闲逛)/stop(停下)/enter_vehicle(上车)/"
    "exit_vehicle(下车)/anim(带dict,name,duration)。没有动作就不加这行。"
)

_log = print  # start_server 时换成 main.log，落 game_buddy.log
_lock = threading.Lock()
_last_llm = 0.0
_sub_ids = itertools.count(1_000_000)  # 与 main._sub_seq 错开，字幕 id 全局唯一


def extract_commands(reply: str) -> tuple[str, list]:
    """抽出「动：[...]」指令行 → (剩余回复, commands)；坏 JSON 静默丢弃。"""
    kept: list[str] = []
    commands: list = []
    for ln in (reply or "").splitlines():
        s = ln.strip()
        if s.startswith(("动：", "动:")):
            m = re.search(r"\[.*\]", s[2:], re.S)
            if m:
                try:
                    parsed = json.loads(m.group(0))
                    if isinstance(parsed, list):
                        commands = parsed
                except json.JSONDecodeError:
                    pass
            continue
        kept.append(ln)
    return "\n".join(kept).strip(), commands


def build_user_text(state: dict) -> tuple[str, bool]:
    """组本轮 user 消息；返回 (user_text, 是否触发对话)。带节流判定。"""
    global _last_llm
    events = [e for e in (state.get("events") or []) if isinstance(e, dict)]
    now = time.monotonic()
    with _lock:
        has_user = any(e.get("type") == "user_text" for e in events)
        has_damage = any(e.get("type") in ("damage", "ped_down") for e in events)
        need = (
            has_user
            or (has_damage and now - _last_llm >= DAMAGE_COOLDOWN_SEC)
            or (not has_user and not has_damage and now - _last_llm >= AUTO_TICK_SEC)
        )
    lines: list[str] = []
    if has_user:
        texts = [str(e.get("text") or "").strip()
                 for e in events if e.get("type") == "user_text"]
        lines.append("玩家在游戏里对你说：" + " / ".join(t for t in texts if t))
    elif has_damage:
        hurt_ped = any(e.get("who") == "ped" for e in events if e.get("type") == "damage")
        down = any(e.get("type") == "ped_down" for e in events)
        who = "你(游戏人物)倒下了" if down else (
            "你(游戏人物)被打" if hurt_ped else "玩家被打")
        amount = max((int(e.get("amount") or 0) for e in events
                      if e.get("type") == "damage"), default=0)
        lines.append(f"[事件] {who}" + (f"，掉了 {amount} 血" if amount else "") +
                     "，反应一句并考虑行动")
    elif need:
        lines.append("（玩家最近没说话，你根据局势主动说一句）")
    compact = {k: state.get(k) for k in ("you", "ped", "context") if state.get(k)}
    lines.append("[当前局势] " + json.dumps(compact, ensure_ascii=False))
    lines.append(COMMAND_DOC)
    return "\n".join(lines), need


def handle_state(buddy, state: dict) -> dict:
    """一轮 aiped 对话：节流判定 → BuddyBrain → 抽指令 → 字幕+朗读 → 回包。"""
    global _last_llm
    user_text, need = build_user_text(state)
    if not need:
        return {"say": "", "commands": []}
    try:
        reply = buddy.brain.chat(user_text)
    except AIOnlineError as e:
        _log(f"aiped 对话失败: {e}")
        return {"say": "", "commands": []}
    with _lock:
        _last_llm = time.monotonic()
    reply, commands = extract_commands(reply)
    zh, ja = split_reply(reply)
    if not zh:
        return {"say": "", "commands": commands}
    sub_id = next(_sub_ids)
    buddy.ui.put(("text", {"text": zh, "sub_id": sub_id, "wait_voice": bool(ja)}))
    if ja:
        buddy.speak_q.put((sub_id, ja))
    _log(f"aiped: {zh}  动作={commands or '无'}")
    return {"say": zh, "commands": commands}


def _make_handler(buddy):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            if self.path.split("?", 1)[0] != "/aiped/state":
                self._json(404, {"error": "not found"})
                return
            try:
                state = json.loads(
                    self.rfile.read(int(self.headers.get("Content-Length", 0)))
                    .decode("utf-8"))
                if not isinstance(state, dict):
                    raise ValueError("body 不是对象")
            except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
                self._json(400, {"error": "bad json"})
                return
            self._json(200, handle_state(buddy, state))

        def _json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            # 只绑 127.0.0.1；放开跨域方便调试页直读
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # 静音
            pass

    return Handler


def start_server(buddy, port: int = 8809, log=None) -> ThreadingHTTPServer:
    """起 aiped 对话口；返回 server 对象（便于自测用临时端口）。"""
    global _log
    _log = log or (lambda m: print(f"[aiped] {m}"))
    srv = ThreadingHTTPServer(("127.0.0.1", port), _make_handler(buddy))
    threading.Thread(target=srv.serve_forever, daemon=True, name="gb-aiped").start()
    return srv
