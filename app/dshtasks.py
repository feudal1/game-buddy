"""陪玩 AI 派遣 DeepSeek Harness（<dsh> 标签）+ 中转 AI 选话题（2026-12-16）。

用户决定：
  - 普通对话不接触 DSH 话题表；
  - 单独一个「中转 AI」从 DSH 已有会话里挑相关话题续聊，挑不到就新建；
  - 执行用 DSH，不再用 OpenCode。

流程：
  1. 陪玩 AI 回复里带 <dsh>任务描述</dsh>（标签不进字幕）。
  2. 后台线程调用中转 AI（chat-proxy plainCompletion），给它一份精简的
     DSH 话题目录（标题 / 最近活跃 / 最后一轮问答摘要），让它选编号或新建。
  3. 启动 `dsh acp --patch dsh_acp_patch.yml`，用 ACP 协议
     session/resume（已有话题，含网页里建的 standard 会话）或 session/new，
     再 session/prompt 拿到最终中文正文。
  4. 结果经 devin_done（worker=dsh）回陪玩 AI 用口语转述；来源是 QQ 私聊时
     由陪玩主进程另外推回 QQ（reply_ctx 不在这里处理）。

为什么不用 headless：`dsh headless` 的 one-shot runner 拒绝
agentPreset=standard 的会话（网页会话都是 standard），只能新建；ACP 可以
resume 这些会话。话题目录由 `dsh_topics.mjs` 直接从会话文件读（网页/ACP
建的都能看到），不依赖 session_projcache。
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

TAG_RE = re.compile(r"<dsh>(.*?)</dsh>", re.S | re.I)
LEGACY_TAG_RE = re.compile(r"<opencode>(.*?)</opencode>", re.S | re.I)
MAX_CONCURRENT = 2
DEFAULT_CWD = "E:/code"
DEFAULT_DSH_BIN = "E:/code/ts-assistant/node_modules/@deepseek-ai/dsh/lib/bin.js"
APP_DIR = Path(__file__).resolve().parent
DEFAULT_PATCH = str(APP_DIR / "dsh_acp_patch.yml")
DEFAULT_TOPIC_HELPER = APP_DIR / "dsh_topics.mjs"
DEFAULT_TIMEOUT_SEC = 1800
DEFAULT_TOPIC_LIMIT = 30
DEFAULT_TOPIC_CHARS = 160
FEUDAL3D_LOCAL_LINK = "http://192.168.1.230:5173/feudal3d?project="
FEUDAL3D_LOCAL_LINK_HINT = (
    "\n附：如果用户要的是本机 Feudal3D 模型/项目的可打开链接，除了远端 Gitee 仓库，"
    "再给一条局域网可直接打开的链接：\n"
    f"{FEUDAL3D_LOCAL_LINK}<URL 编码后的 .f3d.json 绝对路径>\n"
    "（工作助手 5173 的 Feudal3D 页，本机常开；当前 WLAN IP 192.168.1.230，"
    "变了用 ipconfig 查 WLAN IPv4；路径用 encodeURIComponent 编码；"
    "模型文件在 E:\\code\\feudal3d 里自己找。同机看也可以用 "
    "http://localhost:5173/feudal3d?project=...。）\n"
)

# 本机 chat-proxy 别掺和系统代理
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_active = 0
_active_lock = threading.Lock()
_tasks_lock = threading.Lock()
_tasks: list[dict] = []


class SessionBusy(RuntimeError):
    """选中的 DSH 会话被占用/写不进去，调用方应改新建会话。"""


class _AcpError(RuntimeError):
    """DSH ACP 返回的 JSON-RPC error。"""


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
    # 任务放最前：DSH 的会话标题会从第一句生成，话题目录里才认得出这件事。
    return (
        task.strip() + "\n\n"
        "（你是本机的 DeepSeek Harness 代理。用户的游戏陪玩 AI 把上面这件事委派给你，"
        "它自己动不了手，你是它的后台执行者。什么活都归你：改/查代码仓库、跑命令、"
        "联网搜资料（arXiv、网页、文档）、读文件、装机、算数据、盯进度，都在范围内；"
        "需要哪个 skill 自己挑，别问它有没有。任务可能没说清在哪个仓库/哪个文件——"
        "那些你自己去 `E:\\code` 里找。）\n\n"
        "要求：\n"
        "1. 先读 `E:\\code\\AGENTS.md` 的仓库总表，判断该进哪个子仓库，再读那个仓库的 AGENTS.md "
        "并严格遵守（尤其各仓库 git 提交/推送规矩）。找不到就按关键词全局搜，别反问。\n"
        "2. 只做任务范围内的事，别扩展别的工程。\n"
        "3. 能在本机查证/做到的先做，别把需要用户确认的事留给用户。\n"
        "4. 自己完成，不要再把任务转派给 OpenCode 或其他代理。\n"
        "5. 做完把结果写成中文一两段口语（会由陪玩 AI 原样转述给用户，所以要有结论、"
        "说清做了什么、还需不需要后续；别用 markdown 列表，别只回「已处理」）。\n"
        + FEUDAL3D_LOCAL_LINK_HINT
    )


def build_resume_prompt(task: str) -> str:
    # 同上：任务在最前，话题目录的「最近一问」才是真正的任务。
    return (
        task.strip() + "\n\n"
        "（陪玩 AI 从 QQ/别的入口转来这条新任务，接着这个会话已有的话题做，别重复开场。"
        "优先直接用本会话里已有的信息回答，不要重复搜索/验证；需要动手时再动手。"
        "在这个会话里自己完成，不要再转派给 OpenCode；做完用中文一两段口语给结论，"
        "说清结果/链接/做了什么/还要不要后续；别用 markdown 列表，别只回「已处理」。）"
        + FEUDAL3D_LOCAL_LINK_HINT
    )


# ---------------------------------------------------------------- DSH 话题目录

def _dsh_home(home: str | None = None) -> Path:
    if home:
        return Path(home)
    raw = os.environ.get("DSH_HOME", "").strip()
    return Path(raw) if raw else Path.home() / ".dsh"


def _squash(text, limit: int = DEFAULT_TOPIC_CHARS) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if limit > 0 and len(s) > limit:
        return s[:limit] + "…"
    return s


def _read_topics_via_node(cwd: str = DEFAULT_CWD, limit: int = DEFAULT_TOPIC_LIMIT,
                          home: str | None = None) -> list[dict]:
    """调 dsh_topics.mjs 扫 DSH 会话文件，返回话题列表（不含缓存）。"""
    node = shutil.which("node") or shutil.which("node.exe") or "node"
    helper = DEFAULT_TOPIC_HELPER
    if not helper.is_file():
        raise RuntimeError(f"找不到 DSH 话题脚本：{helper}")
    env = os.environ.copy()
    if home:
        env["DSH_HOME"] = str(home)
    try:
        proc = subprocess.run(
            [str(node), str(helper), str(cwd), str(max(1, int(limit)))],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, env=env,
            creationflags=(subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("读取 DSH 话题超时（>60s）") from exc
    except OSError as exc:
        raise RuntimeError(f"读取 DSH 话题失败：{exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"读取 DSH 话题失败：{(proc.stderr or proc.stdout)[-300:]}")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise RuntimeError(f"DSH 话题脚本回了非 JSON：{(proc.stdout or '')[:200]}") from exc
    rows = data.get("topics") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    for t in rows:
        if not isinstance(t, dict):
            continue
        sid = str(t.get("id") or "").strip()
        title = str(t.get("title") or "").strip()
        if not sid or not title:
            continue
        out.append({
            "id": sid,
            "title": title,
            "cwd": str(t.get("cwd") or ""),
            "last_prompt_at": float(t.get("last_prompt_at") or 0),
            "prompt": str(t.get("prompt") or ""),
            "response": str(t.get("response") or ""),
        })
    return out


def list_dsh_topics(cwd: str = DEFAULT_CWD, limit: int = DEFAULT_TOPIC_LIMIT,
                    home: str | None = None) -> list[dict]:
    """列同工作区的已有 DSH 话题（按最近活跃排序）。"""
    topics = _read_topics_via_node(cwd, limit, home)
    topics.sort(key=lambda t: t["last_prompt_at"], reverse=True)
    return topics[: max(0, int(limit or DEFAULT_TOPIC_LIMIT))]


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
    empty = {"session_id": "", "index": 0, "title": "", "reason": ""}
    if topics is None:
        try:
            topics = list_dsh_topics(cwd=cwd, limit=limit, home=home)
        except Exception as exc:  # noqa: BLE001
            log(f"DSH 中转读话题失败，改新建：{exc}")
            topics = []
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


# ---------------------------------------------------------------- 凭据 / DSH ACP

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
    """DSH ACP 的 credentials 插件没捞到 ref 时，退回 OpenCode 登录态。"""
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
    # 派遣任务完全自动，不弹审批
    env["DSH_PERMISSION_MODE"] = "danger-full-access"
    return env


def _is_session_unavailable(text: str) -> bool:
    low = text.lower()
    return any(k in low for k in (
        "already active", "already owned", "sessionalreadyowned",
        "not resumable", "unknown session", "does not exist", "not found",
    ))


class _AcpClient:
    """一次性 dsh acp stdio 客户端：initialize → resume/new → prompt → close。"""

    def __init__(self, node: str, dsh_bin: str, patch: str, cwd: str,
                 timeout_sec: int, home: str | None, log=print):
        self.cwd = str(cwd)
        self.log = log
        self._deadline = time.time() + max(30, int(timeout_sec))
        cmd = [str(node), str(dsh_bin), "acp", "--patch", str(patch)]
        self.proc = subprocess.Popen(
            cmd, cwd=self.cwd, env=_dsh_env(home), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", bufsize=1,
            creationflags=(subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0),
        )
        self._q: queue.Queue = queue.Queue()
        self._err: deque[str] = deque(maxlen=40)
        self._next_id = 0
        self._chunks: list[str] = []
        self._summaries: list[str] = []
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()
        self._request("initialize", {
            "protocolVersion": 1,
            "clientInfo": {"name": "game-buddy-dsh", "version": "1.0"},
            "capabilities": {},
        }, timeout=60)

    def _pump_stdout(self) -> None:
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if line:
                    self._q.put(line)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._q.put(None)

    def _pump_stderr(self) -> None:
        try:
            for line in self.proc.stderr:
                line = line.strip()
                if line:
                    self._err.append(line[:400])
        except Exception:  # noqa: BLE001
            pass

    def _remaining(self) -> float:
        return max(1.0, self._deadline - time.time())

    def _write(self, obj: dict) -> None:
        if self.proc.stdin is None:
            raise RuntimeError("DSH ACP stdin 已关闭")
        try:
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except OSError as exc:
            raise RuntimeError(f"写 DSH ACP 请求失败：{exc}") from exc

    def _request(self, method: str, params: dict, *, timeout: float | None = None) -> dict:
        self._next_id += 1
        rid = self._next_id
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        end = time.time() + (float(timeout) if timeout else self._remaining())
        while time.time() < end:
            try:
                raw = self._q.get(timeout=min(0.5, max(0.05, end - time.time())))
            except queue.Empty:
                if self.proc.poll() is not None:
                    raise RuntimeError(
                        f"DSH ACP 提前退出（{self.proc.returncode}）：{' | '.join(self._err)[-500:]}")
                continue
            if raw is None:
                raise RuntimeError(f"DSH ACP 已退出：{' | '.join(self._err)[-500:]}")
            try:
                msg = json.loads(raw)
            except ValueError:
                self._err.append(raw[:300])
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == rid and ("result" in msg or "error" in msg):
                if "error" in msg:
                    err = msg.get("error") or {}
                    text = str(err.get("message") if isinstance(err, dict) else err)
                    raise _AcpError(text)
                res = msg.get("result")
                return res if isinstance(res, dict) else {}
            if "id" in msg and msg.get("method"):
                self._server_request(msg)
                continue
            if msg.get("method") == "session/update":
                self._handle_update(msg)
        raise RuntimeError(f"DSH ACP 等待 {method} 超时")

    def _server_request(self, msg: dict) -> None:
        if msg.get("method") == "session/request_permission":
            params = msg.get("params") or {}
            options = params.get("options") if isinstance(params, dict) else None
            options = options if isinstance(options, list) else []
            pick = None
            for kind in ("allow_once", "allow_always", "allow"):
                for opt in options:
                    if isinstance(opt, dict) and str(opt.get("kind") or "") == kind:
                        pick = opt
                        break
                if pick:
                    break
            if pick is None:
                for opt in options:
                    if isinstance(opt, dict) and str(opt.get("kind") or "").startswith("allow"):
                        pick = opt
                        break
            outcome = ({"outcome": "selected", "optionId": pick.get("optionId")}
                       if pick else {"outcome": "cancelled"})
            self._write({"jsonrpc": "2.0", "id": msg.get("id"),
                         "result": {"outcome": outcome}})
            return
        # 其它 server request 不支持；回错误别卡住
        self._write({"jsonrpc": "2.0", "id": msg.get("id"),
                     "error": {"code": -32601, "message": "not supported"}})

    def _handle_update(self, msg: dict) -> None:
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return
        update = params.get("update") or {}
        if not isinstance(update, dict):
            return
        if update.get("sessionUpdate") == "agent_message_chunk":
            content = update.get("content") or {}
            if isinstance(content, dict) and content.get("type") == "text":
                self._chunks.append(str(content.get("text") or ""))
        elif update.get("sessionUpdate") == "tool_call":
            title = str(update.get("title") or update.get("toolCallId") or "")
            if title:
                self._summaries.append(title[:80])

    def new_session(self) -> str:
        res = self._request("session/new", {"cwd": self.cwd, "mcpServers": []})
        sid = str(res.get("sessionId") or "")
        if not sid:
            raise RuntimeError(f"DSH ACP 没给会话 id：{str(res)[:200]}")
        return sid

    def resume_session(self, session_id: str) -> None:
        self._request("session/resume", {
            "sessionId": session_id, "cwd": self.cwd, "mcpServers": [],
        })

    def prompt(self, session_id: str, text: str) -> str:
        self._chunks = []
        self._summaries = []
        res = self._request("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": text}],
        })
        reply = "".join(self._chunks).strip()
        if not reply:
            stop = str(res.get("stopReason") or "")
            raise RuntimeError(f"DSH 做完了但没有文字总结（会话 {session_id}，stopReason={stop or '?'}）")
        return reply

    def close_session(self, session_id: str) -> None:
        if not session_id:
            return
        try:
            self._request("session/close", {"sessionId": session_id}, timeout=30)
        except Exception:  # noqa: BLE001 - 关会话失败不影响结果
            pass

    def close(self) -> None:
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                self.proc.kill()
            except Exception:  # noqa: BLE001
                pass


def run_dsh_task(task: str, *, session_id: str = "", cwd: str = DEFAULT_CWD,
                 dsh_bin: str = DEFAULT_DSH_BIN, patch: str = "", node: str = "",
                 timeout_sec: int = DEFAULT_TIMEOUT_SEC, log=print,
                 home: str | None = None) -> tuple[str, str]:
    """跑一次 DSH ACP（resume 或新建），返回（最终中文正文, session id）。"""
    task = (task or "").strip()
    if not task:
        raise RuntimeError("任务为空")
    node = node or shutil.which("node") or shutil.which("node.exe") or "node"
    dsh_bin = str(dsh_bin or DEFAULT_DSH_BIN)
    if not Path(dsh_bin).is_file():
        raise RuntimeError(f"找不到 DSH 入口：{dsh_bin}")
    patch_path = str(patch or DEFAULT_PATCH)
    if not Path(patch_path).is_file():
        raise RuntimeError(f"找不到 DSH ACP patch：{patch_path}")
    prompt = build_resume_prompt(task) if session_id else build_dispatch_prompt(task)
    started = time.time()
    client = None
    sid = ""
    try:
        client = _AcpClient(node, dsh_bin, patch_path, cwd, timeout_sec, home, log)
        if session_id:
            try:
                client.resume_session(session_id)
                sid = session_id
                log(f"DSH ACP 续聊会话 {session_id}")
            except _AcpError as exc:
                if _is_session_unavailable(str(exc)):
                    raise SessionBusy(str(exc)) from exc
                raise
        else:
            sid = client.new_session()
            log(f"DSH ACP 新建会话 {sid}")
        reply = client.prompt(sid, prompt)
        log(f"DSH 回复 {len(reply)} 字（会话 {sid}，{time.time() - started:.1f}s）")
        return reply, sid
    finally:
        if client is not None:
            client.close_session(sid)
            client.close()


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
        try:
            topics = list_dsh_topics(cwd=cwd, home=home,
                                     limit=int(cfg.get("topics_limit") or DEFAULT_TOPIC_LIMIT))
        except Exception as exc:  # noqa: BLE001
            log(f"DSH 中转读话题失败，改新建：{exc}")
            topics = []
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
