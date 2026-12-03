"""自动巡视记录：截图 + AI台词 + 战况 落盘，并提供本地查看页面。

数据：app/autoshots/<时间戳>.jpg + history.json（最新在前，最多保留 KEEP 条）
页面：http://127.0.0.1:8797/ （暗色卡片流，30 秒自动刷新）
接口：GET /api/entries（JSON）· GET /img/<文件名>（JPEG）
      GET /api/idle-cam（闲时看一眼倒计时状态，main 注入 provider；给任务栏显示用）
      GET /api/chat-history?source=&limit=（对话正本 chat_history.jsonl，给工作助手网页用）
"""
from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs

DIR = Path(__file__).with_name("autoshots")
HISTORY = DIR / "history.json"
CHAT_LOG = Path(__file__).with_name("chat_history.jsonl")
KEEP = 500  # 页面/图像与GLM标签共用保留上限；训练集目标 200 有人 + 200 无人，留少量不确定余量
_lock = threading.Lock()
_status_provider: Callable[[], dict] | None = None
_devin_provider: Callable[[], dict] | None = None

GAME_NAMES = {"gta5": "GTA5剧情", "mhw": "怪猎世界", "l4d2": "求生之路"}


def set_status_provider(fn: Callable[[], dict] | None) -> None:
    """注入 /api/idle-cam 的数据来源（main 的 _buddy_status）。"""
    global _status_provider
    _status_provider = fn


def set_devin_provider(fn: Callable[[], dict] | None) -> None:
    """注入 /api/devin-progress 的数据来源（main 的 DevinWatchdog.snapshot）。"""
    global _devin_provider
    _devin_provider = fn


def record(img_b64: str, zh: str, ja: str, game: str, state: str,
           person_img_b64: str = "", person_present: bool | None = None,
           person_label_source: str = "", person_label_model: str = "") -> dict:
    """存一条巡视记录；person_* 仅由 GLM 明确输出的人身标签填写。"""
    ts = time.strftime("%Y%m%d-%H%M%S")
    with _lock:
        hist = _load()
        # 保留到秒级文件名的同时避免同一秒并发巡视覆盖照片/历史记录。
        base_ts = ts
        suffix = 1
        while (person_img_b64 and (DIR / f"{ts}-person.jpg").exists()) or \
              (img_b64 and (DIR / f"{ts}.jpg").exists()):
            ts = f"{base_ts}-{suffix}"
            suffix += 1
    name = ""
    person_name = ""
    if img_b64:
        DIR.mkdir(exist_ok=True)
        name = f"{ts}.jpg"
        try:
            (DIR / name).write_bytes(base64.b64decode(img_b64))
        except (OSError, ValueError):
            name = ""
    if person_img_b64:
        DIR.mkdir(exist_ok=True)
        person_name = f"{ts}-person.jpg"
        try:
            (DIR / person_name).write_bytes(base64.b64decode(person_img_b64))
        except (OSError, ValueError):
            person_name = ""
    entry = {
        "img": name,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "game": game,
        "zh": zh,
        "ja": ja,
        "state": state,
        "person_img": person_name,
        "person_present": person_present if isinstance(person_present, bool) and person_name else None,
        "person_label_source": person_label_source if person_name and (isinstance(person_present, bool) or person_label_source == "glm_maybe") else "",
        "person_label_model": person_label_model if person_name and (isinstance(person_present, bool) or person_label_source == "glm_maybe") else "",
    }
    with _lock:
        hist = _load()
        hist.insert(0, entry)
        for old in hist[KEEP:]:
            for key in ("img", "person_img"):
                if old.get(key):
                    try:
                        (DIR / old[key]).unlink()
                    except OSError:
                        pass
        hist = hist[:KEEP]
        try:
            DIR.mkdir(exist_ok=True)
            HISTORY.write_text(
                json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except OSError:
            pass
    return entry


def history() -> list[dict]:
    with _lock:
        return _load()


def chat_history(source: str | None = None, limit: int = 300) -> list[dict]:
    """读 main 落盘的对话正本；按 source 过滤（缺 source 字段的旧行不匹配），取最新 limit 条。"""
    try:
        lines = CHAT_LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict) or not item.get("text"):
            continue
        if source and item.get("source") != source:
            continue
        rows.append(item)
    return rows[-limit:] if limit > 0 and len(rows) > limit else rows


def person_label_stats() -> dict:
    """Counts only labels explicitly emitted by vision model and paired with saved camera images."""
    rows = [e for e in history() if e.get("person_img") and e.get("person_label_source") == "glm"]
    present = sum(e.get("person_present") is True for e in rows)
    absent = sum(e.get("person_present") is False for e in rows)
    per_class_target = 200
    all_rows = history()
    maybe_relabel = sum(e.get("person_label_source") == "glm_maybe" for e in all_rows)
    models = {}
    for e in rows:
        name = str(e.get("person_label_model") or "unknown")
        item = models.setdefault(name, {"present": 0, "absent": 0})
        item["present" if e.get("person_present") is True else "absent"] += 1
    return {
        "total": present + absent,
        "present": present,
        "absent": absent,
        "maybe_relabel": maybe_relabel,
        "by_model": models,
        "target_per_class": per_class_target,
        "training_ready": present >= per_class_target and absent >= per_class_target,
        "by_model": models,
        "source": "glm",
    }


def _load() -> list[dict]:
    try:
        data = json.loads(HISTORY.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


PAGE = """<!doctype html>
<html lang="zh"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GTA5 陪玩记录</title>
<style>
  body{background:#0d1117;color:#e6edf3;font-family:"Microsoft YaHei",system-ui,sans-serif;
       margin:0;padding:24px 16px 60px}
  h1{font-size:20px;font-weight:600;margin:0 auto 18px;max-width:880px}
  h1 .sub{color:#8b949e;font-size:13px;font-weight:400;margin-left:10px}
  .card{background:#161b22;border:1px solid #30363d;border-radius:12px;
        padding:14px 16px;margin:0 auto 18px;max-width:880px}
  .meta{display:flex;gap:10px;align-items:center;color:#8b949e;font-size:12px;flex-wrap:wrap}
  .badge{background:#1f6feb33;color:#79c0ff;border-radius:6px;padding:1px 8px}
  .zh{font-size:17px;line-height:1.5;margin:9px 0 4px}
  .ja{color:#a5b4fc;font-size:13px;line-height:1.5;margin:0 0 10px}
  .state{color:#7ee787;font-size:12px;background:#12261a;border-radius:8px;
         padding:5px 10px;display:inline-block}
  img{width:100%;border-radius:8px;display:block;margin-top:10px;cursor:zoom-in}
  .empty{color:#8b949e;text-align:center;padding:60px 0;max-width:880px;margin:0 auto}
  .label-strip{max-width:880px;margin:0 auto 14px;color:#9da7b3;font-size:12px}
</style></head><body>
<h1>🎮 陪玩记录<span class="sub" id="cnt"></span></h1>
<div class="label-strip" id="labels">视觉标注统计加载中…</div>
<div id="list"><div class="empty">加载中…</div></div>
<script>
const GAME = {gta5:"GTA5剧情", mhw:"怪猎世界", l4d2:"求生之路"};
let labels = {total:0,present:0,absent:0,maybe_relabel:0,target_per_class:200};
const labelInfo = async () => {
  try {
    labels = await (await fetch('/api/person-labels')).json();
    document.getElementById('labels').textContent =
      `视觉标注 ${labels.total} 条（有人 ${labels.present} / 无人 ${labels.absent}）` +
      (labels.maybe_relabel ? ` · 待复核 ${labels.maybe_relabel}` : '') +
      (labels.training_ready ? ' · 可训练' : ` · 每类目标 ${labels.target_per_class}`);
  } catch {}
};
const esc = s => (s||"").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
async function load(){
  try{
    const list = await (await fetch('/api/entries')).json();
    document.getElementById('cnt').textContent = list.length ? `共 ${list.length} 条 · 30s 自动刷新` : '';
    document.getElementById('list').innerHTML = list.length ? list.map(e => `
      <div class="card">
        <div class="meta">
          <span class="badge">${GAME[e.game]||esc(e.game)||'游戏'}</span>
          <span>${esc(e.time)}</span>
        </div>
        <div class="zh">${esc(e.zh)}</div>
        ${e.ja ? `<div class="ja">${esc(e.ja)}</div>` : ''}
        ${e.state ? `<span class="state">${esc(e.state)}</span>` : ''}
        ${e.img ? `<a href="/img/${esc(e.img)}" target="_blank"><img loading="lazy" src="/img/${esc(e.img)}"></a>` : ''}
      </div>`).join('')
      : '<div class="empty">还没有记录 —— AI巡视到画面后会自动存到这里</div>';
  }catch(e){
    document.getElementById('list').innerHTML = '<div class="empty">加载失败：'+esc(String(e))+'</div>';
  }
}
load(); labelInfo(); setInterval(load, 30000); setInterval(labelInfo, 30000);
</script></body></html>
"""


def _make_handler():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            path, _, query = self.path.partition("?")
            try:
                if path in ("/", "/index.html"):
                    self._reply(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
                elif path == "/api/entries":
                    body = json.dumps(history(), ensure_ascii=False).encode("utf-8")
                    self._reply(200, "application/json; charset=utf-8", body)
                elif path == "/api/chat-history":
                    params = parse_qs(query)
                    src = (params.get("source") or [None])[0]
                    try:
                        lim = int((params.get("limit") or ["300"])[0])
                    except ValueError:
                        lim = 300
                    body = json.dumps(chat_history(src, lim),
                                      ensure_ascii=False).encode("utf-8")
                    self._reply(200, "application/json; charset=utf-8", body)
                elif path == "/api/person-labels":
                    body = json.dumps(person_label_stats(), ensure_ascii=False).encode("utf-8")
                    self._reply(200, "application/json; charset=utf-8", body)
                elif path == "/api/idle-cam":
                    data = _status_provider() if _status_provider else {"enabled": False}
                    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                    self._reply(200, "application/json; charset=utf-8", body)
                elif path == "/api/devin-progress":
                    data = _devin_provider() if _devin_provider else {"enabled": False}
                    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                    self._reply(200, "application/json; charset=utf-8", body)
                elif path.startswith("/img/"):
                    name = Path(path[5:]).name  # 只取文件名，防目录穿越
                    f = DIR / name
                    if not name or not f.exists():
                        self._reply(404, "text/plain", b"not found")
                    else:
                        self._reply(200, "image/jpeg", f.read_bytes())
                else:
                    self._reply(404, "text/plain", b"not found")
            except OSError as e:
                try:
                    self._reply(500, "text/plain", str(e).encode("utf-8"))
                except Exception:  # noqa: BLE001
                    pass

        def _reply(self, code: int, ctype: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            # 只绑 127.0.0.1；放开跨域让 5173 任务栏页/工作助手直接读接口
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # 静音
            pass

    return Handler


def start_server(port: int = 8797) -> ThreadingHTTPServer:
    """起本地查看页服务；返回 server 对象（便于自测用临时端口）。"""
    srv = ThreadingHTTPServer(("127.0.0.1", port), _make_handler())
    threading.Thread(target=srv.serve_forever, daemon=True,
                     name="gb-shots-page").start()
    return srv
