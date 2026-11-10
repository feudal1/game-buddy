"""ZCode CLI 无头调用：把用户的输入直接送进一个全新的 ZCode 会话。

用法（app/main.py 唤起时）：
  node <zcode.cjs> --prompt <文本> [--attach <图> ...] --cwd E:/code --no-color

- 每次调用 = 新会话（用户要求"唤起直接连入 ZCode 新对话"），不复用 session
- cwd 固定 E:/code（主仓库），ZCode 会按那里的 AGENTS.md 工作
- 不走 chat-proxy / GLM API，用的是本机 ZCode 登录态
"""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_CLI = "D:/zcode/resources/glm/zcode.cjs"
DEFAULT_CWD = "E:/code"

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# 额度熔断：上游报「使用上限/限额」类错误时记住恢复时刻，期间调用方直接走
# 回退链，不再每次白等十几秒起 node 进程去失败。
_blocked_until = 0.0
_QUOTA_HINTS = ("使用上限", "限额", "quota", "ProviderBusinessError")
_RESET_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")


def blocked_remaining() -> float:
    """额度熔断剩余秒数；0 = 可以正常发起 ZCode 调用。"""
    return max(0.0, _blocked_until - time.time())


def _mark_blocked(err_text: str) -> None:
    global _blocked_until
    if not any(h in err_text for h in _QUOTA_HINTS):
        return
    until = time.time() + 1800  # 没解析出重置时间先挡 30 分钟
    m = _RESET_RE.search(err_text)
    if m:
        try:
            reset_at = time.mktime(
                time.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S"))
            # 至少挡 60s，最多挡 7 天（防日期解析出离谱值）
            until = max(time.time() + 60,
                        min(reset_at, time.time() + 7 * 86400))
        except ValueError:
            pass
    if until > _blocked_until:
        _blocked_until = until
        _log(f"ZCode 额度熔断至 "
             f"{time.strftime('%m-%d %H:%M:%S', time.localtime(_blocked_until))}")


def _log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] [zcode] {msg}\n"
    try:
        with (Path(__file__).with_name("game_buddy.log")).open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def build_cmd(prompt: str, cli: str, cwd: str, attach_paths: list[str]) -> list[str]:
    # 无头 --prompt 默认 --mode yolo，MCP 工具自动放行（workspace .mcp.json 挂 gamebuddy）
    cmd = ["node", cli, "--prompt", prompt, "--cwd", cwd, "--no-color"]
    for p in attach_paths:
        cmd += ["--attach", p]
    return cmd


def parse_output(stdout: str) -> str:
    """从无头输出提取最终回复。

    无头模式 stdout = 过程日志 + 最终回复文本。策略：去 ANSI 后取最后一个
    非空段落；常见错误（ProviderBusinessError 等）整段抛给调用方判断。
    """
    text = _ANSI.sub("", stdout or "").strip()
    if not text:
        return ""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    return blocks[-1] if blocks else ""


def run_zcode(
    prompt: str,
    images: list[str] | None = None,
    cwd: str = DEFAULT_CWD,
    cli: str = DEFAULT_CLI,
    timeout_sec: int = 600,
) -> str:
    """跑一次全新 ZCode 会话，返回回复文本。images = JPEG base64 列表。"""
    tmp_files: list[str] = []
    try:
        for b64 in images or []:
            import base64

            with tempfile.NamedTemporaryFile(
                "wb", suffix=".jpg", delete=False
            ) as f:
                f.write(base64.b64decode(b64))
                tmp_files.append(f.name)

        cmd = build_cmd(prompt, cli, cwd, tmp_files)
        _log(f"ZCode 无头调用: {prompt[:60]}{'…' if len(prompt) > 60 else ''}"
             f"{' +图x%d' % len(tmp_files) if tmp_files else ''}")
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout_sec,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    finally:
        for t in tmp_files:
            try:
                Path(t).unlink(missing_ok=True)
            except OSError:
                pass

    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        _mark_blocked(_ANSI.sub("", out))
        head = _ANSI.sub("", out).strip().splitlines()
        err = next((ln for ln in head if "Error" in ln or "error" in ln), head[0] if head else "")
        raise RuntimeError(f"exit={proc.returncode}: {err[:180]}")
    reply = parse_output(proc.stdout or "")
    if not reply:
        raise RuntimeError("ZCode 无输出")
    _log(f"ZCode 回复 {len(reply)} 字")
    return reply
