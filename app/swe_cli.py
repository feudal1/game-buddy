"""Devin CLI 无头调用：热键输入直接送进一个全新的 Devin(SWE) 会话。

用法（app/main.py 唤起时）：
  devin.exe --model swe --respect-workspace-trust false -p -- <文本>

- 每次调用 = 新会话（同 zcode_cli 的约定，不复用 session）
- 工作目录 = cwd（默认 E:/code 主仓库），Devin 会按那里的 AGENTS.md/.mcp.json 干活
- 不走 chat-proxy / GLM API，用的是本机 Devin 登录态；
  需要先跑过一次 `devin.exe auth login`（浏览器登录，写 credentials.toml）
- 不支持附图（CLI 无 attach 参数），图片走 main 的 _look_call 视觉链
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_CLI = "D:/Devin/resources/app/extensions/windsurf/devin/bin/devin.exe"
DEFAULT_CWD = "E:/code"
DEFAULT_MODEL = "swe"
# `devin auth login` 写入的凭据；未登录时 -p 会停在交互式登录界面不返回，
# 只能靠超时兜底，所以先做文件存在性预检（不熔断，每次唤起只亏毫秒级）。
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


def run_swe(
    prompt: str,
    cwd: str = DEFAULT_CWD,
    cli: str = DEFAULT_CLI,
    model: str = DEFAULT_MODEL,
    timeout_sec: int = 600,
    permission_mode: str | None = None,
) -> str:
    """跑一次全新 Devin(SWE) 会话，返回回复文本。"""
    if not CREDENTIALS.is_file():
        raise RuntimeError("Devin 未登录（先跑一次 devin.exe auth login）")
    cmd = [cli, "--model", model]
    if permission_mode:
        cmd += ["--permission-mode", permission_mode]
    cmd += ["--respect-workspace-trust", "false", "-p", "--", prompt]
    _log(f"SWE 无头调用: {prompt[:60]}{'…' if len(prompt) > 60 else ''}")
    proc = subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout_sec, stdin=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        _mark_blocked(_ANSI.sub("", out))
        head = _ANSI.sub("", out).strip().splitlines()
        err = next((ln for ln in head if "rror" in ln or "ogged" in ln),
                   head[0] if head else "")
        raise RuntimeError(f"exit={proc.returncode}: {err[:180]}")
    reply = parse_output(proc.stdout or "")
    if not reply:
        raise RuntimeError("SWE 无输出")
    _log(f"SWE 回复 {len(reply)} 字")
    return reply
