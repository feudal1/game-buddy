"""Devin 会话进度 + 四足爬楼梯训练看守。

职责：
- 只读本机 Devin CLI sessions.db，给陪玩/Devin MCP 提供紧凑进度摘要；
- 扫描 quadruped-stairs 的训练结果/日志/进程，判断爬楼训练是否在跑；
- 训练停住时按需调用一次 Devin(SWE)，让它检查并用 MCP/后台方式续训；
- 状态经 8797 /api/devin-progress 暴露，启停与恢复写入 devinwatch_state.json。

不往 quadruped-stairs 提交任何东西；训练输出仍只在 sim/runs 本地目录。
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

APP_DIR = Path(__file__).resolve().parent
STATE_PATH = APP_DIR / "devinwatch_state.json"
STATUS_PATH = APP_DIR / "devinwatch_status.json"
DEFAULT_REPO = Path(os.environ.get("QUADRUPED_STAIRS_REPO", r"E:\code\quadruped-stairs"))
APPDATA = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
DEVIN_DB = APPDATA / "devin" / "cli" / "sessions.db"
DEVIN_LOCK_DIR = APPDATA / "devin" / "cli" / "session_locks"

TRAIN_PROFILES = {
    "realquad": {
        "label": "实物四足爬楼",
        "pattern": "quadreal-r*.json",
        "round_re": r"quadreal-r(\d+)\.json$",
        "seed": "seeds/quadreal-r1445.json",
        "script": "sim/autopilot_realquad.py",
        "autopilot_log": "autopilot-quadreal.log",
        "train_log_pattern": "quadreal-r*-train.log",
        "target_climb": 1.32,
    },
    "quad4": {
        "label": "理想化四足对照",
        "pattern": "quad4-r*.json",
        "round_re": r"quad4-r(\d+)\.json$",
        "seed": "seeds/quad4-r23.json",
        "script": "sim/autopilot_quad.py",
        "autopilot_log": "autopilot-quad.log",
        "train_log_pattern": "quad4-r*-train.log",
        "target_climb": 2.78,
    },
}
PRIMARY_PROFILE = "realquad"
TRAIN_WORD_RE = re.compile(
    r"爬楼|爬楼梯|stair|stairs|quadreal|quad4|train_stair|autopilot", re.I)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status_snapshot(snapshot: dict, path: Path = STATUS_PATH) -> None:
    """给 game-buddy/独立看守进程共享的最近状态快照（尽力而为，不影响看守）。"""
    try:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def read_status_snapshot(path: Path = STATUS_PATH) -> dict:
    data = _read_json(path)
    if data.get("enabled") is None:
        return {}
    return data


_MUTEX_HANDLE = None


def try_acquire_watch_singleton() -> bool:
    """Windows 命名互斥：陪玩本体和独立看守只留一个真正轮询者。

    没抢到时不退出——抢到的一方结束后（比如 game-buddy 随游戏退出），待命方
    下一轮就能接管，保证 ts-assistant 常驻看守的连续性。
    """
    global _MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    if _MUTEX_HANDLE:
        return True
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, True, "Local\\GameBuddyDevinWatch")
    if not handle:
        return False
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return False
    _MUTEX_HANDLE = handle
    return True


def push_say_to_game_buddy(kind: str, zh: str, ja: str, port: int = 8796) -> None:
    """独立看守没有语音线程，事件经 8796 推给正在运行的陪玩本体；不在线就只落日志。"""
    try:
        payload = json.dumps({"cmd": "say", "kind": kind, "text": zh, "ja": ja}, ensure_ascii=False)
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            sock.sendall(payload.encode("utf-8"))
    except OSError:
        pass


def _tail_lines(path: Path, count: int = 8) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > 65536:
                f.seek(size - 65536)
            data = f.read().decode("utf-8", "replace")
        return [ln.strip() for ln in data.splitlines() if ln.strip()][-count:]
    except OSError:
        return []


def _round_of(path: Path, pattern: str) -> int:
    m = re.search(pattern, path.name)
    return int(m.group(1)) if m else -1


def _result_metrics(path: Path) -> tuple[float, float]:
    data = _read_json(path)
    reach = data.get("best_reach") or {}
    try:
        climb = float(reach.get("peak_climb_m") or 0.0)
    except (TypeError, ValueError):
        climb = 0.0
    try:
        score = float(data.get("score") or 0.0)
    except (TypeError, ValueError):
        score = 0.0
    return climb, score


def _latest_by_mtime(paths: list[Path]) -> Path | None:
    if not paths:
        return None
    try:
        return max(paths, key=lambda p: p.stat().st_mtime)
    except OSError:
        return paths[-1]


def scan_training_processes(timeout_sec: float = 6.0) -> list[dict]:
    """Windows 下按命令行找 quadruped-stairs 训练相关 python 进程。"""
    if sys.platform != "win32":
        return []
    script = (
        "$rows = Get-CimInstance Win32_Process | Where-Object { "
        "$_.ProcessId -ne $PID -and $_.CommandLine -and ("
        "$_.CommandLine -like '*quadruped-stairs*' -or "
        "$_.CommandLine -like '*train_stair_morphology.py*' -or "
        "$_.CommandLine -like '*autopilot_realquad.py*' -or "
        "$_.CommandLine -like '*autopilot_quad.py*'"
        ") } | Select-Object ProcessId,Name,CommandLine; "
        "if ($rows) { $rows | ConvertTo-Json -Compress }"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_sec, stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    text = (proc.stdout or "").strip()
    if proc.returncode != 0 or not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    rows = data if isinstance(data, list) else [data]
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("Name") or "")
        # 只认 Python 解释器本身：Devin/PowerShell 的命令行里也可能出现 prompt 或
        # 监控脚本字符串（里面有 autopilot_realquad.py），不能误判成训练进程。
        if not re.fullmatch(r"(?:pythonw?|py)(?:\d*(?:\.\d+)?)?\.exe", name.lower()):
            continue
        cmd = str(row.get("CommandLine") or "")
        if not cmd:
            continue
        out.append({
            "pid": int(row.get("ProcessId") or 0),
            "name": name,
            "cmdline": cmd,
            "profile": process_profile(cmd),
        })
    return out


def process_profile(cmdline: str) -> str:
    low = cmdline.lower()
    # python -c "…autopilot_realquad.py…" 只是脚本/测试字符串，不是直接在跑训练入口。
    if re.search(r"(?:^|\s)-c(?:\s|$)", low):
        return ""
    if "autopilot_realquad.py" in low or "--real-quad" in low or "quadreal-r" in low:
        return "realquad"
    if "autopilot_quad.py" in low or "quad4-r" in low:
        return "quad4"
    if "train_stair" in low or "autopilot" in low or "quadruped-stairs" in low:
        return "training"
    return ""


def scan_profile(repo: Path, key: str) -> dict:
    spec = TRAIN_PROFILES[key]
    runs = repo / "sim" / "runs"
    rows = []
    try:
        candidates = list(runs.glob(spec["pattern"]))
    except OSError:
        candidates = []
    for path in candidates:
        if "-reach" in path.name:
            continue
        rnd = _round_of(path, spec["round_re"])
        if rnd < 0:
            continue
        climb, score = _result_metrics(path)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        rows.append({"round": rnd, "file": str(path), "name": path.name,
                     "climb": climb, "score": score, "mtime": mtime})
    latest = max(rows, key=lambda r: r["round"]) if rows else None

    seed_path = repo / spec["seed"]
    seed = None
    if seed_path.is_file():
        climb, score = _result_metrics(seed_path)
        seed = {"file": str(seed_path), "name": seed_path.name,
                "round": _round_of(seed_path, spec["round_re"]),
                "climb": climb, "score": score,
                "mtime": seed_path.stat().st_mtime}

    autopilot_log = runs / spec["autopilot_log"]
    train_log = None
    try:
        train_log = _latest_by_mtime(list(runs.glob(spec["train_log_pattern"])))
    except OSError:
        train_log = None
    mtimes = [r["mtime"] for r in rows]
    for p in (autopilot_log, train_log):
        if p and p.is_file():
            try:
                mtimes.append(p.stat().st_mtime)
            except OSError:
                pass
    best_climb = max([r["climb"] for r in rows] + ([seed["climb"]] if seed else [0.0]))
    return {
        "key": key,
        "label": spec["label"],
        "target_climb": spec["target_climb"],
        "round_count": len(rows),
        "latest": latest,
        "seed": seed,
        "best_climb": best_climb,
        "complete": best_climb >= spec["target_climb"],
        "autopilot_log": str(autopilot_log),
        "autopilot_log_mtime": autopilot_log.stat().st_mtime if autopilot_log.is_file() else 0.0,
        "autopilot_tail": _tail_lines(autopilot_log),
        "train_log": str(train_log) if train_log else "",
        "train_log_mtime": train_log.stat().st_mtime if train_log and train_log.is_file() else 0.0,
        "train_tail": _tail_lines(train_log) if train_log else [],
        "last_activity": max(mtimes or [0.0]),
        "rows": rows,
    }


def extract_latest_frame_b64(repo: Path | str = DEFAULT_REPO, key: str = PRIMARY_PROFILE) -> str:
    """最新一轮训练 mp4 的中间帧 → jpeg base64（给视觉模型看进展用）；失败返回 ''。"""
    try:
        import base64

        import cv2
    except Exception:  # noqa: BLE001
        return ""
    runs = Path(repo) / "sim" / "runs"
    prefix = {"realquad": "quadreal", "quad4": "quad4"}.get(key, "quadreal")
    best_path = None
    best_round = -1
    for suffix in ("-reach.mp4", ".mp4"):
        try:
            for f in runs.glob(f"{prefix}-r*{suffix}"):
                if suffix == ".mp4" and "-reach" in f.name:
                    continue
                m = re.search(rf"{prefix}-r(\d+)", f.name)
                if m and int(m.group(1)) > best_round:
                    best_round = int(m.group(1))
                    best_path = f
        except OSError:
            pass
        if best_path is not None:
            break
    if best_path is None:
        return ""
    try:
        cap = cv2.VideoCapture(str(best_path))
        if not cap.isOpened():
            return ""
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total > 4:
            cap.set(cv2.CAP_PROP_POS_FRAMES, total // 2)
        ok, frame = cap.read()
        cap.release()
        if not ok or frame is None:
            return ""
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if not ok:
            return ""
        return base64.b64encode(buf.tobytes()).decode("ascii")
    except Exception:  # noqa: BLE001
        return ""


def progress_metrics(primary: dict) -> dict:
    """从 rows 算进展：距上次创新高过了多少轮、近 10 轮提升多少。"""
    rows = sorted((r for r in primary.get("rows") or [] if isinstance(r.get("round"), int)),
                  key=lambda r: r["round"])
    if not rows:
        return {"rounds_since_best": 0, "best_climb": 0.0, "latest_round": -1,
                "improve_last10": 0.0, "round_count": 0}
    best = 0.0
    best_round = rows[0]["round"]
    for r in rows:
        if float(r.get("climb") or 0.0) > best:
            best = float(r.get("climb") or 0.0)
            best_round = r["round"]
    latest_round = rows[-1]["round"]
    last10 = rows[-10:]
    before = rows[:-10]
    improve_last10 = max(float(r.get("climb") or 0.0) for r in last10) - \
        (max((float(r.get("climb") or 0.0) for r in before), default=0.0))
    return {"rounds_since_best": max(0, latest_round - best_round),
            "best_climb": best, "latest_round": latest_round,
            "improve_last10": max(0.0, improve_last10),
            "round_count": len(rows)}


def collect_training_status(repo: Path | str = DEFAULT_REPO,
                            processes: list[dict] | None = None) -> dict:
    """汇总两套四足训练；realquad 是主目标。"""
    repo = Path(repo)
    if processes is None:
        processes = scan_training_processes()
    profiles = {key: scan_profile(repo, key) for key in TRAIN_PROFILES}
    by_profile: dict[str, list[dict]] = {key: [] for key in TRAIN_PROFILES}
    unknown = []
    for row in processes:
        prof = row.get("profile") or process_profile(str(row.get("cmdline") or ""))
        if prof in by_profile:
            by_profile[prof].append(row)
        elif prof:
            unknown.append(row)
    for key, rows in by_profile.items():
        profiles[key]["processes"] = rows
        profiles[key]["running"] = bool(rows)
    primary = profiles[PRIMARY_PROFILE]
    running = bool(processes)
    complete = bool(primary["complete"])  # 主目标是实物四足；理想化对照达标不算主训练完成
    last_activity = max(p["last_activity"] for p in profiles.values())
    if complete:
        state = "complete"
    elif running:
        state = "running"
    elif primary["round_count"] or primary["autopilot_log_mtime"] or primary["train_log_mtime"]:
        state = "stopped"
    else:
        state = "never_started"
    return {
        "state": state,
        "running": running,
        "complete": complete,
        "processes": processes,
        "unknown_processes": unknown,
        "profiles": profiles,
        "primary": PRIMARY_PROFILE,
        "last_activity": last_activity,
        "last_activity_age_sec": (time.time() - last_activity) if last_activity else None,
        "repo": str(repo),
    }


def _fmt_age(sec: float | None) -> str:
    if sec is None:
        return "无记录"
    sec = max(0, int(sec))
    if sec < 3600:
        return f"{sec // 60}分钟前"
    if sec < 86400:
        return f"{sec // 3600}小时前"
    return f"{sec // 86400}天前"


def format_training_status(status: dict) -> str:
    prof = status["profiles"][status["primary"]]
    latest = prof.get("latest") or prof.get("seed") or {}
    rnd = latest.get("round")
    climb = float(latest.get("climb") or 0.0)
    target = float(prof.get("target_climb") or 0.0)
    procs = status.get("processes") or []
    state_cn = {
        "running": "在跑", "stopped": "停了", "complete": "已达标",
        "never_started": "还没开始",
    }.get(status.get("state"), str(status.get("state")))
    bits = [f"四足爬楼梯训练：{state_cn}"]
    if rnd is not None and rnd >= 0:
        bits.append(f"最新 r{rnd}，爬升 {climb:.3f}/{target:.2f}m")
    else:
        bits.append(f"还没有本地轮次，种子最高 {climb:.3f}/{target:.2f}m")
    if procs:
        bits.append("进程 " + ",".join(str(p.get("pid")) for p in procs[:6]))
    else:
        bits.append("没检测到训练进程")
    bits.append("最后写入 " + _fmt_age(status.get("last_activity_age_sec")))
    tails = prof.get("autopilot_tail") or []
    if tails:
        bits.append("最新日志：" + tails[-1][:180])
    return "；".join(bits)


def _db_connect(path: Path) -> sqlite3.Connection:
    uri = "file:" + str(path).replace("\\", "/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=1.5)


def _text_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                parts.append(str(part.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return ""


def _parse_msg(raw: str) -> tuple[str, bool, str]:
    try:
        msg = json.loads(raw or "{}")
    except ValueError:
        msg = {}
    role = str(msg.get("role") or "")
    content = _text_content(msg.get("content"))
    tool_calls = msg.get("tool_calls") if isinstance(msg.get("tool_calls"), list) else []
    in_progress = role in ("user", "tool") or (role == "assistant" and bool(tool_calls))
    preview = re.sub(r"\s+", " ", content).strip()[:150]
    if tool_calls:
        names = []
        for call in tool_calls[:4]:
            if isinstance(call, dict):
                names.append(str(call.get("name") or call.get("kind") or "tool"))
        if names:
            tool_text = "调用工具: " + ", ".join(names)
            preview = f"{preview} · {tool_text}" if preview else tool_text
    return role, in_progress, preview


def probe_locks(session_ids: list[str], lock_dir: Path = DEVIN_LOCK_DIR,
                timeout_sec: float = 5.0) -> dict[str, dict]:
    """用 PowerShell/.NET FileShare.None 探测锁文件仍否被 Devin 持有。"""
    ids = [s for s in session_ids if re.fullmatch(r"[A-Za-z0-9_-]+", s or "")]
    if sys.platform != "win32" or not ids or not lock_dir.is_dir():
        return {}
    script = (
        "$rows=@(); foreach($id in ($env:DEVINWATCH_IDS -split ',')){"
        "$p=Join-Path $env:DEVINWATCH_LOCK_DIR ($id + '.lock');"
        "if(Test-Path $p){$locked=$false; try{"
        "$fs=[System.IO.File]::Open($p,[System.IO.FileMode]::Open,[System.IO.FileAccess]::ReadWrite,[System.IO.FileShare]::None);"
        "$fs.Close()}catch{$locked=$true};"
        "$rows += [PSCustomObject]@{id=$id;locked=$locked;lockModifiedAt=[int](Get-Item $p).LastWriteTimeUtc.Subtract([datetime]'1970-01-01').TotalSeconds}}};"
        "if($rows.Count){$rows|ConvertTo-Json -Compress}"
    )
    env = dict(os.environ)
    env["DEVINWATCH_IDS"] = ",".join(ids)
    env["DEVINWATCH_LOCK_DIR"] = str(lock_dir)
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_sec, stdin=subprocess.DEVNULL, env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    text = (proc.stdout or "").strip()
    if proc.returncode != 0 or not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    rows = data if isinstance(data, list) else [data]
    return {str(r.get("id")): r for r in rows if isinstance(r, dict) and r.get("id")}


def read_devin_sessions(limit: int = 8, db_path: Path = DEVIN_DB,
                        lock_dir: Path = DEVIN_LOCK_DIR) -> dict:
    """读本地 Devin CLI 最近会话，输出不含密钥的紧凑状态。"""
    limit = max(1, min(int(limit or 8), 30))
    if not db_path.is_file():
        return {"available": False, "error": f"找不到 {db_path}", "sessions": []}
    try:
        con = _db_connect(db_path)
    except sqlite3.Error as e:
        return {"available": False, "error": str(e), "sessions": []}
    try:
        rows = list(con.execute(
            "SELECT id,title,working_directory,last_activity_at,main_chain_id "
            "FROM sessions ORDER BY last_activity_at DESC LIMIT ?", (limit,)))
        locks = probe_locks([str(r[0]) for r in rows], lock_dir)
        out = []
        for sid, title, cwd, last_activity, main_chain in rows:
            leaf = None
            if main_chain is not None:
                leaf = con.execute(
                    "SELECT chat_message FROM message_nodes WHERE session_id=? AND node_id=?",
                    (sid, main_chain)).fetchone()
            if leaf is None:
                leaf = con.execute(
                    "SELECT chat_message FROM message_nodes WHERE session_id=? ORDER BY node_id DESC LIMIT 1",
                    (sid,)).fetchone()
            role, in_progress, preview = _parse_msg(leaf[0] if leaf else "")
            lock = locks.get(str(sid)) or {}
            open_session = bool(lock.get("locked"))
            if open_session and in_progress:
                status = "working"
            elif open_session:
                status = "waiting"
            elif in_progress:
                status = "interrupted"
            else:
                status = "ended"
            text = f"{title or ''}\n{preview}\n{cwd or ''}"
            relevant = bool(TRAIN_WORD_RE.search(text)) or (
                "训练" in text and ("四足" in text or "4足" in text))
            out.append({
                "id": str(sid), "title": str(title or sid),
                "cwd": str(cwd or ""), "status": status,
                "open": open_session, "leaf_role": role,
                "preview": preview, "relevant_training": relevant,
                "last_activity_at": float(last_activity or 0),
                "last_activity_age_sec": max(0.0, time.time() - float(last_activity or 0)),
            })
        return {"available": True, "error": "", "sessions": out}
    except sqlite3.Error as e:
        return {"available": False, "error": str(e), "sessions": []}
    finally:
        try:
            con.close()
        except Exception:
            pass


def active_training_sessions(devin: dict) -> list[dict]:
    return [s for s in devin.get("sessions", [])
            if s.get("relevant_training") and s.get("status") == "working"]


def format_devin_sessions(devin: dict) -> str:
    if not devin.get("available"):
        return "本地 Devin 会话读不到：" + str(devin.get("error") or "未知错误")
    rows = devin.get("sessions") or []
    if not rows:
        return "本地 Devin 还没有会话记录。"
    cn = {"working": "工作中", "waiting": "等待", "interrupted": "中断", "ended": "结束"}
    lines = []
    for s in rows:
        mark = "【爬楼相关】" if s.get("relevant_training") else ""
        lines.append(
            f"- [{cn.get(s.get('status'), s.get('status'))}]{mark} {s.get('title')} "
            f"({s.get('id')}) · {_fmt_age(s.get('last_activity_age_sec'))}"
            + (f" · {s.get('preview')}" if s.get("preview") else ""))
    return "本地 Devin 会话（新到旧）：\n" + "\n".join(lines)


def find_stair_topic() -> dict | None:
    """话题台账里的爬楼训练话题（每次新鲜读文件，跨进程可见）；没有返回 None。"""
    try:
        import topics

        for t in topics.list_topics():
            if "爬楼" in str(t.get("title") or ""):
                return t
    except Exception:  # noqa: BLE001
        return None
    return None


def stair_topic_paused() -> bool:
    t = find_stair_topic()
    return bool(t and t.get("status") == "paused")


def set_stair_topic_status(status: str, note: str = "") -> dict | None:
    try:
        import topics

        t = find_stair_topic()
        if t:
            return topics.set_status(str(t["id"]), status, note)
    except Exception:  # noqa: BLE001
        return None
    return None


def stop_training(repo: Path | str = DEFAULT_REPO) -> dict:
    """杀掉所有爬楼训练相关进程（autopilot 连带训练子进程树）。"""
    procs = scan_training_processes()
    killed: list[int] = []
    errors: list[str] = []
    flags = subprocess.CREATE_NO_WINDOW if (sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW")) else 0
    for p in procs:
        pid = int(p.get("pid") or 0)
        if pid <= 0 or pid in killed:
            continue
        try:
            r = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=8, stdin=subprocess.DEVNULL,
                creationflags=flags)
            if r.returncode == 0:
                killed.append(pid)
            else:
                errors.append(f"{pid}: taskkill rc={r.returncode}")
        except (OSError, subprocess.TimeoutExpired) as e:
            errors.append(f"{pid}: {e}")
    return {"ok": not errors, "killed": killed, "errors": errors,
            "message": (f"已停掉 {len(killed)} 个训练进程。" if killed else "没有在跑的训练进程。")
            + (("；失败：" + ";".join(errors)) if errors else "")}


def training_control(action: str = "status", repo: Path | str = DEFAULT_REPO) -> dict:
    """MCP/看守共用控制口。

    status 查状态；start/resume 续训（同时把爬楼话题转 active，允许看守自动续训）；
    stop/pause 停训（杀训练进程 + 话题转 paused，看守不会再自动拉起，
    挂起期间谁把训练跑起来看守都会再杀掉，直到话题恢复）。
    """
    action = (action or "status").strip().lower()
    status = collect_training_status(repo)
    if action == "status":
        return {"ok": True, "action": action, "status": status,
                "paused": stair_topic_paused(),
                "message": format_training_status(status)}
    if action in ("stop", "pause"):
        res = stop_training(repo)
        set_stair_topic_status("paused", "手动停止训练：看守不再自动续训")
        status2 = collect_training_status(repo, processes=scan_training_processes())
        return {**res, "action": action, "status": status2, "paused": True,
                "message": str(res.get("message") or "")
                + "\n爬楼话题已挂起，看守不会再自动续训；恢复用 action=start。"
                + "\n" + format_training_status(status2)}
    if action not in ("start", "resume"):
        return {"ok": False, "error": "action 只支持 status/start/stop（resume/pause 同义）",
                "status": status}
    if action == "resume" or stair_topic_paused():
        set_stair_topic_status("active", "手动恢复训练")
    if status.get("running"):
        return {"ok": True, "started": False, "already_running": True, "status": status,
                "message": "训练进程已经在跑，没有重复启动。"}
    started = start_training(PRIMARY_PROFILE, repo)
    status2 = collect_training_status(repo, processes=scan_training_processes())
    return {**started, "status": status2,
            "message": str(started.get("message") or "") + "\n" + format_training_status(status2)}


def _python_for_training(repo: Path) -> Path:
    candidates = [
        repo / ".venv" / "Scripts" / "python.exe",
        repo / ".venv" / "Scripts" / "pythonw.exe",
        Path(r"E:\code\feudal3d\.venv-hexapod\Scripts\python.exe"),
        Path(r"E:\code\feudal3d\.venv-hexapod\Scripts\pythonw.exe"),
    ]
    for path in candidates:
        if path.is_file():
            return path
    return Path(sys.executable)


def start_training(profile: str = PRIMARY_PROFILE, repo: Path | str = DEFAULT_REPO) -> dict:
    """后台启动实物四足 autopilot；返回立即，不等训练回合。"""
    if profile not in TRAIN_PROFILES:
        return {"ok": False, "started": False, "error": f"未知训练 {profile}"}
    repo = Path(repo)
    spec = TRAIN_PROFILES[profile]
    script = repo / spec["script"]
    if not script.is_file():
        return {"ok": False, "started": False, "error": f"找不到 {script}"}
    existing = [p for p in scan_training_processes()
                if p.get("profile") in (profile, "training")]
    if existing:
        return {"ok": True, "started": False, "already_running": True,
                "pids": [p.get("pid") for p in existing],
                "message": "训练已经在跑，未重复启动。"}
    py = _python_for_training(repo)
    runs = repo / "sim" / "runs"
    try:
        runs.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return {"ok": False, "started": False, "error": f"runs 目录不可写: {e}"}
    launcher_log = runs / f"launcher-{profile}.log"
    try:
        out = launcher_log.open("ab")
    except OSError as e:
        return {"ok": False, "started": False, "error": f"日志打不开: {e}"}
    flags = 0
    if sys.platform == "win32":
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        flags |= getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
    try:
        proc = subprocess.Popen(
            [str(py), "-u", spec["script"]], cwd=str(repo),
            stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            close_fds=True, creationflags=flags,
        )
    except OSError as e:
        out.close()
        return {"ok": False, "started": False, "error": str(e)}
    finally:
        try:
            out.close()
        except Exception:
            pass
    return {"ok": True, "started": True, "pid": proc.pid,
            "python": str(py), "script": str(script), "log": str(launcher_log),
            "message": f"已后台启动{spec['label']} autopilot，PID {proc.pid}。"}


def _load_state(path: Path = STATE_PATH) -> dict:
    data = _read_json(path)
    return data if data else {"launches": []}


def _save_state(state: dict, path: Path = STATE_PATH) -> None:
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


class DevinWatchdog:
    """低频看守（陪玩内嵌线程或独立 pythonw 进程）；只读扫描，必要时呼叫 Devin/本地续训。"""

    def __init__(self, cfg: dict, swe_cfg: dict,
                 emit: Callable[[str, str, str], None] | None = None,
                 log: Callable[[str], None] | None = None,
                 repo: Path | str = DEFAULT_REPO,
                 state_path: Path = STATE_PATH,
                 status_path: Path = STATUS_PATH,
                 app_cfg: dict | None = None):
        self.cfg = cfg or {}
        self.swe_cfg = swe_cfg or {}
        self.emit = emit or (lambda kind, zh, ja: None)
        self.log = log or (lambda msg: None)
        self.repo = Path(repo)
        self.state_path = Path(state_path)
        self.status_path = Path(status_path)
        self.state = _load_state(self.state_path)
        self.state.setdefault("launches", [])
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._snapshot: dict = {"enabled": True, "state": "starting"}
        self._stopped_since: float | None = None
        self._launching = False
        # app_cfg 用来取 glm_api/fallback_api 做周期性「看画面复盘」；没有就只按数据复盘
        self.app_cfg = app_cfg or {}
        self._glm = None
        self._last_review_at = 0.0
        self._stuck = False
        # 爬楼话题挂起状态（None=还没读过台账）；挂起 = 训练该停，看守不续训
        self._topic_paused: bool | None = None
        self._pause_kill_announced = False

    def snapshot(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._snapshot, ensure_ascii=False))

    def loop(self) -> None:
        poll = max(15.0, float(self.cfg.get("poll_sec", 60) or 60))
        self.log(f"Devin/爬楼看守启动，每 {poll:.0f}s 扫描")
        waiting_other = False
        while not self._stop.is_set():
            if try_acquire_watch_singleton():
                waiting_other = False
                try:
                    self.poll_once()
                except Exception as e:  # noqa: BLE001
                    self.log(f"Devin/爬楼看守扫描失败: {e}")
            elif not waiting_other:
                waiting_other = True
                self.log("另一个 Devin/爬楼看守已在轮询，本进程待命接管")
            self._stop.wait(poll)

    def stop(self) -> None:
        self._stop.set()

    def _set_snapshot(self, training: dict, devin: dict, active: list[dict]) -> None:
        snap = {
            "enabled": True,
            "checked_at": time.time(),
            "state": training.get("state"),
            "training": training,
            "training_text": format_training_status(training),
            "devin_sessions": devin,
            "active_training_devin": active,
            "stopped_since": self._stopped_since,
            "launching": self._launching,
            "launches_today": len(self._launches_today()),
            "auto_restart": bool(self.cfg.get("auto_restart", True)),
            "topic_paused": bool(self._topic_paused),
        }
        with self._lock:
            self._snapshot = snap
        write_status_snapshot(snap, self.status_path)

    def _event(self, kind: str, zh: str, ja: str) -> None:
        self.log(f"爬楼看守[{kind}]: {zh}")
        silent = self.cfg.get("silent_kinds", ["round"])
        if kind in silent:
            return
        if self.cfg.get("speak_events", True):
            try:
                self.emit(kind, zh, ja)
            except Exception as e:  # noqa: BLE001
                self.log(f"爬楼看守播报失败: {e}")

    # ---- 话题台账：爬楼训练也是一个话题，看守自动维护（进行中/挂起/了结） ----

    def _stair_topic(self, create: bool = True) -> dict | None:
        try:
            import topics

            for t in topics.list_topics():
                if "爬楼" in str(t.get("title") or ""):
                    return t
            if create:
                return topics.open_topic("四足爬楼梯训练", "看守自动建立：跟踪实物四足爬楼进展")
        except Exception:  # noqa: BLE001
            return None
        return None

    def _topic_note(self, note: str) -> None:
        try:
            import topics

            t = self._stair_topic()
            if t:
                topics.add_note(str(t["id"]), note)
        except Exception:  # noqa: BLE001
            pass

    def _topic_status(self, status: str, note: str = "") -> None:
        try:
            import topics

            t = self._stair_topic()
            if t and t.get("status") != status:
                topics.set_status(str(t["id"]), status, note)
            elif t and note:
                topics.add_note(str(t["id"]), note)
        except Exception:  # noqa: BLE001
            pass

    # ---- 周期性复盘：看数据 + 抽帧给视觉模型看一眼，判断有进展还是卡住 ----

    def _glm_client(self):
        if self._glm is not None:
            return self._glm
        try:
            from aiclient import DirectGLM

            glm_cfg = self.app_cfg.get("glm_api") or {}
            fb = self.app_cfg.get("fallback_api") or {}
            self._glm = DirectGLM(
                base_url=glm_cfg.get("base_url", "https://open.bigmodel.cn/api/paas/v4"),
                model=glm_cfg.get("model", "glm-5.3-flash"),
                key_file=glm_cfg.get("key_file", "E:/code/ts-assistant/.local/zcode-config.json"),
                fallback_base_url=fb.get("base_url", ""),
                fallback_model=fb.get("model", ""),
                fallback_api_key=fb.get("api_key", ""),
            )
        except Exception as e:  # noqa: BLE001
            self.log(f"复盘视觉模型不可用: {e}")
            self._glm = False
        return self._glm or None

    def _maybe_review(self, training: dict) -> None:
        """每隔 review_interval_sec（默认 30 分钟）复盘一次：数据指标 + 最新一轮画面。

        结果写进话题台账（静默），并播报一条简短进展；卡住/恢复另有专门事件。
        """
        if str(training.get("state")) != "running":
            return
        interval = float(self.cfg.get("review_interval_sec", 1800) or 1800)
        now = time.time()
        if now - self._last_review_at < interval:
            return
        self._last_review_at = now
        primary = training["profiles"][training["primary"]]
        latest = primary.get("latest") or {}
        rnd = latest.get("round")
        target = float(primary.get("target_climb") or 0.0)
        m = progress_metrics(primary)
        best = float(m.get("best_climb") or 0.0)
        data_text = (
            f"第 {rnd} 轮，历史最好 {best:.2f}/{target:.2f} 米，"
            f"近 10 轮提升 {m['improve_last10']:.2f} 米，{m['rounds_since_best']} 轮没创新高"
        )
        # 抽一帧给视觉模型看姿态（失败不阻塞，纯数据复盘照出）
        comment = ""
        frame = extract_latest_frame_b64(self.repo, training["primary"])
        glm = self._glm_client() if frame else None
        if frame and glm:
            try:
                comment = glm.chat(
                    "这是四足机器人爬楼梯训练最新一轮的视频画面。"
                    "用一句中文判断：机器人爬楼的姿态看起来正常/有进展，还是异常（摔倒、卡墙、原地打转）？"
                    "只答判断，别展开。", images=[frame])
                comment = re.sub(r"\s+", " ", (comment or "")).strip()[:120]
            except Exception as e:  # noqa: BLE001
                self.log(f"复盘看画面失败: {e}")
        note = data_text + (f"；画面判断：{comment}" if comment else "")
        self._topic_note(note)
        zh = f"爬楼训练复盘：{data_text}" + (f"。画面上看：{comment}" if comment else "")
        ja = f"階段訓練の復盤です。第{rnd}ラウンド、最高記録は{best:.2f}メートルです。"
        self._event("review", zh, ja)

    def _stuck_check(self, training: dict) -> None:
        """训练在跑但长期没创新高 = 卡住 → 话题挂起等人来看；恢复创新高自动解除。"""
        if str(training.get("state")) != "running":
            if self._stuck:
                self._stuck = False
            return
        primary = training["profiles"][training["primary"]]
        m = progress_metrics(primary)
        threshold = int(self.cfg.get("stuck_rounds", 25) or 25)
        # 恢复跟进时记过基线轮：只数基线之后没创新高的轮数，
        # 否则刚恢复的训练会因为历史累计轮数立刻又被判卡住。
        baseline = int(self.state.get("stuck_baseline_round") or 0)
        latest_round = int(m.get("latest_round") or 0)
        since = min(int(m["rounds_since_best"]), max(0, latest_round - baseline))
        stuck = since >= threshold
        if stuck and not self._stuck:
            self._stuck = True
            self._topic_status("paused",
                               f"卡住：{since} 轮没创新高（最好 {m['best_climb']:.2f} 米），等人来看")
            self._event(
                "stuck",
                f"爬楼训练还在跑，但已经 {since} 轮没创新高了，"
                f"最好停在 {m['best_climb']:.2f} 米。我先把训练停掉挂起，等先生看看要不要改策略。",
                "階段訓練は動いていますが、記録が伸びていません。いったん停止して保留にしておきます。")
        elif not stuck and self._stuck:
            self._stuck = False
            self._topic_status("active", f"恢复进展：最好 {m['best_climb']:.2f} 米")
            self._event(
                "unstuck",
                f"爬楼训练又有进展了，最好爬升到 {m['best_climb']:.2f} 米，话题恢复跟进。",
                "階段訓練の記録が更新されました。引き続き見守ります。")

    def _launches_today(self) -> list[float]:
        cutoff = time.time() - 86400
        rows = [float(x) for x in self.state.get("launches", [])
                if isinstance(x, (int, float)) and float(x) > cutoff]
        self.state["launches"] = rows
        return rows

    def _record_launch(self) -> None:
        rows = self._launches_today()
        rows.append(time.time())
        self.state["launches"] = rows
        _save_state(self.state, self.state_path)

    def poll_once(self) -> dict:
        training = collect_training_status(self.repo)
        devin = read_devin_sessions(limit=10)
        active = active_training_sessions(devin)
        paused = self._topic_paused_fresh()
        self._topic_transition(paused, training)
        if paused and training.get("state") == "running":
            self._enforce_pause()
        self._set_snapshot(training, devin, active)
        self._status_events(training)
        self._stuck_check(training)
        self._maybe_review(training)
        self._maybe_launch(training, active)
        return self.snapshot()

    # ---- 挂起语义：爬楼话题 paused = 训练该停着，谁拉起来都杀掉，直到话题恢复 ----

    def _topic_paused_fresh(self) -> bool:
        return stair_topic_paused()

    def _topic_transition(self, paused: bool, training: dict) -> None:
        prev = self._topic_paused
        self._topic_paused = paused
        if not paused:
            self._pause_kill_announced = False
        if prev and not paused:
            # 挂起恢复：以当前最新轮为基线，再给 stuck_rounds 轮机会才重新判卡住，
            # 否则累计的「没创新高轮数」会让刚恢复的训练立刻又被挂起。
            primary = training["profiles"][training["primary"]]
            latest = primary.get("latest") or {}
            rnd = latest.get("round")
            if isinstance(rnd, int) and rnd >= 0:
                self.state["stuck_baseline_round"] = rnd
                _save_state(self.state, self.state_path)
                self.log(f"爬楼话题恢复跟进，卡住基线轮 = r{rnd}")

    def _enforce_pause(self) -> None:
        res = stop_training()
        if not res.get("killed"):
            return
        self.log(f"爬楼话题挂起中，停掉训练进程: {res.get('killed')}")
        if not self._pause_kill_announced:
            self._pause_kill_announced = True
            self._event(
                "pause_stop",
                "爬楼训练挂起了，我把还在跑的训练停掉了；说一声继续再恢复。",
                "階段訓練は一時停止中です。走っていた分は止めました。再開は言ってくださいね。")

    def _status_events(self, training: dict) -> None:
        primary = training["profiles"][training["primary"]]
        latest = primary.get("latest") or primary.get("seed") or {}
        state = str(training.get("state"))
        rnd = latest.get("round")
        climb = float(latest.get("climb") or 0.0)
        target = float(primary.get("target_climb") or 0.0)
        last_state = self.state.get("last_status")
        last_round = self.state.get("last_round")
        if state != last_state:
            if state == "running":
                self._event("running", f"四足爬楼训练跑起来了，现在看到 {len(training.get('processes') or [])} 个训练进程。",
                            "四足歩行ロボットの階段訓練が動き始めました。")
            elif state == "complete":
                self._event("complete", f"四足爬楼训练达标了，最好爬升 {climb:.2f} 米，目标 {target:.2f} 米。",
                            "階段訓練が目標に届きました。やりましたね。")
            elif state in ("stopped", "never_started") and last_state == "running":
                if self._topic_paused:
                    self.log("爬楼训练停了（话题挂起中，不叫 Devin 不续训）")
                else:
                    self._event("stopped", "四足爬楼训练停了，我先盯着，确认不是换轮空档就叫 Devin 去接上。",
                                "階段訓練が止まりました。少し確認してからデビンに引き継ぎます。")
        if state == "complete":
            self._topic_status("done", f"达标了结：最好 {climb:.2f}/{target:.2f} 米")
        # 注意：训练中不再自动把话题转 active——paused（手动暂停/卡住挂起）只能由
        # 用户恢复（题：续 / MCP start）或恢复创新高时的 unstuck 解除，否则暂停永远挂不住。
        if isinstance(rnd, int) and rnd >= 0 and last_round is not None and rnd > int(last_round):
            self._event("round", f"爬楼训练进到第 {rnd} 轮，目前最好爬升 {climb:.2f} 米。",
                        f"階段訓練は第{rnd}ラウンドに進みました。")
        self.state["last_status"] = state
        if isinstance(rnd, int) and rnd >= 0:
            self.state["last_round"] = rnd
        _save_state(self.state, self.state_path)

    def _maybe_launch(self, training: dict, active: list[dict]) -> None:
        if not self.cfg.get("auto_restart", True):
            return
        if self._topic_paused:
            # 话题挂起（手动暂停/卡住等人来看）= 不要自动续训，等人发话
            self._stopped_since = None
            return
        if training.get("state") in ("running", "complete"):
            self._stopped_since = None
            return
        now = time.time()
        if self._stopped_since is None:
            self._stopped_since = now
            return
        grace = float(self.cfg.get("stop_grace_sec", 180) or 180)
        if now - self._stopped_since < grace:
            return
        if active:
            self.log("爬楼训练停了，但已有相关 Devin 会话在工作中，不重复呼叫")
            return
        if self._launching:
            return
        cooldown = float(self.cfg.get("launch_cooldown_sec", 3600) or 3600)
        rows = self._launches_today()
        if rows and now - rows[-1] < cooldown:
            return
        if len(rows) >= int(self.cfg.get("max_launches_per_day", 3) or 3):
            self.log("爬楼训练仍停着，但今日自动呼叫 Devin 次数已用完")
            return
        self._launching = True
        self._record_launch()
        threading.Thread(target=self._launch_devin, args=(format_training_status(training),),
                         daemon=True, name="gb-devinwatch-launch").start()

    def _launch_devin(self, status_text: str) -> None:
        if self._topic_paused_fresh():
            self.log("爬楼话题挂起中，取消本次 Devin 续训呼叫")
            self._launching = False
            return
        zh = "四足爬楼训练停住了，我正在叫 Devin 去检查并续训。"
        ja = "階段訓練が止まっているので、デビンに確認と再開を任せます。"
        self._event("launching", zh, ja)
        prompt = build_recovery_prompt(status_text)
        try:
            from swe_cli import DEFAULT_CLI, DEFAULT_CWD, DEFAULT_MODEL, blocked_remaining, run_swe
            remain = blocked_remaining()
            if remain > 0:
                raise RuntimeError(f"Devin 调用熔断中还有 {int(remain)} 秒")
            reply = run_swe(
                prompt,
                cwd=self.swe_cfg.get("cwd", DEFAULT_CWD),
                cli=self.swe_cfg.get("cli", DEFAULT_CLI),
                model=self.swe_cfg.get("model", DEFAULT_MODEL),
                timeout_sec=int(self.swe_cfg.get("timeout_sec", 600) or 600),
                permission_mode=str(self.cfg.get("permission_mode") or "smart"),
            )
            self.log("Devin 爬楼恢复会话回复: " + reply[:1000].replace("\n", " "))
            self._event("launched", "Devin 已经接手爬楼训练，接下来我继续盯进程和日志。",
                        "デビンが訓練を引き継ぎました。私は進行を見続けます。")
        except Exception as e:  # noqa: BLE001
            self.log(f"呼叫 Devin 续训失败: {e}")
            if self._topic_paused_fresh():
                # 呼叫期间用户让暂停了：别再本地兜底拉起
                self.log("爬楼话题挂起中，放弃本地兜底续训")
                return
            # Devin 登录/额度出问题时别让训练一直躺平：仍先按用户要求尝试叫 Devin，
            # 失败后直接用本地后台入口续跑。真正的代码故障留给下一轮 Devin/人工看日志。
            try:
                started = start_training(PRIMARY_PROFILE, self.repo)
            except Exception as start_err:  # noqa: BLE001
                started = {"ok": False, "error": str(start_err)}
            if started.get("ok") and (started.get("started") or started.get("already_running")):
                detail = f"PID {started.get('pid')}" if started.get("pid") else "进程已在跑"
                self._event(
                    "fallback_started",
                    f"Devin 没接上（{str(e)[:50]}），我已直接后台续跑实物四足训练，{detail}。",
                    "デビンは使えませんでしたが、訓練を直接再開しました。",
                )
            else:
                extra = str(started.get("error") or started.get("message") or "未知原因")
                self._event("launch_failed", f"叫 Devin 续训失败了：{str(e)[:60]}；直接启动也没成：{extra[:60]}。",
                            "デビン呼び出しと直接再開の両方に失敗しました。")
        finally:
            self._launching = False


def build_recovery_prompt(status_text: str) -> str:
    return (
        "你是本机 Devin 编程代理。陪玩看守发现四足机器人爬楼梯训练停了。\n"
        "当前看守摘要：" + status_text + "\n\n"
        "请只做这件小任务，别扩展别的工程：\n"
        "1. 先读 E:/code/quadruped-stairs/AGENTS.md 并严格遵守；尤其不要 git commit/push。\n"
        "2. 优先使用 gamebuddy MCP 工具 quadruped_training 查看实物四足训练状态；"
        "如果 MCP 不可用，再手工检查 E:/code/quadruped-stairs/sim/runs 的 "
        "autopilot-quadreal.log、quadreal-r*-train.log 和进程。\n"
        "3. 若确认没有训练进程，优先调用 gamebuddy MCP 工具 quadruped_training_control "
        "action=start 后台续跑实物四足 sim/autopilot_realquad.py；"
        "若启动失败，先根据日志做最小修复后再启动。\n"
        "4. 不要等待训练完成，不要长时间守着；确认进程已启动或已在跑后立即收尾。\n"
        "5. 最后用中文两三句汇报：最新轮次/最好爬升/进程 PID/日志路径。"
    )


def standalone_main() -> int:
    """ts-assistant 拉起的轻量常驻看守入口（无 tkinter/TTS 依赖）。

    事件能推到 8796 时由游戏陪玩本体播报；陪玩不在线也不影响自动呼叫 Devin。
    与陪玩本体里的看守线程用命名互斥协调，谁拿到谁扫，另一方待命接管。
    """
    try:
        import config as app_config
        cfg = app_config.load()
    except Exception as e:  # noqa: BLE001
        print(f"devinwatch config load failed: {e}", file=sys.stderr)
        cfg = {}
    dw = cfg.get("devin_watch") or {}
    if not dw.get("enabled", True):
        return 0
    log_path = APP_DIR / "devinwatch.log"

    def log(msg: str) -> None:
        line = time.strftime("[%Y-%m-%d %H:%M:%S] ") + str(msg) + "\n"
        try:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass

    watch = DevinWatchdog(
        cfg.get("devin_watch", {}),
        cfg.get("swe", {}),
        emit=push_say_to_game_buddy,
        log=log,
        app_cfg=cfg,
    )
    try:
        watch.loop()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(standalone_main())
