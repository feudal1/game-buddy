"""离线对话历史查看器：陪玩没跑时 Ctrl+Alt+G 弹出的只读窗口。

只读 app/chat_history.jsonl（对话正本，含 B站消息 AI 提醒行），
不启动陪玩服务、没有输入框。陪玩若在查看期间启动，新行 1.5s 内自动跟上。
8802 单实例：已开着再按热键 → 收到 raise 把窗口拉回前台。
用法：pythonw app/history_viewer.py   （由 app/hotkey_stub.py 拉起）
"""
from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

VIEWER_PORT = 8802
HISTORY = Path(__file__).with_name("chat_history.jsonl")
KEEP_LINES = 1000  # 和 main.py 对话窗同口径：只回放最后 1000 行


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    try:
        with Path(__file__).with_name("history_viewer.log").open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def load_chunk() -> str:
    try:
        lines = HISTORY.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    chunk = []
    for line in lines[-KEEP_LINES:]:
        try:
            item = json.loads(line)
            chunk.append(f"{item['time']}  {item['role']}\n{item['text']}\n\n")
        except (ValueError, KeyError, TypeError):
            continue
    return "".join(chunk)


def main() -> None:
    srv = socket.socket()
    try:
        srv.bind(("127.0.0.1", VIEWER_PORT))
        srv.listen(4)
    except OSError:
        # 已开着 → 叫它回前台，本进程退出
        try:
            with socket.create_connection(("127.0.0.1", VIEWER_PORT), timeout=1) as s:
                s.sendall(b"raise")
        except OSError:
            pass
        return

    import tkinter as tk
    from tkinter.scrolledtext import ScrolledText

    root = tk.Tk()
    root.title("陪玩对话历史")
    root.overrideredirect(True)
    root.attributes("-topmost", True)

    hint = tk.Label(root, text="陪玩未启动 · 只读历史 · Esc 关闭 · 拖动此条移动",
                    fg="#777", font=("Microsoft YaHei", 9), anchor="w")
    hint.pack(fill="x", padx=8, pady=(6, 0))
    text = ScrolledText(root, wrap="word", font=("Microsoft YaHei", 11),
                        height=16, state="disabled", cursor="arrow")
    text.pack(fill="both", expand=True, padx=8, pady=6)

    w, h = 640, 460
    x = (root.winfo_screenwidth() - w) // 2
    y = max(0, (root.winfo_screenheight() - h) // 2)
    root.geometry(f"{w}x{h}+{x}+{y}")

    def close(*_a) -> None:
        root.destroy()

    text.bind("<Escape>", close)
    root.bind("<Escape>", close)

    # 提示条拖动窗口（无边框窗自己搬）
    drag = {"x": 0, "y": 0}

    def drag_start(e) -> None:
        drag["x"], drag["y"] = e.x_root - root.winfo_x(), e.y_root - root.winfo_y()

    def drag_move(e) -> None:
        root.geometry(f"+{e.x_root - drag['x']}+{e.y_root - drag['y']}")

    hint.bind("<ButtonPress-1>", drag_start)
    hint.bind("<B1-Motion>", drag_move)

    def fill() -> None:
        chunk = load_chunk()
        text.config(state="normal")
        text.delete("1.0", "end")
        if chunk:
            text.insert("end", chunk)
            text.see("end")
        text.config(state="disabled")

    fill()
    last_stat = [None]

    def refresh() -> None:
        try:
            st = HISTORY.stat()
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key != last_stat[0]:
            last_stat[0] = key
            fill()
        root.after(1500, refresh)

    root.after(1500, refresh)

    def raise_win() -> None:
        try:
            root.deiconify()
            root.lift()
            root.focus_force()
        except tk.TclError:
            pass

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
                conn.close()
            except OSError:
                return
            try:
                root.after(0, raise_win)
            except tk.TclError:
                return

    threading.Thread(target=serve, daemon=True, name="viewer-raise").start()
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 - pythonw 无控制台，崩了只能落日志
        import traceback

        log("history_viewer 异常退出:\n" + traceback.format_exc())
        raise
