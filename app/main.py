"""game-buddy 桌面陪玩字幕（纯 tkinter + winsound，无 Electron）。

- 字幕条：置顶透明窗，金色描边字（沿用 KiraAI desktop_subtitle 的样式），可拖动，
  右键收起本条；新内容自动弹出，N 秒后自动隐藏
- Ctrl+Alt+G：文字主动对话（全局热键呼出输入窗，Enter 发送，Esc 收起）
- Ctrl+Alt+S：框选截图 + 配文，发给视觉模型（通义 qwen-vl，经 chat-proxy）
- TTS：AI每段话朗读出来（GSV-lite → GPT-SoVITS api_role → SAPI 自动兜底）
- 连麦循环：每段话读完 → 读最新战况 → 继续说，直到游戏下线（speak_loop 配置）
- AI：工作助手 chat-proxy /api/chat（plainCompletion），上下文每小时重置
- 单实例：127.0.0.1:8796；其他程序往这个口发 UTF-8 文本即可推字幕
  （JSON {"cmd":"show","text":"..."} 或纯文本）

用法：pythonw app/main.py          控制台静默常驻
      pythonw app/main.py 开头语    已有实例时把开头语推送过去
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import config as cfgmod
from aiclient import (AIOnlineError, BuddyBrain, DirectGLM, JA_VOICE_STYLE,
                      split_reply, split_reply_segments, split_seen_marker,
                      state_summary_for)
from cadence import ACTIVITY_BANDS, AdaptiveCadence
from devintasks import extract_devin_tasks, launch_devin_task
from maristicker import extract_sticker_tag, generate as generate_sticker
from topics import extract_topic_cmds
from musicctl import extract_music_cmd, run_music_action
from schedulectl import apply_schedule_tag
from tts import Speaker
from watcher import Watcher

import autoshots
import recall

GB_PORT = 8796
IDLE_LOOK_LABEL = "闲时·看屏幕"  # 记录页标签 / autochat 任务标记（清 _idle_busy 也认它）
PERSON_LABEL_PROBE = "人员标签校验"  # 只让视觉模型判有/无人，不显示、不朗读、不计训练样本
BG = "black"          # 透明色键
FILL = "#FFD54A"      # 歌词金黄
OUTLINE = "#101010"
MAX_WIDTH = 900
MOD_ALT, MOD_CONTROL, MOD_SHIFT = 0x1, 0x2, 0x4
WM_HOTKEY = 0x0312
HK_INPUT, HK_SNIP = 1, 2
IDLE_MIN_GAP_SEC = 1200.0  # 闲时（没玩游戏）最快每 20 分钟看一眼；游戏里不设此下限
SUB_LINGER_MS = 5000      # 语音读完后字幕多停 5 秒再收（别跟语音同步消失）
IDLE_PRESENT_SEC = 300.0  # 闲时判人在：距上次键鼠输入 < 5 分钟算「在用电脑」
# 远端渠道（QQ 机器人 / 微信客服 / QQ 群）只回这一句：不喂主动巡视节奏、不调活跃度、不清朗读队列。
# 用户 2026-12-12 要求：QQ 调陪玩不要“开启心跳”（主动巡视/闲时看一眼的调频）。
# qqgroup（2026-12-13）：群里有人说话/被 @ 时回一句，同样不许把陪玩节奏带起来。
REMOTE_CHAT_SOURCES = ("qq", "wechat", "qqgroup")


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    try:
        with Path(__file__).with_name("game_buddy.log").open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def fmt_gap(sec: float) -> str:
    """陪玩间隔秒数 → 日志用「N 分钟」/「N 小时」（1 小时以上换算成小时）。"""
    if sec < 3600:
        return f"{round(sec / 60, 2):g} 分钟"
    return f"{round(sec / 3600, 2):g} 小时"


def build_email_notice(email_text: str) -> str:
    """163 邮件提醒的本轮 prompt。

    邮件内容只在当前这一轮提醒里用一次，不进 brain.history，后续对话不再携带。
    """
    return (
        "你是用户的陪玩搭档。用户的网易邮箱刚收到新邮件，发件人、主题和正文如下：\n"
        f"{email_text}\n"
        "像熟人一样用口语提醒用户：谁发来的、邮件里到底说了什么事；"
        "以正文为准，别自己编主题或正文里没有的细节；一两句说完别啰嗦；"
        "如果是验证码/登录码邮件，把具体码准确告诉用户。"
        "别用书面语、括号注释和 markdown。"
        "回复只写一段：「日：」开头写日语台词短句（供语音朗读），"
        "下一行「中：」开头写它的中文字幕翻译。"
    )


def _last_input_idle_sec() -> float:
    """距上次键鼠输入的秒数（Win32 GetLastInputInfo）；取不到当没在用（inf）。"""
    class _LII(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.wintypes.DWORD)]

    lii = _LII()
    lii.cbSize = ctypes.sizeof(_LII)
    try:
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return float("inf")
        tick = ctypes.windll.kernel32.GetTickCount()  # DWORD ms，与 dwTime 同源，差值抗 49.7 天回绕
        return max(0.0, ((tick - lii.dwTime) & 0xFFFFFFFF) / 1000.0)
    except Exception:  # noqa: BLE001
        return float("inf")


def forward_to_running(text: str) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", GB_PORT), timeout=1) as s:
            s.sendall(text.encode("utf-8"))
        return True
    except OSError:
        return False


def hotkey_loop(hotkeys: dict[int, tuple[int, list[int]]], ui: "queue.Queue") -> None:
    """hotkeys: {热键id: (mods, [vk 候选列表])}。

    配置的键被其他程序占用（RegisterHotKey 返回失败）时自动试下一个候选，
    最终生效的键通过 ("hotkey_map", {id: 键字符}) 回报给 GUI。
    退到候选键（或一个都没注册上）后每 5 秒重试配置键，抢回来再报一次——
    离线热键桩（hotkey_stub.py）在陪玩上线时让位，靠这里把键接回来。
    """
    user32 = ctypes.windll.user32
    registered: dict[int, int] = {}
    for hid, (mods, vks) in hotkeys.items():
        for vk in vks:
            if user32.RegisterHotKey(None, hid, mods, vk):
                registered[hid] = vk
                break
        if hid not in registered:
            log(f"热键 id={hid} 全部候选键注册失败（都被占用？）")
    ui.put(("hotkey_map", {hid: chr(vk) for hid, vk in registered.items()}))
    msg = ctypes.wintypes.MSG()
    pressed: dict[int, bool] = {}
    last_fire: dict[int, float] = {}
    last_retry = time.monotonic()

    def fire(hid: int) -> None:
        now = time.monotonic()
        if now - last_fire.get(hid, -1.0) >= 0.25:
            last_fire[hid] = now
            log(f'热键触发 id={hid} key={chr(registered[hid])}')
            ui.put(("hotkey", hid))

    try:
        while True:
            now = time.monotonic()
            if now - last_retry >= 5.0:
                last_retry = now
                changed = False
                for hid, (mods, vks) in hotkeys.items():
                    want = vks[0]
                    old = registered.get(hid)
                    if old == want:
                        continue
                    if old is not None:
                        user32.UnregisterHotKey(None, hid)
                    if user32.RegisterHotKey(None, hid, mods, want):
                        registered[hid] = want
                        changed = True
                        log(f"热键 id={hid} 抢回配置键 {chr(want)}")
                    elif old is not None:
                        user32.RegisterHotKey(None, hid, mods, old)
                if changed:
                    ui.put(("hotkey_map",
                            {h: chr(v) for h, v in registered.items()}))
            # 游戏可能吞掉 WM_HOTKEY；同时检查按键上升沿，避免长按重复呼出。
            for hid, vk in list(registered.items()):
                mods = hotkeys[hid][0]
                down = bool(user32.GetAsyncKeyState(vk) & 0x8000)
                for mask, modifier in ((MOD_CONTROL, 0x11), (MOD_ALT, 0x12),
                                       (MOD_SHIFT, 0x10)):
                    down = down and (bool(user32.GetAsyncKeyState(modifier) & 0x8000)
                                     == bool(mods & mask))
                if down and not pressed.get(hid, False):
                    fire(hid)
                pressed[hid] = down
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                if msg.message == 0x0012:  # WM_QUIT
                    return
                if msg.message == WM_HOTKEY and int(msg.wParam) in registered:
                    hid = int(msg.wParam)
                    if not pressed.get(hid, False):
                        fire(hid)
            time.sleep(0.02)
    finally:
        for hid in registered:
            user32.UnregisterHotKey(None, hid)


class BuddyApp:
    def __init__(self, opening_text: str, push_srv: socket.socket, *, boot: bool = False):
        self._boot = boot
        self.cfg = cfgmod.load()
        self.ui: "queue.Queue[tuple]" = queue.Queue()    # text/notice/hotkey → GUI
        self.jobs: "queue.Queue[tuple]" = queue.Queue()  # manual/snip/auto/voice_done → AI 线程
        self.speak_q: "queue.Queue[str]" = queue.Queue()  # AI 回复 → TTS 线程
        self._seg_pending: deque = deque()  # 多段回复的后续段（_tts_worker 读完一段排下一段）
        self._seg_grp_seq = 0  # 每次 _emit_segments 一组，播出追踪组 id
        self._airing: dict[int, dict] = {}  # grp -> {"idx": brain history 下标, "aired": [(zh,ja)...]}
        self.pending_events: list[str] = []
        self.last_auto = 0.0
        self.last_loop = 0.0
        self.ai_offline_shown = False
        self.tts_fail_shown = False
        self._snipping = False
        self._snip_pending: str | None = None  # 待配文的截图 base64
        self.effective_keys: dict[int, str] = {}  # 实际注册成功的热键 {id: 键字符}
        # 息屏/锁屏联动（screen_pause）：灭屏/锁屏 = 用户不在，主动陪玩整轮暂停。
        # 先给默认亮（screen_pause=false 就一直亮），screenwatch 线程起来后由回调纠偏
        self._screen_pause = bool(self.cfg.get("screen_pause", True))
        self._screen_awake = True

        if not self.cfg.get("state_file"):
            log("state_file 未配置（先跑 install_l4d2.py）；仅手动对话可用")

        # 角色卡口风（characters.py 选卡）：对话 system 和各 autochat prompt 共用
        self.voice_style = str(self.cfg.get("voice_style") or JA_VOICE_STYLE)
        self._cursor_buddy_context = cfgmod.cursor_buddy_context_enabled(self.cfg)
        self._devin_buddy_context = (
            cfgmod.devin_buddy_context_enabled(self.cfg) and not self._cursor_buddy_context
        )
        self._dsh_buddy_context = cfgmod.dsh_buddy_context_enabled(self.cfg)
        self._mari_sticker_enabled = cfgmod.mari_sticker_enabled(self.cfg)
        # 回忆模式（默认关）：开启后主动聊天会翻过去的记录找话题；
        # 用户主动对话时也按消息关键词检索旧记录（带「还记得/之前/上次…」时放宽门槛）。
        self._recall_mode = bool(self.cfg.get("recall_mode", False))
        self.brain = BuddyBrain(
            self.cfg["chat_url"],
            self.cfg["persona"],
            self.cfg["context_reset_minutes"],
            provider=self.cfg.get("ai_provider", "free"),
            voice_style=self.voice_style,
            devin_context=self._devin_buddy_context,
            cursor_context=self._cursor_buddy_context,
            dsh_context=self._dsh_buddy_context,
            sticker_context=self._mari_sticker_enabled,
            chat_model=str(self.cfg.get("chat_model") or ""),
        )
        self.speaker = Speaker(self.cfg.get("tts", {}))

        # 先起无 GUI 依赖的后端口：游戏开机时 Tk/历史回放可能卡分钟级，
        # 8797/8809 不等界面，桥接心跳即刻可通；回复在 ui/speak_q 排队等 Tk
        try:
            from autoshots import start_server

            start_server(8797)
        except Exception as e:  # noqa: BLE001
            log(f"陪玩记录页不可用: {e}")

        # ---- FiveM AI 陪玩人物口（fivem-ai-ped 资源直连，对话/字幕/语音复用本管线）----
        try:
            from aiped import start_server as aiped_start

            aiped_start(self, 8809, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"AI陪玩人物口不可用: {e}")

        import tkinter as tk
        from tkinter import font as tkfont
        from tkinter import ttk

        # ---- 字幕窗（root 本体）----
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-transparentcolor", BG)
        sub = self.cfg["subtitle"]
        self.font = tkfont.Font(
            family="Microsoft YaHei", size=sub["font_size"], weight="bold"
        )
        self.canvas = tk.Canvas(self.root, bg=BG, highlightthickness=0)
        self.canvas.pack()
        self._hide_job = None
        self._drag_xy = None
        self._sub_seq = 0
        self._sub_seq_lock = threading.Lock()  # _sub_seq 多线程自增（AI/TTS/aiped 线程）
        self._cur_sub_id: int | None = None
        # 「正在说话」跟踪：AI 字幕显示期间 _speech_active=True，模型名随字幕走；
        # _last_model 记最近一次回复的模型（思考期/字幕间隙兜底展示）
        self._speech_active = False
        self._speech_model: str | None = None
        self._speech_sub: int | None = None
        self._last_model = ""
        self._ai_busy = 0  # 正在生成回复的调用数（字幕出来前的思考期也算忙）
        self._chat_lock = threading.RLock()

        self.canvas.bind("<ButtonPress-1>", self._on_drag_start)
        self.canvas.bind("<B1-Motion>", self._on_drag_move)
        self.canvas.bind("<ButtonRelease-1>", self._on_drag_end)
        self.canvas.bind("<Button-3>", lambda e: self.hide_subtitle())

        # ---- 输入窗（文字对话 / 截图配文共用）----
        self.win = tk.Toplevel(self.root)
        self.win.title("陪玩字幕")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        top_bar = tk.Frame(self.win)
        top_bar.pack(fill="x", padx=8, pady=(6, 0))
        self.hint_label = tk.Label(top_bar, text="", fg="#777",
                                   font=("Microsoft YaHei", 9))
        self.hint_label.pack(side="left", fill="x", expand=True)
        close_lbl = tk.Label(top_bar, text="✕", fg="#777",
                             font=("Microsoft YaHei", 10), cursor="hand2",
                             padx=4)
        close_lbl.pack(side="right")
        close_lbl.bind("<Button-1>", lambda e: self._hide_input())
        close_lbl.bind("<Enter>", lambda e: close_lbl.config(fg="#c04040"))
        close_lbl.bind("<Leave>", lambda e: close_lbl.config(fg="#777"))
        self.wake_label = tk.Label(self.win, text="", fg="#555",
                                   font=("Microsoft YaHei", 9), anchor="w")
        self.wake_label.pack(fill="x", padx=8, pady=(2, 0))
        self.music_label = tk.Label(self.win, text="", fg="#7a5c66",
                                    font=("Microsoft YaHei", 9), anchor="w")
        self.music_label.pack(fill="x", padx=8, pady=(0, 0))
        # ---- 控件行：AI陪玩开关（同任务栏菜单 ai_buddy）+ 闲时让AI看哪个窗口 ----
        ctl_bar = tk.Frame(self.win)
        ctl_bar.pack(fill="x", padx=8, pady=(3, 0))
        self._buddy_var = tk.BooleanVar(
            value=bool(self.cfg.get("ai_buddy", False)))
        tk.Checkbutton(
            ctl_bar, text="AI陪玩", variable=self._buddy_var,
            command=self._on_buddy_check,
            font=("Microsoft YaHei", 9), anchor="w",
        ).pack(side="left")
        self._recall_var = tk.BooleanVar(
            value=bool(self.cfg.get("recall_mode", False)))
        tk.Checkbutton(
            ctl_bar, text="回忆模式", variable=self._recall_var,
            command=self._on_recall_check,
            font=("Microsoft YaHei", 9), anchor="w",
        ).pack(side="left", padx=(8, 0))
        tk.Label(ctl_bar, text="闲时看：", fg="#555",
                 font=("Microsoft YaHei", 9)).pack(side="left", padx=(10, 2))
        self._watch_var = tk.StringVar()
        self._watch_box = ttk.Combobox(
            ctl_bar, textvariable=self._watch_var, state="readonly",
            width=36, font=("Microsoft YaHei", 9))
        self._watch_box.pack(side="left", fill="x", expand=True)
        self._watch_box.bind("<<ComboboxSelected>>", self._on_watch_pick)
        self._watch_choices: list[tuple[str, int | None, str, str]] = []
        self._watch_gw_on = False  # 「闲时看」下拉框第一项是不是「游戏（自动）」占位
        self._wake_job = None
        from tkinter.scrolledtext import ScrolledText
        self.chat_history = ScrolledText(
            self.win, wrap="word", font=("Microsoft YaHei", 11),
            height=16, state="disabled", cursor="arrow")
        self.chat_history.pack(fill="both", expand=True, padx=8, pady=6)
        self.chat_history.bind("<Escape>", lambda e: self._on_input_esc())
        self._chat_history_path = Path(__file__).with_name("chat_history.jsonl")
        try:
            lines = self._chat_history_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        chunk = []
        for line in lines[-1000:]:
            try:
                item = json.loads(line)
                chunk.append(f"{item['time']}  {item['role']}\n{item['text']}\n\n")
            except (ValueError, KeyError, TypeError):
                continue
        if chunk:
            self.chat_history.config(state="normal")
            self.chat_history.insert("end", "".join(chunk))
            self.chat_history.config(state="disabled")
            self.chat_history.see("end")
        self.entry_var = tk.StringVar()
        self.entry = tk.Entry(self.win, textvariable=self.entry_var,
                              font=("Microsoft YaHei", 13), width=42)
        self.entry.pack(fill="x", padx=8, pady=(2, 8))
        self.entry.bind("<Return>", lambda e: self._send_input())
        self.entry.bind("<Escape>", lambda e: self._on_input_esc())
        self.win.withdraw()

        # ---- 线程 ----
        self.watcher: Watcher | None = None
        self.mhw = None
        self.gta5 = None
        self.re4 = None
        loop_mode = (self.cfg.get("speak_loop") or {}).get("mode", "always")
        self._loop_mode = loop_mode
        if self.cfg.get("state_file"):
            self.watcher = Watcher(
                self.cfg["state_file"],
                on_events=lambda phrases, st: self.jobs.put(("auto", phrases)),
                on_online=self._on_game_online,
                on_offline=self._queue_clear_history,  # 退出不提示，但清对话历史
            )
            self.watcher.start()
        if self.cfg.get("mhw", {}).get("enabled", True):
            try:
                from mhw_reader import MhwWatcher

                self.mhw = MhwWatcher(
                    on_events=lambda phrases, st: self.jobs.put(("auto", phrases)),
                    on_online=self._on_mhw_online,
                    on_offline=self._queue_clear_history,  # 退出不提示，但清对话历史
                )
                self.mhw.start()
            except Exception as e:  # noqa: BLE001
                log(f"MHW 监控不可用: {e}")
        gta5_cfg = self.cfg.get("gta5", {})
        if gta5_cfg.get("enabled") and gta5_cfg.get("state_file"):
            try:
                from gta5_reader import Gta5Watcher

                self.gta5 = Gta5Watcher(
                    gta5_cfg["state_file"],
                    on_events=lambda phrases, st: self.jobs.put(("auto", phrases)),
                    on_online=self._on_gta5_online,
                    on_offline=self._queue_clear_history,  # 退出不提示，但清对话历史
                    poll_sec=float(gta5_cfg.get("poll_sec", 1.0)),
                )
                self.gta5.start()
            except Exception as e:  # noqa: BLE001
                log(f"GTA5 监控不可用: {e}")
        re4_cfg = self.cfg.get("re4", {})
        if re4_cfg.get("enabled") and re4_cfg.get("state_file"):
            try:
                from re4_reader import Re4Watcher

                self.re4 = Re4Watcher(
                    re4_cfg["state_file"],
                    on_events=lambda phrases, st: self.jobs.put(("auto", phrases)),
                    on_online=self._on_re4_online,
                    on_offline=self._queue_clear_history,  # 退出不提示，但清对话历史
                    poll_sec=float(re4_cfg.get("poll_sec", 1.0)),
                )
                self.re4.start()
            except Exception as e:  # noqa: BLE001
                log(f"RE4 监控不可用: {e}")

        hotkeys: dict[int, tuple[int, list[int]]] = {}
        fallback_letters = "XSBVCDFGHJKLNMPQRTUWYZ"
        # 只留 G 一个热键 = 框选看图（X 已并入，不再注册）
        for hid, name in ((HK_INPUT, "input"),):
            hk = self.cfg["hotkeys"][name]
            mods = (
                (MOD_CONTROL if hk.get("ctrl") else 0)
                | (MOD_ALT if hk.get("alt") else 0)
                | (MOD_SHIFT if hk.get("shift") else 0)
            )
            primary = str(hk.get("key", "G")).upper()
            candidates = [ord(primary)] + [
                ord(c) for c in fallback_letters if c != primary
            ]
            hotkeys[hid] = (mods, candidates)
        threading.Thread(target=hotkey_loop, args=(hotkeys, self.ui),
                         daemon=True, name="gb-hotkey").start()

        threading.Thread(target=self._push_server, args=(push_srv,),
                         daemon=True, name="gb-push").start()
        threading.Thread(target=self._ai_worker, daemon=True, name="gb-ai").start()
        threading.Thread(target=self._tts_worker, daemon=True, name="gb-tts").start()
        threading.Thread(target=self._music_poll_loop, daemon=True,
                         name="gb-music").start()

        # ---- 自动巡视：每 N 分钟截图看一眼，主动说一句（游戏在线时）----
        # GLM 直连客户端无条件建（构造不做 I/O）：zcode 模式下热键看图也走它
        glm_cfg = self.cfg.get("glm_api") or {}
        self.glm = DirectGLM(
            base_url=glm_cfg.get("base_url", "https://open.bigmodel.cn/api/paas/v4"),
            model=glm_cfg.get("model", "glm-5.3-flash"),
            key_file=glm_cfg.get(
                "key_file", "E:/code/ts-assistant/.local/zcode-config.json"),
            fallback_base_url=(self.cfg.get("fallback_api") or {}).get("base_url", ""),
            fallback_model=(self.cfg.get("fallback_api") or {}).get("model", ""),
            fallback_api_key=(self.cfg.get("fallback_api") or {}).get("api_key", ""),
            on_fallback=lambda message: log("视觉模型切换: " + message),
        )
        # ---- AI陪玩总开关（任务栏按钮切换）+ 统一自适应节奏（游戏里巡视 / 闲时看一眼共用一条间隔） ----
        self._ai_buddy = bool(self.cfg.get("ai_buddy", False))
        if self._boot:
            # 开机/守护拉起：主进程常驻，主动巡视与闲时看一眼默认关，由任务栏「AI陪玩」开
            self._set_ai_buddy(False, persist=False)
            if hasattr(self, "_buddy_var"):
                self._buddy_var.set(False)
            log("开机拉起：AI陪玩主动节奏默认关（任务栏「AI陪玩」可开）")
        self._user_spoke_recently = False  # 游戏里不看摄像头：这轮巡视之间用户有没有说话（调频靠对话）
        self._auto_chat_on = float(self.cfg.get("auto_chat_minutes") or 0) > 0  # 数值只当开关
        idle_cfg = self.cfg.get("idle_cam") or {}
        self._idle_on = float(idle_cfg.get("minutes") or 0) > 0  # 数值只当开关
        cad_cfg = self.cfg.get("buddy_cadence") or {}
        pivot = float(cad_cfg.get("pivot_sec", 1200))
        self._cad_min = float(cad_cfg.get("min_gap_sec", 60))
        self._cad_max = float(cad_cfg.get("max_gap_sec", 43200))
        self.cadence = AdaptiveCadence(
            start=pivot,
            min_gap=self._cad_min,
            max_gap=self._cad_max,
            pivot=pivot,
        )
        # min==max → 不玩游戏时固定主动间隔，不调键鼠 ÷2/×2
        self._idle_fixed_gap = self._cad_min == self._cad_max
        # 统一计时：_last_look_at = 上次主动看的时刻，_next_look_at = 下次到点（间隔一变就重算）
        self._last_look_at = time.time()  # 开机先等满一个间隔再看
        self._next_look_at = self._last_look_at + self._effective_gap()
        # 活跃度挡位（任务栏「活跃度」弹窗切，持久在 config.json buddy_activity_level）：
        # 开机应用上次保存的挡位（给节奏加夹逼区间 + 按新间隔重算下次时间），不重复落盘；
        # 旧配置里的 "auto"（全距自动挡，已移除）按中挡处理
        self._activity_level = "medium"
        self._set_activity_level(str(self.cfg.get("buddy_activity_level") or "medium"),
                                 persist=False)
        self._idle_busy = False  # 闲时看一眼：从截图到AI说完这一轮
        self._idle_return_pending = False  # 判没人后又检测到键鼠动 → 已排了一次 30s 后提前看
        try:
            from autoshots import set_chat_handler, set_status_provider

            set_status_provider(self._buddy_status)  # 8797 /api/idle-cam → 任务栏活跃度/倒计时
            set_chat_handler(self.web_chat)
        except Exception as e:  # noqa: BLE001
            log(f"陪玩状态接口不可用: {e}")

        # ---- Devin/四足爬楼训练看守：陪玩能看见 Devin 会话进度；
        # 训练停稳后按冷却呼叫一次 Devin(SWE) 去检查并续训 ----
        self.devin_watch = None
        try:
            dw_cfg = self.cfg.get("devin_watch") or {}
            if dw_cfg.get("enabled", True):
                from autoshots import set_devin_provider
                from devinwatch import DevinWatchdog

                self.devin_watch = DevinWatchdog(
                    dw_cfg, self.cfg.get("swe") or {},
                    emit=self._emit_devinwatch, log=log,
                    app_cfg=self.cfg)
                set_devin_provider(self._devinwatch_snapshot)  # 8797 /api/devin-progress
                if self._devin_buddy_context:
                    self.brain.extra_context_provider = self._devinwatch_brain_context
                threading.Thread(target=self.devin_watch.loop, daemon=True,
                                 name="gb-devinwatch").start()
        except Exception as e:  # noqa: BLE001
            log(f"Devin/爬楼看守不可用: {e}")
        if self._screen_pause:
            try:
                import screenwatch

                screenwatch.start(self._on_screen_awake, log=log)
            except Exception as e:  # noqa: BLE001
                log(f"息屏监控不可用: {e}")
        if self._auto_chat_on or self._idle_on:
            threading.Thread(target=self._buddy_loop, daemon=True, name="gb-buddy").start()
        if bool((self.cfg.get("idle_cam") or {}).get("game_sleep", True)):
            # 游戏开→板子休眠省电、游戏关→唤醒（不跟 AI陪玩开关挂钩，独立省电联动）
            threading.Thread(target=self._robot_sleep_loop, daemon=True,
                             name="gb-robot-sleep").start()

        self.root.after(80, self._poll_queue)
        hk_in = self.cfg["hotkeys"]["input"].get("key", "G")
        hk_sn = self.cfg["hotkeys"]["snip"].get("key", "X")
        self.show_subtitle(
            opening_text or f"陪玩字幕已启动 · Ctrl+Alt+{hk_in} 呼出对话", 8
        )
        self.root.after(2000, self._keep_topmost)

    def _keep_topmost(self) -> None:
        """字幕显示期间周期重声明 HWND_TOPMOST：无边框全屏游戏/别的置顶窗会把
        字幕压到下面（-topmost 只在显示时声明一次，z-order 抢不赢）。
        SWP_NOMOVE|NOSIZE|NOACTIVATE：只提层级，不挪位置不抢焦点。"""
        try:
            for w in (self.root, self.win):
                if w.winfo_viewable():
                    ctypes.windll.user32.SetWindowPos(
                        w.winfo_id(), -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:  # noqa: BLE001
            pass
        self.root.after(2000, self._keep_topmost)

    # ---------------- 字幕窗 ----------------

    def show_subtitle(self, text: str, seconds: float | None = None,
                      sub_id: int | None = None, wait_voice: bool = False) -> None:
        if not text:
            return
        c = self.canvas
        c.delete("all")
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):  # 描边
            c.create_text(12 + dx, 12 + dy, text=text, anchor="nw",
                          fill=OUTLINE, font=self.font, width=MAX_WIDTH)
        c.create_text(12, 12, text=text, anchor="nw",
                      fill=FILL, font=self.font, width=MAX_WIDTH)
        c.update_idletasks()
        bbox = c.bbox("all")
        w = max(320, (bbox[2] if bbox else MAX_WIDTH) + 24)
        h = (bbox[3] if bbox else 40) + 24
        c.config(width=w, height=h)

        sub = self.cfg["subtitle"]
        if sub.get("x") is not None:
            x, y = int(sub["x"]), int(sub["y"])
        else:
            x = (self.root.winfo_screenwidth() - w) // 2
            # 闲时抬高点：不玩游戏时大多在看视频，底部贴边会压视频字幕
            margin = 90 if self._game_online() else 280
            y = self.root.winfo_screenheight() - h - margin
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.root.attributes("-topmost", True)
        self.root.deiconify()
        self.root.lift()

        self._cur_sub_id = sub_id
        if sub_id is None:
            # 通知/「我：」截图等非 AI 台词盖住画面 → 不再算正在说话
            self._speech_active = False
            self._speech_model = None
            self._speech_sub = None
        if self._hide_job:
            self.root.after_cancel(self._hide_job)
            self._hide_job = None
        # 一句话显示超 show_seconds(15s) 直接消失——等语音的段也一样硬上限；
        # 提前读完仍由 sub_hide 关（+5s 停留），定时器只是兜底
        show_sec = seconds if seconds is not None else sub.get("show_seconds", 15)
        self._hide_job = self.root.after(int(show_sec * 1000), self.hide_subtitle)

    def _hide_subtitle_if(self, sub_id: int | None) -> None:
        """只关当前显示的就是这条的字幕（语音读完回调用）。"""
        if sub_id is not None and self._cur_sub_id != sub_id:
            return
        self.hide_subtitle()

    def _arm_subtitle_timer_if(self, sub_id: int | None) -> None:
        """语音失败的兜底：给还在显示的这条字幕开定时收起。"""
        if sub_id is not None and self._cur_sub_id != sub_id:
            return
        if self._hide_job:
            return
        show_sec = float(self.cfg["subtitle"].get("show_seconds", 15))
        self._hide_job = self.root.after(int(show_sec * 1000), self.hide_subtitle)

    def hide_subtitle(self) -> None:
        if self._hide_job:
            # 取消还挂着的兜底计时器：字幕已收，旧回调别再误关后来的字幕
            self.root.after_cancel(self._hide_job)
            self._hide_job = None
        self.root.withdraw()
        self._speech_active = False
        self._speech_model = None
        self._speech_sub = None

    def _on_drag_start(self, e) -> None:
        self._drag_xy = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def _on_drag_move(self, e) -> None:
        if self._drag_xy:
            self.root.geometry(
                f"+{e.x_root - self._drag_xy[0]}+{e.y_root - self._drag_xy[1]}"
            )

    def _on_drag_end(self, e) -> None:
        sub = self.cfg["subtitle"]
        sub["x"], sub["y"] = self.root.winfo_x(), self.root.winfo_y()
        try:
            cfgmod.save(self.cfg)
        except OSError:
            pass

    # ---------------- 输入窗 / 截图流 ----------------

    def _queue_opening(self, game_cn: str) -> None:
        """进游戏连上战况先开一次口（speak_loop=always 时由连麦开场顶替，别双说）。

        走 autochat（zcode/swe 与普通模式都处理）：带一帧画面+实时战况，
        record_presence=False——游戏里在场判断照旧靠用户说不说话，别让开场白喂节奏。"""
        img = ""
        try:
            from snip import grab_game_screen_b64

            img = grab_game_screen_b64()
        except Exception as e:  # noqa: BLE001
            log(f"进场截图失败: {e}")
        prompt = (
            f"你是用户的游戏陪玩搭档，用户刚进《{game_cn}》，你刚连上实时战况。"
            "先开口打个招呼：结合画面和战况自然说三四段口语；"
            "别复述数字、别列清单、别用书面语和 markdown。"
            "输出双语行对：每段一组——「日：」开头写日语台词短句（供语音朗读），"
            "下一行「中：」开头写它的中文字幕翻译；一次回复最多四组。"
        ) + self.voice_style
        summary = state_summary_for(self._snapshot())
        if summary:
            prompt += f"\n\n[实时战况] {summary}"
        prompt += self._recall_topic_block()
        self.jobs.put(("autochat", {
            "text": prompt, "img": img, "label": "进场",
            "record_presence": False,
        }))

    def _on_game_online(self) -> None:
        self._queue_clear_history()
        self.ui.put(("notice", "🎮 求生之路2 · 数据已连接"))
        if getattr(self, "_loop_mode", "always") == "always":
            self.jobs.put(("voice_done", None))  # 连麦模式开场
        else:
            self._queue_opening("求生之路2")

    def _on_mhw_online(self) -> None:
        self._queue_clear_history()
        self.ui.put(("notice", "🎮 怪物猎人：世界 · 数据已连接"))
        if getattr(self, "_loop_mode", "always") == "always":
            self.jobs.put(("voice_done", None))  # 连麦模式开场
        else:
            self._queue_opening("怪物猎人：世界")

    def _on_gta5_online(self) -> None:
        self._queue_clear_history()
        self.ui.put(("notice", "🎮 GTA5 剧情模式 · 数据已连接"))
        if getattr(self, "_loop_mode", "always") == "always":
            self.jobs.put(("voice_done", None))
        else:
            self._queue_opening("GTA5 剧情模式")

    def _on_re4_online(self) -> None:
        self._queue_clear_history()
        self.ui.put(("notice", "🎮 生化危机4：重制版 · 数据已连接"))
        if getattr(self, "_loop_mode", "always") == "always":
            self.jobs.put(("voice_done", None))
        else:
            self._queue_opening("生化危机4：重制版")

    def _toggle_input(self) -> None:
        self._show_input(snip_mode=False)

    def _show_input(self, snip_mode: bool) -> None:
        if not snip_mode:
            self._snip_pending = None  # 回普通对话模式，丢弃未发截图
        if snip_mode:
            hint = "截图完成 · 输入配文（可空直接回车）· Esc 丢弃截图 · /quit 退出"
        else:
            hint = "Ctrl+Alt+{} 呼出 · Enter 发送 · Esc 收起 · /quit 退出".format(
                self._hotkey_char(HK_INPUT, str(
                    self.cfg["hotkeys"]["input"].get("key", "G")).upper())
            )
        self.hint_label.config(text=hint)
        # 控件行回显最新状态：勾选框跟 _ai_buddy（任务栏也可能刚切过），下拉框重列窗口
        self._buddy_var.set(self._ai_buddy)
        self._recall_var.set(self._recall_mode)
        self._refresh_watch_choices()
        w, h = 640, 490
        x = (self.win.winfo_screenwidth() - w) // 2
        y = max(0, (self.win.winfo_screenheight() - h) // 2)
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.win.deiconify()
        self.win.attributes("-topmost", True)
        self.win.lift()
        self.win.update_idletasks()
        if self._wake_job:
            self.root.after_cancel(self._wake_job)
            self._wake_job = None
        self._update_wake_label()
        self.win.focus_force()
        self.entry.focus_force()
        # 窗口刚映射时 focus_force 可能落空，50ms 后再补一次
        self.root.after(50, lambda: self.entry.focus_force())

    def _update_wake_label(self) -> None:
        """Show the live game companion wake time while the chat window is open."""
        if not self.win.winfo_exists() or not self.win.winfo_viewable():
            return
        try:
            from aiped import wake_status
            status = wake_status()
        except Exception:  # noqa: BLE001
            status = None
        self._buddy_var.set(self._ai_buddy)  # 开窗期间任务栏切的也同步到勾选框
        self._recall_var.set(self._recall_mode)
        try:
            from snip import game_window
            if (game_window() is not None) != self._watch_gw_on:
                self._refresh_watch_choices()  # 游戏窗出现/消失：下拉框加/撤「游戏（自动）」
        except Exception:  # noqa: BLE001
            pass
        if not status:
            text = "下次唤醒：游戏陪玩未连接"
        elif status.get("busy"):
            text = "下次唤醒：人物回复后更新"
        else:
            next_at = status.get("next_at")
            if next_at:
                remaining = max(0, int(next_at - time.time() + 0.999))
                clock = time.strftime("%H:%M:%S", time.localtime(next_at))
                text = f"下次唤醒：{clock}（{remaining // 60}分{remaining % 60}秒后）"
            else:
                text = "下次唤醒：暂无计划"
        self.wake_label.config(text=text)
        self._wake_job = self.root.after(1000, self._update_wake_label)

    def _on_buddy_check(self) -> None:
        """对话窗顶部「AI陪玩」勾选框：同 8796 {"cmd":"ai_buddy"} / 任务栏开关一路。"""
        self._set_ai_buddy(bool(self._buddy_var.get()))

    def _on_recall_check(self) -> None:
        """对话窗顶部「回忆模式」勾选框：同 8796 {"cmd":"recall_mode"} 一路。"""
        self._set_recall_mode(bool(self._recall_var.get()))

    def _on_watch_pick(self, _e=None) -> None:
        """对话窗「闲时看」下拉框：选哪个应用窗口给AI看；选「整个屏幕」恢复全屏截。
        存 config idle_watch。游戏窗口在屏上时第一项是「游戏（自动）」占位，
        选了不动配置（进游戏本来就自动切游戏窗口）。"""
        idx = self._watch_box.current()
        if idx < 0 or idx >= len(self._watch_choices):
            return
        if self._watch_gw_on and idx == 0:
            return  # 游戏（自动）占位项，不写配置
        _label, hwnd, exe, title = self._watch_choices[idx]
        if hwnd is None and not exe:
            watch = {"type": "screen"}
        else:
            watch = {"type": "window", "hwnd": hwnd, "exe": exe, "title": title}
        self.cfg["idle_watch"] = watch
        try:
            cfgmod.save_key("idle_watch", watch)
        except (OSError, ValueError) as e:
            log(f"闲时看窗口选择没存进 config.json（本次运行仍生效）: {e}")
        log(f"闲时看: {_label}")
        self.ui.put(("notice", f"闲时AI看：{_label}"))

    def _refresh_watch_choices(self) -> None:
        """重列「闲时看」下拉框（开窗时 + 游戏窗口出现/消失翻转时），并回显当前选择。

        游戏进程窗口在屏上 → 第一项加「游戏（自动）：exe — 标题」并选中：
        进游戏后 AI 自动改看游戏窗口（_ai_screen_grab），手动选只影响游戏退出后。
        """
        try:
            from snip import game_window, list_app_windows
            gw = game_window()
            wins = list_app_windows()
        except Exception as e:  # noqa: BLE001
            log(f"闲时看窗口列表枚举失败: {e}")
            gw, wins = None, []
        self._watch_gw_on = gw is not None
        # (label, hwnd, exe, title)；hwnd None + exe 空 = 「整个屏幕」占位项
        self._watch_choices = []
        labels = []
        if gw:
            gw_label = f"游戏（自动）：{gw['exe']} — {(gw['title'] or '')[:32]}"
            self._watch_choices.append(
                (gw_label, gw["hwnd"], gw["exe"], gw["title"]))
            labels.append(gw_label)
        base = len(labels)
        self._watch_choices.append(("整个屏幕", None, "", ""))
        labels.append("整个屏幕")
        for w in wins:
            label = f"{w['exe']} — {w['title'][:40]}"
            self._watch_choices.append((label, w["hwnd"], w["exe"], w["title"]))
            labels.append(label)
        watch = self.cfg.get("idle_watch") or {"type": "screen"}
        cur = 0 if gw else base
        if watch.get("type") == "window":
            for i, (_l, hwnd, exe, _t) in enumerate(self._watch_choices):
                if hwnd and (hwnd == watch.get("hwnd") or exe == watch.get("exe")):
                    cur = i
                    break
            else:
                # 保存的窗口现在没开：插个占位项回显，选中后仍按 exe 重找
                exe = str(watch.get("exe") or "")
                label = f"{exe or '?'} — {watch.get('title') or ''}（没在跑）"
                self._watch_choices.append(
                    (label, None, exe, str(watch.get("title") or "")))
                labels.append(label)
                cur = len(labels) - 1
        self._watch_box.config(values=labels)
        self._watch_box.current(cur)

    def _music_poll_loop(self) -> None:
        """Ctrl+Alt+G 对话窗的「现在在放什么歌」：每 5s 问一次 chat-proxy 听歌房状态，
        只在文案变化时推 ui 队列（不刷队列）；chat-proxy 不在线就留空。"""
        last = None
        while True:
            text = ""
            try:
                from musicctl import room_state
                data = room_state()
                if data is not None:
                    np = (data.get("state") or {}).get("nowPlaying")
                    if np:
                        name = str(np.get("songName") or np.get("title") or "").strip()
                        author = str(np.get("author") or "").strip()
                        text = f"♪ 现在在放：《{name}》"
                        if author:
                            text += f" — {author}"
                    else:
                        text = "♪ 音乐没在放"
            except Exception:  # noqa: BLE001
                text = ""
            if text != last:
                last = text
                self.ui.put(("music", text))
            time.sleep(5.0)

    def _append_chat_history(self, role: str, text: str, *,
                             stamp: str | None = None, persist: bool = True,
                             source: str | None = None) -> None:
        """Only called on the Tk thread; transcript survives model context resets."""
        if not text:
            return
        stamp = stamp or time.strftime("%Y-%m-%d %H:%M:%S")
        self.chat_history.config(state="normal")
        self.chat_history.insert("end", f"{stamp}  {role}\n{text}\n\n")
        self.chat_history.config(state="disabled")
        self.chat_history.see("end")
        if persist:
            try:
                item = {"time": stamp, "role": role, "text": text}
                if source:
                    item["source"] = source  # gta5-story/fivem/…，网页端按此过滤
                with self._chat_history_path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(item, ensure_ascii=False) + "\n")
                if getattr(self, "_recall_mode", False):
                    # 回忆模式开启期间额外持久归档：对话窗在进/退游戏时会清空，
                    # 归档保留下来供以后翻旧话题（关闭回忆模式时不写）。
                    recall.append_archive(role, text, stamp, source)
                try:
                    import mobilefanout

                    mobilefanout.publish_history_line(
                        role=role, text=text, stamp=stamp, source=source)
                except Exception:  # noqa: BLE001
                    pass
            except OSError as exc:
                log(f"对话历史保存失败: {exc}")

    def _queue_clear_history(self) -> None:
        """进/退游戏清对话历史（watcher 线程调，经 ui 队列在主线程执行）。"""
        self.ui.put(("clear_history", None))

    def _hide_input(self) -> None:
        self._snip_pending = None
        if self._wake_job:
            self.root.after_cancel(self._wake_job)
            self._wake_job = None
        self.win.withdraw()

    def _on_input_esc(self) -> None:
        self._hide_input()

    def _send_input(self) -> None:
        text = self.entry_var.get().strip()
        if not text and not self._snip_pending:
            self._hide_input()
            return
        if text == "/quit":
            self.root.destroy()
            return
        if len(text) <= 5:
            self._snip_pending = None
        elif not self._snip_pending:
            self._hide_input()
            self.root.after(120, lambda: self._send_long_input(text))
            return
        self.entry_var.set("")
        try:  # 输入窗发话时若游戏桥还在心跳，带上来源（GTA 传承版的文字就走这里）
            from aiped import current_source
            src = current_source()
        except Exception:  # noqa: BLE001
            src = None
        self._append_chat_history("我", ("（截图）" if self._snip_pending else "") + text,
                                  source=src)

        if self._snip_pending:
            img, self._snip_pending = self._snip_pending, None
            self.show_subtitle(f"我：（截图）{text}".rstrip(), 10)
            self.jobs.put(("snip", {"img": img, "text": text}))
            self._user_spoke()
            return

        self.show_subtitle(f"我：{text}", 10)
        self.jobs.put(("manual", text))
        self._user_spoke()

    def _send_long_input(self, text: str) -> None:
        try:
            img, _t, _k = self._ai_screen_grab()
            self._snip_pending = img
        except Exception as e:
            log(f"截图失败，继续文字对话: {e}")
            self.entry_var.set("")
            self._append_chat_history("我", text)
            self.jobs.put(("manual", text))
            self._user_spoke()
            return
        self.entry_var.set(text)
        self._send_input()

    def _capture_now(self) -> None:
        if self._snipping:
            return
        self._snipping = True
        self.hide_subtitle()
        self._hide_input()
        self.root.after(120, self._send_screen)

    def _send_screen(self) -> None:
        try:
            b64, _t, _k = self._ai_screen_grab()
            self._snip_pending = b64
            self._show_input(snip_mode=True)
        except Exception as e:
            log(f"Screenshot failed: {e}")
            self.show_subtitle("Screenshot failed", 5)
        finally:
            self._snipping = False

    def _start_snip(self) -> None:
        if self._snipping:
            return
        self._snipping = True
        self.hide_subtitle()
        self._hide_input()
        self.root.after(120, self._do_snip)  # 等自家窗口收起再截

    def _do_snip(self) -> None:
        try:
            from snip import snip_screen

            got = snip_screen(self.root)
        except Exception as e:  # noqa: BLE001
            log(f"截图失败: {e}")
            got = None
        finally:
            self._snipping = False
        if not got:
            # Esc / 异常 → 退回纯文字输入（老 G 流程）
            self._toggle_input()
            return
        b64, _w, _h = got
        if not self.cfg.get("snip_ask_text", False):
            # 框完直接分析，不打字
            self.show_subtitle("我：（截图）", 8)
            self.jobs.put(("snip", {"img": b64, "text": ""}))
            self._user_spoke()
            return
        self._snip_pending = b64
        self._show_input(snip_mode=True)

    # ---------------- 自动巡视线程 ----------------

    def _effective_gap(self) -> float:
        """当前生效的主动看间隔：闲时夹到 ≥IDLE_MIN_GAP_SEC；min==max 时固定为该值。
        游戏里用 cadence.gap（可调频）。"""
        if not self._game_online() and self._idle_fixed_gap:
            return max(self._cad_min, IDLE_MIN_GAP_SEC)
        gap = self.cadence.gap
        if not self._game_online():
            gap = max(gap, IDLE_MIN_GAP_SEC)
        return gap

    def _reload_cadence_from_cfg(self) -> None:
        """从磁盘重读 buddy_cadence（8796 reload_cadence），不重启进程。"""
        self.cfg = cfgmod.load()
        cad_cfg = self.cfg.get("buddy_cadence") or {}
        pivot = float(cad_cfg.get("pivot_sec", 1200))
        self._cad_min = float(cad_cfg.get("min_gap_sec", 60))
        self._cad_max = float(cad_cfg.get("max_gap_sec", 43200))
        self.cadence.min_gap = self._cad_min
        self.cadence.max_gap = max(float(self._cad_max), self._cad_min)
        self.cadence.pivot = pivot
        self.cadence.gap = self.cadence._clamp(pivot)
        self._idle_fixed_gap = self._cad_min == self._cad_max
        self._set_activity_level(
            str(self.cfg.get("buddy_activity_level") or "medium"), persist=False)
        self._reschedule()
        log(f"主动间隔已重载: 闲时固定={self._idle_fixed_gap} "
            f"gap={fmt_gap(self._effective_gap())}")

    def _reschedule(self, retry_in: float | None = None) -> None:
        """重算下次主动看的时刻：默认 = 上次看 + 当前间隔；retry_in 给了 = 从现在起这么多秒后。"""
        if retry_in is not None:
            self._next_look_at = time.time() + retry_in
        else:
            self._next_look_at = self._last_look_at + self._effective_gap()

    def _on_screen_awake(self, awake: bool, why: str) -> None:
        """息屏/锁屏翻转回调（screenwatch 线程）：
        灭 = 主动陪玩整轮暂停（_buddy_loop/朗读/连麦续说/机器人休眠各自看 _screen_awake）；
        亮 = 30 秒后先看一眼在不在，别等满当前（可能数小时的）间隔。"""
        self._screen_awake = awake
        log(f"息屏联动: {why} → 主动陪玩{'恢复' if awake else '暂停'}")
        if awake and (self._auto_chat_on or self._idle_on):
            self._reschedule(retry_in=30)

    def _observe_presence(self, seen: bool | None, why: str) -> None:
        """喂一轮「人在不在」给统一节奏（None = 不确定/没拍到，不调），并重算下次时间。
        游戏里 = 这轮间隔说过话没；闲时 = 键鼠在不在动。

        第一次看到人 / 第一次没看到人（含开机首次判断）→ 挡位自动切到中挡
        （2026-11-03 定稿：不再有全距自动挡），先切挡再 observe 让间隔正好回到 20 分钟。
        """
        if self.cadence.is_first_change(seen) and self._activity_level != "medium":
            self._set_activity_level("medium")
        old = self.cadence.gap
        new = self.cadence.observe(seen)
        if seen is not None:
            log(f"陪玩频率: {why} → 间隔 {fmt_gap(old)} → {fmt_gap(new)}")
        self._reschedule()

    def _observe_idle_input(self, present: bool, why: str) -> None:
        """闲时按键鼠活动调频（2026-11-11 定稿）：不走「第一次变化回 pivot / 自动切中挡」——
        在动 ÷2、没在动 ×2 平滑走（键鼠离开/回来是常态，不该把间隔拍回 20 分钟）；
        闲时 5 分钟最快下限由 _effective_gap 兜着。
        buddy_cadence min==max 时闲时固定间隔，此处不再调频。"""
        if not self._game_online() and self._idle_fixed_gap:
            return
        old = self.cadence.gap
        new = self.cadence.observe_simple(present)
        log(f"陪玩频率: {why} → 间隔 {fmt_gap(old)} → {fmt_gap(new)}")
        self._reschedule()

    def _buddy_loop(self) -> None:
        """AI陪玩主动看一眼的统一循环：到点后游戏在线 → 游戏里巡视（全屏截图 + 战况），
        游戏离线 → 闲时看一眼（转头摄像头）。两种模式共用 self.cadence 一条间隔：
        游戏里调频靠对话（这轮间隔里说过话=÷2，一句话没有=×2，不拍摄像头），
        闲时靠摄像头看人在不在；第一次变化都自动切到中挡。

        标签只使用视觉模型明确的「人：有/无」行；不要从台词里是否提衣服/椅子推断。
        """
        cad = self.cadence
        modes = [m for m, on in (("游戏里巡视", self._auto_chat_on), ("闲时看一眼", self._idle_on)) if on]
        eff = fmt_gap(self._effective_gap())
        fixed = "闲时固定间隔" if self._idle_fixed_gap else "闲时可调频"
        log(f"AI陪玩: {'+'.join(modes)}，当前生效 {eff}（{fixed}），游戏里按说过话/没说话调频，直连 GLM")
        fails = 0
        while True:
            time.sleep(5.0)
            now = time.time()
            if not self._ai_buddy or self._idle_busy or not self._screen_awake:
                continue  # AI陪玩关了 / 上一眼还没看完 / 息屏锁屏中（screen_pause）
            from aiped import wake_status
            if wake_status() is not None:
                continue  # FiveM 的下一次发言由人物回复调度，避免旧巡视重复开口
            # 人回来检测：上一轮判「键鼠没在动」之后又动了 → 30s 后先看一眼，别等满长间隔
            if (self._idle_on and not self._game_online() and not self._idle_fixed_gap
                    and self.cadence.last_seen is False and not self._idle_return_pending
                    and _last_input_idle_sec() < 60):
                self._idle_return_pending = True
                self._reschedule(retry_in=30)
            if now < self._next_look_at:
                continue
            if self._game_online():
                if not self._auto_chat_on:
                    continue
                self._last_look_at = now  # 先计时，截图/排任务失败也别狂刷
                self._reschedule()
                self._patrol_once()
            else:
                if not self._idle_on:
                    continue
                self._last_look_at = now
                self._reschedule()
                if self._idle_screen_look():
                    fails = 0
                else:
                    fails += 1
                    # 截图失败很罕见：第一次弹字幕说明（不然倒计时到了不说话显得像没触发），
                    # 2 分钟后再试；连着失败就等下个周期，别刷日志也别连弹字幕
                    if fails == 1:
                        self.ui.put(("notice", "（闲时看屏幕截图失败）"))
                        self._reschedule(retry_in=120)

    def _patrol_once(self) -> None:
        """游戏里巡视一轮：全屏截图 + 战况摘要 → 排进 autochat 任务。

        游戏里不拍摄像头（2026-11-03：开游戏就不要摄像头，板子整场休眠省电）；
        调频靠对话：这轮间隔里用户说过话 = 看到人（÷2），一句话没有 = 没看到（×2），
        第一次变化照旧自动切中挡。闲时（游戏离线）的在场判断仍走转头摄像头。
        """
        spoke = self._user_spoke_recently
        self._user_spoke_recently = False
        self._observe_presence(spoke, "游戏里用户说过话" if spoke else "游戏里一轮没说话")
        img = ""
        try:
            from snip import grab_game_screen_b64

            img = grab_game_screen_b64()
        except Exception as e:  # noqa: BLE001
            log(f"自动巡视截图失败: {e}")
        prompt = self._auto_game_prompt()
        summary = state_summary_for(self._snapshot())
        if summary:
            prompt += f"\n\n[实时战况] {summary}"
        prompt += self._recall_topic_block()
        self.jobs.put(("autochat", {
            "text": prompt,
            "img": img,
            "record_presence": False,
        }))

    def _auto_game_prompt(self) -> str:
        return (
            "你是用户的游戏陪玩搭档，正看到用户的游戏画面。"
            "结合截图和实时战况，自然地说三四段口语：吐槽画面里正在发生的事、"
            "提醒危险或给一句建议；别复述数字、别列清单、别用书面语和 markdown。"
            "输出双语行对：每段一组——「日：」开头写日语台词短句（供语音朗读），"
            "下一行「中：」开头写它的中文字幕翻译；一次回复最多四组。"
        ) + self.voice_style

    # ---------------- 简易机器人休眠联动 ----------------

    def _robot_base_url(self) -> str:
        return str((self.cfg.get("idle_cam") or {}).get("url") or "").rstrip("/")

    def _robot_board_asleep(self) -> bool | None:
        """问板子现在是不是休眠中；不通/超时给 None（调用方退避重试，别当假拍）。"""
        import urllib.request

        base = self._robot_base_url()
        if not base:
            return None
        try:
            with urllib.request.urlopen(base + "/status", timeout=4) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return None
        return bool(data.get("asleep")) if isinstance(data, dict) else None

    def _robot_post(self, path: str) -> bool:
        import urllib.request

        base = self._robot_base_url()
        if not base:
            return False
        try:
            req = urllib.request.Request(base + path, data=b"{}", method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                return 200 <= r.status < 300
        except Exception as e:  # noqa: BLE001
            log(f"机器人 {path} 失败: {e}")
            return False

    def _robot_ensure_awake(self) -> None:
        """拍之前确保板子醒着（休眠中就唤醒；摄像头释放过的话首次 /snap 现建相机，多花一两秒）。"""
        if self._robot_board_asleep() is True and self._robot_post("/wake"):
            log("机器人已唤醒")
            time.sleep(0.5)

    def _robot_sleep_now(self) -> None:
        if self._robot_post("/sleep"):
            log("机器人已休眠（熄屏+关摄像头+WiFi省电）")

    def _robot_sleep_loop(self) -> None:
        """游戏开 → 简易机器人休眠省电（熄屏+释放摄像头+WiFi modem sleep），游戏关 → 唤醒。

        游戏状态要连续两轮一致才动手（进程一闪而过别跟着翻）；每 20s 拿板子实际
        状态纠偏（板子重启过/手动动过也能拉回来），推流中板子拒绝休眠（503）或
        板子不通就 5 分钟后再试，不刷日志。旧固件没有 /sleep（404）= 需要更新固件。
        """
        if not self._robot_base_url():
            log("机器人休眠联动没跑：idle_cam.url 没配")
            return
        log("机器人休眠联动: 游戏启动或息屏休眠 / 恢复唤醒（idle_cam.game_sleep + screen_pause）")
        last_desired: bool | None = None
        desired_since = 0.0
        retry_after = 0.0
        while True:
            time.sleep(20.0)
            # 屏幕灭/锁屏（screen_pause）也当「人不在」让板子休眠，亮屏再唤醒
            desired = self._game_online() or not self._screen_awake
            if desired != last_desired:
                last_desired = desired
                desired_since = time.time()
                continue
            if time.time() - desired_since < 40 or time.time() < retry_after:
                continue
            board = self._robot_board_asleep()
            if board is None:
                retry_after = time.time() + 300
                continue
            if board == desired:
                continue
            if self._robot_post("/sleep" if desired else "/wake"):
                log("{} → 机器人已{}".format(
                    ("游戏启动" if self._game_online() else "息屏") if desired
                    else "恢复",
                    "休眠（熄屏+关摄像头+WiFi省电）" if desired else "唤醒"))
                retry_after = time.time() + 120  # 给板子一点时间反映状态，别对着它连发
            else:
                retry_after = time.time() + 300

    def _user_spoke(self) -> None:
        """用户主动说话（打字/框选看图）= 看到人：统一节奏加快，并从现在起重新计时（别紧跟着插一轮）。

        对话后切到高活跃度，每次说话继续缩短间隔，最快一分钟；
        同时记下「说过话」，游戏里下一轮巡视以此为调频依据（不看摄像头）。
        用户开口 = AI 让路：丢掉还没念的段（历史只记已上字幕的部分），
        当前正在念的一句放完自然收尾。
        """
        self._user_spoke_recently = True
        if self._seg_pending:
            log(f"用户说话，丢弃 {len(self._seg_pending)} 段未读回复")
            self._seg_pending.clear()
        try:
            while True:
                self.speak_q.get_nowait()
        except queue.Empty:
            pass
        if not (self._auto_chat_on or self._idle_on):
            return
        if self._activity_level != "high":
            self._set_activity_level("high")
        old = self.cadence.gap
        new = self.cadence.user_spoke()
        self._last_look_at = time.time()
        self._reschedule()
        log(f"陪玩频率: 用户说话 → 间隔 {fmt_gap(old)} → {fmt_gap(new)}")

    def _set_recall_mode(self, on: bool, *, persist: bool = True) -> None:
        """回忆模式开关（对话窗勾选框 / 8796 {"cmd":"recall_mode"}）。

        默认关（config.DEFAULTS.recall_mode=False）。开 = 主动聊天会翻过去的
        聊天记录找话题、对话里提到旧事可按关键词检索；关 = 完全不读旧记录、
        也不往 recall_history.jsonl 写新行。只回写 recall_mode 一个键。
        """
        on = bool(on)
        self._recall_mode = on
        self.cfg["recall_mode"] = on
        recall.clear_recent()
        if persist:
            try:
                cfgmod.save_key("recall_mode", on)
            except (OSError, ValueError) as e:
                log(f"回忆模式开关没存进 config.json（本次运行仍生效）: {e}")
        log(f"回忆模式: {'开' if on else '关'}")
        self.ui.put(("notice", "回忆模式已开启（主动聊天会翻旧记录找话题）" if on
                      else "回忆模式已关闭"))

    def _recall_topic_block(self, count: int = 3) -> str:
        """主动聊天用的 [回忆模式] 提示块；关闭时或没历史返回空串。"""
        if not getattr(self, "_recall_mode", False):
            return ""
        try:
            return recall.build_topic_block(count=count, remember=True)
        except Exception as e:  # noqa: BLE001
            log(f"回忆模式取样失败: {e}")
            return ""

    def _set_ai_buddy(self, on: bool, *, persist: bool = True) -> None:
        """AI陪玩开关（8796 {"cmd":"ai_buddy"} ← 任务栏按钮）：关 = 自动巡视 + 闲时看一眼都停，热键照常。

        关掉立即闭嘴：未念的段/排队的朗读/积压的战况事件全丢（seg_gap 180s 时
        十几段能拖着播半小时），当前正在念的一句放完自然收尾（同用户开口让路）。
        persist 时只回写 config.json 的 ai_buddy 一个键；开机 --boot 拉回进程时 persist=False 不写盘。
        """
        self._ai_buddy = on
        self.cfg["ai_buddy"] = on
        if not on:
            self._seg_pending.clear()
            self.pending_events = []
            try:
                while True:
                    self.speak_q.get_nowait()
            except queue.Empty:
                pass
        if persist:
            try:
                cfgmod.save_key("ai_buddy", on)
            except (OSError, ValueError) as e:
                log(f"AI陪玩开关没存进 config.json（本次运行仍生效）: {e}")
        log(f"AI陪玩: {'开' if on else '关'}")
        if persist or on:
            self.ui.put(("notice", "AI陪玩已开启" if on else "AI陪玩已关闭（热键照常）"))

    def _set_activity_level(self, level: str, persist: bool = True) -> None:
        """活跃度挡位（8796 {"cmd":"activity","level":...} ← 任务栏「活跃度」弹窗）。

        高=1~5 分钟 / 中=10~40 分钟 / 低=1~12 小时，挡内仍按摄像头看到/没看到 ×2÷2 自适应，
        当前间隔立即夹进新挡并重算下次时间。摄像头第一次看到/没看到人时（_observe_presence /
        _user_spoke）挡位自动切到中挡；2026-11-03 全距「自动」挡已移除，旧值 "auto" 按中挡处理。
        persist=True 只回写 config.json 的 buddy_activity_level 一个键（重启后保持）；
        开机初始化 persist=False 只应用；未知挡位忽略不动。
        """
        level = str(level or "medium").strip().lower()
        if level == "auto":  # 旧版全距自动挡已移除：按中挡处理
            level = "medium"
        if level not in ACTIVITY_BANDS:
            log(f"活跃度挡位忽略未知值: {level!r}")
            return
        self._activity_level = level
        band = ACTIVITY_BANDS[level]
        self.cadence.set_band(band)
        self._reschedule()
        if not persist:
            return
        self.cfg["buddy_activity_level"] = level
        try:
            cfgmod.save_key("buddy_activity_level", level)
        except (OSError, ValueError) as e:
            log(f"活跃度挡位没存进 config.json（本次运行仍生效）: {e}")
        label = {"high": "高", "medium": "中", "low": "低"}[level]
        desc = f"每 {fmt_gap(band[0])}~{fmt_gap(band[1])}"
        log(f"活跃度挡位: {label}（{desc}）")
        self.ui.put(("notice", f"活跃度已调到{label}挡（{desc}）"))

    def _ai_screen_grab(self) -> tuple[str, str, str]:
        """「给AI看的画面」统一入口：受支持游戏进程窗口在屏上 → 游戏窗口（进游戏
        自动切换，不要求战况已连上）；否则按对话窗选的 idle_watch 应用窗口；
        都没有 → 整屏。返回 (jpeg_b64, 窗口标题, kind∈game/window/screen)。"""
        from snip import (grab_game_window_only_b64, grab_screen_b64,
                          grab_window_b64, resolve_watch_window)

        img, title = grab_game_window_only_b64()
        if img:
            return img, title or "游戏窗口", "game"
        img, title = "", ""
        watch = self.cfg.get("idle_watch") or {"type": "screen"}
        if watch.get("type") == "window":
            try:
                hwnd, title = resolve_watch_window(watch)
                if hwnd:
                    img = grab_window_b64(hwnd)
            except Exception as e:  # noqa: BLE001
                log(f"闲时看所选窗口截图失败（回落整屏）: {e}")
        if not img:
            img, title = grab_screen_b64(), ""
            return img, title, "screen"
        return img, title, "window"

    def _idle_screen_look(self) -> bool:
        """闲时主动看（2026-11-11 起不用摄像头）：GetLastInputInfo 键鼠没在动 = 人不在 →
        喂节奏「没看到」并跳过；在用电脑 → 截图给 GLM 看屏幕说两句（字幕+朗读+记录页）。
        截哪里看 _ai_screen_grab：游戏窗口 > idle_watch 所选窗口 > 整屏。

        返回本轮判断是否完成（False 才计失败重试）。人在不在直接由键鼠活动喂
        _observe_presence，不再要视觉模型打「人：」标签。
        """
        self._idle_return_pending = False
        if self._idle_busy:
            return False
        idle_sec = _last_input_idle_sec()
        if idle_sec > IDLE_PRESENT_SEC:
            self._observe_idle_input(False, f"闲时键鼠 {fmt_gap(idle_sec)} 没在动")
            return True  # 本轮已判断：人不在，跳过截图闲聊
        self._idle_busy = True
        try:
            img, win_title, kind = self._ai_screen_grab()
        except Exception as e:  # noqa: BLE001
            self._idle_busy = False
            log(f"闲时看屏幕截图失败: {e}")
            return False
        self._last_look_at = time.time()
        self._observe_idle_input(True, "闲时键鼠在动")  # 内部按新 _last_look_at 重排
        if kind == "game":
            seen = f"他正在玩游戏。这是游戏窗口《{win_title}》的画面。"
        elif kind == "window":
            seen = f"这是他正在用的窗口《{win_title}》的截图。"
        else:
            seen = "这是他的屏幕截图。"
        seg_hint = (
            "自然说 2～3 段口语即可，别写太多；"
            if (not self._game_online() and self._idle_fixed_gap) else
            "像熟人一样自然地说三四段口语：搭话或吐槽他正在干的事；"
        )
        prompt = (
            "你是用户的陪玩搭档。" + seen + seg_hint +
            "别复述数字、别列清单、别用书面语和 markdown。"
            "输出双语行对：每段一组——「日：」开头写日语台词短句（供语音朗读），"
            "下一行「中：」开头写它的中文字幕翻译。"
            + ("一次回复写 2～3 组。" if self._idle_fixed_gap and not self._game_online()
               else "一次回复最多四组。")
        ) + self.voice_style
        prompt += self._recall_topic_block()
        self.jobs.put(("autochat", {
            "text": prompt, "img": img, "label": IDLE_LOOK_LABEL,
            "record_presence": False,
            "seg_pause": (float(self.cfg.get("idle_seg_gap_sec", 0))
                          if self._idle_fixed_gap else None),
        }))
        return True

    def _idle_cam_look(self, reason: str = "manual") -> bool:
        """手动看一眼（8796 口 {"cmd":"idle_look"} / look-camera skill）：转头摄像头拍一张 →
        排进 autochat 任务。自动闲时看已改走 _idle_screen_look（键鼠活动+屏幕截图），不经这里。

        不管游戏在不在线都拍，失败上字幕提示；拍到就从现在起重新计时（手动看过了就别紧跟着又来一次）。
        busy 从拍照持续到 _autochat_call 回复/失败（label==IDLE_LOOK_LABEL 时 finally 清）。
        """
        from camera import snap_b64

        if self._idle_busy:
            self.ui.put(("notice", "（上一眼还没看完）"))
            return False
        self._idle_busy = True
        cfg = self.cfg.get("idle_cam") or {}
        try:
            self._robot_ensure_awake()  # 游戏里板子休眠了：看一眼先唤醒
            img = snap_b64(str(cfg.get("url") or ""), cfg.get("angle"),
                           speed=int(cfg.get("speed") or 5))
        except Exception as e:  # noqa: BLE001
            self._idle_busy = False
            log(f"手动看摄像头拍照失败: {e}")
            self.ui.put(("notice", f"（摄像头没拍到: {str(e)[:80]}）"))
            return False
        if self._game_online() and bool(cfg.get("game_sleep", True)):
            self._robot_sleep_now()  # 游戏开着的手动看：拍完让它睡回去省电
        self._last_look_at = time.time()
        self._reschedule()
        prompt = (
            "你是用户的陪玩搭档，用户现在没在打游戏。这张照片是桌边摄像头拍到的现场。"
            "请像熟人一样自然地说三四段口语。"
            "输出双语行对：每段一组——「日：」开头写日语台词短句（供语音朗读），"
            "下一行「中：」开头写它的中文字幕翻译；一次回复最多四组。"
        ) + self.voice_style
        prompt += self._recall_topic_block()
        self.jobs.put(("autochat", {
            "text": prompt, "img": img, "label": IDLE_LOOK_LABEL,
            "record_presence": False,
        }))
        return True

    def _emit_devinwatch(self, kind: str, zh: str, ja: str) -> None:
        """爬楼看守事件播报：AI陪玩开着就走字幕+语音，关了只留静默通知字幕。"""
        if self._ai_buddy:
            self._emit_segments([(zh, ja)], model_label="Devin看守")
        else:
            self.ui.put(("notice", zh))

    def _devinwatch_snapshot(self) -> dict:
        """8797/MCP 的 Devin 看守状态：优先读独立常驻看守写出的共享快照。

        game-buddy 本体和 ts-assistant 拉起的 devinwatch.py 只有拿到命名互斥的一方
        真正轮询；另一方仍要能给页面/大脑提供状态，所以状态走 devinwatch_status.json。
        """
        try:
            from devinwatch import read_status_snapshot
            shared = read_status_snapshot()
            if shared:
                return shared
        except Exception:  # noqa: BLE001
            pass
        if self.devin_watch is not None:
            try:
                return self.devin_watch.snapshot()
            except Exception:  # noqa: BLE001
                pass
        return {"enabled": False, "state": "unavailable"}

    def _devinwatch_brain_context(self) -> str:
        """给 BuddyBrain system 注入一行训练/Devin 看守近况（proxy 模式问起来能答）。"""
        try:
            return str(self._devinwatch_snapshot().get("training_text") or "")
        except Exception:  # noqa: BLE001
            return ""

    def web_chat(self, payload: dict) -> dict:
        started = time.time()
        text = str((payload or {}).get("text") or "").strip()
        source = str((payload or {}).get("source") or "webchat").strip() or "webchat"
        reply_ctx = (payload or {}).get("reply_ctx")
        if not isinstance(reply_ctx, dict) or not reply_ctx.get("openid"):
            reply_ctx = None
        if source in ("qq", "wechat"):
            if source == "qq":
                origin_label = "QQ"
                prompt_head = "（用户从 QQ 机器人发来消息说）"
                shot_only_prompt = "（用户从 QQ 机器人发来一张屏幕截图）看看现在什么情况"
            else:
                origin_label = "微信"
                prompt_head = "（用户从微信客服会话发来消息说）"
                shot_only_prompt = "（用户从微信客服会话发来一张屏幕截图）看看现在什么情况"
        elif source == "qqgroup":
            origin_label = "QQ群"
            prompt_head = "（下面是一条 QQ 群消息，群里不止一个人；看群聊上下文接着聊）"
            shot_only_prompt = "（QQ 群里有人发了一张图）看看这是啥，回一句"
        else:
            source = "webchat"
            origin_label = "AI聊天页"
            prompt_head = "（用户在网页 AI 聊天页说）"
            shot_only_prompt = "（用户在网页 AI 聊天页发来一张屏幕截图）看看现在什么情况"
        raw_images = (payload or {}).get("images") or []
        if isinstance(raw_images, str):
            raw_images = [raw_images]
        images: list[str] = []
        if isinstance(raw_images, list):
            for item in raw_images[:2]:
                s = str(item or "").strip()
                if s.startswith("data:image") and "," in s:
                    s = s.split(",", 1)[1]
                if s:
                    images.append(s)
        if not text and not images:
            return {"ok": False, "error": "文字和截图至少要有一样"}
        shown_text = text or "（屏幕截图）"
        if images and text:
            shown_text = f"（截图）{text}"
        self.ui.put(("chat_user", {"text": shown_text, "source": source}))
        if source in REMOTE_CHAT_SOURCES:
            # 人可能不在电脑前：QQ/微信只是远程问一句，别让这条消息把陪玩节奏带起来
            # （不改活跃度/间隔、不重排下次巡视，也不清桌面上正在读的段）。
            log(f"{origin_label} 消息：只回复，不调整主动巡视节奏")
        else:
            self._user_spoke()
        if text:
            prompt = f"{prompt_head}{text}"
            if images:
                prompt += "\n（附发送那一刻的电脑屏幕截图）"
        else:
            prompt = shot_only_prompt
        reply = self._call(
            prompt,
            manual=True,
            images=images or None,
            requeue_on_fail=False,
            origin=origin_label,
            source=source,
            reply_ctx=reply_ctx,
            # QQ 群由 qqbot_bridge 一次带多条群消息进 prompt；群聊不读也不写共享历史。
            use_history=(source != "qqgroup"),
        )
        duration_ms = int((time.time() - started) * 1000)
        if not reply:
            return {"ok": False, "error": "AI 离线或回复为空", "durationMs": duration_ms}
        zh, ja = split_reply(reply)
        return {
            "ok": True,
            "reply": zh or reply,
            "ja": ja,
            "raw": reply,
            "segments": [{"zh": z, "ja": j} for z, j in split_reply_segments(reply)],
            "model": self.brain.last_model_label or "",
            "durationMs": duration_ms,
        }

    def _buddy_status(self) -> dict:
        """给 8797 /api/idle-cam（任务栏「AI陪玩」开关 + 「活跃度」+ 「AI看摄像头」倒计时）。

        统一节奏：gap_sec = 当前多少秒主动看一次（游戏里巡视 / 闲时看一眼共用），next_at = 下次到点；
        activity 按 gap 分档给颜色（high ≤5 分钟、medium ≤40 分钟、low 更慢；off = 当前不会主动看：
        AI陪玩关着，或当前游戏状态对应的模式没开）；level = 当前挡位（高/中/低，全距自动挡已移除；
        第一次看到/没看到人会自动切到中挡；任务栏弹窗高亮用）。
        """
        game_online = self._game_online()
        from aiped import wake_status

        ped_status = wake_status()
        speech = {
            "speaking": bool(self._speech_active),
            "model": self._speech_model or self._last_model or "",
        }
        if ped_status is not None:
            gap = ped_status["gap_sec"]
            return {
                "ai_buddy": self._ai_buddy, "game_online": True,
                "recall_mode": self._recall_mode,
                "screen_awake": self._screen_awake,
                "busy": ped_status["busy"] or self._ai_busy > 0,
                **speech,
                "patrol_enabled": True,
                "idle_enabled": self._idle_on, "gap_sec": gap,
                "activity": ("off" if not self._ai_buddy else
                             "high" if gap <= 300 else "medium" if gap <= 2400 else "low"),
                "level": self._activity_level,
                "next_at": ped_status["next_at"] if self._ai_buddy else None,
                "wake_source": ped_status["source"],
                "kills": ped_status.get("kills"),
            }
        active = (self._ai_buddy and self._screen_awake
                  and (self._auto_chat_on if game_online else self._idle_on))
        gap = round(self._effective_gap())
        if not active:
            activity = "off"
        elif gap <= 300:
            activity = "high"
        elif gap <= 2400:
            activity = "medium"
        else:
            activity = "low"
        return {
            "ai_buddy": self._ai_buddy,
            "recall_mode": self._recall_mode,
            "game_online": game_online,
            "screen_awake": self._screen_awake,
            "busy": self._idle_busy or self._ai_busy > 0,
            **speech,
            "patrol_enabled": self._auto_chat_on,
            "idle_enabled": self._idle_on,
            "gap_sec": gap,
            "activity": activity,
            "level": self._activity_level,
            "next_at": self._next_look_at if active else None,
            "last_seen": self.cadence.last_seen,
            "person_labels": autoshots.person_label_stats(),
        }

    def _look_call(self, question: str, img: str) -> None:
        """看图：用户框选的画面 + 可选问题 → 直连 GLM 视觉 → 字幕+语音+记录。"""
        prompt = "你是用户的游戏陪玩搭档，正看到用户框选的游戏画面。"
        if question.strip():
            prompt += f"用户的问题：{question.strip()}"
        else:
            prompt += "看看画面里正在发生什么，主动说三四段。"
        prompt += (
            "结合截图和实时战况，口语回答/吐槽；别复述数字、别用书面语和 markdown。"
            "输出双语行对：每段一组——「日：」开头写日语台词短句（供语音朗读），"
            "下一行「中：」开头写它的中文字幕翻译；一次回复最多四组。"
        ) + self.voice_style
        summary = state_summary_for(self._snapshot())
        if summary:
            prompt += f"\n\n[实时战况] {summary}"
        self._autochat_call(prompt, img)

    def _autochat_call(self, text: str, img: str, label: str = "",
                       extra_imgs: list[str] | None = None, adaptive: bool = False,
                       record_presence: bool = True,
                       brain_note: str | None = None,
                       seg_pause: float | None = None,
                       prefer_chat_proxy: bool = False) -> None:
        """自动巡视 / 闲时看一眼：直连智谱 GLM（能看图），回复走现有字幕+语音管线。

        extra_imgs 跟在 img 后一起发（闲时看一眼的座位照），记录页只存 img；
        adaptive=True（闲时看一眼带座位图）时抽出回复里的「人：有/无」喂给 self.cadence
        调统一节奏；游戏里巡视 adaptive=False，调频靠这轮间隔里用户有没有说话（_patrol_once 喂）。
        brain_note 非空（B站消息等通知）：回复成功后把原文+中文字幕并进
        BuddyBrain 对话上下文，之后对话窗追问（谁发的/说的啥）AI 接得上——
        只进 brain.history 上下文，不出现在窗口对话历史。
        """
        try:
            self._ai_busy += 1
            self._autochat_call_inner(text, img, label, extra_imgs, adaptive,
                                      record_presence, brain_note, seg_pause,
                                      prefer_chat_proxy)
        finally:
            self._ai_busy -= 1
            if label == IDLE_LOOK_LABEL:
                self._idle_busy = False  # 回复到了（或失败了）这一轮才算完

    def _autochat_call_inner(self, text: str, img: str, label: str,
                             extra_imgs: list[str] | None, adaptive: bool,
                             record_presence: bool,
                             brain_note: str | None = None,
                             seg_pause: float | None = None,
                             prefer_chat_proxy: bool = False) -> None:
        images = ([img] if img else []) + list(extra_imgs or [])
        model_label = ""
        origin = label or "自动巡视"
        # 邮件提醒等纯文本通知优先走 chat-proxy（当前是 opencode-go），别再先等
        # GLM 直连失败（直连挂掉时 120s 超时 + 回退链会把提醒拖成几分钟）。
        order = ["chat-proxy", "glm"] if prefer_chat_proxy else ["glm", "chat-proxy"]
        reply = ""
        failed: list[str] = []
        for which in order:
            try:
                if which == "chat-proxy":
                    reply = self.brain.vision_once(text, images, origin=origin + "/chat-proxy")
                    model_label = self.brain.last_model_label
                else:
                    # GLM 直连（含 fallback_api 备用）
                    reply = self.glm.chat(text, images or None, origin=origin)
                    model_label = self.glm.last_model
                if failed:
                    log(f"巡视改走 {which} 成功（{'；'.join(failed)[:240]}）")
                break
            except AIOnlineError as e:
                failed.append(f"{which}: {e}")
        if not reply:
            log(f"自动巡视失败: {'；'.join(failed)}")
            self.ui.put(("notice", f"（自动巡视失败: {failed[-1][:100]}）"))
            return
        log(f"自动巡视回复全文:\n{reply}")
        person_present = None
        if adaptive:
            reply, seen = split_seen_marker(reply)
            person_present = seen
            self._observe_presence(seen, "看到人" if seen else "没看到人")
        elif record_presence:
            reply, person_present = split_seen_marker(reply)
        zh, ja = split_reply(reply)
        brain_idx = None
        if brain_note:
            # 存原始双语行对而不是纯中文 zh——无「日：」格式的 assistant 历史
            # 会教模型掉格式（语音全哑），这正是格式尾注要对抗的污染源
            self.brain.history.append({"role": "user", "content": brain_note})
            self.brain.history.append({"role": "assistant", "content": reply})
            brain_idx = len(self.brain.history) - 1
        self._emit_segments(split_reply_segments(reply),
                            model_label=model_label,
                            brain_idx=brain_idx,
                            seg_pause=seg_pause)
        # 落盘到陪玩记录页
        try:
            from autoshots import record

            snap = self._snapshot() or {}
            record(img, zh, ja, label or str(snap.get("game", "")),
                   state_summary_for(snap),
                   # 闲时看一眼 img 本身就是座位照（extra_imgs 重复一份），别再存一遍
                   person_img_b64=(extra_imgs[-1] if adaptive and extra_imgs and extra_imgs[-1] != img else ""),
                   person_present=person_present,
                   person_label_source=("glm" if person_present is not None else "glm_maybe") if record_presence else "",
                   person_label_model=self.glm.last_model if record_presence else "")
        except Exception as e:  # noqa: BLE001
            log(f"巡视记录落盘失败: {e}")

    # ---------------- AI 线程 ----------------

    def _ai_worker(self) -> None:
        auto_gap = int(self.cfg.get("min_auto_interval_sec", 90))
        loop_cfg = self.cfg.get("speak_loop") or {}
        loop_mode = loop_cfg.get("mode", "off")
        loop_gap = int(loop_cfg.get("min_gap_sec", 18))
        cli_mode = self.cfg.get("ai_mode", "buddy")
        zcode_mode = cli_mode in ("zcode", "swe")
        while True:
            time.sleep(0.5)
            snips: list[dict] = []
            manuals: list[str] = []
            autochats: list[dict] = []
            devin_dones: list[dict] = []
            voice_done = False
            drained = False
            try:
                while True:
                    kind, payload = self.jobs.get_nowait()
                    drained = True
                    if kind == "manual":
                        from aiped import queue_manual_text

                        if not queue_manual_text(payload):
                            manuals.append(payload)
                    elif kind == "snip":
                        from aiped import queue_manual_text

                        if not queue_manual_text(payload.get("text") or "看看当前画面，结合局势回应。",
                                                 payload.get("img")):
                            snips.append(payload)
                    elif kind == "auto":
                        self.pending_events += payload
                    elif kind == "autochat":
                        autochats.append(payload)
                    elif kind == "devin_done":
                        devin_dones.append(payload)
                    elif kind == "cursor_done":
                        devin_dones.append(payload)
                    elif kind == "voice_done":
                        voice_done = True
            except queue.Empty:
                pass
            if not drained:
                continue

            for d in devin_dones:
                raw_result = str(d.get("result") or "").strip().replace("\n", " ")
                brief = raw_result[:900] + ("…" if len(raw_result) > 900 else "")
                status = "完成了" if d.get("ok") else "失败了"
                worker = str(d.get("worker") or "devin").lower()
                if worker == "cursor":
                    prompt = (
                        f"（Cursor回报）你之前派给 Cursor 的任务「{str(d.get('task') or '')[:80]}」{status}。"
                        f"Cursor 的原话：{brief}\n"
                        "用一两组日/中口语向用户转达这个结果，别逐字念任务描述。"
                    )
                    origin = "Cursor回报转述"
                elif worker == "dsh":
                    prompt = (
                        f"（DSH回报）你之前派给 DeepSeek Harness 的任务「{str(d.get('task') or '')[:80]}」{status}。"
                        f"DSH 的原话：{brief}\n"
                        "用一两组日/中口语向用户转达这个结果，别逐字念任务描述。"
                        "原话里出现的链接/URL 必须原样完整写出来；不要省略，"
                        "也不要只说「已经发过来了」而不附链接。"
                    )
                    origin = "DSH回报转述"
                else:
                    prompt = (
                        f"（Devin回报）你之前派给 Devin 的任务「{str(d.get('task') or '')[:80]}」{status}。"
                        f"Devin 的原话：{brief}\n"
                        "用一两组日/中口语向用户转达这个结果，别逐字念任务描述。"
                    )
                    origin = "Devin回报转述"
                out = self._call(
                    prompt,
                    manual=False, requeue_on_fail=False, allow_worker=False,
                    origin=origin)
                if out and isinstance(d.get("reply_ctx"), dict):
                    self._push_qq_reply(d["reply_ctx"], out, d.get("result") or "")

            # zcode/swe 是 legacy 直连模式：热键唤起绕过陪玩 AI 直接进 CLI。
            # 默认 buddy supervisor 模式不走这里——用户对话先由陪玩 AI 持有，
            # 是否派 Devin 由它用 <devin> 标签决定。
            if zcode_mode:
                self.pending_events = []
                for p in snips:
                    self._look_call(p["text"], p["img"])
                for text in manuals:
                    if cli_mode == "swe":
                        self._swe_call(text)
                    else:
                        self._zcode_call(text)
                # 自动巡视直连 GLM（zcode/swe 均无视觉，chat-proxy 又多一跳）
                for p in autochats:
                    self._autochat_call(p["text"], p.get("img", ""), p.get("label", ""),
                                        p.get("extra_imgs"), p.get("adaptive", False),
                                        p.get("record_presence", True),
                                        p.get("brain_note"), p.get("seg_pause"),
                                        p.get("prefer_chat_proxy", False))
                continue

            # 优先级：截图问话 > 文字主动 > 自动巡视 > 战况事件 > 连麦续说
            for p in snips:
                self._call(p["text"] or "（截图）", manual=True,
                           images=[p["img"]], requeue_on_fail=False,
                           origin="截图问话")
            for text in manuals:
                self._call(f"（用户说）{text}", manual=True, requeue_on_fail=False,
                           origin="手动文字")
            for p in autochats:
                self._autochat_call(p["text"], p.get("img", ""), p.get("label", ""),
                                    p.get("extra_imgs"), p.get("adaptive", False),
                                    p.get("record_presence", True),
                                    p.get("brain_note"), p.get("seg_pause"),
                                    p.get("prefer_chat_proxy", False))

            now = time.time()
            if self.pending_events and not self._ai_buddy:
                self.pending_events = []  # AI陪玩关闭期间来的战况事件直接丢，重开不补旧账
            elif self.pending_events and self._screen_awake \
                    and now - self.last_auto >= auto_gap:
                events, self.pending_events = self.pending_events, []
                self.last_auto = now
                self._call("（战况）" + "；".join(events), manual=False,
                           requeue_on_fail=True, origin="战况事件")
            elif voice_done and self._ai_buddy and loop_mode == "always" \
                    and self._game_online() and self._screen_awake \
                    and now - self.last_loop >= loop_gap:
                self.last_loop = now
                self._call(self._loop_prompt(), manual=False, requeue_on_fail=False,
                           origin="连麦续说")

    def _zcode_call(self, text: str, images: list[str] | None = None) -> None:
        """唤起 → 全新 ZCode 会话（cwd=E:/code），回复上字幕；不朗读。

        自动带当前游戏上下文：监视器识别到哪个游戏在线（L4D2/MHW/GTA5），
        就把它的战况摘要拼进 prompt，ZCode 不用问也知道用户在玩什么。
        """
        zc = self.cfg.get("zcode") or {}
        try:
            from zcode_cli import (
                DEFAULT_CLI, DEFAULT_CWD, blocked_remaining, run_zcode)

            remain = blocked_remaining()
            if remain > 0:
                # 额度熔断期间跳过 node 启动直接回退，省掉每次十数秒的注定失败
                log(f"ZCode 额度熔断中（剩 {int(remain)}s），直接走陪玩AI")
                self.ui.put(("notice", "（ZCode 额度未恢复，陪玩AI顶上）"))
                self._call(f"（用户说）{text}", manual=True,
                           images=images, requeue_on_fail=False,
                           origin="手动文字")
                return
            self.ui.put(("notice", "（ZCode 处理中…）"))
            prompt = text or "（截图）看看这是什么情况"
            summary = state_summary_for(self._snapshot())
            if summary:
                prompt = (
                    f"{prompt}\n\n"
                    f"[实时战况] {summary}\n"
                    "（用户此刻正在玩上面这个游戏，回答时结合战况/截图，口语一点。"
                    "需要更多数据可以用 gamebuddy MCP 的 game_state / recent_shots 工具查）"
                )
            self._ai_busy += 1
            try:
                reply = run_zcode(
                    prompt,
                    images=images,
                    cwd=zc.get("cwd", DEFAULT_CWD),
                    cli=zc.get("cli", DEFAULT_CLI),
                    timeout_sec=int(zc.get("timeout_sec", 600)),
                )
            finally:
                self._ai_busy -= 1
        except ImportError as e:
            self.ui.put(("notice", f"（zcode_cli 模块缺失: {e}）"))
            return
        except Exception as e:  # noqa: BLE001
            # ZCode 挂了（额度上限/通道故障）→ 回退 BuddyBrain chat-proxy 回退链，
            # 用户照样拿到陪玩回复；ZCode 恢复后下次唤起自动回主路，无需切配置
            log(f"ZCode 失败，回退 chat-proxy 陪玩AI: {e}")
            self.ui.put(("notice", "（ZCode 不可用，陪玩AI顶上）"))
            self._call(f"（用户说）{text}", manual=True,
                       images=images, requeue_on_fail=False,
                       origin="手动文字")
            return
        log(f"ZCode 回复全文:\n{reply}")
        self._last_model = "ZCode"
        display = reply if len(reply) <= 400 else reply[:400] + " …（全文见 game_buddy.log）"
        self.ui.put(("text", {"text": f"ZCode：{display}",
                              "sub_id": self._next_sub_id(), "wait_voice": False,
                              "model": "ZCode"}))

    def _swe_call(self, text: str) -> None:
        """唤起 → 全新 Devin(SWE) 会话（devin.exe -p），回复上字幕；不朗读。

        与 _zcode_call 同构：带战况摘要；任何失败回退 BuddyBrain chat-proxy。
        """
        sc = self.cfg.get("swe") or {}
        try:
            from swe_cli import (
                DEFAULT_CLI, DEFAULT_CWD, DEFAULT_MODEL,
                blocked_remaining, run_swe)

            remain = blocked_remaining()
            if remain > 0:
                log(f"SWE 熔断中（剩 {int(remain)}s），直接走陪玩AI")
                self.ui.put(("notice", "（SWE 不可用，陪玩AI顶上）"))
                self._call(f"（用户说）{text}", manual=True, requeue_on_fail=False,
                           origin="手动文字")
                return
            self.ui.put(("notice", "（SWE 处理中…）"))
            prompt = text or "看看当前情况"
            summary = state_summary_for(self._snapshot())
            if summary:
                prompt = (
                    f"{prompt}\n\n"
                    f"[实时战况] {summary}\n"
                    "（用户此刻正在玩上面这个游戏，回答时结合战况，口语一点。"
                    "需要更多数据可以用 gamebuddy MCP 的 game_state / recent_shots 工具查）"
                )
            self._ai_busy += 1
            try:
                reply = run_swe(
                    prompt,
                    cwd=sc.get("cwd", DEFAULT_CWD),
                    cli=sc.get("cli", DEFAULT_CLI),
                    model=sc.get("model", DEFAULT_MODEL),
                    timeout_sec=int(sc.get("timeout_sec", 600)),
                )
            finally:
                self._ai_busy -= 1
        except ImportError as e:
            self.ui.put(("notice", f"（swe_cli 模块缺失: {e}）"))
            return
        except Exception as e:  # noqa: BLE001
            log(f"SWE 失败，回退 chat-proxy 陪玩AI: {e}")
            self.ui.put(("notice", "（SWE 不可用，陪玩AI顶上）"))
            self._call(f"（用户说）{text}", manual=True, requeue_on_fail=False,
                           origin="手动文字")
            return
        log(f"SWE 回复全文:\n{reply}")
        self._last_model = "SWE"
        display = reply if len(reply) <= 400 else reply[:400] + " …（全文见 game_buddy.log）"
        self.ui.put(("text", {"text": f"SWE：{display}",
                              "sub_id": self._next_sub_id(), "wait_voice": False,
                              "model": "SWE"}))

    def _loop_prompt(self) -> str:
        if self.pending_events:
            events, self.pending_events = self.pending_events, []
            return "（战况）" + "；".join(events)
        return ("（接着聊）结合最新战况自然接三四段，别重复刚才说过的内容"
                + self._recall_topic_block())

    def _game_online(self) -> bool:
        if self.mhw is not None and self.mhw.is_online():
            return True
        if self.gta5 is not None and self.gta5.is_online():
            return True
        if self.re4 is not None and self.re4.is_online():
            return True
        return self.watcher is not None and self.watcher.is_online()

    def _snapshot(self) -> dict | None:
        # 多个数据源同时在跑时优先有状态的那个（一般只会开一个游戏）
        for w in (self.mhw, self.gta5, self.re4, self.watcher):
            if w is not None and w.is_online() and getattr(w, "state", None):
                return dict(w.state)
        return None

    def _call(self, text: str, manual: bool,
              images: list[str] | None = None, requeue_on_fail: bool = False,
              allow_worker: bool = True, origin: str = "",
              source: str | None = None, *, allow_devin: bool | None = None,
              reply_ctx: dict | None = None, use_history: bool = True) -> str:
        if allow_devin is not None:
            allow_worker = allow_devin
        with self._chat_lock:
            return self._call_inner(
                text, manual, images=images, requeue_on_fail=requeue_on_fail,
                allow_worker=allow_worker, origin=origin, source=source,
                reply_ctx=reply_ctx, use_history=use_history)

    def _call_inner(self, text: str, manual: bool,
                    images: list[str] | None = None, requeue_on_fail: bool = False,
                    allow_worker: bool = True, origin: str = "",
                    source: str | None = None,
                    reply_ctx: dict | None = None,
                    use_history: bool = True) -> str:
        chat_meta: dict = {}
        recall_extra = ""
        if manual and getattr(self, "_recall_mode", False):
            try:
                # 只有用户主动对话里才按关键词检索；主动聊天的 [回忆模式] 块
                # 在各自的 prompt 里已经拼好，这里不再重复检索。
                recall_extra = recall.maybe_search_block(text)
            except Exception as e:  # noqa: BLE001
                log(f"回忆模式检索失败: {e}")
        brain_kwargs: dict = {
            "images": images, "origin": origin, "meta_out": chat_meta,
            "use_history": use_history,
        }
        if recall_extra:
            brain_kwargs["extra_system"] = recall_extra
        try:
            self._ai_busy += 1
            reply = self.brain.chat(text, self._snapshot(), **brain_kwargs)
        except AIOnlineError as e:
            log(f"AI 离线: {e}")
            if not self.ai_offline_shown:
                self.ai_offline_shown = True
                self.ui.put(("notice", "（AI 离线，等工作助手起来后自动恢复）"))
            if requeue_on_fail:
                self.pending_events.append(text)
                self.last_auto = time.time()  # 走 auto 节流，稍后再试
            return ""
        finally:
            self._ai_busy -= 1
        self.ai_offline_shown = False
        reply, music_cmd = extract_music_cmd(reply)
        if music_cmd:
            note = run_music_action(music_cmd)
            log(f"音乐命令 {music_cmd} → {note or '失败/被拒'}")
            if note:
                self.ui.put(("chat_note", note))
        reply, sched_note = apply_schedule_tag(reply)
        if sched_note:
            log(f"日程表: {sched_note}")
            self.ui.put(("chat_note", sched_note))
        if self._mari_sticker_enabled:
            reply, sticker_reqs = extract_sticker_tag(reply)
            for sr in sticker_reqs:
                self._dispatch_sticker(sr)
        if allow_worker and self._dsh_buddy_context:
            from dshtasks import extract_dsh_tasks

            reply, dsh_tasks = extract_dsh_tasks(reply)
            for dt in dsh_tasks:
                self._dispatch_dsh(dt, reply_ctx)
        if allow_worker and self._cursor_buddy_context:
            from cursortasks import extract_cursor_tasks

            reply, cursor_tasks = extract_cursor_tasks(reply)
            for ct in cursor_tasks:
                self._dispatch_cursor(ct)
        elif allow_worker and self._devin_buddy_context:
            from devintasks import extract_devin_tasks

            reply, devin_tasks = extract_devin_tasks(reply)
            for dt in devin_tasks:
                self._dispatch_devin(dt)
        # 话题台账「题：」行永远抽（devin 回报链也要能结话题）；不显示不朗读
        reply, topic_notes = extract_topic_cmds(reply)
        for tn in topic_notes:
            log(f"话题台账: {tn}")
            self.ui.put(("chat_note", tn))
        self._emit_segments(split_reply_segments(reply),
                            model_label=self.brain.last_model_label or "",
                            source=source,
                            brain_idx=chat_meta.get("assistant_idx"))
        return reply

    def _dispatch_sticker(self, req: str) -> None:
        """<表情>…</表情> → 后台用 Krea 2 画一张玛丽表情包，画好弹小窗。"""
        threading.Thread(target=self._sticker_job, args=(req,), daemon=True).start()

    def _sticker_job(self, req: str) -> None:
        log(f"表情包: 开始画「{req}」")
        self.ui.put(("notice", "（画玛丽表情包…要一两分钟）"))
        try:
            res = generate_sticker(req)
        except Exception as e:  # noqa: BLE001
            log(f"表情包失败: {e}")
            self.ui.put(("notice", f"（表情包没画成：{str(e)[:60]}）"))
            return
        if not res.get("ok"):
            log(f"表情包失败: {res.get('error')}")
            self.ui.put(("notice", f"（表情包没画成：{str(res.get('error') or '')[:60]}）"))
            return
        log(f"表情包: {res.get('path')}（{res.get('elapsed')}s）")
        self.ui.put(("sticker", res))

    def _show_sticker(self, info: dict) -> None:
        """表情包小窗：置顶、点一下关、10 秒自动收。"""
        path = str(info.get("path") or "")
        if not path or not os.path.isfile(path):
            return
        try:
            import tkinter as tk

            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg="#101010")
            try:
                img = tk.PhotoImage(file=path)
                if img.width() > 360:
                    img = img.subsample(max(1, img.width() // 360))
            except Exception:  # noqa: BLE001
                img = None
            if img is not None:
                lbl = tk.Label(win, image=img, bg="#101010", bd=0)
                lbl.image = img
                lbl.pack()
            else:
                tk.Label(win, text=f"表情包：{os.path.basename(path)}", fg="#FFD54A",
                         bg="#101010", font=("Microsoft YaHei", 12)).pack(padx=12, pady=8)
            cap = str(info.get("emotion") or "")
            if cap:
                tk.Label(win, text=f"伊落玛丽 · {cap}", fg="#FFD54A", bg="#101010",
                         font=("Microsoft YaHei", 10)).pack(pady=(0, 6))
            win.update_idletasks()
            w, h = win.winfo_width(), win.winfo_height()
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            win.geometry(f"+{sw - w - 40}+{max(40, sh - h - 160)}")
            win.bind("<Button-1>", lambda _e: win.destroy())
            for child in win.winfo_children():
                child.bind("<Button-1>", lambda _e: win.destroy())

            def _auto_close() -> None:
                try:
                    win.destroy()
                except Exception:  # noqa: BLE001 - 已手动关掉
                    pass

            self.root.after(10000, _auto_close)
            self._append_chat_history("🖼", f"伊落玛丽表情包 · {cap or '表情'}")
        except Exception as e:  # noqa: BLE001
            log(f"表情包小窗失败: {e}")

    def _dispatch_devin(self, task: str) -> None:
        ok, err = launch_devin_task(
            task, self._devin_task_done,
            swe_cfg=self.cfg.get("swe") or {}, log=log)
        if ok:
            log(f"陪玩 AI 派遣 Devin: {task[:120]}")
            self.ui.put(("notice", f"（已派 Devin 后台处理：{task[:36]}{'…' if len(task) > 36 else ''}）"))
        else:
            log(f"Devin 派遣被拒: {err}")
            self.ui.put(("notice", f"（Devin 没派出去：{err[:60]}）"))

    def _devin_task_done(self, task: str, ok: bool, result: str) -> None:
        self.jobs.put(("devin_done", {"task": task, "ok": ok, "result": result, "worker": "devin"}))

    def _dispatch_dsh(self, task: str, reply_ctx: dict | None = None) -> None:
        from dshtasks import launch_dsh_task

        cfg = dict(self.cfg.get("dsh_buddy") or {})
        cfg.setdefault("chat_url", self.cfg.get("chat_url", ""))
        if not cfg.get("router_provider"):
            cfg["router_provider"] = self.cfg.get("ai_provider", "")
        if not cfg.get("router_model"):
            cfg["router_model"] = self.cfg.get("chat_model", "")
        ok, err = launch_dsh_task(
            task,
            lambda t, o, r: self._dsh_task_done(t, o, r, reply_ctx),
            cfg=cfg, log=log)
        if ok:
            log(f"陪玩 AI 派遣 DSH: {task[:120]}")
            self.ui.put(("notice", f"（已派 DSH 后台处理：{task[:36]}{'…' if len(task) > 36 else ''}）"))
        else:
            log(f"DSH 派遣被拒: {err}")
            self.ui.put(("notice", f"（DSH 没派出去：{err[:60]}）"))

    def _dsh_task_done(self, task: str, ok: bool, result: str,
                       reply_ctx: dict | None = None) -> None:
        payload: dict = {"task": task, "ok": ok, "result": result, "worker": "dsh"}
        if reply_ctx:
            payload["reply_ctx"] = reply_ctx
        self.jobs.put(("devin_done", payload))

    def _push_qq_reply(self, reply_ctx: dict, reply: str, source_text: str = "") -> None:
        """异步结果回报推回来源 QQ 私聊（qqbot_bridge 的本地回传口）。"""
        zh = split_reply(reply)[0]
        if not zh:
            return
        # 转述常把 URL 省略成「链接已经发过来了」（2026-12-16 实际踩过）：
        # 从原回报里抠出转述没带的链接，补在推送文本末尾。
        try:
            import re
            missing: list[str] = []
            for m in re.finditer(r"https?://[^\s<>\"'）】]+", str(source_text or "")):
                link = m.group(0).rstrip(".,;:!?，。；：！？）)]}>\"'")
                if link and link not in zh and link not in missing:
                    missing.append(link)
            if missing:
                zh = zh.rstrip() + "\n\n链接：\n" + "\n".join(missing[:5])
        except Exception:  # noqa: BLE001 - 抠链接失败照常推原文
            pass
        url = str(self.cfg.get("qq_push_url") or "http://127.0.0.1:8795/push")
        body = json.dumps({
            "openid": str(reply_ctx.get("openid") or ""),
            "msg_id": str(reply_ctx.get("msg_id") or ""),
            "text": zh,
        }, ensure_ascii=False).encode("utf-8")
        try:
            import urllib.request
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                url, data=body, headers={"Content-Type": "application/json"},
                method="POST")
            with opener.open(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            log(f"QQ 回传: {str(data)[:160]}")
        except Exception as exc:  # noqa: BLE001 - 回传失败不影响电脑端播报
            log(f"QQ 回传失败: {exc}")

    def _dispatch_cursor(self, task: str) -> None:
        from cursortasks import launch_cursor_task

        ok, err = launch_cursor_task(
            task, self._cursor_task_done,
            cursor_cfg=cfgmod.cursor_buddy_cfg(self.cfg), log=log)
        if ok:
            log(f"陪玩 AI 派遣 Cursor: {task[:120]}")
            self.ui.put(("notice", f"（已派 Cursor 后台处理：{task[:36]}{'…' if len(task) > 36 else ''}）"))
        else:
            log(f"Cursor 派遣被拒: {err}")
            self.ui.put(("notice", f"（Cursor 没派出去：{err[:60]}）"))

    def _cursor_task_done(self, task: str, ok: bool, result: str) -> None:
        self.jobs.put(("cursor_done", {"task": task, "ok": ok, "result": result, "worker": "cursor"}))

    def _next_sub_id(self) -> int:
        with self._sub_seq_lock:
            self._sub_seq += 1
            return self._sub_seq

    def _emit_segments(self, segments: list[tuple[str, str]], *,
                       model_label: str = "", source: str | None = None,
                       brain_idx: int | None = None,
                       seg_pause: float | None = None) -> int:
        """AI 一次多段回复：逐段上字幕+朗读。只把第一段排进 speak_q，其余进
        _seg_pending，_tts_worker 每读完一段排下一段（speak_q 串行天然保序）。
        字幕事件由 worker 在轮到该段朗读时才发（字幕和读的时候一起出现，
        不提前显示）；字幕=中文，语音=日语；字幕等语音读完才关。返回首段 sub_id。

        brain_idx：该回复在 brain.history 里的 assistant 下标。给了就把这条
        历史随播出进度改写——llm 一次给十几段、用户中途打断时，没上字幕的段
        不进历史，AI 不会误以为自己说过用户没听到的话。"""
        segs = [(str(zh or "").strip(), str(ja or "").strip())
                for zh, ja in segments if str(zh or ja or "").strip()]
        if not segs:
            return 0
        self._seg_grp_seq += 1
        grp = self._seg_grp_seq
        if brain_idx is not None:
            self._airing[grp] = {"idx": brain_idx, "aired": []}
            if len(self._airing) > 40:  # 封顶防漏：只留最近 40 组
                for old in sorted(self._airing)[:-40]:
                    self._airing.pop(old, None)
            self._rewrite_airing_history(grp)
        pause = seg_pause
        for zh, ja in segs[1:]:
            self._seg_pending.append(
                {"zh": zh, "ja": ja, "model": model_label, "source": source,
                 "grp": grp, "seg_pause": pause})
        zh, ja = segs[0]
        sub_id = self._next_sub_id()
        if model_label:
            self._last_model = model_label
        self.speak_q.put({"sub_id": sub_id, "ja": ja, "zh": zh,
                          "model": model_label, "source": source, "grp": grp,
                          "seg_pause": pause})
        return sub_id

    def _rewrite_airing_history(self, grp: int) -> None:
        """把 grp 组已上字幕的段按「日：/中：」格式回写进 brain.history。

        用户只算听过上了字幕的段；没播到的段（被打断/没轮到）不留进历史。
        每小时重置清掉 history 后下标越界自动跳过。"""
        rec = self._airing.get(grp)
        if not rec:
            return
        parts = []
        for z, j in rec["aired"]:
            if j:
                parts.append(f"日：{j}\n中：{z}" if z else f"日：{j}")
            elif z:
                parts.append(z)
        text = "\n".join(parts)
        idx = int(rec.get("idx", -1))
        try:
            with self.brain._lock:
                if 0 <= idx < len(self.brain.history) \
                        and self.brain.history[idx].get("role") == "assistant":
                    self.brain.history[idx]["content"] = text
        except Exception:  # noqa: BLE001
            pass

    def _mark_aired(self, grp, zh, ja) -> None:
        if grp is None:
            return
        rec = self._airing.get(grp)
        if not rec:
            return
        rec["aired"].append((str(zh or "").strip(), str(ja or "").strip()))
        self._rewrite_airing_history(grp)

    # ---------------- TTS 线程：读完才算完 ----------------

    def _tts_worker(self) -> None:
        while True:
            item = self.speak_q.get()
            if isinstance(item, dict):
                sub_id = item.get("sub_id")
                text = str(item.get("ja") or "")
                zh = str(item.get("zh") or "")
                model = str(item.get("model") or "")
                source = item.get("source")
                seconds = item.get("seconds")
                grp = item.get("grp")
                seg_pause = item.get("seg_pause")
            else:  # 兼容旧 (sub_id, ja) 元组
                sub_id, text = item
                zh, model, source, seconds, grp = "", "", None, None, None
            # 字幕和「开始播放」同一瞬上屏（on_start 由 provider 在真正出声前点）；
            # 合成期间屏幕空着，不再出现字幕比语音早几秒的情况
            shown = threading.Event()

            audio_id_holder: dict[str, str | None] = {"id": None}

            def _show(sid=sub_id, z=zh, t=text, m=model, src=source, sec=seconds,
                      g=grp):
                shown.set()
                self._mark_aired(g, z, t)  # 字幕上屏 = 用户算看到了，回写进历史
                try:
                    import mobilefanout

                    mobilefanout.publish_subtitle(
                        zh=z, ja=t, sub_id=sid, model=m, source=src,
                        audio_id=audio_id_holder.get("id"), wait_voice=bool(t))
                except Exception:  # noqa: BLE001
                    pass
                self.ui.put(("text", {"text": z, "sub_id": sid,
                                      "wait_voice": bool(t), "model": m,
                                      "source": src, "seconds": sec}))

            wav_bytes = None
            if text:
                try:
                    wav_bytes = self.speaker.fetch_wav(text)
                    if wav_bytes:
                        audio_id_holder["id"] = mobilefanout.store_audio(wav_bytes)
                except Exception:  # noqa: BLE001
                    wav_bytes = None

            # 息屏/锁屏中不念（screen_pause）：正在念的念完，排队的跳过；
            # sub_timer + voice_done 照发，字幕照常定时收起、连麦节拍不断
            spoken = False
            if text and self._screen_awake:
                if wav_bytes:
                    spoken = self.speaker.speak_wav(wav_bytes, on_start=_show)
                else:
                    spoken = self.speaker.speak(text, on_start=_show)
            if not shown.is_set():
                # 全 provider 失败/没语音行/息屏跳过：字幕模式照样上屏（sub_timer 收）
                _show()
            if not spoken and text and not self.tts_fail_shown:
                self.tts_fail_shown = True
                self.ui.put(("notice", "（语音不可用，仅字幕模式）"))
            if self._seg_pending:
                # 多段回复：这段读完排下一段（字幕+朗读）；整组读完才发
                # voice_done（连麦续说按整组算一拍）。本段字幕由下段 text 顶掉。
                if self._screen_awake:
                    # 每念完/显示完一小句停 seg_gap 再换段（闲时固定间隔可用 seg_pause=0）
                    if seg_pause is None:
                        seg_pause = self.cfg.get("seg_gap_sec", 10)
                    time.sleep(max(0.0, float(seg_pause or 0)))
                try:
                    seg = self._seg_pending.popleft()
                except IndexError:  # 关掉/用户打断时 _seg_pending 刚被清空
                    seg = None
                if seg is not None:
                    nxt_id = self._next_sub_id()
                    self.speak_q.put({"sub_id": nxt_id, "ja": seg["ja"],
                                      "zh": seg["zh"],
                                      "model": seg.get("model", ""),
                                      "source": seg.get("source"),
                                      "grp": seg.get("grp"),
                                      "seg_pause": seg.get("seg_pause")})
                    continue
            if spoken:
                # 读完了 → 关这条字幕，并通知连麦循环读取最新战况继续生成
                self.ui.put(("sub_hide", sub_id))
                self.jobs.put(("voice_done", None))
            else:
                # 没声音（无日语行/TTS 失败）：字幕转定时收起，循环也继续
                self.ui.put(("sub_timer", sub_id))
                self.jobs.put(("voice_done", None))

    # ---------------- 外部推送 ----------------

    def _push_server(self, srv: socket.socket) -> None:
        while True:
            try:
                conn, _ = srv.accept()
                with conn:
                    chunks = []
                    while True:
                        d = conn.recv(4096)
                        if not d:
                            break
                        chunks.append(d)
                    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
            except OSError:
                continue
            try:
                msg = json.loads(raw)
                if not isinstance(msg, dict):
                    raise ValueError
                cmd = str(msg.get("cmd", "show"))
                text = msg.get("text", "") if cmd == "show" else ""
            except ValueError:
                cmd, text = "show", raw
            if cmd == "quit":
                # 任务栏「陪玩程序」停止键（chat-proxy /api/game-buddy/stop）：
                # 经 UI 队列在主线程 destroy，daemon 线程随进程退出
                log("收到 quit 命令，退出")
                self.ui.put(("quit", None))
                continue
            if cmd == "idle_look":
                # 手动触发闲时看一眼（不管游戏在不在线）；拍照是网络 I/O，别卡住推送口
                threading.Thread(target=self._idle_cam_look, args=("manual",),
                                 daemon=True, name="gb-idlecam-manual").start()
                continue
            if cmd == "ai_buddy":
                # 任务栏「AI陪玩」按钮：{"cmd":"ai_buddy","on":true/false}，不带 on = 反转
                on = msg.get("on")
                self._set_ai_buddy(not self._ai_buddy if on is None else bool(on))
                continue
            if cmd in ("recall_mode", "recall"):
                # 回忆模式开关：{"cmd":"recall_mode","on":true/false}，不带 on = 反转；
                # 默认关。只写 config 的 recall_mode 一个键。
                on = msg.get("on")
                self._set_recall_mode(not self._recall_mode if on is None else bool(on))
                continue
            if cmd == "activity":
                # 任务栏「活跃度」弹窗：{"cmd":"activity","level":"high|medium|low"}（旧 auto 按中挡）
                self._set_activity_level(str(msg.get("level", "")))
                continue
            if cmd == "reload_cadence":
                self._reload_cadence_from_cfg()
                continue
            if cmd == "tell":
                # 外部事件交给 AI 组织语言：{"cmd":"tell","text":"事件描述"}
                # 与用户手动输入同一路（→ BuddyBrain/ZCode → 回复字幕+朗读）。
                tell_text = str(msg.get("text") or "")
                if tell_text:
                    self.jobs.put(("manual", tell_text))
                continue
            if cmd == "say":
                # 外部系统播报：{"cmd":"say","text":"中文字幕","ja":"日语朗读","seconds":N}
                # 与 AI 回复同一路径：字幕随朗读开始才上屏、等读完才收起，ja 为空则定时收起。
                sub_id = self._next_sub_id()
                self.speak_q.put({"sub_id": sub_id,
                                  "ja": str(msg.get("ja") or ""),
                                  "zh": str(msg.get("text") or ""),
                                  "seconds": msg.get("seconds")})
                continue
            if cmd == "bili_msg":
                # chat-proxy B站消息监听（私信/回复/艾特）推送：{"cmd":"bili_msg","text":"摘要"}
                # 走 autochat → GLM 用人设口吻提醒（字幕+朗读），不进游戏对话历史。
                bili_text = str(msg.get("text") or "")
                if bili_text:
                    prompt = (
                        "你是用户的陪玩搭档。用户的B站刚收到新消息，内容如下：\n"
                        f"{bili_text}\n"
                        "像熟人一样用口语提醒用户：谁发来的、大概什么事；一两句说完别啰嗦；"
                        "别用书面语、括号注释和 markdown。"
                        "回复只写一段：「日：」开头写日语台词短句（供语音朗读），"
                        "下一行「中：」开头写它的中文字幕翻译。"
                    ) + self.voice_style
                    self.jobs.put(("autochat", {
                        "text": prompt, "img": "", "label": "B站消息",
                        "record_presence": False,
                        "brain_note": f"用户B站收到新消息：{bili_text}",
                    }))
                continue
            if cmd == "email_msg":
                # chat-proxy 163 邮箱 IMAP 监听：{"cmd":"email_msg","text":"发件人+主题+正文"}
                email_text = str(msg.get("text") or "")
                if email_text:
                    prompt = build_email_notice(email_text) + self.voice_style
                    self.jobs.put(("autochat", {
                        "text": prompt, "img": "", "label": "163邮件",
                        "record_presence": False,
                        "prefer_chat_proxy": True,
                        # 邮件只用于本次提醒，不写 brain.history；后续对话不再携带邮件内容。
                    }))
                continue
            if cmd == "chat_input":
                # 离线热键桩（app/hotkey_stub.py）：陪玩没跑时 Ctrl+Alt+G 拉起本进程
                # 后由桩发这个命令 = 等价按下热键，弹出对话窗（窗内即完整历史）
                log("收到 chat_input，弹对话窗")
                self.ui.put(("hotkey", HK_INPUT))
                continue
            if text:
                self.ui.put(("text", text))

    # ---------------- GUI 主循环 ----------------

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui.get_nowait()
                if kind == "text":
                    info = payload if isinstance(payload, dict) else {"text": str(payload)}
                    self._append_chat_history("AI", info.get("text", ""),
                                              source=info.get("source"))
                    sub_id = info.get("sub_id")
                    if sub_id is not None and not info.get("text"):
                        # 只朗读没字幕的段：撤掉上一条字幕，别让它残留到下一段
                        if self._hide_job:
                            self.root.after_cancel(self._hide_job)
                            self._hide_job = None
                        self._cur_sub_id = sub_id
                        self.hide_subtitle()
                    self._speech_sub = sub_id
                    self._speech_active = bool(sub_id)
                    model = str(info.get("model") or "").strip()
                    self._speech_model = model or None
                    if model:
                        self._last_model = model
                    self.show_subtitle(
                        info.get("text", ""),
                        seconds=info.get("seconds"),
                        sub_id=info.get("sub_id"),
                        wait_voice=bool(info.get("wait_voice")),
                    )
                elif kind == "chat_user":
                    if isinstance(payload, dict):
                        self._append_chat_history("我", str(payload.get("text") or ""),
                                                  source=payload.get("source"))
                    else:
                        self._append_chat_history("我", payload)
                elif kind == "notice":
                    self.show_subtitle(payload)
                elif kind == "quit":
                    # GSV 推理子进程（py -3.12 常驻模型）是独立子进程，不杀会变孤儿
                    try:
                        self.speaker._kill_gsv_worker()
                    except Exception:  # noqa: BLE001
                        pass
                    self.root.destroy()
                    return  # 不再排下一轮 after
                elif kind == "music":
                    try:
                        self.music_label.config(text=payload or "")
                    except Exception:  # noqa: BLE001 - 窗口可能已销毁
                        pass
                elif kind == "chat_note":
                    self._append_chat_history("🎵", str(payload))
                elif kind == "sticker":
                    self._show_sticker(payload if isinstance(payload, dict) else {"path": payload})
                elif kind == "clear_history":
                    # 进/退游戏：对话窗 + jsonl + LLM 上下文一起清（新一局新开始）
                    self.chat_history.config(state="normal")
                    self.chat_history.delete("1.0", "end")
                    self.chat_history.config(state="disabled")
                    try:
                        self._chat_history_path.write_text("", encoding="utf-8")
                    except OSError as exc:
                        log(f"对话历史清空失败: {exc}")
                    self.brain.history.clear()
                elif kind == "sub_hide":
                    # 读完让字幕多停一会再收；期间新字幕顶上就把这条 hide 跳过
                    self.root.after(SUB_LINGER_MS,
                                    lambda sid=payload: self._hide_subtitle_if(sid))
                elif kind == "sub_timer":
                    self._arm_subtitle_timer_if(payload)
                elif kind == "hotkey_map":
                    self._apply_hotkey_map(payload)
                elif kind == "hotkey":
                    # Capture after submission only when the text exceeds five characters.
                    self._toggle_input()
        except queue.Empty:
            pass
        self.root.after(80, self._poll_queue)

    def _apply_hotkey_map(self, mapping: dict[int, str]) -> None:
        self.effective_keys = dict(mapping)
        remaps = []
        for hid, name in ((HK_INPUT, "看图"),):
            want = str(self.cfg["hotkeys"][
                "input" if hid == HK_INPUT else "snip"
            ].get("key", "")).upper()
            got = mapping.get(hid, want)
            if got != want:
                remaps.append(f"Ctrl+Alt+{want}（{name}）被占用，已改用 Ctrl+Alt+{got}")
        if remaps:
            log("；".join(remaps))
            self.show_subtitle("；".join(remaps), 12)

    def _hotkey_char(self, hid: int, default: str) -> str:
        return self.effective_keys.get(hid, default)

    def run(self) -> None:
        self.root.mainloop()


def ensure_overlay() -> None:
    """右上角「AI陪玩刷新倒计时」小窗（overlay/GameBuddyOverlay.exe，见 overlay/ 说明）。
    exe 内有单实例互斥，重复拉起自动退出；显隐归它自己管（轮询 8797 的 game_online，
    和游戏一起出现/消失），这里只负责拉起；exe 没编译过（不存在）就静默跳过。"""
    exe = Path(__file__).resolve().parent.parent / "overlay" / "GameBuddyOverlay.exe"
    if not exe.is_file():
        return
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen([str(exe)], cwd=str(exe.parent), creationflags=flags,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def main() -> None:
    if not cfgmod.load().get("enabled", True):
        log("config enabled=false，不启动")
        return
    raw_args = sys.argv[1:]
    boot = "--boot" in raw_args
    opening = " ".join(a for a in raw_args if a != "--boot").strip()
    srv = socket.socket()
    try:
        srv.bind(("127.0.0.1", GB_PORT))
        srv.listen(4)
    except OSError:
        # 已有实例：转发开头语（如有）后退出
        if opening:
            forward_to_running(opening)
        return
    ensure_overlay()
    BuddyApp(opening, srv, boot=boot).run()


if __name__ == "__main__":
    main()
