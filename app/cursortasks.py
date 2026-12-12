"""陪玩 AI 派遣 Cursor Agent 后台任务（KiraAI 式 <cursor> 标签，替代 Devin）。"""
from __future__ import annotations

import re
import threading
import time

from cursor_cli import run_agent_task

TAG_RE = re.compile(r"<cursor>(.*?)</cursor>", re.S | re.I)
MAX_CONCURRENT = 1

_active = 0
_active_lock = threading.Lock()
_tasks_lock = threading.Lock()
_tasks: list[dict] = []


def extract_cursor_tasks(reply: str) -> tuple[str, list[str]]:
    tasks = [t.strip() for t in TAG_RE.findall(reply or "") if t.strip()]
    clean = TAG_RE.sub("", reply or "")
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, tasks


def active_count() -> int:
    with _active_lock:
        return _active


def recent_tasks(limit: int = 10) -> list[dict]:
    with _tasks_lock:
        return [dict(t) for t in _tasks[-limit:]]


def build_dispatch_prompt(task: str) -> str:
    return (
        "你是用户的 Cursor 编程代理。游戏陪玩 AI 把下面任务委派给你；"
        "它不能直接改仓库，你是后台执行者。\n\n"
        "任务（应已自包含；缺信息就做小步验证，别反问用户）：\n"
        + task.strip()
        + "\n\n"
        "要求：\n"
        "1. 先读目标仓库 AGENTS.md 并遵守 git/提交规矩。\n"
        "2. 只做任务范围内的事。\n"
        "3. 最后用中文一两段口语总结：做了什么、结果如何、要不要后续——"
        "陪玩 AI 会原样转述给用户，别用 markdown 列表。\n"
    )


def launch_cursor_task(task: str, on_done, cursor_cfg: dict | None = None,
                      log=print) -> tuple[bool, str]:
    global _active
    task = (task or "").strip()
    if not task:
        return False, "任务描述为空"
    with _active_lock:
        if _active >= MAX_CONCURRENT:
            return False, f"已有 {MAX_CONCURRENT} 个 Cursor 任务在跑，等它先做完"
        _active += 1
    rec = {"task": task, "started_at": time.time(), "status": "running", "reply": ""}
    with _tasks_lock:
        _tasks.append(rec)
        del _tasks[:-20]

    def work() -> None:
        global _active
        try:
            reply = run_agent_task(build_dispatch_prompt(task), cursor_cfg or {}, log=log)
            rec["status"] = "done"
            rec["reply"] = reply
            log(f"Cursor 派遣完成: {task[:60]} → {reply[:200]}")
            on_done(task, True, reply)
        except Exception as e:  # noqa: BLE001
            rec["status"] = "failed"
            rec["reply"] = str(e)
            log(f"Cursor 派遣失败: {task[:60]} → {e}")
            on_done(task, False, str(e))
        finally:
            with _active_lock:
                _active -= 1

    threading.Thread(target=work, daemon=True, name="gb-cursor-task").start()
    return True, ""