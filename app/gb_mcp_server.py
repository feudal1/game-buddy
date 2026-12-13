"""gamebuddy MCP 服务器（stdio）：把陪玩的实时游戏状态暴露给 ZCode 会话。

由 ZCode 通过 workspace 根目录的 .mcp.json 拉起（每次会话一个进程，stdin EOF 退出）。
只读文件，不依赖陪玩应用活着：GTA5/L4D2 读状态 JSON，巡视记录读 autoshots/history.json；
MHW 是内存直读没有状态文件，这里看不到（返回说明）。

工具：
  game_state   当前在线游戏的战况摘要 + 原始 JSON
  recent_shots 最近 N 条自动巡视记录（时间/台词/战况）
  latest_shot  最新一张巡视截图（MCP image 内容）+ 台词
  devin_progress 本机 Devin 会话进度 + 四足爬楼训练摘要
  quadruped_training(_control) 查/后台启动四足爬楼梯训练
  opencode_task  把任务派给本机 OpenCode（opencode-dashboard 8819）并等结果
  music_state/music_cmd 听歌房音乐
  mari_sticker   画一张伊落玛丽表情包（本机 Krea 2）

协议：MCP stdio（换行分隔 JSON-RPC 2.0），手写实现零第三方依赖。
"""
from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

SERVER_INFO = {"name": "gamebuddy", "version": "1.0.0"}

# MCP stdio 按 UTF-8 走；Windows Python 默认 cp936 会让 Devin 端按 UTF-8 读时炸解码。
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _cfg() -> dict:
    import config as cfgmod

    return cfgmod.load()


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _state_files() -> list[tuple[str, Path | None]]:
    cfg = _cfg()
    out: list[tuple[str, Path | None]] = [("l4d2", None), ("gta5", None), ("re4", None)]
    if cfg.get("state_file"):
        out[0] = ("l4d2", Path(cfg["state_file"]))
    gta5 = cfg.get("gta5") or {}
    if gta5.get("state_file"):
        out[1] = ("gta5", Path(gta5["state_file"]))
    re4 = cfg.get("re4") or {}
    if re4.get("state_file"):
        out[2] = ("re4", Path(re4["state_file"]))
    return out


def tool_game_state(_: dict) -> list[dict]:
    from aiclient import state_summary_for

    lines: list[str] = []
    raw: dict[str, dict] = {}
    for game, path in _state_files():
        if path is None:
            continue
        st = _read_json(path)
        if not st:
            continue
        # mtime 20s 内才算在线（与 app/watcher.py 同判据）
        fresh = time.time() - path.stat().st_mtime < 20
        raw[game] = st
        if fresh:
            lines.append(f"[{game}] 在线：{state_summary_for(st)}")
        else:
            lines.append(f"[{game}] 离线（状态文件 {int(time.time() - path.stat().st_mtime)}s 未更新）")
    if not lines:
        text = "当前没有检测到任何在线游戏（GTA5/L4D2/RE4 状态文件都不存在）。"
    else:
        text = "\n".join(lines)
        mhw = "MHW 是内存直读、无状态文件，本工具看不到；MHW 在玩时以用户描述为准。"
        text += f"\n（说明：{mhw}）\n\n原始 JSON：\n{json.dumps(raw, ensure_ascii=False)[:4000]}"
    return [{"type": "text", "text": text}]


def tool_recent_shots(args: dict) -> list[dict]:
    n = max(1, min(int(args.get("n") or 5), 20))
    hist = _read_json(APP_DIR / "autoshots" / "history.json") or []
    if not hist:
        return [{"type": "text", "text": "还没有巡视记录。"}]
    items = []
    for e in hist[:n]:
        line = f"{e.get('time')} [{e.get('game')}] {e.get('zh', '')}"
        if e.get("state"):
            line += f"\n  战况: {e['state']}"
        items.append(line)
    return [{"type": "text", "text": f"最近 {len(items)} 条巡视记录：\n" + "\n".join(items)}]


def tool_music_state(_: dict) -> list[dict]:
    from musicctl import now_playing

    np = now_playing(force=True)
    if not np:
        return [{"type": "text",
                 "text": "B站听歌房现在没在放歌（或工作助手 chat-proxy 8787 没在跑）。"}]
    name = str(np.get("songName") or np.get("title") or "").strip()
    author = str(np.get("author") or "").strip()
    dur = int(np.get("durationSec") or 0)
    lines = [f"正在放：《{name}》" + (f" — {author}" if author else "")]
    if dur:
        lines.append(f"时长 {dur // 60}:{dur % 60:02d}")
    started = str(np.get("startedAt") or "")
    if started:
        lines.append(f"开始于 {started[:19].replace('T', ' ')}")
    chosen = {"ai": "AI 选的", "user": "用户点的"}.get(str(np.get("chosenBy") or ""))
    if chosen:
        lines.append(f"来源：{chosen}")
    return [{"type": "text", "text": "\n".join(lines)}]


def tool_music_cmd(args: dict) -> list[dict]:
    from musicctl import _CMD_LABELS, bili_search, choose_music, cmd

    action = str(args.get("action") or "").strip().lower()
    if action not in {"skip", "pause", "resume", "toggle", "stop", "pick", "play"}:
        return [{"type": "text",
                 "text": "action 只支持 skip/pause/resume/toggle/stop/pick/play。"}]
    song = None
    title = ""
    if action == "play":
        q = str(args.get("query") or "").strip()
        if q:
            hits = bili_search(q)
            song = choose_music(hits)
            if not song:
                return [{"type": "text", "text": f"B站没搜到《{q}》，换个关键词试试。"}]
        else:
            song = {k: args[k] for k in
                    ("bvid", "title", "songName", "author", "durationSec", "cover")
                    if k in args}
            if not song.get("bvid"):
                return [{"type": "text",
                         "text": "play 需要 query（搜歌关键词）或完整 song 字段（含 bvid）。"}]
        title = str(song.get("songName") or song.get("title") or "")
    res = cmd(action, song=song)
    if not res.get("ok"):
        return [{"type": "text", "text": f"命令被拒/失败: {res}"}]
    label = _CMD_LABELS.get(action, action)
    extra = f"《{title}》" if title else ""
    return [{"type": "text",
             "text": f"{label}{extra}（已下发，听歌房页约 1.5 秒内执行；pick/play 要等 AI 选歌/解析，十几秒才出声）"}]


def tool_mari_sticker(args: dict) -> list[dict]:
    """画一张伊落玛丽表情包（本机 Krea 2 / ComfyUI 8199），返回图片 + 路径。"""
    import maristicker

    emotion = str(args.get("emotion") or "开心").strip()
    extra = str(args.get("extra") or "").strip()
    seed = args.get("seed")
    res = maristicker.generate(emotion, extra, int(seed) if seed is not None else None)
    if not res.get("ok"):
        return [{"type": "text", "text": f"表情包没画成：{res.get('error')}"}]
    content: list[dict] = [{"type": "text",
                            "text": f"伊落玛丽表情包 · {res.get('emotion')}\n路径：{res.get('path')}"}]
    try:
        data = Path(str(res["path"])).read_bytes()
        content.append({"type": "image", "data": base64.b64encode(data).decode("ascii"),
                        "mimeType": "image/png"})
    except OSError:
        pass
    return content


def tool_devin_progress(args: dict) -> list[dict]:
    import devinwatch

    n = max(1, min(int(args.get("n") or 8), 20))
    devin = devinwatch.read_devin_sessions(limit=n)
    training = devinwatch.collect_training_status()
    text = devinwatch.format_training_status(training) + "\n\n" + devinwatch.format_devin_sessions(devin)
    try:
        import topics

        topics_text = topics.format_for_prompt()
    except Exception:  # noqa: BLE001
        topics_text = ""
    if topics_text:
        text += "\n\n陪玩 AI 话题台账（用户在跟进的事）：" + topics_text
    return [{"type": "text", "text": text}]


def tool_quadruped_training(_: dict) -> list[dict]:
    import devinwatch

    status = devinwatch.collect_training_status()
    return [{"type": "text", "text": devinwatch.format_training_status(status)}]


def tool_quadruped_training_control(args: dict) -> list[dict]:
    import devinwatch

    action = str(args.get("action") or "status")
    result = devinwatch.training_control(action)
    lines = [str(result.get("message") or result.get("error") or "")]
    if result.get("error"):
        lines.append("错误：" + str(result["error"]))
    return [{"type": "text", "text": "\n".join(x for x in lines if x)}]


def tool_latest_shot(_: dict) -> list[dict]:
    hist = _read_json(APP_DIR / "autoshots" / "history.json") or []
    if not hist:
        return [{"type": "text", "text": "还没有巡视记录。"}]
    e = hist[0]
    content: list[dict] = [{"type": "text",
                            "text": f"{e.get('time')} [{e.get('game')}] {e.get('zh', '')}"}]
    if e.get("img"):
        f = APP_DIR / "autoshots" / e["img"]
        try:
            content.append({"type": "image",
                            "data": base64.b64encode(f.read_bytes()).decode("ascii"),
                            "mimeType": "image/jpeg"})
        except OSError:
            pass
    return content


def tool_opencode_task(args: dict) -> list[dict]:
    """派一个任务给本机 OpenCode（opencode-dashboard 8819），同步等结果。"""
    import opencodetasks

    task = str(args.get("task") or "").strip()
    if not task:
        return [{"type": "text", "text": "task 不能为空"}]
    timeout = max(30, min(int(args.get("timeout_sec") or 600), 3600))
    try:
        cfg = _cfg().get("opencode_buddy") or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    try:
        reply = opencodetasks.run_opencode_task(
            opencodetasks.build_dispatch_prompt(task),
            cwd=str(args.get("cwd") or cfg.get("cwd") or opencodetasks.DEFAULT_CWD),
            url=str(cfg.get("url") or opencodetasks.DEFAULT_URL),
            dashboard_dir=str(cfg.get("dashboard_dir") or opencodetasks.DEFAULT_DASHBOARD_DIR),
            model=str(cfg.get("model") or ""),
            timeout_sec=timeout,
            log=lambda _m: None,
        )
    except Exception as e:  # noqa: BLE001
        return [{"type": "text", "text": f"OpenCode 任务失败：{e}"}]
    return [{"type": "text", "text": reply}]


TOOLS = [
    {
        "name": "game_state",
        "description": "查用户当前在玩的游戏与实时战况（GTA5/L4D2：角色/血量/金钱/通缉/位置/载具速度；含原始 JSON）",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "recent_shots",
        "description": "查最近 N 条自动巡视记录（截图时的台词与战况）",
        "inputSchema": {"type": "object",
                        "properties": {"n": {"type": "integer", "description": "条数，默认 5"}},
                        "required": []},
    },
    {
        "name": "latest_shot",
        "description": "拿最新一张巡视截图（图像）及其台词",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "mari_sticker",
        "description": "画一张伊落玛丽（伊落玛丽 / Iochi Mari，蔚蓝档案）表情包贴纸：本机 Krea 2 生成，抠好透明底，返回图片和文件路径；一张约 1~2 分钟（ComfyUI 没起会自动拉起，冷启动更久）",
        "inputSchema": {"type": "object",
                        "properties": {
                            "emotion": {"type": "string",
                                        "description": "情绪/表情：开心、害羞、生气、惊讶、哭、无语、加油、晚安、比心、点赞、吃瓜、抱抱；也可写「害羞，捂脸」补充动作"},
                            "extra": {"type": "string", "description": "额外动作/场景描述，可空"},
                            "seed": {"type": "integer", "description": "随机种子，可空"},
                        },
                        "required": ["emotion"]},
    },
    {
        "name": "devin_progress",
        "description": "查本机 Devin CLI 最近会话进度（工作中/等待/中断/结束）以及四足爬楼梯训练摘要；token 与私密全文不返回",
        "inputSchema": {"type": "object",
                        "properties": {"n": {"type": "integer", "description": "最近会话条数，默认 8"}},
                        "required": []},
    },
    {
        "name": "quadruped_training",
        "description": "查 E:/code/quadruped-stairs 四足机器人爬楼梯训练：进程、最新轮次、最好爬升、最后日志",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "quadruped_training_control",
        "description": "控制四足爬楼梯训练：status=查状态；start/resume=恢复（话题转 active + 没在跑时后台启动实物四足 autopilot）；stop/pause=停训（杀训练进程 + 话题挂起，看守不再自动续训，直到恢复）",
        "inputSchema": {"type": "object",
                        "properties": {"action": {"type": "string",
                                                  "enum": ["status", "start", "stop", "pause", "resume"]}},
                        "required": ["action"]},
    },
    {
        "name": "music_state",
        "description": "查 B 站听歌房现在在放什么歌（歌名/UP主/时长/点歌来源）；没在放或 chat-proxy 没起会说明",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "music_cmd",
        "description": "控制 B 站听歌房背景音乐：skip=下一首/切歌、pause/resume/toggle/stop、pick=让 AI 选一首、play=按 query 搜歌播放",
        "inputSchema": {"type": "object",
                        "properties": {
                            "action": {"type": "string",
                                       "enum": ["skip", "pause", "resume", "toggle",
                                                "stop", "pick", "play"]},
                            "query": {"type": "string",
                                      "description": "play 时的搜歌关键词（歌名/歌手）"},
                        },
                        "required": ["action"]},
    },
    {
        "name": "opencode_task",
        "description": "把一项开发/查仓库任务派给本机 OpenCode（opencode-dashboard 8819，全新干净会话），同步等它做完并返回中文总结；任务要自包含（它看不到当前对话）",
        "inputSchema": {"type": "object",
                        "properties": {
                            "task": {"type": "string", "description": "自包含的任务描述：仓库路径/现象/目标"},
                            "cwd": {"type": "string", "description": "工作目录，默认 E:/code"},
                            "timeout_sec": {"type": "integer",
                                            "description": "最多等多少秒，默认 600，上限 3600"},
                        },
                        "required": ["task"]},
    },
]


def _dispatch(name: str, args: dict) -> list[dict]:
    if name == "game_state":
        return tool_game_state(args)
    if name == "recent_shots":
        return tool_recent_shots(args)
    if name == "latest_shot":
        return tool_latest_shot(args)
    if name == "mari_sticker":
        return tool_mari_sticker(args)
    if name == "devin_progress":
        return tool_devin_progress(args)
    if name == "quadruped_training":
        return tool_quadruped_training(args)
    if name == "quadruped_training_control":
        return tool_quadruped_training_control(args)
    if name == "music_state":
        return tool_music_state(args)
    if name == "music_cmd":
        return tool_music_cmd(args)
    if name == "opencode_task":
        return tool_opencode_task(args)
    raise KeyError(name)


def main() -> None:
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        method = msg.get("method", "")
        mid = msg.get("id")
        if method == "initialize":
            _send({"id": mid, "result": {
                "protocolVersion": (msg.get("params") or {}).get(
                    "protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            }})
        elif method == "tools/list":
            _send({"id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = msg.get("params") or {}
            try:
                content = _dispatch(str(params.get("name")), params.get("arguments") or {})
                _send({"id": mid, "result": {"content": content, "isError": False}})
            except Exception as e:  # noqa: BLE001
                _send({"id": mid, "result": {
                    "content": [{"type": "text", "text": f"工具出错: {type(e).__name__}: {e}"}],
                    "isError": True}})
        elif mid is not None:
            _send({"id": mid, "error": {"code": -32601, "message": f"unknown method: {method}"}})


def _send(obj: dict) -> None:
    # MCP/JSON-RPC 2.0 响应必须带 jsonrpc 字段；此前裸 object 会被严格客户端拒收。
    obj = {"jsonrpc": "2.0", **obj}
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
