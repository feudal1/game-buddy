"""gamebuddy MCP 服务器（stdio）：把陪玩的实时游戏状态暴露给 ZCode 会话。

由 ZCode 通过 workspace 根目录的 .mcp.json 拉起（每次会话一个进程，stdin EOF 退出）。
只读文件，不依赖陪玩应用活着：GTA5/L4D2 读状态 JSON，巡视记录读 autoshots/history.json；
MHW 是内存直读没有状态文件，这里看不到（返回说明）。

工具：
  game_state   当前在线游戏的战况摘要 + 原始 JSON
  recent_shots 最近 N 条自动巡视记录（时间/台词/战况）
  latest_shot  最新一张巡视截图（MCP image 内容）+ 台词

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
    out: list[tuple[str, Path | None]] = [("l4d2", None), ("gta5", None)]
    if cfg.get("state_file"):
        out[0] = ("l4d2", Path(cfg["state_file"]))
    gta5 = cfg.get("gta5") or {}
    if gta5.get("state_file"):
        out[1] = ("gta5", Path(gta5["state_file"]))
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
        text = "当前没有检测到任何在线游戏（GTA5/L4D2 状态文件都不存在）。"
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
]


def _dispatch(name: str, args: dict) -> list[dict]:
    if name == "game_state":
        return tool_game_state(args)
    if name == "recent_shots":
        return tool_recent_shots(args)
    if name == "latest_shot":
        return tool_latest_shot(args)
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
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
