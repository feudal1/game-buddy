"""本机 Cursor Agent CLI（agent -p）封装，供陪玩 AI 后台派活。"""
from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

DEFAULT_CWD = "E:/code"
DEFAULT_MODEL = "composer-2.5-fast"
STATE_DB = Path(os.environ.get("APPDATA", "")) / "Cursor/User/globalStorage/state.vscdb"


def _read_ide_access_token() -> str:
    if not STATE_DB.is_file():
        return ""
    try:
        con = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True)
        row = con.execute(
            "SELECT value FROM ItemTable WHERE key='cursorAuth/accessToken' LIMIT 1"
        ).fetchone()
        con.close()
        return str(row[0] or "").strip() if row else ""
    except Exception:  # noqa: BLE001
        return ""


def _read_api_key(key_file: str) -> str:
    if key_file:
        try:
            p = Path(key_file).expanduser()
            if p.is_file():
                return p.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return (os.environ.get("CURSOR_API_KEY") or "").strip()


def auth_env(cfg: dict) -> tuple[dict[str, str], str]:
    """拼装子进程环境；返回 (env, 失败原因)。"""
    env = os.environ.copy()
    key_file = str(cfg.get("api_key_file") or "")
    api_key = _read_api_key(key_file)
    if api_key:
        env["CURSOR_API_KEY"] = api_key
        env.pop("CURSOR_AUTH_TOKEN", None)
        return env, ""
    if env.get("CURSOR_API_KEY", "").strip():
        return env, ""
    token = _read_ide_access_token()
    if token:
        env["CURSOR_AUTH_TOKEN"] = token
        env.pop("CURSOR_API_KEY", None)
        return env, ""
    return env, "未配置 Cursor 认证：请 agent login，或设 CURSOR_API_KEY / cursor_buddy.api_key_file"


def run_agent_task(
    prompt: str,
    cfg: dict | None = None,
    log=print,
) -> str:
    """非交互跑一轮 agent -p，返回 stdout 文本。"""
    c = cfg or {}
    env, auth_err = auth_env(c)
    if auth_err:
        raise RuntimeError(auth_err)
    cwd = str(c.get("cwd") or DEFAULT_CWD)
    cli = str(c.get("cli") or "agent")
    model = str(c.get("model") or DEFAULT_MODEL).strip()
    timeout = int(c.get("timeout_sec", 1800) or 1800)
    cmd = [cli, "-p", "--force", "--trust", "--workspace", cwd, "--output-format", "text"]
    if model and model.lower() not in ("auto", "default"):
        cmd.extend(["--model", model])
    cmd.append(prompt)

    log(f"Cursor Agent 启动: cwd={cwd} model={model or 'default'}")
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(60, timeout),
        shell=False,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        tail = (err or out or f"exit {proc.returncode}")[-800:]
        raise RuntimeError(tail)
    if not out:
        raise RuntimeError(err or "Cursor Agent 没有输出")
    return out