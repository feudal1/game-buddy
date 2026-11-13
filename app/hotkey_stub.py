"""Ctrl+Alt+G 离线热键桩：陪玩没跑时也接得住热键。

- 陪玩（8796）不在线：桩注册 Ctrl+Alt+G；按下 → start-on-boot.ps1 拉起陪玩
  （顺带 gsv-lite TTS）→ 等 8796 通了发 {"cmd":"chat_input"} 弹对话窗。
  窗内即完整对话历史；chat-proxy 攒的 B站 pending 随后照常补播进历史。
- 陪玩在线：桩不抢键，已注册就让位——陪玩本体 hotkey_loop 每 5 秒重试
  抢回配置键。过渡期桩还占着键时按下，转发 chat_input 到 8796，等价按热键。

由 chat-proxy 拉起（ts-assistant server/gameBuddy.mjs
startGameBuddyHotkeyStub，每分钟巡检自愈）；单实例靠命名互斥，
互斥冲突退出码 0（chat-proxy 据此不重拉）。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
REPO_DIR = APP_DIR.parent
GB_PORT = 8796
HOTKEY_ID = 1
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
ERROR_ALREADY_EXISTS = 183
MOD_ALT, MOD_CONTROL, MOD_SHIFT = 0x1, 0x2, 0x4
ALIVE_POLL_SEC = 2.0
START_WAIT_SEC = 120.0


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    try:
        with APP_DIR.joinpath("hotkey_stub.log").open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def single_instance() -> bool:
    """命名互斥：已有桩在跑就退出（chat-proxy 巡检/重启重拉时的正常路径）。"""
    ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\GameBuddyHotkeyStub")
    return ctypes.windll.kernel32.GetLastError() != ERROR_ALREADY_EXISTS


def load_hotkey() -> tuple[int, int]:
    """config.json hotkeys.input → (mods, vk)；读不到默认 Ctrl+Alt+G。"""
    try:
        import config as cfgmod

        hk = (cfgmod.load().get("hotkeys") or {}).get("input") or {}
    except Exception:  # noqa: BLE001
        hk = {}
    mods = (
        (MOD_CONTROL if hk.get("ctrl", True) else 0)
        | (MOD_ALT if hk.get("alt", True) else 0)
        | (MOD_SHIFT if hk.get("shift", False) else 0)
    )
    key = str(hk.get("key", "G")).upper()[:1] or "G"
    return mods, ord(key)


def alive() -> bool:
    """8796 能不能连上 = 陪玩在不在跑（空连接对端解析为空文本，无副作用）。"""
    try:
        with socket.create_connection(("127.0.0.1", GB_PORT), timeout=0.8):
            return True
    except OSError:
        return False


def send_chat_input() -> None:
    with socket.create_connection(("127.0.0.1", GB_PORT), timeout=2) as s:
        s.sendall(json.dumps({"cmd": "chat_input"}).encode("utf-8"))


def start_buddy() -> None:
    """和开机任务/任务栏启动键同一入口（顺带起 gsv-lite TTS）。"""
    script = REPO_DIR / "start-on-boot.ps1"
    subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(script)],
        cwd=str(REPO_DIR),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def main() -> int:
    if not single_instance():
        return 0
    user32 = ctypes.windll.user32
    mods, vk = load_hotkey()
    registered = False
    last_poll = 0.0
    last_fire = 0.0
    pressed = False
    msg = ctypes.wintypes.MSG()
    log(f"热键桩启动：Ctrl+Alt+{chr(vk)}")

    def press() -> None:
        nonlocal registered, last_fire
        now = time.monotonic()
        if now - last_fire < 0.25:
            return
        last_fire = now
        if registered:
            user32.UnregisterHotKey(None, HOTKEY_ID)
            registered = False
        if alive():
            # 过渡期（陪玩刚上线还没抢到键）：转发命令，等价按下热键弹对话窗
            try:
                send_chat_input()
            except OSError as e:
                log(f"转发 chat_input 失败: {e}")
            return
        log("热键按下，陪玩不在线 -> 拉起")
        try:
            start_buddy()
        except OSError as e:
            log(f"拉起陪玩失败: {e}")
            return
        deadline = time.monotonic() + START_WAIT_SEC
        while time.monotonic() < deadline and not alive():
            time.sleep(1.0)
        try:
            # 8796 在 BuddyApp.__init__ 前就 bind，命令进 backlog 等 accept，
            # Tk 起来后照样弹窗
            send_chat_input()
            log("已发 chat_input，对话窗弹出")
        except OSError as e:
            log(f"chat_input 发送失败: {e}")

    try:
        while True:
            now = time.monotonic()
            if now - last_poll >= ALIVE_POLL_SEC:
                last_poll = now
                up = alive()
                if registered and up:
                    # 陪玩上线了 → 让位，它的 hotkey_loop 每 5 秒重试抢回配置键
                    user32.UnregisterHotKey(None, HOTKEY_ID)
                    registered = False
                    log("陪玩已上线，热键让位")
                elif not registered and not up:
                    if user32.RegisterHotKey(None, HOTKEY_ID, mods, vk):
                        registered = True
                        log("陪玩不在线，热键桩接管")
            if registered:
                # 和 main.py hotkey_loop 同款上升沿检测（游戏可能吞 WM_HOTKEY）
                down = bool(user32.GetAsyncKeyState(vk) & 0x8000)
                for mask, modifier in ((MOD_CONTROL, 0x11), (MOD_ALT, 0x12),
                                       (MOD_SHIFT, 0x10)):
                    down = down and (bool(user32.GetAsyncKeyState(modifier) & 0x8000)
                                     == bool(mods & mask))
                if down and not pressed:
                    press()
                pressed = down
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                if msg.message == WM_QUIT:
                    return 0
                if msg.message == WM_HOTKEY and int(msg.wParam) == HOTKEY_ID \
                        and not pressed:
                    press()
            time.sleep(0.02)
    finally:
        if registered:
            user32.UnregisterHotKey(None, HOTKEY_ID)


if __name__ == "__main__":
    sys.exit(main())
