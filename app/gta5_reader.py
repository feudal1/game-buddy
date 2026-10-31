"""GTA5（增强版）数据源：轮询 .asi 插件写的状态 JSON（仅故事模式）。

插件侧（plugin/gta5_game_state.cpp）：ScriptHookV 脚本线程 250ms 采样差分事件，
1Hz 心跳 + 事件立即原子写盘；进 GTA Online 不写（SHV 本身会杀游戏）。
本模块只提供 GTA5 的事件表与战况摘要，轮询逻辑完全复用 watcher.Watcher。
"""
from __future__ import annotations

from watcher import Watcher

# GTA5 事件 → 是否主动吐槽（wasted/busted 这种大事件都值得说一句）
NOTABLE = {
    "wasted", "busted", "wanted_rise", "wanted_clear",
    "vehicle_enter", "vehicle_exit", "zone_change", "char_switch",
}

EVENT_PHRASES = {
    "wasted": "被干掉了，Wasted",
    "busted": "被抓了，Busted",
    "wanted_rise": "通缉升级到 {a} 星",
    "wanted_clear": "甩掉通缉了",
    "vehicle_enter": "上车了，{a}",
    "vehicle_exit": "下车了",
    "zone_change": "到了 {a}",
    "char_switch": "切换到 {a}",
}

_CHAR_CN = {"Michael": "麦克", "Franklin": "富兰克林", "Trevor": "崔佛"}


def gta5_state_summary(state: dict) -> str:
    """把最新状态压成给 LLM 的几行摘要（中文）。"""
    p = state.get("player") or {}
    v = state.get("vehicle") or {}
    place = state.get("place") or {}
    char = _CHAR_CN.get(p.get("char", "?"), p.get("char", "?"))
    wanted = p.get("wanted", 0)
    parts = [
        "游戏:GTA5剧情",
        f"角色:{char} 现金${p.get('money', 0)} 血量{p.get('hp', 0)}% "
        f"护甲{p.get('armor', 0)} 通缉{wanted}星{'(死亡中)' if p.get('dead') else ''}"
        f"{'(被逮捕中)' if p.get('busted') else ''}",
    ]
    if v.get("in"):
        parts.append(f"载具:{v.get('name', '?')} {v.get('speed_kmh', 0)}km/h 车况{v.get('body', 0)}")
    loc = "；".join(x for x in (place.get("zone", ""), place.get("street", "")) if x)
    if loc:
        parts.append(f"位置:{loc}")
    return "；".join(parts)


class Gta5Watcher(Watcher):
    """GTA5 状态文件监视：表换成 GTA5 的，其余复用。"""

    def __init__(self, state_file: str, on_events, on_online, on_offline, poll_sec: float = 1.0):
        super().__init__(
            state_file,
            on_events,
            on_online,
            on_offline,
            poll_sec=poll_sec,
            notable=NOTABLE,
            phrases=EVENT_PHRASES,
            name="gb-gta5",
        )
