"""轮询 SourceMod 插件写的状态 JSON，产出「新事件」与上/下线信号。

插件侧（plugin/l4d2_game_state.sp）：
  - 每 2 秒 + 每次事件立即写 addons/sourcemod/data/game_buddy_state.json
  - events 带单调递增 seq，本模块用 seq 去重
  - 文件 mtime 停更 > 20s 视为下线（退出单人局/本地服）
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable

# 会触发 AI 主动吐槽的事件；special_down 太频繁，只进摘要不触发
NOTABLE = {
    "tank_spawn", "tank_down", "witch_killed", "incap", "revive",
    "survivor_died", "mission_lost", "finale_win", "chapter_done",
    "round_start", "map_start", "milestone_commons", "milestone_specials",
}

EVENT_PHRASES = {
    "tank_spawn": "坦克出现了",
    "tank_down": "坦克被放倒了",
    "witch_killed": "女妖被处理了",
    "incap": "{a}倒地了",
    "revive": "{a}被扶起来了",
    "survivor_died": "{a}死了",
    "mission_lost": "团灭了，任务失败",
    "finale_win": "终局过关，战役通关！",
    "chapter_done": "本章打完，进下一章",
    "round_start": "新一轮开始",
    "map_start": "进入 {a}",
    "milestone_commons": "本章普感杀到 {a}",
    "milestone_specials": "本章特感杀到 {a}",
}


class Watcher(threading.Thread):
    """state_file 有更新时回调；daemon 线程。"""

    def __init__(
        self,
        state_file: str,
        on_events: Callable[[list[str], dict], None],
        on_online: Callable[[], None],
        on_offline: Callable[[], None],
        poll_sec: float = 1.0,
    ):
        super().__init__(daemon=True, name="gb-watcher")
        self.path = Path(state_file)
        self.on_events = on_events
        self.on_online = on_online
        self.on_offline = on_offline
        self.poll_sec = poll_sec
        self._stop = threading.Event()
        self._last_seq = 0
        self._online = False
        self._mtime: float = 0.0
        self.state: dict = {}
        self._seen_first = False

    def stop(self) -> None:
        self._stop.set()

    def is_online(self) -> bool:
        return self._online

    # ---- 供自测注入 ----
    def _load(self) -> dict | None:
        try:
            if not self.path.exists():
                return None
            mtime = self.path.stat().st_mtime
            if mtime == self._mtime:
                return None  # 没变化
            self._mtime = mtime
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def run(self) -> None:
        while not self._stop.is_set():
            self._tick()
            self._stop.wait(self.poll_sec)

    def _tick(self) -> None:
        data = self._load()
        if data is None:
            # 文件没更新/不存在 → 判定下线
            if self._online and time.time() - self._mtime > 20:
                self._online = False
                self._seen_first = False
                self.on_offline()
            return

        self.state = data
        if not self._online:
            self._online = True
            self.on_online()

        events = data.get("events") or []
        if not self._seen_first:
            # 刚连上：不吃历史事件，只记 seq
            self._seen_first = True
            if events:
                self._last_seq = events[-1].get("s", 0)
            return

        fresh = [e for e in events if e.get("s", 0) > self._last_seq]
        if not fresh:
            return
        self._last_seq = fresh[-1].get("s", 0)

        notable = [e for e in fresh if e.get("e") in NOTABLE]
        if notable:
            self.on_events(
                [self._phrase(e) for e in notable],
                data,
            )

    @staticmethod
    def _phrase(e: dict) -> str:
        tpl = EVENT_PHRASES.get(e.get("e", ""), "")
        if not tpl:
            return ""
        return tpl.format(a=e.get("a", "")).strip()


def state_summary(state: dict) -> str:
    """把最新状态压成给 LLM 的几行摘要（中文）。"""
    totals = state.get("totals") or {}
    mapt = state.get("map_totals") or {}
    parts = [
        f"章节:{state.get('map', '?')}",
        f"今晚累计:普感{totals.get('commons', 0)} 特感{totals.get('specials', 0)} "
        f"爆头{totals.get('headshots', 0)} 女妖{totals.get('witch', 0)} 坦克{totals.get('tank', 0)}",
        f"本章:普感{mapt.get('commons', 0)} 特感{mapt.get('specials', 0)}",
    ]
    players = state.get("players") or []
    if players:
        team = "、".join(
            f"{p.get('n', '?')}({'机器人' if p.get('bot') else '真人'},"
            f"HP{p.get('hp', 0)}{'倒地' if p.get('incap') else ''},"
            f"杀{p.get('c', 0)}/{p.get('sp', 0)})"
            for p in players
        )
        parts.append(f"队伍:{team}")
    return "；".join(parts)
