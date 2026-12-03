"""Devin CLI 无头调用：热键输入直接送进一个全新的 Devin(SWE) 会话。

用法（app/main.py 唤起时）：
  devin.exe acp  （NDJSON stdio：initialize → authenticate → session/new → prompt）

- 每次调用 = 新会话（同 zcode_cli 的约定，不复用 session）
- 工作目录 = cwd（默认 E:/code 主仓库），Devin 会按那里的 AGENTS.md/.mcp.json 干活
- 不走 chat-proxy / GLM API，用 `%APPDATA%/devin/credentials.toml` 的 windsurf_api_key
  走 ACP authenticate（同 ts-assistant 出片窗口）；不要求 `devin auth login` 的交互登录态
- 不支持附图（CLI 无 attach 参数），图片走 main 的 _look_call 视觉链
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

DEFAULT_CLI = "D:/Devin/resources/app/extensions/windsurf/devin/bin/devin.exe"
DEFAULT_CWD = "E:/code"
DEFAULT_MODEL = "swe"
# Windsurf/Devin 本机凭据；ACP authenticate 直接吃 windsurf_api_key，绕开 -p 的交互登录要求。
CREDENTIALS = Path(os.environ.get("APPDATA", "")) / "devin" / "credentials.toml"

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# 熔断：未登录/额度/限流类错误记住一段时间，期间调用方直接走回退链，
# 不再每次白等十几秒起进程去失败。带日期的重置时间按日期挡，否则挡 30 分钟。
_blocked_until = 0.0
_BLOCK_HINTS = ("Not logged in", "log in", "auth login", "quota", "limit",
                "上限", "限额", "credit", "insufficient", "unauthorized")
_RESET_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")


def blocked_remaining() -> float:
    """熔断剩余秒数；0 = 可以正常发起 Devin 调用。"""
    return max(0.0, _blocked_until - time.time())


def _mark_blocked(err_text: str) -> None:
    global _blocked_until
    if not any(h in err_text for h in _BLOCK_HINTS):
        return
    until = time.time() + 1800
    m = _RESET_RE.search(err_text)
    if m:
        try:
            reset_at = time.mktime(
                time.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S"))
            until = max(time.time() + 60,
                        min(reset_at, time.time() + 7 * 86400))
        except ValueError:
            pass
    if until > _blocked_until:
        _blocked_until = until
        _log(f"SWE 熔断至 "
             f"{time.strftime('%m-%d %H:%M:%S', time.localtime(_blocked_until))}")


def _log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] [swe] {msg}\n"
    try:
        with (Path(__file__).with_name("game_buddy.log")).open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def parse_output(stdout: str) -> str:
    """无头输出提取最终回复：去 ANSI 后取最后一个非空段落。"""
    text = _ANSI.sub("", stdout or "").strip()
    if not text:
        return ""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    return blocks[-1] if blocks else ""


def _read_windsurf_api_key() -> str:
    key = os.environ.get("WINDSURF_API_KEY", "").strip()
    if key:
        return key
    try:
        text = CREDENTIALS.read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r'^\s*windsurf_api_key\s*=\s*"([^"]+)"', text, re.M)
    return m.group(1) if m else ""


def _acp_send(proc: subprocess.Popen, obj: dict) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proc.stdin.flush()


def _run_swe_acp(prompt: str, cwd: str, cli: str, timeout_sec: int,
                 permission_mode: str | None = None) -> str:
    """`devin acp` NDJSON 会话；用 credentials.toml 的 key authenticate，绕过 -p 的交互登录要求。"""
    api_key = _read_windsurf_api_key()
    if not api_key:
        raise RuntimeError("Devin 未登录（找不到 credentials.toml 的 windsurf_api_key）")
    env = dict(os.environ)
    env["WINDSURF_API_KEY"] = api_key
    try:
        proc = subprocess.Popen(
            [cli, "acp"], cwd=cwd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            env=env, creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except OSError as e:
        raise RuntimeError(f"Devin ACP 启动失败: {e}") from e

    lines: queue.Queue[str | None] = queue.Queue()
    stderr_lines: list[str] = []

    def read_stdout() -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    def read_stderr() -> None:
        try:
            assert proc.stderr is not None
            for line in proc.stderr:
                stderr_lines.append(line.rstrip())
        except Exception:
            pass

    threading.Thread(target=read_stdout, daemon=True, name="swe-acp-out").start()
    threading.Thread(target=read_stderr, daemon=True, name="swe-acp-err").start()

    next_id = 0
    stage = "init"
    session_id = ""
    chunks: list[str] = []
    tool_notes: list[str] = []

    def send(method: str, params: dict) -> None:
        nonlocal next_id
        next_id += 1
        _acp_send(proc, {"jsonrpc": "2.0", "id": next_id, "method": method, "params": params})

    def close() -> None:
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass

    try:
        send("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "game-buddy", "version": "1.0.0"},
        })
        deadline = time.time() + max(10, timeout_sec)
        while True:
            remain = deadline - time.time()
            if remain <= 0:
                raise TimeoutError(f"Devin ACP 超时（{timeout_sec}s）")
            try:
                line = lines.get(timeout=min(1.0, remain))
            except queue.Empty:
                if proc.poll() is not None:
                    tail = "；".join(x for x in stderr_lines[-3:] if x.strip())
                    raise RuntimeError("Devin ACP 提前退出" + (f": {tail[:160]}" if tail else ""))
                continue
            if line is None:
                tail = "；".join(x for x in stderr_lines[-3:] if x.strip())
                raise RuntimeError("Devin ACP 输出关闭" + (f": {tail[:160]}" if tail else ""))
            try:
                msg = json.loads(line)
            except ValueError:
                continue

            if msg.get("method") and msg.get("id") is not None:
                if msg.get("method") == "session/request_permission":
                    params = msg.get("params") or {}
                    opts = params.get("options") or []
                    opt = next((o for o in opts if "always" in str(o.get("kind") or "").lower()), None)
                    if opt is None:
                        opt = next((o for o in opts if "allow" in (str(o.get("kind") or "") + str(o.get("optionId") or "")).lower()), None)
                    if opt is None and opts:
                        opt = opts[0]
                    _acp_send(proc, {"jsonrpc": "2.0", "id": msg.get("id"), "result": {
                        "outcome": {"outcome": "selected", "optionId": (opt or {}).get("optionId")}}})
                else:
                    _acp_send(proc, {"jsonrpc": "2.0", "id": msg.get("id"),
                                      "error": {"code": -32601, "message": "not implemented"}})
                continue

            if msg.get("method") == "session/update":
                upd = (msg.get("params") or {}).get("update") or {}
                kind = upd.get("sessionUpdate")
                if kind == "agent_message_chunk":
                    chunks.append(str((upd.get("content") or {}).get("text") or ""))
                elif kind == "tool_call":
                    title = str(upd.get("title") or upd.get("kind") or "").strip()
                    if title:
                        tool_notes.append(title)
                continue
            if msg.get("method"):
                continue
            if msg.get("id") is None:
                continue

            if stage == "init":
                stage = "auth"
                send("authenticate", {"methodId": "devin-browser", "_meta": {"api_key": api_key}})
                continue
            if stage == "auth":
                if msg.get("error"):
                    raise RuntimeError("Devin ACP 认证失败: " + str(msg["error"].get("message") or msg["error"]))
                stage = "new"
                send("session/new", {"cwd": cwd, "mcpServers": []})
                continue
            if stage == "new":
                if msg.get("error"):
                    raise RuntimeError("Devin 建会话失败: " + str(msg["error"].get("message") or msg["error"]))
                session_id = str((msg.get("result") or {}).get("sessionId") or "")
                if not session_id:
                    raise RuntimeError("Devin 建会话失败：没有 sessionId")
                stage = "mode"
                mode = (permission_mode or "smart").strip().lower()
                if mode in ("dangerous", "yolo", "bypass"):
                    mode = "bypass"
                elif mode not in ("normal", "accept-edits", "smart", "bypass"):
                    mode = "smart"
                send("session/set_mode", {"sessionId": session_id, "modeId": mode})
                continue
            if stage == "mode":
                # set_mode 失败也继续发 prompt；剩余权限请求由上面的自动批准兜底。
                stage = "prompt"
                send("session/prompt", {"sessionId": session_id,
                                         "prompt": [{"type": "text", "text": prompt}]})
                continue
            if stage == "prompt":
                if msg.get("error"):
                    raise RuntimeError("Devin 会话失败: " + str(msg["error"].get("message") or msg["error"]))
                reply = "".join(chunks).strip()
                if not reply and tool_notes:
                    reply = "Devin 会话已结束；最后工具步骤：" + "、".join(tool_notes[-4:])
                if not reply:
                    reply = "Devin 会话已结束。"
                return reply
    finally:
        close()


def run_swe(
    prompt: str,
    cwd: str = DEFAULT_CWD,
    cli: str = DEFAULT_CLI,
    model: str = DEFAULT_MODEL,
    timeout_sec: int = 600,
    permission_mode: str | None = None,
) -> str:
    """跑一次全新 Devin(SWE) 会话，返回回复文本。走 ACP 自动认证，不要求交互 auth login。"""
    if not CREDENTIALS.is_file() and not os.environ.get("WINDSURF_API_KEY"):
        raise RuntimeError("Devin 未登录（找不到 credentials.toml 的 windsurf_api_key）")
    _log(f"SWE ACP 调用: {prompt[:60]}{'…' if len(prompt) > 60 else ''}")
    try:
        reply = _run_swe_acp(prompt, cwd=cwd, cli=cli, timeout_sec=timeout_sec,
                             permission_mode=permission_mode)
    except TimeoutError:
        raise
    except Exception as e:
        _mark_blocked(str(e))
        raise
    if not reply:
        raise RuntimeError("SWE 无输出")
    _log(f"SWE 回复 {len(reply)} 字")
    return reply
