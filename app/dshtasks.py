"""陪玩 AI 派遣 DeepSeek Harness（<dsh> 标签）+ 中转 AI 选话题（2026-12-16）。

用户决定：
  - 普通对话不接触 DSH 话题表；
  - 单独一个「中转 AI」从 DSH 已有会话里挑相关话题续聊，挑不到就新建；
  - 执行用 DSH（headless profile），不再用 OpenCode。

流程：
  1. 陪玩 AI 回复里带 <dsh>任务描述</dsh>（标签不进字幕）。
  2. 后台线程调用中转 AI（chat-proxy plainCompletion），给它一份精简的
     DSH 话题目录（标题 / 最近活跃 / 最后一轮问答摘要），让它选编号或新建。
  3. 跑 `dsh headless --patch dsh_headless_patch.yml --json [--session-id id] <prompt>`，
     解析 NDJSON 里最后的 {"type":"final","text":...}。
  4. 结果经 devin_done（worker=dsh）回陪玩 AI 用口语转述；来源是 QQ 私聊时
     由陪玩主进程另外推回 QQ（reply_ctx 不在这里处理）。

话题目录读的是 DSH 的 projection cache（storages/session_projcache），不拆
会话 zstd 全文；一轮只有几千字，成本很低。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

TAG_RE = re.compile(r"<dsh>(.*?)</dsh>", re.S | re.I)
LEGACY_TAG_RE = re.compile(r"<opencode>(.*?)</opencode>", re.S | re.I)
MAX_CONCURRENT = 2
DEFAULT_CWD = "E:/code"
DEFAULT_DSH_BIN = "E:/code/ts-assistant/node_modules/@deepseek-ai/dsh/lib/bin.js"
APP_DIR = Path(__file__).resolve().parent
DEFAULT_PATCH = str(APP_DIR / "dsh_headless_patch.yml")
DEFAULT_TIMEOUT_SEC = 1800
DEFAULT_TOPIC_LIMIT = 30
DEFAULT_TOPIC_CHARS = 160

# 本机 chat-proxy 别掺和系统代理
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_active = 0
_active_lock = threading.Lock()
_tasks_lock = threading.Lock()
_tasks: list[dict] = []


class SessionBusy(RuntimeError):
    """选中的 DSH 会话被占用/写不进去，调用方应改新建会话。"""


# ---------------------------------------------------------------- 标签 / 提示词

def extract_dsh_tasks(reply: str) -> tuple[str, list[str]]:
    """拆出 <dsh> 标签（兼容旧的 <opencode> 标签）；返回（干净回复, 任务列表）。"""
    tasks = [t.strip() for t in TAG_RE.findall(reply or "") if t.strip()]
    tasks += [t.strip() for t in LEGACY_TAG_RE.findall(reply or "") if t.strip()]
    clean = TAG_RE.sub("", reply or "")
    clean = LEGACY_TAG_RE.sub("", clean)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, tasks


def build_dispatch_prompt(task: str) -> str:
    return (
        "你是本机的 DeepSeek Harness 代理。用户的游戏陪玩 AI 在对话里把下面这件事委派给你，"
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
        "3. 能在本机查证/做到的先做，别把需要用户确认的事留给用户。\n"
        "4. 自己完成，不要再把任务转派给 OpenCode 或其他代理。\n"
        "5. 做完把结果写成中文一两段口语（会由陪玩 AI 原样转述给用户，所以要有结论、"
        "说清做了什么、还需不需要后续；别用 markdown 列表，别只回「已处理」）。\n"
    )


def build_resume_prompt(task: str) -> str:
    return (
        "（陪玩 AI 从 QQ/别的入口转来一条新任务，接着这个会话已有的话题做，别重复开场）\n"
        + task.strip() + "\n\n"
        "要求：在这个会话里自己完成，不要再转派给 OpenCode；做完用中文一两段口语给结论，"
        "说清结果/链接/做了什么/还要不要后续；别用 markdown 列表，别只回「已处理」。"
    )


# ---------------------------------------------------------------- DSH 话题目录

def _dsh_home(home: str | None = None) -> Path:
    if home:
        return Path(home)
    raw = os.environ.get("DSH_HOME", "").strip()
    return Path(raw) if raw else Path.home() / ".dsh"


def _same_dir(a, b) -> bool:
    if not a or not b:
        return False
    try:
        na = os.path.normcase(os.path.normpath(os.path.abspath(os.path.expanduser(str(a)))))
        nb = os.path.normcase(os.path.normpath(os.path.abspath(os.path.expanduser(str(b)))))
    except (OSError, ValueError):
        return False
    return na == nb


def _squash(text, limit: int = DEFAULT_TOPIC_CHARS) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if limit > 0 and len(s) > limit:
        return s[:limit] + "…"
    return s


def list_dsh_topics(cwd: str = DEFAULT_CWD, limit: int = DEFAULT_TOPIC_LIMIT,
                    home: str | None = None) -> list[dict]:
    """读 DSH projection cache，列同工作区的已有话题（按最近活跃排序）。

    只列主会话：id 需是 `session-...`（DSH 子代理会话 id 是裸 uuid，且没有标题），
    没有标题或还是空白的会话也跳过。
    """
    cache_dir = _dsh_home(home) / "storages" / "session_projcache" / "sessions"
    if not cache_dir.is_dir():
        return []
    out: list[dict] = []
    for path in cache_dir.glob("*.json"):
        sid = path.stem
        if not sid.startswith("session-"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        record = data.get("record") if isinstance(data, dict) else None
        if not isinstance(record, dict):
            continue
        ident = record.get("identity") or {}
        if not _same_dir(ident.get("cwd"), cwd):
            continue
        rows = record.get("rows") or {}
        title = str(((rows.get("title") or {}).get("val")) or "").strip()
        if not title:
            continue
        meta = ((rows.get("sessionListMetadata") or {}).get("val")) or {}
        if not isinstance(meta, dict):
            meta = {}
        if meta.get("blank"):
            continue
        try:
            last_at = float(meta.get("lastPromptAt") or ident.get("createdAt") or 0)
        except (TypeError, ValueError):
            last_at = 0.0
        outline = (((rows.get("turnOutline") or {}).get("val")) or {}).get("turns") or []
        last = outline[-1] if isinstance(outline, list) and outline else {}
        if not isinstance(last, dict):
            last = {}
        out.append({
            "id": sid,
            "title": title,
            "cwd": str(ident.get("cwd") or ""),
            "last_prompt_at": last_at,
            "prompt": _squash(last.get("prompt")),
            "response": _squash(last.get("response")),
        })
    out.sort(key=lambda t: t["last_prompt_at"], reverse=True)
    return out[: max(0, int(limit or DEFAULT_TOPIC_LIMIT))]


def format_topics_for_prompt(topics: list[dict]) -> str:
    lines: list[str] = []
    for i, t in enumerate(topics, 1):
        when = (time.strftime("%m-%d %H:%M", time.localtime(t["last_prompt_at"] / 1000.0))
                if t.get("last_prompt_at") else "-")
        lines.append(f"[{i}] {t['title']} · 最近 {when}")
        if t.get("prompt"):
            lines.append(f"    最近一问：{t['prompt']}")
        if t.get("response"):
            lines.append(f"    最近一答：{t['response']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 中转 AI

def _plain_completion(chat_url: str, *, provider: str = "", model: str = "",
                      messages: list[dict], timeout: float = 45.0) -> str:
    if not chat_url:
        raise RuntimeError("chat_url 为空")
    body: dict = {
        "messages": messages,
        "plainCompletion": True,
        "noMemoryInject": True,
        "disableTools": True,
        "chatSessionKey": "game-buddy-router",
        "reasoning_effort": "none",
    }
    if provider:
        body["provider"] = provider
    if model:
        body["model"] = model
    req = urllib.request.Request(
        chat_url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    reply = str((data or {}).get("reply") or "").strip()
    if not reply:
        raise RuntimeError(f"chat-proxy 空回复：{str(data)[:200]}")
    return reply


def pick_dsh_topic(task: str, *, chat_url: str, provider: str = "", model: str = "",
                   topics: list[dict] | None = None, cwd: str = DEFAULT_CWD,
                   home: str | None = None, limit: int = DEFAULT_TOPIC_LIMIT,
                   timeout: float = 45.0, log=print) -> dict:
    """中转 AI：从已有 DSH 话题里挑一个编号，或 0=新建。返回选中项（含 session_id）。"""
    if topics is None:
        topics = list_dsh_topics(cwd=cwd, limit=limit, home=home)
    empty = {"session_id": "", "index": 0, "title": "", "reason": ""}
    if not topics:
        return {**empty, "reason": "没有可续的 DSH 话题"}
    if not chat_url:
        return {**empty, "reason": "没配置 chat-proxy，新建"}
    catalog = format_topics_for_prompt(topics)
    system = (
        "你是 AI 陪玩的中转员。陪玩 AI 把一件需要动手的任务转给你，你只负责挑一个 "
        "DeepSeek Harness 的已有会话（话题）让它接着做，或者新建会话。"
        "你不需要自己完成任务，也没看到陪玩和用户的对话。\n\n"
        "已有会话目录（编号 | 标题 | 最近活跃；下面是该会话最后一轮问/答摘要）：\n"
        f"{catalog}\n\n"
        "编号 0 = 新建会话。判断规则：\n"
        "- 只有标题或最后一轮内容明确属于同一件事/同一个话题时，才选那个编号；"
        "话题不同、拿不准、或目录为空时选 0。\n"
        "- 不要把新任务硬塞进只是词面沾边的会话。\n"
        "只输出 JSON：{\"pick\": 编号, \"reason\": \"不超过 30 字的理由\"}，不要别的文字。"
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"任务：{task.strip()}"},
    ]
    try:
        raw = _plain_completion(chat_url, provider=provider, model=model,
                                messages=messages, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 选题失败就新建，别挡任务
        log(f"DSH 中转选题失败，改新建：{exc}")
        return {**empty, "reason": f"选题失败：{str(exc)[:60]}"}
    pick = 0
    reason = ""
    m = re.search(r"\{.*\}", raw, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            p = data.get("pick")
            if isinstance(p, str) and p.strip().lstrip("+-").isdigit():
                p = int(p.strip())
            if isinstance(p, (int, float)) and not isinstance(p, bool):
                pick = int(p)
            reason = str(data.get("reason") or "")[:80]
        except (ValueError, TypeError, AttributeError):
            pick = 0
    if 1 <= pick <= len(topics):
        t = topics[pick - 1]
        return {"session_id": t["id"], "index": pick, "title": t["title"],
                "reason": reason or "相关"}
    return {**empty, "reason": reason or "新建会话"}


# ---------------------------------------------------------------- DSH 进程

def _load_dsh_refs(home: str | None = None) -> dict[str, str]:
    path = _dsh_home(home) / ".credentials.yaml"
    if not path.is_file():
        return {}
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        refs = data.get("refs") if isinstance(data, dict) else {}
        return {str(k): str(v) for k, v in (refs or {}).items() if v}
    except ImportError:
        refs: dict[str, str] = {}
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r"^\s{2}([A-Za-z0-9_]+):\s*(.+?)\s*$", line)
                if m:
                    refs[m.group(1)] = m.group(2).strip().strip("'\"")
        except OSError:
            pass
        return refs
    except Exception:  # noqa: BLE001 - 读凭据失败交给环境变量
        return {}


def _opencode_auth_key() -> str:
    """DSH headless 的 credentials 插件没捞到 ref 时，退回 OpenCode 登录态。"""
    p = Path.home() / ".local" / "share" / "opencode" / "auth.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        entry = data.get("opencode-go") if isinstance(data, dict) else None
        return str((entry or {}).get("key") or "").strip() if isinstance(entry, dict) else ""
    except (OSError, ValueError):
        return ""


def _dsh_env(home: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for key, value in _load_dsh_refs(home).items():
        if value and not env.get(key):
            env[key] = value
    if not env.get("OPENCODE_API_KEY"):
        key = _opencode_auth_key()
        if key:
            env["OPENCODE_API_KEY"] = key
    return env


def run_dsh_task(task: str, *, session_id: str = "", cwd: str = DEFAULT_CWD,
                 dsh_bin: str = DEFAULT_DSH_BIN, patch: str = "", node: str = "",
                 timeout_sec: int = DEFAULT_TIMEOUT_SEC, log=print,
                 home: str | None = None) -> tuple[str, str]:
    """跑一次 DSH headless（resume 或新建），返回（最终中文正文, session id）。"""
    task = (task or "").strip()
    if not task:
        raise RuntimeError("任务为空")
    node = node or shutil.which("node") or shutil.which("node.exe") or "node"
    dsh_bin = str(dsh_bin or DEFAULT_DSH_BIN)
    if not Path(dsh_bin).is_file():
        raise RuntimeError(f"找不到 DSH 入口：{dsh_bin}")
    patch_path = str(patch or DEFAULT_PATCH)
    if not Path(patch_path).is_file():
        raise RuntimeError(f"找不到 DSH headless patch：{patch_path}")
    prompt = build_resume_prompt(task) if session_id else build_dispatch_prompt(task)
    cmd = [str(node), dsh_bin, "headless", "--patch", patch_path, "--json"]
    if session_id:
        cmd += ["--session-id", session_id]
    cmd.append(prompt)
    started = time.time()
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd), env=_dsh_env(home), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=max(30, int(timeout_sec)),
            creationflags=(subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"DSH 任务超时（>{int(timeout_sec)} 秒，会话 {session_id or '新会话'}）") from exc
    except OSError as exc:
        raise RuntimeError(f"启动 DSH 失败：{exc}") from exc

    session_out = session_id
    final = ""
    err = ""
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        typ = ev.get("type")
        if typ == "session":
            session_out = str(ev.get("sessionId") or session_out)
        elif typ == "final":
            final = str(ev.get("text") or "")
        elif typ == "status" and ev.get("phase") == "turn_end":
            reason = ev.get("reason") or {}
            if isinstance(reason, dict) and reason.get("kind") == "error":
                e = reason.get("error") or {}
                err = str(e.get("message") if isinstance(e, dict) else e) or "未知错误"
        elif typ == "error":
            err = str(ev.get("message") or ev.get("error") or "未知错误")
    if not final and not err:
        tail = (proc.stderr or proc.stdout or "").strip()
        err = tail[-400:] if tail else f"退出码 {proc.returncode}"
    if err:
        text = f"{err} {proc.stderr or ''} {proc.stdout or ''}"
        low = text.lower()
        if "already owned" in low or "sessionalreadyowned" in low:
            raise SessionBusy(f"DSH 会话 {session_id} 正在被占用：{err[:200]}")
        if session_id and ("not found" in low or "不存在" in text):
            raise SessionBusy(f"DSH 会话 {session_id} 不存在：{err[:200]}")
        raise RuntimeError(f"DSH 任务失败：{err[:300]}")
    if proc.returncode != 0:
        raise RuntimeError(f"DSH 退出码 {proc.returncode}：{(proc.stderr or '')[-300:]}")
    if not final.strip():
        raise RuntimeError(f"DSH 做完了但没有文字总结（会话 {session_out}）")
    log(f"DSH 回复 {len(final)} 字（会话 {session_out}，{time.time() - started:.1f}s）")
    return final.strip(), session_out


# ---------------------------------------------------------------- 后台派遣

def active_count() -> int:
    with _active_lock:
        return _active


def recent_tasks(limit: int = 10) -> list[dict]:
    with _tasks_lock:
        return [dict(t) for t in _tasks[-limit:]]


def _pick_and_run(task: str, cfg: dict, log=print) -> tuple[str, str]:
    cfg = cfg or {}
    cwd = str(cfg.get("cwd") or DEFAULT_CWD)
    home = cfg.get("dsh_home") or None
    session_id = ""
    if cfg.get("router", True):
        topics = list_dsh_topics(cwd=cwd, home=home,
                                 limit=int(cfg.get("topics_limit") or DEFAULT_TOPIC_LIMIT))
        chosen = pick_dsh_topic(
            task, chat_url=str(cfg.get("chat_url") or ""),
            provider=str(cfg.get("router_provider") or ""),
            model=str(cfg.get("router_model") or ""),
            topics=topics, cwd=cwd, home=home, log=log,
        )
        session_id = str(chosen.get("session_id") or "")
        if session_id:
            log(f"DSH 中转选了话题 [{chosen.get('index')}] {chosen.get('title')}"
                f"（{session_id}）：{chosen.get('reason')}")
        else:
            log(f"DSH 中转新建会话：{chosen.get('reason') or '没有相关话题'}")
    kwargs = dict(
        cwd=cwd,
        dsh_bin=str(cfg.get("dsh_bin") or DEFAULT_DSH_BIN),
        patch=str(cfg.get("patch") or DEFAULT_PATCH),
        node=str(cfg.get("node") or ""),
        timeout_sec=int(cfg.get("task_timeout_sec") or DEFAULT_TIMEOUT_SEC),
        log=log,
        home=home,
    )
    if session_id:
        try:
            return run_dsh_task(task, session_id=session_id, **kwargs)
        except SessionBusy as exc:
            log(f"{exc}，改新建会话")
    return run_dsh_task(task, session_id="", **kwargs)


def run_dsh_routed_task(task: str, cfg: dict | None = None, log=print) -> str:
    """同步跑一次「中转选题 → DSH」，返回最终正文（MCP 工具用）。"""
    reply, _sid = _pick_and_run((task or "").strip(), cfg or {}, log=log)
    return reply


def launch_dsh_task(task: str, on_done, cfg: dict | None = None,
                    log=print) -> tuple[bool, str]:
    """后台跑一个 DSH 任务；on_done(task, ok, result_text)。"""
    global _active
    task = (task or "").strip()
    if not task:
        return False, "任务描述为空"
    with _active_lock:
        if _active >= MAX_CONCURRENT:
            return False, f"已有 {MAX_CONCURRENT} 个 DSH 任务在跑，等它们先做完"
        _active += 1
    rec = {"task": task, "started_at": time.time(), "status": "running",
           "reply": "", "worker": "dsh", "session_id": ""}
    with _tasks_lock:
        _tasks.append(rec)
        del _tasks[:-20]

    def work() -> None:
        global _active
        try:
            reply, sid = _pick_and_run(task, cfg or {}, log=log)
            rec["status"] = "done"
            rec["reply"] = reply
            rec["session_id"] = sid
            log(f"DSH 派遣任务完成: {task[:60]} → {reply[:200]}")
            on_done(task, True, reply)
        except Exception as exc:  # noqa: BLE001
            rec["status"] = "failed"
            rec["reply"] = str(exc)
            log(f"DSH 派遣任务失败: {task[:60]} → {exc}")
            on_done(task, False, str(exc))
        finally:
            with _active_lock:
                _active -= 1

    threading.Thread(target=work, daemon=True, name="gb-dsh-task").start()
    return True, ""
