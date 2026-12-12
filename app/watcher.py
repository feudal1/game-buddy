"""轮询状态 JSON（SourceMod 插件 / GTA5 .asi 插件写的），产出「新事件」与上/下线信号。

插件侧（plugin/l4d2_game_state.sp / plugin/gta5_game_state.cpp）：
  - 周期写状态 JSON（L4D2 每 2s；GTA5 1Hz 心跳 + 事件立即）
  - events 带单调递增 seq，本模块用 seq 去重
  - 文件 mtime 停更 > 20s 视为下线（退出游戏/单人局）

事件表（NOTABLE / EVENT_PHRASES）按游戏可替换：L4D2 用模块级默认表，
GTA5 在 gta5_reader.Gta5Watcher 里传自己的表。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable

# 状态文件 mtime 超过此秒数未刷新 → 视为游戏未在跑（读盘旧 JSON 不算上线）
STALE_SEC = 20.0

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
        notable: set[str] | None = None,
        phrases: dict[str, str] | None = None,
        name: str = "gb-watcher",
    ):
        super().__init__(daemon=True, name=name)
        self.path = Path(state_file)
        self.on_events = on_events
        self.on_online = on_online
        self.on_offline = on_offline
        self.poll_sec = poll_sec
        self._notable = notable if notable is not None else NOTABLE
        self._phrases = phrases if phrases is not None else EVENT_PHRASES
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
            if self._online and time.time() - self._mtime > STALE_SEC:
                self._online = False
                self._seen_first = False
                self.on_offline()
            return

        # 磁盘上很久没刷新的 JSON（游戏未开、上次存档）不能当「在线」
        if time.time() - self._mtime > STALE_SEC:
            self.state = data
            if self._online:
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

        notable = [e for e in fresh if e.get("e") in self._notable]
        if notable:
            self.on_events(
                [self._phrase(e) for e in notable],
                data,
            )

    def _phrase(self, e: dict) -> str:
        tpl = self._phrases.get(e.get("e", ""), "")
        if not tpl:
            return ""
        return tpl.format(a=e.get("a", "")).strip()


def state_summary(state: dict) -> str:
    """把最新状态压成给 LLM 的几行摘要（中文）。"""
    totals = state.get("totals") or {}
    mapt = state.get("map_totals") or {}
    parts = [
        "游戏:求生之路2",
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
