"""息屏/锁屏监听（Windows，纯 ctypes）：后台线程建 HWND_MESSAGE 隐藏消息窗，
收 WM_POWERBROADCAST（显示器电源 / 合盖）和 WM_WTSSESSION_CHANGE（锁屏/解锁），
汇总成「用户能不能看见屏幕」回调给主程序（screen_pause 配置）。

显示器电源事件订两个 GUID：
- GUID_MONITOR_POWER_ON    显示器超时息屏 / 息屏按钮 / 「关闭显示器」电源键
- GUID_CONSOLE_DISPLAY_STATE 笔记本合盖、现代待机屏灭
Data：0=灭 1=亮 2=变暗（按灭处理，变暗紧跟着就灭，提前停一轮无害）。

ScreenState 是纯逻辑（selftest 可测）：灭屏和锁屏两路信号与汇总，
只有汇总状态翻转才回调——灭屏后再锁屏不重复，亮屏但还锁着不恢复。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import threading

WM_POWERBROADCAST = 0x0218
PBT_POWERSETTINGCHANGE = 0x8013
WM_WTSSESSION_CHANGE = 0x02B1
WTS_LOGON, WTS_LOGOFF, WTS_LOCK, WTS_UNLOCK = 5, 6, 7, 8
NOTIFY_FOR_THIS_SESSION = 0
HWND_MESSAGE = -3
ERROR_CLASS_ALREADY_EXISTS = 1410
_CLASS_NAME = "GameBuddyScreenWatch"


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


class _POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [("PowerSetting", _GUID), ("DataLength", wintypes.DWORD),
                ("Data", wintypes.DWORD)]


WNDPROC = ctypes.WINFUNCTYPE(
    wintypes.LPARAM, wintypes.HWND, wintypes.UINT,
    wintypes.WPARAM, wintypes.LPARAM)


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON), ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HICON)]


def _guid(d1: int, d2: int, d3: int, d4: bytes) -> _GUID:
    g = _GUID()
    g.Data1, g.Data2, g.Data3 = d1, d2, d3
    g.Data4 = (ctypes.c_ubyte * 8)(*d4)
    return g


GUID_MONITOR_POWER_ON = _guid(
    0x02731015, 0x4510, 0x4526, bytes.fromhex("99e6e5a17ebd1aea"))
GUID_CONSOLE_DISPLAY_STATE = _guid(
    0x6FE69556, 0x704A, 0x47A0, bytes.fromhex("8f24c28d936fda47"))


def _guid_eq(a: _GUID, b: _GUID) -> bool:
    return (a.Data1 == b.Data1 and a.Data2 == b.Data2 and a.Data3 == b.Data3
            and bytes(a.Data4) == bytes(b.Data4))


class ScreenState:
    """灭屏（电源事件）+ 锁屏（会话事件）两路 → 汇总「用户可见」。

    回调签名 on_change(awake: bool, why: str)，只在汇总翻转时发。
    """

    def __init__(self, on_change) -> None:
        self._on_change = on_change
        self.monitor_on = True
        self.unlocked = True
        self.awake = True

    def feed_display(self, data: int) -> bool:
        """电源事件 Data：0=灭 1=亮 2=变暗（当灭）；其他值不管。"""
        if data not in (0, 1, 2):
            return self.awake
        return self._set(monitor_on=(data == 1),
                         why="屏幕亮" if data == 1 else "屏幕灭")

    def feed_session(self, wparam: int) -> bool:
        """WM_WTSSESSION_CHANGE wParam：锁屏/登出 = 灭，解锁/登入 = 亮。"""
        if wparam in (WTS_LOCK, WTS_LOGOFF):
            return self._set(unlocked=False, why="锁屏")
        if wparam in (WTS_UNLOCK, WTS_LOGON):
            return self._set(unlocked=True, why="解锁")
        return self.awake

    def _set(self, monitor_on: bool | None = None,
             unlocked: bool | None = None, why: str = "") -> bool:
        if monitor_on is not None:
            self.monitor_on = monitor_on
        if unlocked is not None:
            self.unlocked = unlocked
        awake = self.monitor_on and self.unlocked
        if awake != self.awake:
            self.awake = awake
            self._on_change(awake, why)
        return self.awake


def _run(on_change, log) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    wtsapi = ctypes.WinDLL("wtsapi32", use_last_error=True)
    # 消息里的 LPARAM 是 64 位指针值，不声明会被 ctypes 当 32-bit int 转溢出
    user32.DefWindowProcW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = wintypes.LPARAM
    state = ScreenState(on_change)

    def _wnd(hwnd, msg, wparam, lparam):
        if msg == WM_POWERBROADCAST and int(wparam) == PBT_POWERSETTINGCHANGE:
            st = ctypes.cast(
                lparam, ctypes.POINTER(_POWERBROADCAST_SETTING)).contents
            if (_guid_eq(st.PowerSetting, GUID_MONITOR_POWER_ON)
                    or _guid_eq(st.PowerSetting, GUID_CONSOLE_DISPLAY_STATE)):
                state.feed_display(int(st.Data))
            return 0
        if msg == WM_WTSSESSION_CHANGE:
            state.feed_session(int(wparam))
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = WNDPROC(_wnd)  # 必须保持引用，否则 GC 后回调崩
    wc = _WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
    wc.lpfnWndProc = proc
    wc.hInstance = ctypes.windll.kernel32.GetModuleHandleW(None)
    wc.lpszClassName = _CLASS_NAME
    if not user32.RegisterClassExW(ctypes.byref(wc)) \
            and ctypes.get_last_error() != ERROR_CLASS_ALREADY_EXISTS:
        log(f"息屏监控注册窗口类失败: err={ctypes.get_last_error()}")
        return
    hwnd = user32.CreateWindowExW(
        0, _CLASS_NAME, _CLASS_NAME, 0, 0, 0, 0, 0,
        wintypes.HWND(HWND_MESSAGE), None,
        wintypes.HINSTANCE(wc.hInstance), None)
    if not hwnd:
        log(f"息屏监控建消息窗失败: err={ctypes.get_last_error()}")
        return
    for g in (GUID_MONITOR_POWER_ON, GUID_CONSOLE_DISPLAY_STATE):
        if not user32.RegisterPowerSettingNotification(hwnd, ctypes.byref(g), 0):
            log(f"息屏监控订电源事件失败: err={ctypes.get_last_error()}")
    if not wtsapi.WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION):
        log(f"息屏监控订锁屏事件失败: err={ctypes.get_last_error()}")
    log("息屏监控已启动：灭屏/锁屏暂停陪玩，亮屏/解锁恢复")
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), hwnd, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


def start(on_change, log=print) -> threading.Thread:
    """拉起监听线程。on_change(awake: bool, why: str) 在汇总翻转时回调
    （在监听线程里跑，别干重活）。窗口建不起来只记日志，不影响主程序。"""
    t = threading.Thread(target=_run, args=(on_change, log),
                         daemon=True, name="gb-screenwatch")
    t.start()
    return t
