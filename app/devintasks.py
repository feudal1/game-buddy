"""陪玩 AI 派遣 Devin 后台任务（agents-as-tools 的 KiraAI 式 XML 标签版）。

BuddyBrain 回复里的 <devin>任务描述</devin> 标签 = 陪玩 AI（supervisor，持有用户对话）
把仓库开发/监控类工作委派给 Devin CLI 子代理（devin acp，每次全新干净会话）。
标签不进字幕不朗读；完成后结果以（Devin回报）事件回到陪玩 AI，由它口语转述用户。

设计共识（参考 openai-agents / langgraph supervisor / KiraAI）：
- 委派指令自包含——worker 看不到主对话，任务描述必须写全背景（system prompt 里要求）
- worker 干净上下文——每次全新 devin 会话
- 结果回 supervisor 转述，不直接面对用户
- 并发上限 MAX_CONCURRENT，防陪玩 AI 一口气派一堆烧额度
"""
from __future__ import annotations

import re
import threading
import time

TAG_RE = re.compile(r"<devin>(.*?)</devin>", re.S | re.I)
MAX_CONCURRENT = 2

_active = 0
_active_lock = threading.Lock()
_tasks_lock = threading.Lock()
_tasks: list[dict] = []


def extract_devin_tasks(reply: str) -> tuple[str, list[str]]:
    """拆出 <devin> 标签；返回（给用户看的干净回复, 任务描述列表）。"""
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
        "你是本机 Devin 编程代理。用户的游戏陪玩 AI 在对话中把下面这项任务委派给你，"
        "它本身不能写代码/跑命令，你是它的后台执行者。\n\n"
        "任务描述（陪玩 AI 根据用户原话整理，应该已自包含；实在缺关键信息就往最合理的方向做小步验证，别反问）：\n"
        + task.strip() + "\n\n"
        "要求：\n"
        "1. 动手前先读目标仓库的 AGENTS.md 并严格遵守（尤其各仓库 git 提交/推送规矩）。\n"
        "2. 只做任务范围内的事，别扩展别的工程。\n"
        "3. 游戏/训练/Devin 会话状态可用 gamebuddy MCP 工具查。\n"
        "4. 最后用中文一两段话说清：做了什么、结果如何、还需不需要后续——这段话会由陪玩 AI 原样转述给用户，写口语一点，别用 markdown 列表。\n"
    )


def launch_devin_task(task: str, on_done, swe_cfg: dict | None = None,
                      log=print) -> tuple[bool, str]:
    """后台跑一个 Devin 任务；on_done(task, ok, result_text) 在完成/失败时回调。
    返回 (是否成功派出, 失败原因)。并发已满/参数为空时拒派。"""
    global _active
    task = (task or "").strip()
    if not task:
        return False, "任务描述为空"
    with _active_lock:
        if _active >= MAX_CONCURRENT:
            return False, f"已有 {MAX_CONCURRENT} 个 Devin 任务在跑，等它们先做完"
        _active += 1
    rec = {"task": task, "started_at": time.time(), "status": "running", "reply": ""}
    with _tasks_lock:
        _tasks.append(rec)
        del _tasks[:-20]

    def work() -> None:
        global _active
        try:
            from swe_cli import (
                DEFAULT_CLI, DEFAULT_CWD, DEFAULT_MODEL,
                blocked_remaining, run_swe)

            remain = blocked_remaining()
            if remain > 0:
                raise RuntimeError(f"Devin 调用熔断中（剩 {int(remain)} 秒）")
            cfg = swe_cfg or {}
            reply = run_swe(
                build_dispatch_prompt(task),
                cwd=cfg.get("cwd", DEFAULT_CWD),
                cli=cfg.get("cli", DEFAULT_CLI),
                model=cfg.get("model", DEFAULT_MODEL),
                timeout_sec=int(cfg.get("task_timeout_sec", 1800) or 1800),
                permission_mode=str(cfg.get("permission_mode") or "smart"),
            )
            rec["status"] = "done"
            rec["reply"] = reply
            log(f"Devin 派遣任务完成: {task[:60]} → {reply[:200]}")
            on_done(task, True, reply)
        except Exception as e:  # noqa: BLE001
            rec["status"] = "failed"
            rec["reply"] = str(e)
            log(f"Devin 派遣任务失败: {task[:60]} → {e}")
            on_done(task, False, str(e))
        finally:
            with _active_lock:
                _active -= 1

    threading.Thread(target=work, daemon=True, name="gb-devin-task").start()
    return True, ""
