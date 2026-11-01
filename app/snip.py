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


def grab_screen_b64() -> str:
    """全屏抓一张 JPEG base64（自动巡视用；不弹窗，可在任意线程调用）。"""
    from PIL import Image, ImageGrab

    img = ImageGrab.grab(all_screens=True)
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
