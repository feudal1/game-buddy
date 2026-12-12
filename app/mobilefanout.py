"""陪玩手机端：字幕/历史/语音片段广播（8797 HTTP，chat-proxy 8787 转发）。

手机 APK 连 chat-proxy：
  GET  /api/game-buddy/mobile/events?since=   SSE 增量事件
  GET  /api/game-buddy/mobile/audio/<id>    单段 WAV（津风 TTS）
  GET  /api/game-buddy/chat-history         对话正本（已有）
"""
from __future__ import annotations

import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_lock = threading.Lock()
_seq = 0
_events: list[dict[str, Any]] = []
_subs: set[queue.Queue] = set()
_listener_touch = 0.0
AUDIO_DIR = Path(__file__).with_name("mobile_audio")
KEEP_EVENTS = 400
KEEP_AUDIO = 48


def _next_seq() -> int:
    global _seq
    with _lock:
        _seq += 1
        return _seq


def touch_listener() -> None:
    global _listener_touch
    with _lock:
        _listener_touch = time.time()


def has_listeners() -> bool:
    with _lock:
        if _subs:
            return True
        return (time.time() - _listener_touch) < 120.0


def subscribe() -> queue.Queue:
    q: queue.Queue = queue.Queue(maxsize=200)
    with _lock:
        _subs.add(q)
    return q


def unsubscribe(q: queue.Queue) -> None:
    with _lock:
        _subs.discard(q)


def _broadcast(item: dict[str, Any]) -> None:
    with _lock:
        _events.append(item)
        if len(_events) > KEEP_EVENTS:
            _events[:] = _events[-KEEP_EVENTS:]
        dead: list[queue.Queue] = []
        for sub in _subs:
            try:
                sub.put_nowait(item)
            except queue.Full:
                dead.append(sub)
        for sub in dead:
            _subs.discard(sub)


def store_audio(wav: bytes) -> str | None:
    if not wav or len(wav) < 44:
        return None
    AUDIO_DIR.mkdir(exist_ok=True)
    aid = uuid.uuid4().hex[:16]
    path = AUDIO_DIR / f"{aid}.wav"
    try:
        path.write_bytes(wav)
    except OSError:
        return None
    try:
        files = sorted(AUDIO_DIR.glob("*.wav"), key=lambda p: p.stat().st_mtime)
        for old in files[:-KEEP_AUDIO]:
            old.unlink(missing_ok=True)
    except OSError:
        pass
    return aid


def read_audio(aid: str) -> bytes | None:
    name = Path(str(aid or "")).name
    if not name or ".." in name:
        return None
    path = AUDIO_DIR / f"{name}.wav"
    if not path.is_file():
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def events_since(since: int = 0, limit: int = 120) -> list[dict]:
    with _lock:
        rows = [e for e in _events if int(e.get("seq") or 0) > since]
    return rows[-limit:] if limit > 0 else rows


def publish_subtitle(
    *,
    zh: str,
    ja: str = "",
    sub_id: int | None = None,
    model: str = "",
    source: str | None = None,
    audio_id: str | None = None,
    wait_voice: bool = False,
) -> dict:
    item = {
        "seq": _next_seq(),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "type": "subtitle",
        "zh": str(zh or ""),
        "ja": str(ja or ""),
        "sub_id": sub_id,
        "model": model or "",
        "source": source or "",
        "audio_id": audio_id or "",
        "wait_voice": bool(wait_voice),
    }
    _broadcast(item)
    return item


def publish_history_line(*, role: str, text: str, stamp: str | None = None,
                         source: str | None = None) -> dict:
    if not text:
        return {}
    item = {
        "seq": _next_seq(),
        "ts": stamp or time.strftime("%Y-%m-%d %H:%M:%S"),
        "type": "history",
        "role": str(role or ""),
        "text": str(text),
        "source": source or "",
    }
    _broadcast(item)
    return item


def publish_notice(text: str) -> dict:
    item = {
        "seq": _next_seq(),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "type": "notice",
        "text": str(text or ""),
    }
    _broadcast(item)
    return item