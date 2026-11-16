"""生化危机4：重制版数据源：轮询 REFramework Lua 探针写的状态 JSON。

插件侧（plugin/re4_game_state.lua）：REFramework autorun 每秒采样
chainsaw.CharacterManager/InventoryManager/EquipmentManager 写游戏根目录
re4_game_buddy_state.json（沙箱无 os.getenv，相对路径 CWD=游戏目录）。
本模块只提供 RE4 的事件表与战况摘要，轮询逻辑完全复用 watcher.Watcher。
"""
from __future__ import annotations

from watcher import Watcher

# RE4 事件 → 是否主动吐槽；scene_change 太频繁只进摘要不触发
NOTABLE = {
    "player_dead", "player_hurt", "player_low", "player_heal",
    "boss_engage", "boss_down", "kill_milestone",
    "weapon_change", "ammo_low", "mob_surge",
}

EVENT_PHRASES = {
    "player_dead": "{a}阵亡了",
    "player_hurt": "被狠揍了一下，血量剩 {a}%",
    "player_low": "血量见底，只剩 {a}%",
    "player_heal": "回了口血，到 {a}%",
    "boss_engage": "强敌出现：{a}",
    "boss_down": "{a}被击杀了",
    "kill_milestone": "今晚已放倒 {a} 个",
    "weapon_change": "换了 {a}",
    "ammo_low": "{a}弹药快见底了",
    "mob_surge": "周围一下冒出来 {a} 个敌人",
    "scene_change": "进了 {a}",
}


def re4_state_summary(state: dict) -> str:
    """把最新状态压成给 LLM 的几行摘要（中文）。"""
    p = state.get("player") or {}
    hmax = p.get("max") or 0
    pct = int(p.get("hp", 0) / hmax * 100) if hmax else 0
    parts = [
        "游戏:生化危机4重制版",
        f"角色:{p.get('name', '?')} 血量{pct}%{'(已阵亡)' if p.get('dead') else ''} "
        f"钱{state.get('money') if state.get('money') is not None else '?'}ptas",
    ]
    partner = state.get("partner") or {}
    if partner:
        amax = partner.get("max") or 0
        apct = int(partner.get("hp", 0) / amax * 100) if amax else 0
        parts.append(f"同伴:{partner.get('name', '?')} 血量{apct}%")
    w = state.get("weapon") or {}
    if w:
        ammo = f" {w.get('ammo')}/{w.get('cap')}" if w.get("ammo") is not None else ""
        parts.append(f"武器:{w.get('name', '?')}{ammo}")
    scene = state.get("scene")
    if scene:
        parts.append(f"场景:{scene}")
    bosses = [
        e for e in (state.get("enemies") or [])
        if e.get("boss") and (e.get("hp") or 0) > 0
    ]
    parts.append(
        f"敌人:{state.get('enemies_alive', 0)}个在场 本节已杀:{state.get('kills', 0)}"
    )
    for b in bosses[:3]:
        bm = b.get("max") or 0
        bpct = int(b.get("hp", 0) / bm * 100) if bm else 0
        parts.append(f"强敌:{b.get('name', '?')}({bpct}%)")
    return "；".join(parts)


class Re4Watcher(Watcher):
    """RE4 状态文件监视：表换成 RE4 的，其余复用。"""

    def __init__(self, state_file: str, on_events, on_online, on_offline, poll_sec: float = 1.0):
        super().__init__(
            state_file,
            on_events,
            on_online,
            on_offline,
            poll_sec=poll_sec,
            notable=NOTABLE,
            phrases=EVENT_PHRASES,
            name="gb-re4",
        )
