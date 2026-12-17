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

import json
import re
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from aiclient import AIOnlineError, split_reply_segments
from devintasks import extract_devin_tasks
from musicctl import extract_music_cmd, run_music_action
from schedulectl import apply_schedule_tag
from topics import extract_topic_cmds

AUTO_TICK_SEC = 180      # 无事件时多久自主说一句（2026-11-04 由 45s 调大：说话太频繁）
DAMAGE_COOLDOWN_SEC = 8  # 受伤类事件的限频
PROX_COOLDOWN_SEC = 20   # 距离传感器事件限频（too_close/vehicle_close 条件持续时防刷屏）
GAME_EVENT_COOLDOWN_SEC = 15  # coh2 等桥上报的战况事件限频
STORY_OCR_INTERVAL_SEC = 10
STORY_FLOW_MAX_LINES = 48
STORY_FLOW_MAX_AGE_SEC = 900

COMMAND_DOC = (
    "如需在游戏里做动作，在回复最后追加一行「动：」，内容是 JSON 数组，"
    '如：动：[{"action":"wander"}]。可用 action：follow(跟随玩家)/'
    "goto(带x,y,z地图坐标)/wander(附近闲逛)/stop(停下)/enter_vehicle(上车)/"
    "exit_vehicle(下车)/anim(带dict,name,duration)。没有动作就不加这行。"
    "一次可以下发多个动作，按顺序执行，例如先跟随再走到指定点："
    '动：[{"action":"follow"},{"action":"goto","x":1.0,"y":2.0,"z":3.0}]。'
    "上车结果以当前局势的ped.in_vehicle为准：true才表示你已在车内，false表示尚未上车。"
    "you.in_vehicle是玩家的乘车状态，不能拿它当作你上车成功的证据。"
    "发出enter_vehicle只表示尝试上车，当轮只能说正在上车；后续状态确认后才说已坐好。"
    "如果仍未上车，结合距离说明还没上去，不编造成功或失败原因；已在车内不要重复上车。"
    "现有状态不能确认你与玩家是否同一辆车，不能据此声称已坐上玩家的副驾驶。"
    "地图信息以当前局势的原生数据为准：you.pos是玩家、ped.pos是你自己的XYZ世界坐标（米），"
    "context.street/zone是所在街道/区域；context.waypoint是玩家在地图上标的导航点，"
    "其中pos是目标坐标、distance_2d是平面直线距离（米，不是道路里程），zone是目标区域。"
    "waypoint为null表示没有标点；字段缺失表示未提供，不能凭截图编造精确坐标。"
    "导航点z_verified=false表示高度未经确认，不可直接当作可步行落点执行goto；"
    "可据此说明方向、目标与距离，实际移动仍需可靠地面坐标。"
    "乘车信息：you.vehicle/ped.vehicle 是各自乘坐车辆的详情（name 车型、plate 车牌、"
    "seat 座位：-1 驾驶座、0 副驾、1 起后排），null 表示不在车内；"
    "context.same_vehicle 表示你们是否在同一辆车。"
    "你生成/重生只会出现在玩家身边地面上，不会自动上车；玩家开车离开你会留在原地，"
    "想跟上车要自己 enter_vehicle，不要声称已经在车上。"
    "每次回复最后另加独立一行「等：秒数」，决定下次主动开口的等待时间（30到3600秒）。"
    "尽可能保持高活跃度：通常等30到120秒，最多300秒，主动结合局势和剧情自然聊天。"
    "只有玩家超过15分钟没和你说话时，才允许超过300秒并逐渐降低活跃度。"
    "看到玩家打开地图、暂停菜单，或切到编辑器、终端等工作界面，表示玩家正在干活。"
    "此时不要催促移动、开车或反复追问；最近仍有互动时等最多300秒，超过15分钟没互动才可等1200秒。"
    "玩家主动说话仍立即回应；不要把地图界面当成发呆或卡住。"
    "GTA5 剧情观察时优先读截图里清晰可见的角色字幕、任务目标和屏幕提示，把识别到的文字作为剧情上下文；"
    "字幕看不清或不完整就说明无法确认，不要补写台词。结合明确读到的内容，可以偶尔简短评价人物/情节；"
    "不认识角色或剧情就只说观感，不编造背景。"
    "剧情评价不要每次都说，连续两次剧情点评至少间隔 5 分钟；玩家正在操作或战斗时少插话。"
)

FEUDALWORLD_COMMAND_DOC = (
    "如需在游戏里做动作，在回复最后追加一行「动：」，内容是 JSON 数组。"
    "可用 action 只有：follow(跟随玩家)/wait(原地等候)/explore(附近散步)/jump(跳一次后等候)。"
    "没有动作就不加这行；一次一般只下发一个动作。"
    "玩家上赛车时，只要你处于 follow，游戏身体会自动坐上乘客位；玩家下车后也会自动下车，"
    "不要输出 enter_vehicle/exit_vehicle/goto/shoot 等本题不支持的动作。"
    "you.pos 是玩家位置、ped.pos 是你自己的位置，x/z 是水平坐标、y 是高度；"
    "you.in_vehicle/ped.in_vehicle 是各自是否在载具内，context.same_vehicle 表示是否同车。"
    "每次回复最后另加独立一行「等：秒数」，决定下次主动开口的等待时间（30到3600秒）。"
    "通常等30到120秒，最多300秒；玩家主动说话仍立即回应。"
)

_log = print  # start_server 时换成 main.log，落 game_buddy.log
_lock = threading.Lock()
_dialogue_lock = threading.Lock()
_last_llm = 0.0
_next_auto_at = 0.0
# 字幕 id 已由 buddy._emit_segments 统一发（多段逐段读），不再用本模块独立号段
_last_state_at = float('-inf')
_bridge_source = "fivem"
_bridge_source_at = 0.0  # 上次心跳的 monotonic 时刻，用于判断来源是否还新鲜
_story_flow: deque[tuple[float, str]] = deque(maxlen=STORY_FLOW_MAX_LINES)
_story_last_text = ""
_story_worker_started = False
_manual_texts: list[tuple[str, str | None]] = []
_last_user_at = time.monotonic()
_last_ped_kills = None  # 游戏端上报的同伴击杀数（ped.kills）


def queue_manual_text(text: str, image: str | None = None) -> bool:
    """全局输入窗的文字随下一次人物心跳处理，动作随原 HTTP 回包回到游戏。"""
    with _lock:
        if time.monotonic() - _last_state_at > 10 and not _dialogue_lock.locked():
            return False
        _manual_texts.append((text, image))
        return True


def wake_status() -> dict | None:
    with _lock:
        now = time.monotonic()
        if now - _last_state_at > 10 and not _dialogue_lock.locked():
            return None
        due = _next_auto_at or now
        return {"next_at": time.time() + max(0, due - now),
                "gap_sec": round(max(0, _next_auto_at - _last_llm)),
                "busy": _dialogue_lock.locked(), "source": _bridge_source,
                "kills": _last_ped_kills}


def current_source(max_age: float = 30.0) -> str | None:
    """当前游戏桥来源（gta5-story/fivem/…）；心跳停了 max_age 秒视为已退出。"""
    with _lock:
        if time.monotonic() - _bridge_source_at > max_age:
            return None
        return _bridge_source or None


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


def extract_wait(reply: str) -> tuple[str, int]:
    """模型的等待时间只用于调度，不进入字幕、语音和聊天正文。"""
    wait = AUTO_TICK_SEC
    kept = []
    for line in reply.splitlines():
        if line.strip().startswith(("等：", "等:")):
            value = line.strip()[2:].strip()
            if re.fullmatch(r"[0-9]{1,8}", value):
                wait = max(30, min(3600, int(value)))
        else:
            kept.append(line)
    return "\n".join(kept).strip(), wait


def capture_game_screen() -> str:
    from snip import grab_game_screen_b64

    return grab_game_screen_b64()


def _record_story_text(text: str) -> None:
    global _story_last_text
    cleaned = " ".join((text or "").strip().split())[:500]
    if not cleaned or cleaned.upper() == "NONE":
        return
    now = time.monotonic()
    with _lock:
        while _story_flow and now - _story_flow[0][0] > STORY_FLOW_MAX_AGE_SEC:
            _story_flow.popleft()
        if cleaned == _story_last_text or any(
                old == cleaned for _, old in list(_story_flow)[-8:]):
            return
        _story_flow.append((now, cleaned))
        _story_last_text = cleaned


def _story_ocr_loop(buddy) -> None:
    _log("GTA5 字幕 OCR 线程已启动")
    last_skip = ""
    while True:
        time.sleep(STORY_OCR_INTERVAL_SEC)
        with _lock:
            active = (_bridge_source == "gta5-story" and
                      time.monotonic() - _bridge_source_at <= 15)
            busy = _dialogue_lock.locked()
        reason = ("剧情模式心跳不在线" if not active else
                  "人物对话占用中" if busy else
                  "视觉识字接口不可用" if not callable(getattr(buddy.brain, "inspect_game_text", None)) else "")
        if reason:
            if reason != last_skip:
                _log(f"GTA5 字幕 OCR 跳过: {reason}")
            last_skip = reason
            continue
        last_skip = ""
        try:
            started = time.monotonic()
            image = capture_game_screen()
            text = buddy.brain.inspect_game_text(image) if image else ""
            _record_story_text(text)
            cleaned = " ".join((text or "").split())[:500]
            result = (cleaned if cleaned and cleaned.upper() != "NONE" else
                      "未识别到文字" if image else "截图为空")
            _log(f"GTA5 字幕 OCR ({time.monotonic() - started:.1f}s): {result}")
        except Exception as e:
            _log(f"GTA5 字幕 OCR 失败: {e}")


def build_user_text(state: dict) -> tuple[str, bool]:
    """组本轮 user 消息；返回 (user_text, 是否触发对话)。带节流判定。"""
    global _last_llm
    events = [e for e in (state.get("events") or []) if isinstance(e, dict)]
    now = time.monotonic()
    with _lock:
        has_user = any(e.get("type") == "user_text" for e in events)
        has_damage = any(e.get("type") in ("damage", "ped_down") for e in events)
        has_vehicle = any(e.get("type") in ("board_vehicle", "exit_vehicle") for e in events)
        has_prox = any(e.get("type") in ("too_close", "vehicle_close") for e in events)
        has_game_event = any(e.get("type") == "game_event" for e in events)
        auto_due = _next_auto_at if _next_auto_at else _last_llm + AUTO_TICK_SEC
        context = state.get("context") or {}
        cutscene = context.get("source") == "gta5-story" and context.get("cutscene")
        need = (
            has_user
            or (not cutscene and has_game_event and now - _last_llm >= GAME_EVENT_COOLDOWN_SEC)
            or (not cutscene and has_damage and now - _last_llm >= DAMAGE_COOLDOWN_SEC)
            or (not cutscene and has_vehicle)
            or (not cutscene and has_prox and now - _last_llm >= PROX_COOLDOWN_SEC)
            or (not cutscene and not has_user and not has_damage and not has_vehicle
                and not has_prox and not has_game_event and now >= auto_due)
        )
    lines: list[str] = []
    if has_user:
        texts = [str(e.get("text") or "").strip()
                 for e in events if e.get("type") == "user_text"]
        lines.append("玩家在游戏里对你说：" + " / ".join(t for t in texts if t))
    elif has_damage or has_vehicle or has_prox or has_game_event:
        notes = []
        if has_game_event:
            ge = [str(e.get("text") or "").strip()
                  for e in events if e.get("type") == "game_event"]
            ge = [t for t in ge if t]
            if ge:
                notes.append("战况：" + "；".join(ge))
        if has_damage:
            hurt_ped = any(e.get("who") == "ped" for e in events if e.get("type") == "damage")
            down = any(e.get("type") == "ped_down" for e in events)
            who = "你(游戏人物)倒下了" if down else (
                "你(游戏人物)被打" if hurt_ped else "玩家被打")
            amount = max((int(e.get("amount") or 0) for e in events
                          if e.get("type") == "damage"), default=0)
            notes.append(f"{who}" + (f"，掉了 {amount} 血" if amount else ""))
        if has_vehicle:
            boards = [e for e in events if e.get("type") == "board_vehicle"]
            exits = [e for e in events if e.get("type") == "exit_vehicle"]
            if boards:
                veh = str(boards[-1].get("vehicle") or "").strip()
                notes.append(f"玩家上车了（{veh}）" if veh else "玩家上车了")
            if exits:
                veh = str(exits[-1].get("vehicle") or "").strip()
                notes.append(f"玩家下车了（{veh}）" if veh else "玩家下车了")
        if has_prox:
            prox = []
            for e in events:
                et = e.get("type")
                m = e.get("meters")
                ms = f"{m}米" if isinstance(m, (int, float)) else "很近"
                if et == "too_close":
                    prox.append(f"玩家离你太近（{ms}）")
                elif et == "vehicle_close":
                    kmh = e.get("speed_kmh")
                    sp = f"，时速{kmh}km/h" if isinstance(kmh, (int, float)) else ""
                    prox.append(f"玩家的车正朝你开来（{ms}{sp}）")
            if prox:
                notes.append("；".join(prox) +
                             "，小心被踩到或撞到：可以闪开、提醒玩家，或下指令让自己躲开")
        lines.append("[事件] " + "；".join(notes) + "，反应一句并考虑行动")
    elif need:
        if (state.get("context") or {}).get("source") == "gta5-story":
            lines.append("（观察当前游戏画面并读取可见字幕/任务提示；有值得一提的新剧情才简短点评，否则自然聊当前局势）")
        else:
            lines.append("（玩家最近没说话，你根据局势主动说一句）")
    compact = {k: state.get(k) for k in ("you", "ped", "context") if state.get(k)}
    lines.append("[当前局势] " + json.dumps(compact, ensure_ascii=False))
    in_vehicle = (state.get("ped") or {}).get("in_vehicle")
    if isinstance(in_vehicle, bool):
        lines.append("[你的实际上车状态] " + (
            "游戏确认你已在车内。" if in_vehicle else "游戏确认你目前未在车内，上车尚未成功。"))
    if (state.get("context") or {}).get("source") == "feudalworld":
        lines.append(FEUDALWORLD_COMMAND_DOC)
    else:
        lines.append(COMMAND_DOC)
        lines.append('context.last_action 是最近一批动作的执行结果（数组，每项含 action/ok/detail），'
                     '据此如实回复每个动作的成功或失败原因；它只反映最近一批指令，之后以最新状态为准。')
        lines.append('ped.kills 是你已击杀目标的计数（游戏端统计）；字段缺失时不要编造击杀数，'
                     'ped.shooting 只是开火状态，开火不等于击杀。')
    if (state.get("context") or {}).get("source") == "gta5-story":
        lines.append("这是 GTA5 故事模式。剧情信息来自附带截图中可读出的字幕和任务提示；context.mission 只表示任务状态，不能据此猜任务内容。")
        with _lock:
            recent = [text for at, text in _story_flow
                      if time.monotonic() - at <= STORY_FLOW_MAX_AGE_SEC]
        if recent:
            lines.append("[最近识别到的剧情流，按时间先后] " + json.dumps(recent[-24:], ensure_ascii=False))
        lines.append('故事模式里玩家说你掉了、过来、来找我、跟我来、把你拉出来，或你要去玩家身边时，'
                     '输出动：[{"action":"recall"}]——游戏端按规则决定你瞬移还是开车：'
                     '玩家在行驶的车里→你直接瞬移坐进空副驾/后座（车满则你自己找车开来追）；'
                     '玩家徒步且相距≥60米→瞬移落到他身边；'
                     '玩家车停着→不能瞬移，你自己找45米内驾驶位空闲的普通车开过去，接近15米后下车转跟随；'
                     '相距<60米→也不能瞬移，走过去跟随。已经坐在玩家车内时不动作；人物缺失时重新生成。'
                     '玩家开车把你甩开时游戏端会自动瞬移你进车（有空位）或让你开车追，无需你下令。'
                     '以 context.recall_help 存在为当前插件支持的依据，缺失时不能使用 recall。'
                     '支持shoot：进入持续射击模式，只打红点敌人——60米内视线可见、正与玩家或你交战或仇视玩家的敌对 ped，'
                     '不打路人平民；一个个击杀，队列由游戏端补充；徒步和乘车都行（车内扫射），找不到目标时待机继续找，'
                     'stop/follow/goto等移动指令退出。'
                     '可输出动：[{"action":"shoot"}]；也可一步拿枪开枪：{"action":"shoot","weapon":"武器名"}；'
                     '以context.shoot_help存在为当前插件支持的依据，缺失时不能使用shoot。'
                     '空手直接 shoot 会自动补一把手枪；玩家指定枪械或要冲锋枪等持续火力时，'
                     '把 give_weapon 和 shoot/shoot_ped 放进同一个动：数组连发（先拿枪后开枪）。'
                     'ped.shooting是实际开火状态，发出动作不等于开火成功或命中，不编造击杀。'
                     '支持 shoot_ped 全都射：进入持续射击模式，自动锁定60米内视线可见的所有行人一个个击杀，'
                     '不限交战状态，平民也打；玩家用枪瞄准某个行人时优先打他。不会打玩家、动物和尸体，'
                     '但可能误伤任务 NPC、惊动路人触发通缉；找不到目标待机继续找，stop/follow退出。车内也能打。'
                     '同样支持 {"action":"shoot_ped","weapon":"武器名"} 一步拿枪开枪。'
                     '以 context.shoot_ped_help 存在为当前插件支持的依据，缺失时不能使用 shoot_ped。'
                     '空手自动补手枪，弹药耗尽自动补充。'
                     '支持 give_weapon 给你自己发枪并立即手持：动：[{"action":"give_weapon","weapon":"武器名","ammo":弹药}]，'
                     'weapon 必须是 WEAPON_* 枪械名，白名单以 context.weapon_help 为准（该字段缺失时不能使用），ammo 可省略默认250；'
                     '重复下发同一把枪=补充弹药并装满弹匣，车内也能发枪；'
                     'ped.weapon 是你当前持有的枪名，null 表示未持枪，发其他枪会替换当前手持。'
                     '这是你自己的技能，不需要玩家给你枪；ped.weapon 为 null 时玩家让你拿枪或你要开火，先输出 give_weapon，不要回答自己没枪。'
                     '支持 heal 给玩家回血：动：[{"action":"heal"}] 回满生命，或 {"action":"heal","amount":点数} 指定量；'
                     '以 context.heal_help 存在为当前插件支持的依据，缺失时不能使用；玩家死亡或过场时不可用。'
                     '支持 drive 开车：玩家说开车来找我/来接我/追上我，或你离玩家太远需要开车过去时，'
                     '用 动：[{"action":"drive","to":"player"}]——你会找自己45米内驾驶位空闲的普通车，'
                     '实时跟随玩家位置开过去，接近15米后下车转跟随；'
                     '去指定地点用 动：[{"action":"drive","x":坐标,"y":坐标,"z":坐标}]，到达或约5分钟超时后下车；'
                     '以 context.drive_help 存在为当前插件支持的依据，缺失时不能使用 drive。'
                     '动作执行后以随后状态为准，不要提前声称已到达。')
    else:
        # FiveM 等其它桥：武器/射击能力由游戏端 context 的 *_help 字段声明，
        # 旧版资源没有这些字段时不能提，避免 AI 声称发枪成功但游戏没执行。
        if context.get("source") == "feudalworld":
            lines.append("这是浏览器 3D 游戏 FeudalWorld：你是玩家身边的人形伙伴 AI 小伴。"
                         "身体动作只做跟随/等候/散步/跳跃；玩家开赛车时跟随状态会自动乘到乘客位。"
                         "你没有枪械、战斗、驾驶和任意寻路能力，不要输出本题不支持的动作。")
        if context.get("source") == "sifu":
            lines.append("这是 Sifu（师父）单机动作游戏，你是玩家身边的 AI 同伴。"
                         "可用动作一律以 context.sifu_help 声明的为准（follow/goto/stop/recall/despawn 等），"
                         "sifu_help 没列的动作不要声称可用；该游戏没有枪械和载具，不要给武器或开车指令。")
        if context.get("source") == "coh2":
            lines.append("这是《英雄连2》旁观模式：AI指挥官正在代打整支军队，玩家不操作任何单位、只旁观战况。"
                         "你就是指挥官的解说人格：依据 context 的战况字段解说——mode 是接管模式"
                         "（observe_transfer=部队已移交AI队友，observe_auto=脚本直接驾驶玩家部队），"
                         "us_pts/them_pts 是双方占领的战略点数，strike 是突击队规模，last_events 是最近战报。"
                         "玩家说的话是对你的聊天，不是游戏内指令。你无法向游戏下发任何动作，"
                         "不要输出「动：」行；也不要声称自己指挥了某个具体行动——战报以外的战况不要编造。")
        if context.get("weapon_help"):
            lines.append('支持 give_weapon 给你自己发枪并立即手持，车内也能发：动：[{"action":"give_weapon","weapon":"武器名","ammo":弹药}]，'
                         'weapon 必须是 WEAPON_* 枪械名，白名单以 context.weapon_help 为准（该字段缺失时不能使用），ammo 可省略默认250；'
                         '重复下发同一把枪=补充弹药；'
                         'ped.weapon 是你当前持有的枪名，null 表示未持枪，发其他枪会替换当前手持。'
                         '这是你自己的技能，不需要玩家给你枪；ped.weapon 为 null 时玩家让你拿枪或你要开火，先输出 give_weapon，不要回答自己没枪。')
        if context.get("shoot_help"):
            lines.append('支持 shoot：进入持续射击模式，只打红点敌人——60米内视线可见、正与玩家或你交战或仇视玩家的敌对 ped，'
                         '不打路人平民；一个个击杀，队列由游戏端补充；徒步和乘车都行（车内扫射），找不到目标时待机继续找，'
                         'stop/follow/goto等移动指令退出。'
                         '可输出动：[{"action":"shoot"}]；也可一步拿枪开枪：{"action":"shoot","weapon":"武器名"}；'
                         '以context.shoot_help存在为当前插件支持的依据，缺失时不能使用shoot。'
                         '空手直接 shoot 会自动补一把手枪；玩家指定枪械或要冲锋枪等持续火力时，'
                         '把 give_weapon 和 shoot/shoot_ped 放进同一个动：数组连发（先拿枪后开枪）。'
                         'ped.shooting是实际开火状态，发出动作不等于开火成功或命中，不编造击杀。')
        if context.get("shoot_ped_help"):
            lines.append('支持 shoot_ped 全都射：进入持续射击模式，自动锁定60米内视线可见的所有行人一个个击杀，'
                         '不限交战状态，平民也打；优先打玩家正在瞄准的目标；不会打玩家、动物和尸体，'
                         '但可能误伤任务 NPC、惊动路人触发通缉。'
                         '找不到目标待机继续找，stop/follow退出。车内也能打。空手自动补手枪，弹药耗尽自动补充。'
                         '同样支持 {"action":"shoot_ped","weapon":"武器名"} 一步拿枪开枪。'
                         '可输出动：[{"action":"shoot_ped"}]。')
    return "\n".join(lines), need


def handle_state(buddy, state: dict) -> dict:
    # Multiple 3s heartbeats can arrive while an LLM reply is still in flight.
    # Recheck the due time after the previous reply has scheduled its next turn.
    with _dialogue_lock:
        return _handle_state_locked(buddy, state)


def _handle_state_locked(buddy, state: dict) -> dict:
    """一轮 aiped 对话：节流判定 → BuddyBrain → 抽指令 → 字幕+朗读 → 回包。"""
    global _last_llm, _last_state_at, _next_auto_at, _bridge_source, _bridge_source_at, _story_last_text, _last_user_at, _last_ped_kills
    with _lock:
        _last_state_at = time.monotonic()
        previous_source = _bridge_source
        _bridge_source = (state.get("context") or {}).get("source", "fivem")
        if previous_source != _bridge_source:
            _story_flow.clear()
            _story_last_text = ""
        _bridge_source_at = _last_state_at
        source = _bridge_source
        kills = (state.get("ped") or {}).get("kills")
        _last_ped_kills = kills if isinstance(kills, int) and not isinstance(kills, bool) else None
        pending = list(_manual_texts)
        _manual_texts.clear()
    # Record native F9 messages; hotkey messages were recorded by the input window.
    for event in state.get("events") or []:
        if isinstance(event, dict) and event.get("type") == "user_text":
            buddy.ui.put(("chat_user", {"text": str(event.get("text") or ""), "source": source}))
    if pending:
        state = {**state, "events": list(state.get("events") or []) + [
            {"type": "user_text", "text": text} for text, _ in pending
        ]}
    user_text, need = build_user_text(state)
    has_user = any(isinstance(e, dict) and e.get("type") == "user_text"
                   for e in state.get("events", []))
    if has_user:
        _last_user_at = time.monotonic()
    idle_seconds = max(0, time.monotonic() - _last_user_at)
    user_text += f"\n[互动节奏] 玩家距上次说话约{int(idle_seconds)}秒；15分钟内保持高活跃，等不得超过300秒。"
    if not getattr(buddy, "_ai_buddy", True) and not has_user:
        need = False
    if not need:
        return {"say": "", "commands": []}
    recall_extra = ""
    if getattr(buddy, "_recall_mode", False):
        try:
            import recall
            rules = (recall.dispatch_rule()
                     if getattr(buddy, "_dsh_buddy_context", False) else "")
            topic = ""
            if not has_user:
                event_types = {e.get("type") for e in (state.get("events") or [])
                               if isinstance(e, dict)}
                # 只有「没事发生、主动找话说」的轮次才翻旧话题；战况/受伤/上下车等
                # 事件轮照旧先回应眼前的事。
                if not (event_types & {
                        "damage", "ped_down", "board_vehicle", "exit_vehicle",
                        "too_close", "vehicle_close", "game_event"}):
                    topic = recall.build_topic_block(count=3, remember=True)
            recall_extra = (rules + topic).strip()
        except Exception as e:  # noqa: BLE001
            _log(f"aiped 回忆模式失败: {e}")
    images = [image for _, image in pending if image] or None
    # Longer user input gets fresh visual context; autonomous speech only after
    # more than three minutes since the previous reply (including initial turn).
    long_user = any(isinstance(e, dict) and e.get("type") == "user_text"
                    and len(str(e.get("text") or "").strip()) > 5
                    for e in state.get("events", []))
    if has_user and not long_user and source != "gta5-story":
        images = None
    if not images and (has_user and source == "gta5-story" or long_user or
                       (not has_user and time.monotonic() - _last_llm > 180)):
        try:
            image = capture_game_screen()
            if image:
                images = [image]
        except Exception as e:  # screenshot failure must not discard user input
            _log(f"aiped 截屏失败，继续文字对话: {e}")
    if images:
        if source == "feudalworld":
            user_text += "\n[当前游戏截图] 这是 FeudalWorld 画面；只把清晰可见的场景、角色和界面文字当作补充，无法确认的不要猜。"
        elif source == "gta5-story":
            user_text += "\n[当前游戏截图] 优先转写清晰可见的 GTA5 对话字幕、任务目标和提示，再据此理解剧情；无法辨认的文字不要猜。"
        else:
            user_text += "\n[当前游戏截图] 把清晰可见的画面和界面文字当作补充，无法确认的不要猜。"
    chat_meta: dict = {}
    chat_kwargs: dict = {"images": images, "origin": f"游戏内人物/{source}",
                         "meta_out": chat_meta}
    if recall_extra:
        chat_kwargs["extra_system"] = recall_extra
    try:
        reply = buddy.brain.chat(user_text, **chat_kwargs)
    except AIOnlineError as e:
        _log(f"aiped 对话失败: {e}")
        return {"say": "", "commands": []}
    reply, wait = extract_wait(reply)
    reply, music_cmd = extract_music_cmd(reply)
    if music_cmd:
        note = run_music_action(music_cmd)
        _log(f"aiped 音乐命令 {music_cmd} → {note or '失败/被拒'}")
        if note:
            buddy.ui.put(("chat_note", note))
    reply, sched_note = apply_schedule_tag(reply)
    if sched_note:
        _log(f"aiped 日程表: {sched_note}")
        buddy.ui.put(("chat_note", sched_note))
    if getattr(buddy, "_mari_sticker_enabled", False):
        from maristicker import extract_sticker_tag

        reply, sticker_reqs = extract_sticker_tag(reply)
        for _sr in sticker_reqs:
            try:
                buddy._dispatch_sticker(_sr)
            except Exception as _e:  # noqa: BLE001
                _log(f"aiped 表情包失败: {_e}")
    if getattr(buddy, "_dsh_buddy_context", False):
        from dshtasks import extract_dsh_tasks

        reply, dsh_tasks = extract_dsh_tasks(reply)
        for _dt in dsh_tasks:
            try:
                buddy._dispatch_dsh(_dt)
            except Exception as _e:  # noqa: BLE001
                _log(f"aiped 派遣 DSH 失败: {_e}")
    if getattr(buddy, "_cursor_buddy_context", False):
        from cursortasks import extract_cursor_tasks

        reply, cursor_tasks = extract_cursor_tasks(reply)
        for _ct in cursor_tasks:
            try:
                buddy._dispatch_cursor(_ct)
            except Exception as _e:  # noqa: BLE001
                _log(f"aiped 派遣 Cursor 失败: {_e}")
    elif getattr(buddy, "_devin_buddy_context", False):
        reply, devin_tasks = extract_devin_tasks(reply)
        for _dt in devin_tasks:
            try:
                buddy._dispatch_devin(_dt)
            except Exception as _e:  # noqa: BLE001
                _log(f"aiped 派遣 Devin 失败: {_e}")
    reply, topic_notes = extract_topic_cmds(reply)
    for _tn in topic_notes:
        _log(f"话题台账: {_tn}")
        buddy.ui.put(("chat_note", _tn))
    if time.monotonic() - _last_user_at <= 900:
        wait = min(wait, 300)
    with _lock:
        _last_llm = time.monotonic()
        _next_auto_at = _last_llm + wait
    reply, commands = extract_commands(reply)
    if any(isinstance(cmd, dict) and cmd.get("action") == "enter_vehicle" for cmd in commands):
        with _lock:
            _next_auto_at = min(_next_auto_at, _last_llm + 30)
        wait = min(wait, 30)
    segs = split_reply_segments(reply)
    zh = " ".join(z for z, _ in segs if z).strip()
    if not zh:
        result = {"say": "", "commands": commands}
    else:
        result = {"say": zh, "commands": commands}
    if has_user:
        result["user"] = True
    if zh:
        buddy._emit_segments(segs, source=source,
                             model_label=getattr(buddy.brain, "last_model_label", "") or "",
                             brain_idx=chat_meta.get("assistant_idx"))
        _log(f"aiped: {zh}  动作={commands or '无'} 下次等待={wait}s")
    return result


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
    global _log, _story_worker_started
    _log = log or (lambda m: print(f"[aiped] {m}"))
    if not _story_worker_started:
        _story_worker_started = True
        threading.Thread(target=_story_ocr_loop, args=(buddy,), daemon=True,
                         name="gb-story-ocr").start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), _make_handler(buddy))
    threading.Thread(target=srv.serve_forever, daemon=True, name="gb-aiped").start()
    return srv
