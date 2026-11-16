"""框选截图：全屏半透明遮罩拖一个矩形，返回 JPEG base64。

必须在 GUI 主线程调用（操作 tkinter 窗口）。依赖 Pillow（ImageGrab）。
"""
from __future__ import annotations

from tkinter import Canvas, Toplevel


def snip_screen(root) -> tuple[str, int, int] | None:
    """弹出框选遮罩；返回 (jpeg_base64, w, h)，Esc / 单击 返回 None。"""
    result: dict = {}

    ov = Toplevel(root)
    ov.overrideredirect(True)
    ov.attributes("-topmost", True)
    ov.attributes("-alpha", 0.30)
    sw, sh = ov.winfo_screenwidth(), ov.winfo_screenheight()
    ov.geometry(f"{sw}x{sh}+0+0")
    ov.configure(bg="black", cursor="crosshair")

    canvas = Canvas(ov, bg="black", highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    tip = canvas.create_text(
        sw // 2, 40,
        text="拖动框选要发给 AI 的画面区域 · Esc 取消",
        fill="#FFD54A", font=("Microsoft YaHei", 14, "bold"),
    )
    rect = canvas.create_rectangle(0, 0, 0, 0, outline="#FFD54A", width=2, dash=(6, 4))
    start = {"xy": None}

    def on_press(e):
        start["xy"] = (e.x_root, e.y_root)
        canvas.itemconfigure(tip, text="")

    def on_drag(e):
        if start["xy"]:
            x0, y0 = start["xy"]
            canvas.coords(rect, x0, y0, e.x_root, e.y_root)

    def on_release(e):
        if not start["xy"]:
            return
        x0, y0 = start["xy"]
        x1, y1 = e.x_root, e.y_root
        start["xy"] = None
        ov.destroy()
        if abs(x1 - x0) < 8 or abs(y1 - y0) < 8:
            result["b64"] = None
            return
        result["b64"], result["w"], result["h"] = _grab(x0, y0, x1, y1)

    def on_esc(_e=None):
        result["b64"] = None
        ov.destroy()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    ov.bind("<Escape>", on_esc)
    ov.focus_force()

    ov.wait_window(ov)
    b64 = result.get("b64")
    return (b64, result.get("w", 0), result.get("h", 0)) if b64 else None


# 受支持的游戏进程名（找主窗口用，与 ts-assistant gameBuddy.mjs 名单保持一致；
# fivem* 按前缀匹配）。加新游戏时同步两边。
_GAME_EXE_NAMES = (
    "left4dead2.exe", "monsterhunterworld.exe", "re4.exe",
    "gta5.exe", "gta5_enhanced.exe", "gta5_enhanced_be.exe",
    "sifu-win64-shipping.exe",
)


def _pid_exe_name(pid: int) -> str:
    """进程可执行文件名（小写）。句柄打不开返回 ""。"""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(260)
        size = wintypes.DWORD(260)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1].lower()
    finally:
        kernel32.CloseHandle(h)
    return ""


def _window_title(hwnd: int) -> str:
    import ctypes

    user32 = ctypes.windll.user32
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _enum_top_windows() -> list[dict]:
    """顶层可见且未最小化的窗口：{hwnd, exe, title, rect}。排除本进程
    自己的窗（字幕窗/对话窗别列进「闲时看」选择器也别截进去）。"""
    import ctypes
    import os
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    own_pid = os.getpid()
    wins: list[dict] = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lp):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == own_pid:
            return True
        r = wintypes.RECT()
        rect = (r.left, r.top, r.right, r.bottom) if user32.GetWindowRect(
            hwnd, ctypes.byref(r)) else None
        wins.append({"hwnd": int(hwnd), "exe": _pid_exe_name(pid.value),
                     "title": _window_title(hwnd), "rect": rect})
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return wins


def game_window() -> dict | None:
    """屏上在跑的受支持游戏窗口：{hwnd, exe, title, rect}，没有返回 None。

    只要求进程窗口在屏上（可见、未最小化），不要求战况数据已连上——
    「进游戏自动切游戏窗口给AI看」按这个信号走，比 _game_online() 宽。
    """
    for w in _enum_top_windows():
        exe = w["exe"]
        if exe and (exe in _GAME_EXE_NAMES or exe.startswith("fivem")) and w["rect"]:
            return w
    return None


def _game_window_rect() -> tuple[int, int, int, int] | None:
    """找受支持游戏主窗口的屏幕矩形 (left, top, right, bottom)。

    枚举顶层可见窗口 → 进程名匹配游戏 exe → GetWindowRect。
    找不到/最小化（IsIconic，rect 会是 -32000）返回 None。
    """
    w = game_window()
    return w["rect"] if w else None


def list_app_windows() -> list[dict]:
    """对话窗「闲时让AI看哪个应用」选择器的窗口清单：有标题的顶层应用窗，
    [{hwnd, exe, title}]，按 exe+title 排序。"""
    wins = [w for w in _enum_top_windows() if w["title"].strip() and w["rect"]]
    wins.sort(key=lambda w: (w["exe"], w["title"]))
    return [{"hwnd": w["hwnd"], "exe": w["exe"], "title": w["title"].strip()}
            for w in wins]


def resolve_watch_window(watch: dict) -> tuple[int | None, str]:
    """对话窗选的「闲时看」目标 → (hwnd, 当前标题)。

    保存的 hwnd 还在就先认它（用户选的那个窗）；失效/没存就按 exe 重找，
    同名进程多个窗取面积最大的（一般是主窗口）。找不到返回 (None, "")。
    """
    import ctypes

    user32 = ctypes.windll.user32
    hwnd = int(watch.get("hwnd") or 0)
    if hwnd and user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd) \
            and not user32.IsIconic(hwnd):
        return hwnd, _window_title(hwnd)
    exe = str(watch.get("exe") or "").lower()
    if not exe:
        return None, ""
    best: tuple[int, dict] | None = None
    for w in _enum_top_windows():
        if w["exe"] == exe and w["rect"]:
            r = w["rect"]
            area = (r[2] - r[0]) * (r[3] - r[1])
            if best is None or area > best[0]:
                best = (area, w)
    return (best[1]["hwnd"], best[1]["title"]) if best else (None, "")


def grab_window_b64(hwnd: int) -> str:
    """只截某个应用窗口的可见边框（JPEG base64，任意线程可调）。

    窗口没了/最小化抛 ValueError，调用方回落全屏。
    """
    import ctypes
    from ctypes import wintypes

    from PIL import ImageGrab

    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd) \
            or user32.IsIconic(hwnd):
        raise ValueError("窗口不存在或已最小化")
    r = wintypes.RECT()
    # DWMWA_EXTENDED_FRAME_BOUNDS=9：真实可见边框（GetWindowRect 多算 ~8px 阴影边）
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), wintypes.DWORD(9), ctypes.byref(r),
            wintypes.DWORD(ctypes.sizeof(r))) != 0:
        if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            raise ValueError("拿不到窗口矩形")
    return _grab_resized_b64(ImageGrab.grab(
        bbox=(r.left, r.top, r.right, r.bottom), all_screens=True))


def grab_screen_b64() -> str:
    """全屏抓一张 JPEG base64（自动巡视用；不弹窗，可在任意线程调用）。"""
    from PIL import ImageGrab

    return _grab_resized_b64(ImageGrab.grab(all_screens=True))


def grab_game_window_only_b64() -> tuple[str, str]:
    """屏上有受支持游戏窗口 → (JPEG base64, 窗口标题)；没有 → ("", "")。

    与 grab_game_screen_b64 的区别是找不到游戏窗口不回落整屏，
    让调用方自己决定下一步（闲时看：游戏窗 > 所选应用窗 > 整屏）。
    """
    w = game_window()
    if not w or not w["rect"]:
        return "", ""
    from PIL import ImageGrab

    return (_grab_resized_b64(ImageGrab.grab(bbox=w["rect"], all_screens=True)),
            w["title"])


def grab_game_screen_b64() -> str:
    """只截游戏窗口所在区域：多屏时不把另一个显示器也塞给 AI。

    找到游戏主窗口就按窗口矩形抓（窗口化只给窗口内容，全屏=游戏那块屏）；
    找不到（没在跑/最小化）回落整虚拟屏，保旧行为。
    """
    from PIL import ImageGrab

    rect = _game_window_rect()
    if rect:
        return _grab_resized_b64(ImageGrab.grab(bbox=rect, all_screens=True))
    return _grab_resized_b64(ImageGrab.grab(all_screens=True))


def _grab_resized_b64(img) -> str:
    from PIL import Image

    if img.width > 1280:
        ratio = 1280 / img.width
        img = img.resize((1280, int(img.height * ratio)), Image.Resampling.LANCZOS)
    b64, _, _ = _img_to_jpeg_b64(img)
    return b64


def _img_to_jpeg_b64(img) -> tuple[str, int, int]:
    import base64
    import io

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=85, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return b64, img.width, img.height


def _grab(x0: int, y0: int, x1: int, y1: int):
    from PIL import Image, ImageGrab

    bbox = (min(x0, x1), min(y0, y1), max(x0, x1) + 1, max(y0, y1) + 1)
    img = ImageGrab.grab(bbox=bbox, all_screens=True)
    if img.width > 1280:
        ratio = 1280 / img.width
        img = img.resize((1280, int(img.height * ratio)), Image.Resampling.LANCZOS)
    return _img_to_jpeg_b64(img)
