"""陪玩 AI 派遣 OpenCode 后台任务（agents-as-tools 的 <opencode> 标签版）。

OpenCode 的宿主是兄弟仓库 opencode-dashboard（8819，`@opencode/sdk` 在进程内跑
OpenCode）。本模块负责：
  1. 确保 8819 在线（没起就 `node server.mjs` 拉起，和 ts-assistant 同一入口）
  2. 新建会话 → 把任务提示发进去（每次全新会话，干净上下文）
  3. 轮询到本轮结束，取最后一条助手正文
  4. 交给陪玩 AI 用 persona 口语向用户转述

标签不进字幕不朗读，和 <devin>/<cursor> 同一套规矩：
任务描述自包含（OpenCode 看不到对话）、结果回 supervisor 转述、并发上限防烧额度。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

TAG_RE = re.compile(r"<opencode>(.*?)</opencode>", re.S | re.I)
MAX_CONCURRENT = 2

DEFAULT_URL = "http://127.0.0.1:8819"
DEFAULT_DASHBOARD_DIR = "E:/code/opencode-dashboard"
DEFAULT_CWD = "E:/code"

# 本机系统代理别掺和 127.0.0.1 的请求
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_active = 0
_active_lock = threading.Lock()
_tasks_lock = threading.Lock()
_tasks: list[dict] = []
_ensure_lock = threading.Lock()


def extract_opencode_tasks(reply: str) -> tuple[str, list[str]]:
    """拆出 <opencode> 标签；返回（给用户看的干净回复, 任务描述列表）。"""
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
        "你是本机 OpenCode 代理。用户的游戏陪玩 AI 在对话里把下面这件事委派给你，"
        "它自己动不了手，你是它的后台执行者。什么活都归你：改/查代码仓库、跑命令、"
        "联网搜资料（arXiv、网页、文档）、读文件、装机、算数据、盯进度，都在范围内；"
        "需要哪个 skill 自己挑，别问它有没有。\n\n"
        "任务描述（陪玩 AI 转过来的用户原话，可能没说清在哪个仓库/哪个文件——"
        "**那些你自己去 `E:\\code` 里找**）：\n"
        + task.strip() + "\n\n"
        "要求：\n"
        "1. 先读 `E:\\code\\AGENTS.md` 的仓库总表，判断该进哪个子仓库，再读那个仓库的 AGENTS.md "
        "并严格遵守（尤其各仓库 git 提交/推送规矩）。找不到就按关键词全局搜，别反问。\n"
        "2. 只做任务范围内的事，别扩展别的工程。\n"
        "3. 游戏/训练/Devin 会话状态可用 gamebuddy MCP 工具查。\n"
        "4. 做完把结果写成中文一两段口语（会由陪玩 AI 原样转述给用户，所以要有结论、"
        "说清做了什么、还需不需要后续；别用 markdown 列表，别只回「已处理」）。\n"
    )


def _http_json(method: str, url: str, body: dict | None = None,
               timeout: float = 30.0) -> dict:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:  # noqa: PERF203
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:400]
        except OSError:
            pass
        raise RuntimeError(
            f"OpenCode {method} {url} → HTTP {e.code}: {detail or e.reason}") from e
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"OpenCode 不可达（{url}）: {getattr(e, 'reason', e)}") from e
    raw = raw.strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise RuntimeError(f"OpenCode 回了非 JSON（{url}）: {raw[:200]}") from e
    return data if isinstance(data, dict) else {"data": data}


def dashboard_ready(url: str = DEFAULT_URL, timeout: float = 2.0) -> bool:
    try:
        health = _http_json("GET", f"{url.rstrip('/')}/api/health", timeout=timeout)
    except RuntimeError:
        return False
    return bool(health.get("ok"))


def _node_exe() -> str:
    import shutil

    return shutil.which("node") or shutil.which("node.exe") or "node"


def ensure_dashboard(url: str = DEFAULT_URL, dashboard_dir: str = DEFAULT_DASHBOARD_DIR,
                     wait_sec: float = 60.0, log=print) -> None:
    """8819 没在跑就拉起 opencode-dashboard（与 ts-assistant 的 ensure 同一入口）。"""
    if dashboard_ready(url):
        return
    with _ensure_lock:
        if dashboard_ready(url):
            return
        entry = Path(dashboard_dir) / "server.mjs"
        if not entry.exists():
            raise RuntimeError(f"找不到 OpenCode 会话总览：{entry}")
        log(f"OpenCode 会话总览没起，拉起 {entry}")
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        subprocess.Popen(
            [_node_exe(), str(entry)], cwd=str(entry.parent),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, close_fds=True,
        )
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if dashboard_ready(url):
                log("OpenCode 会话总览已就绪")
                return
            time.sleep(0.4)
    raise RuntimeError(f"OpenCode 会话总览 {url} 启动超时")


def _assistant_text(message: dict) -> str:
    parts = []
    for part in message.get("parts") or []:
        if isinstance(part, dict) and part.get("type") == "text":
            text = str(part.get("text") or "").strip()
            if text:
                parts.append(text)
    return "\n".join(parts).strip()


def run_opencode_task(
    prompt: str,
    cwd: str = DEFAULT_CWD,
    url: str = DEFAULT_URL,
    dashboard_dir: str = DEFAULT_DASHBOARD_DIR,
    model: str = "",
    timeout_sec: int = 1800,
    poll_sec: float = 3.0,
    log=print,
) -> str:
    """跑一次全新 OpenCode 会话，返回最后的正文回复。"""
    prompt = (prompt or "").strip()
    if not prompt:
        raise RuntimeError("任务为空")
    ensure_dashboard(url, dashboard_dir, log=log)
    base = url.rstrip("/")

    first_line = prompt.splitlines()[0].strip()
    title = "陪玩派遣：" + (first_line[:40] or "任务")
    body: dict = {
        "directory": cwd or DEFAULT_CWD,
        "title": title,
        "text": prompt,
    }
    if model:
        body["model"] = model
    created = _http_json("POST", f"{base}/api/sessions", body, timeout=60)
    session_id = str(((created.get("session") or {}) if isinstance(created, dict) else {}).get("id") or "")
    if not session_id:
        raise RuntimeError(f"OpenCode 没给会话 id：{str(created)[:200]}")
    log(f"OpenCode 会话 {session_id} 已建（{len(prompt)} 字）")

    deadline = time.time() + max(60, int(timeout_sec))
    detail: dict = {}
    while True:
        try:
            detail = _http_json(
                "GET", f"{base}/api/sessions/{session_id}", timeout=30)
        except RuntimeError as e:
            if time.time() >= deadline:
                raise RuntimeError(f"OpenCode 会话查询失败：{e}") from e
            time.sleep(poll_sec)
            continue
        messages = [m for m in (detail.get("messages") or []) if isinstance(m, dict)]
        outcome = str(detail.get("outcome") or "")
        idle_seen = any(m.get("kind") == "idle" for m in messages)
        working = str(detail.get("status") or "") == "working"
        # 建会话后忙碌状态可能还没落地，只看「结束证据」：outcome 或 idle 消息
        if not working and (outcome or idle_seen):
            break
        if time.time() >= deadline:
            try:
                _http_json("POST", f"{base}/api/sessions/{session_id}/cancel", {},
                           timeout=10)
            except RuntimeError:
                pass
            raise RuntimeError(
                f"OpenCode 任务超过 {timeout_sec} 秒还没做完（会话 {session_id}）")
        time.sleep(poll_sec)

    assistants = [m for m in messages if m.get("role") == "assistant"]
    last = assistants[-1] if assistants else {}
    text = _assistant_text(last)
    err = (last.get("error") or {}) if isinstance(last.get("error"), dict) else {}
    if outcome == "interrupted":
        raise RuntimeError(f"OpenCode 任务被中断（会话 {session_id}）")
    if outcome == "failed" or err:
        reason = str(err.get("message") or text or "").strip()[:300]
        raise RuntimeError(f"OpenCode 任务失败：{reason or '未知原因'}（会话 {session_id}）")
    if not text:
        raise RuntimeError(f"OpenCode 做完了但没有文字总结（会话 {session_id}）")
    log(f"OpenCode 回复 {len(text)} 字（会话 {session_id}）")
    return text


def launch_opencode_task(task: str, on_done, cfg: dict | None = None,
                         log=print) -> tuple[bool, str]:
    """后台跑一个 OpenCode 任务；on_done(task, ok, result_text) 完成/失败回调。
    返回 (是否成功派出, 失败原因)。并发已满/参数为空时拒派。"""
    global _active
    task = (task or "").strip()
    if not task:
        return False, "任务描述为空"
    with _active_lock:
        if _active >= MAX_CONCURRENT:
            return False, f"已有 {MAX_CONCURRENT} 个 OpenCode 任务在跑，等它们先做完"
        _active += 1
    rec = {"task": task, "started_at": time.time(), "status": "running",
           "reply": "", "worker": "opencode"}
    with _tasks_lock:
        _tasks.append(rec)
        del _tasks[:-20]

    def work() -> None:
        global _active
        try:
            cfg2 = cfg or {}
            reply = run_opencode_task(
                build_dispatch_prompt(task),
                cwd=str(cfg2.get("cwd") or DEFAULT_CWD),
                url=str(cfg2.get("url") or DEFAULT_URL),
                dashboard_dir=str(cfg2.get("dashboard_dir") or DEFAULT_DASHBOARD_DIR),
                model=str(cfg2.get("model") or ""),
                timeout_sec=int(cfg2.get("task_timeout_sec", 1800) or 1800),
                poll_sec=float(cfg2.get("poll_sec", 3) or 3),
                log=log,
            )
            rec["status"] = "done"
            rec["reply"] = reply
            log(f"OpenCode 派遣任务完成: {task[:60]} → {reply[:200]}")
            on_done(task, True, reply)
        except Exception as e:  # noqa: BLE001
            rec["status"] = "failed"
            rec["reply"] = str(e)
            log(f"OpenCode 派遣任务失败: {task[:60]} → {e}")
            on_done(task, False, str(e))
        finally:
            with _active_lock:
                _active -= 1

    threading.Thread(target=work, daemon=True, name="gb-opencode-task").start()
    return True, ""
