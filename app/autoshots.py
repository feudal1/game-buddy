"""自动巡视记录：截图 + AI台词 + 战况 落盘，并提供本地查看页面。

数据：app/autoshots/<时间戳>.jpg + history.json（最新在前，最多保留 KEEP 条）
页面：http://127.0.0.1:8797/ （暗色卡片流，30 秒自动刷新）
      http://127.0.0.1:8797/context （AI 上下文构成监控，5 秒自动刷新）
接口：GET /api/entries（JSON）· GET /img/<文件名>（JPEG）
      GET /api/idle-cam（闲时看一眼倒计时状态，main 注入 provider；给任务栏显示用）
      GET /api/chat-history?source=&limit=（对话正本 chat_history.jsonl，给工作助手网页用）
      GET /api/mobile/events?since=（SSE 增量；长轮询 GET /api/mobile/poll?since=&wait=）
      GET /api/mobile/audio/<id>（单段 WAV，供手机播放）
      GET /api/context-monitor · GET /api/context-monitor/<id>（上下文构成监控）
"""
from __future__ import annotations

import base64
import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs

import mobilefanout

DIR = Path(__file__).with_name("autoshots")
HISTORY = DIR / "history.json"
CHAT_LOG = Path(__file__).with_name("chat_history.jsonl")
KEEP = 500  # 页面/图像与GLM标签共用保留上限；训练集目标 200 有人 + 200 无人，留少量不确定余量
_lock = threading.Lock()
_status_provider: Callable[[], dict] | None = None
_devin_provider: Callable[[], dict] | None = None
_chat_handler: Callable[[dict], dict] | None = None

GAME_NAMES = {"gta5": "GTA5剧情", "mhw": "怪猎世界", "l4d2": "求生之路"}


def set_status_provider(fn: Callable[[], dict] | None) -> None:
    """注入 /api/idle-cam 的数据来源（main 的 _buddy_status）。"""
    global _status_provider
    _status_provider = fn


def set_devin_provider(fn: Callable[[], dict] | None) -> None:
    """注入 /api/devin-progress 的数据来源（main 的 DevinWatchdog.snapshot）。"""
    global _devin_provider
    _devin_provider = fn


def set_chat_handler(fn: Callable[[dict], dict] | None) -> None:
    global _chat_handler
    _chat_handler = fn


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
<h1>🎮 陪玩记录<span class="sub" id="cnt"></span><span class="sub"><a href="/context" style="color:#79c0ff">上下文监控</a></span></h1>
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


CONTEXT_PAGE = """<!doctype html>
<html lang="zh"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI陪玩上下文监控</title>
<style>
  :root{color-scheme:dark}
  body{background:#0d1117;color:#e6edf3;font-family:"Microsoft YaHei",system-ui,sans-serif;margin:0}
  header{position:sticky;top:0;z-index:2;background:#0d1117f2;border-bottom:1px solid #30363d;padding:14px 18px;backdrop-filter:blur(8px)}
  h1{font-size:19px;margin:0;display:flex;align-items:center;gap:14px;flex-wrap:wrap}
  h1 a{font-size:13px;color:#79c0ff;text-decoration:none;font-weight:400}
  #stats{color:#8b949e;font-size:12px;margin-top:7px;display:flex;gap:12px;flex-wrap:wrap}
  main{display:grid;grid-template-columns:360px minmax(0,1fr);gap:16px;padding:16px;max-width:1500px;margin:0 auto}
  aside{min-width:0}
  .call{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:10px 12px;margin-bottom:10px;cursor:pointer}
  .call:hover{border-color:#58a6ff}.call.active{border-color:#1f6feb;background:#10213d}
  .call .top{display:flex;justify-content:space-between;gap:8px;font-size:13px;font-weight:600}
  .call .meta{margin-top:6px;color:#8b949e;font-size:12px;line-height:1.55}
  .status{display:inline-block;border-radius:999px;padding:1px 7px;font-size:11px;font-weight:400;margin-left:6px}
  .ok{background:#12361f;color:#7ee787}.error{background:#4a1620;color:#ffa198}.running{background:#3a2d0d;color:#f2cc60}
  #detail{min-width:0;background:#161b22;border:1px solid #30363d;border-radius:12px;padding:16px;align-self:start}
  .empty{color:#8b949e;text-align:center;padding:70px 20px}
  .title{font-size:18px;font-weight:650;margin-bottom:8px;overflow-wrap:anywhere}
  .meta{color:#8b949e;font-size:12px;line-height:1.7;margin-bottom:12px}
  .chips{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 14px}
  .chip{background:#0d1117;border:1px solid #30363d;color:#a5b4fc;border-radius:999px;padding:4px 9px;font-size:12px}
  #bar{display:flex;width:100%;height:22px;border-radius:8px;overflow:hidden;background:#0d1117;border:1px solid #30363d;margin:10px 0 6px}
  #bar div{min-width:2px}.legend{display:flex;gap:8px 12px;flex-wrap:wrap;color:#9da7b3;font-size:12px;margin-bottom:14px}
  .dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:4px}
  details{background:#0d1117;border:1px solid #30363d;border-radius:10px;margin:10px 0;overflow:hidden}
  summary{cursor:pointer;padding:10px 12px;font-size:13px;list-style:none;display:flex;justify-content:space-between;gap:10px;align-items:center}
  summary::-webkit-details-marker{display:none}
  summary .name{font-weight:600;overflow-wrap:anywhere}
  summary .num{color:#8b949e;font-size:12px;white-space:nowrap}
  pre{white-space:pre-wrap;word-break:break-word;margin:0;border-top:1px solid #30363d;padding:12px;color:#d7dee8;font-size:12px;line-height:1.55;max-height:520px;overflow:auto}
  .section-title{font-size:14px;font-weight:650;margin:18px 0 6px;color:#f0f6fc}
  .role{display:inline-block;border-radius:5px;padding:0 6px;margin-right:6px;background:#1f6feb33;color:#79c0ff}
  .reply{border-left:3px solid #238636;padding-left:10px}
  @media(max-width:900px){main{grid-template-columns:1fr}aside{order:2}#detail{order:1}}
</style></head><body>
<header>
  <h1>AI陪玩上下文监控 <a href="/" id="back">← 陪玩记录</a><a href="#" onclick="location.reload();return false">刷新</a></h1>
  <div id="stats">加载中…</div>
</header>
<main>
  <aside id="list"><div class="empty">加载中…</div></aside>
  <section id="detail"><div class="empty">选择左侧一轮调用查看上下文构成</div></section>
</main>
<script>
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
// 经 chat-proxy 反代（/game-buddy-context/）打开时没有陪玩记录页，隐藏回跳链接。
if (location.pathname.startsWith('/game-buddy-context')) document.getElementById('back').style.display = 'none';
const fmtKb = n => n >= 1024*1024 ? (n/1024/1024).toFixed(1)+'MB' : Math.round(n/1024)+'KB';
const palette = ['#1f6feb','#238636','#9e6a03','#8957e5','#da3633','#39c5cf','#f778ba','#6e7681','#79c0ff','#d29922','#56d4dd','#ff9bce'];
let selectedId = 0;
let latestEntries = [];

function groupLabel(label){
  const s = String(label || '');
  if (/人设|口风/.test(s)) return '人设/角色';
  if (/战况|局势|事件|游戏桥|剧情|截图|画面|OCR|游戏模式/.test(s)) return '游戏状态/画面';
  if (/话题/.test(s)) return '话题台账';
  if (/音乐/.test(s)) return '音乐';
  if (/Devin|爬楼/.test(s)) return 'Devin/训练';
  if (/规则|格式|动作|节奏|能力/.test(s)) return '行为规则';
  if (/用户|玩家|热键/.test(s)) return '用户输入';
  if (/图片/.test(s)) return '图片输入';
  if (/历史/.test(s)) return '滚动历史';
  return s || '其他';
}
function partRows(e){
  const c = e.composition || {};
  const rows = [];
  (c.system_parts || []).forEach(p => rows.push({label:p.label, chars:p.chars||0, area:'system'}));
  if ((c.history_chars || 0) > 0) rows.push({label:'滚动对话历史', chars:c.history_chars, area:'history'});
  (c.user_parts || []).forEach(p => rows.push({label:p.label, chars:p.chars||0, area:'user'}));
  const grouped = new Map();
  rows.filter(r => r.chars > 0).forEach(r => {
    const key = groupLabel(r.label);
    grouped.set(key, (grouped.get(key) || 0) + r.chars);
  });
  return [...grouped.entries()].map(([label, chars]) => ({label, chars})).sort((a,b)=>b.chars-a.chars);
}
function renderStats(stats){
  document.getElementById('stats').innerHTML = [
    `记录 ${stats.count||0}/${stats.keep||0} 轮`, `运行中 ${stats.running||0}`, `失败 ${stats.errors||0}`,
    stats.latest_time ? `最新：${esc(stats.latest_time)} ${esc(stats.latest_origin||'')}` : '暂无调用',
    stats.latest_model ? `模型：${esc(stats.latest_model)}` : ''
  ].filter(Boolean).map(x=>`<span>${x}</span>`).join('');
}
function renderList(entries){
  const box = document.getElementById('list');
  if (!entries.length) {
    box.innerHTML = '<div class="empty">还没有 LLM 调用记录。<br>陪玩对话、自动巡视或游戏内人物说话后会出现在这里。</div>';
    return;
  }
  box.innerHTML = entries.map(e => {
    const c = e.composition || {}, r = e.response || {};
    return `<div class="call ${e.id===selectedId?'active':''}" data-id="${e.id}">
      <div class="top"><span>${esc(e.origin||e.kind||'调用')}<span class="status ${esc(e.status)}">${esc(e.status)}</span></span><span>#${e.id}</span></div>
      <div class="meta">${esc(e.time)} · ${c.total_chars||0} 字 · 图 ${((c.images||{}).count)||0}<br>
      ${esc(r.model||'模型未知')}${r.duration_ms!=null ? ' · '+r.duration_ms+'ms' : ''}${r.reply_preview ? '<br>'+esc(r.reply_preview) : ''}</div>
    </div>`;
  }).join('');
}
function detailSection(title, rows, open){
  if (!rows.length) return '';
  return `<div class="section-title">${esc(title)}</div>` + rows.map((p,i)=>`
    <details ${open || i===0 ? 'open' : ''}>
      <summary><span class="name">${esc(p.label||'未分类')}</span><span class="num">${p.chars||0} 字</span></summary>
      <pre>${esc(p.text||'')}</pre>
    </details>`).join('');
}
function contentText(content){
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) return content.map(p => {
    if (!p || typeof p !== 'object') return String(p);
    if (p.type === 'text') return p.text || '';
    if (p.type === 'image_url') return (p.image_url||{}).url || '[图片]';
    return JSON.stringify(p);
  }).join(String.fromCharCode(10));
  return JSON.stringify(content);
}
function renderDetail(e){
  const box = document.getElementById('detail');
  if (!e) { box.innerHTML = '<div class="empty">这条记录已不在内存窗口内</div>'; return; }
  const c = e.composition || {}, r = e.response || {}, imgs = c.images || {};
  const rows = partRows(e), total = Math.max(1, c.total_chars || rows.reduce((a,b)=>a+b.chars,0));
  const colorOf = new Map(rows.map((x,i)=>[x.label,palette[i%palette.length]]));
  const bar = rows.map(x => `<div title="${esc(x.label)} ${x.chars}字" style="width:${(x.chars/total*100).toFixed(2)}%;background:${colorOf.get(x.label)}"></div>`).join('');
  const legend = rows.map(x => `<span><i class="dot" style="background:${colorOf.get(x.label)}"></i>${esc(x.label)} ${Math.round(x.chars/total*100)}%</span>`).join('');
  const hist = (c.history || []).map(h => ({label:`${h.role==='user'?'用户/输入':'陪玩/助手'} · ${h.role||''}${h.image_count?` · 图${h.image_count}`:''}`, text:h.text, chars:h.chars}));
  const msgs = (c.messages || []).map((m,i)=>`
    <details ${i===0?'open':''}><summary><span class="name"><span class="role">${esc(m.role)}</span>消息 ${i+1}</span><span class="num">${contentText(m.content).length} 字</span></summary>
    <pre>${esc(contentText(m.content))}</pre></details>`).join('');
  box.innerHTML = `
    <div class="title">${esc(e.origin||'AI调用')} <span class="status ${esc(e.status)}">${esc(e.status)}</span></div>
    <div class="meta">#${e.id} · ${esc(e.time)} · ${esc(e.kind||'')} · 路由 ${esc((e.meta||{}).route||'')}<br>
      模型 ${esc(r.model||'未知')} · 耗时 ${r.duration_ms ?? '-'} ms${(e.meta||{}).provider ? ' · provider '+esc(e.meta.provider) : ''}${(e.meta||{}).reset_in_sec != null ? ' · 重置剩余 '+Math.floor(e.meta.reset_in_sec/60)+'分钟' : ''}${r.error ? ' · 错误：'+esc(r.error) : ''}</div>
    <div class="chips">
      <span class="chip">总输入 ${c.total_chars||0} 字</span><span class="chip">system ${c.system_chars||0}</span>
      <span class="chip">历史 ${c.history_chars||0} / ${c.history_count||0} 条</span><span class="chip">user ${c.user_chars||0}</span>
      <span class="chip">图片 ${imgs.count||0} · ${fmtKb(imgs.approx_bytes||0)}</span><span class="chip">消息 ${c.message_count||0} 条</span>
    </div>
    <div class="section-title">上下文来源占比（按字符，不含图片二进制）</div>
    <div id="bar">${bar}</div><div class="legend">${legend}</div>
    ${detailSection('system 构成来源', c.system_parts || [], true)}
    ${detailSection('本轮 user 构成来源', c.user_parts || [], true)}
    ${detailSection('滚动对话历史', hist, false)}
    <div class="section-title">原始消息（图片已替换为占位）</div>${msgs || '<div class="empty">无</div>'}
    <div class="section-title">模型回复</div>
    <details open class="reply"><summary><span class="name">回复文本</span><span class="num">${r.chars||0} 字</span></summary><pre>${esc(r.reply || r.error || '（还没有回复）')}</pre></details>`;
}
async function loadDetail(id){
  try {
    const e = await (await fetch('api/context-monitor/'+id)).json();
    renderDetail(e);
  } catch(err) {
    document.getElementById('detail').innerHTML = '<div class="empty">详情加载失败：'+esc(err)+'</div>';
  }
}
async function load(){
  try {
    const data = await (await fetch('api/context-monitor?limit=80')).json();
    latestEntries = data.entries || [];
    renderStats(data.stats || {});
    if (!selectedId && latestEntries.length) selectedId = latestEntries[0].id;
    if (selectedId && !latestEntries.some(e => e.id === selectedId) && latestEntries.length) selectedId = latestEntries[0].id;
    renderList(latestEntries);
    if (selectedId) {
      const cur = latestEntries.find(e => e.id === selectedId);
      if (cur && (cur.status === 'running' || !document.querySelector('#detail .title'))) loadDetail(selectedId);
    }
  } catch(err) {
    document.getElementById('stats').textContent = '监控接口加载失败：' + err;
  }
}
document.getElementById('list').addEventListener('click', ev => {
  const card = ev.target.closest('.call');
  if (!card) return;
  selectedId = Number(card.dataset.id);
  renderList(latestEntries);
  loadDetail(selectedId);
});
load(); if (selectedId) loadDetail(selectedId);
setInterval(load, 5000);
setInterval(() => {
  const cur = latestEntries.find(e => e.id === selectedId);
  if (selectedId && cur && cur.status === 'running') loadDetail(selectedId);
}, 2000);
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
                elif path == "/api/mobile/poll":
                    params = parse_qs(query)
                    try:
                        since = int((params.get("since") or ["0"])[0])
                    except ValueError:
                        since = 0
                    try:
                        wait = float((params.get("wait") or ["25"])[0])
                    except ValueError:
                        wait = 25.0
                    wait = max(0.5, min(wait, 55.0))
                    mobilefanout.touch_listener()
                    rows = mobilefanout.events_since(since)
                    if not rows and wait > 0:
                        sub = mobilefanout.subscribe()
                        try:
                            mobilefanout.touch_listener()
                            t0 = time.time()
                            while time.time() - t0 < wait:
                                try:
                                    ev = sub.get(timeout=min(2.0, wait))
                                    if int(ev.get("seq") or 0) > since:
                                        break
                                except queue.Empty:
                                    pass
                            rows = mobilefanout.events_since(since)
                        finally:
                            mobilefanout.unsubscribe(sub)
                    body = json.dumps({"events": rows}, ensure_ascii=False).encode("utf-8")
                    self._reply(200, "application/json; charset=utf-8", body)
                elif path == "/api/mobile/events":
                    params = parse_qs(query)
                    try:
                        since = int((params.get("since") or ["0"])[0])
                    except ValueError:
                        since = 0
                    self._mobile_sse(since)
                elif path.startswith("/api/mobile/audio/"):
                    aid = path.rsplit("/", 1)[-1]
                    data = mobilefanout.read_audio(aid)
                    if not data:
                        self._reply(404, "text/plain", b"not found")
                    else:
                        self._reply(200, "audio/wav", data)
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
                elif path in ("/context", "/context.html"):
                    self._reply(200, "text/html; charset=utf-8", CONTEXT_PAGE.encode("utf-8"), cors=False)
                elif path == "/api/context-monitor":
                    import contextmon

                    params = parse_qs(query)
                    try:
                        lim = int((params.get("limit") or ["60"])[0])
                    except ValueError:
                        lim = 60
                    data = {"stats": contextmon.stats(), "entries": contextmon.entries(lim)}
                    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                    self._reply(200, "application/json; charset=utf-8", body, cors=False)
                elif path.startswith("/api/context-monitor/"):
                    import contextmon

                    try:
                        entry_id = int(path.rsplit("/", 1)[-1])
                    except ValueError:
                        entry_id = 0
                    data = contextmon.get(entry_id)
                    if data is None:
                        self._reply(404, "application/json; charset=utf-8", b"{}", cors=False)
                    else:
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self._reply(200, "application/json; charset=utf-8", body, cors=False)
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

        def do_POST(self):  # noqa: N802
            path, _, _query = self.path.partition("?")
            if path == "/api/mobile/tts":
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                    raw = self.rfile.read(length) if length else b"{}"
                    payload = json.loads(raw.decode("utf-8") or "{}")
                    text = str(payload.get("text") or payload.get("ja") or "").strip()
                    if not text:
                        raise ValueError("缺少 text/ja")
                    from config import load
                    from tts import Speaker

                    wav = Speaker((load() or {}).get("tts") or {}).fetch_wav(text)
                    if not wav:
                        body = json.dumps({"ok": False, "error": "合成失败"}, ensure_ascii=False).encode("utf-8")
                        self._reply(503, "application/json; charset=utf-8", body)
                        return
                    aid = mobilefanout.store_audio(wav)
                    body = json.dumps({"ok": True, "audio_id": aid or ""},
                                      ensure_ascii=False).encode("utf-8")
                    self._reply(200, "application/json; charset=utf-8", body)
                except (ValueError, json.JSONDecodeError) as e:
                    body = json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False).encode("utf-8")
                    self._reply(400, "application/json; charset=utf-8", body)
                except Exception as e:  # noqa: BLE001
                    body = json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False).encode("utf-8")
                    self._reply(500, "application/json; charset=utf-8", body)
                return
            if path != "/api/chat":
                self._reply(404, "text/plain", b"not found")
                return
            if _chat_handler is None:
                body = json.dumps({"ok": False, "error": "陪玩聊天接口还没准备好"}, ensure_ascii=False).encode("utf-8")
                self._reply(503, "application/json; charset=utf-8", body)
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if length > 12 * 1024 * 1024:
                    raise ValueError("请求体过大")
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8") or "{}")
                if not isinstance(payload, dict):
                    raise ValueError("请求体必须是 JSON 对象")
                result = _chat_handler(payload)
                if not isinstance(result, dict):
                    result = {"ok": False, "error": "陪玩聊天接口返回异常"}
                body = json.dumps(result, ensure_ascii=False).encode("utf-8")
                self._reply(200, "application/json; charset=utf-8", body)
            except (ValueError, json.JSONDecodeError) as e:
                body = json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False).encode("utf-8")
                self._reply(400, "application/json; charset=utf-8", body)
            except Exception as e:  # noqa: BLE001
                body = json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False).encode("utf-8")
                self._reply(500, "application/json; charset=utf-8", body)

        def do_OPTIONS(self):  # noqa: N802
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def _reply(self, code: int, ctype: str, body: bytes, cors: bool = True) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            # 只绑 127.0.0.1；普通接口放开跨域让 5173 任务栏页/工作助手直接读，
            # 上下文监控含完整提示词，只允许同源页面读取
            if cors:
                self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # 静音
            pass

        def _mobile_sse(self, since: int) -> None:
            mobilefanout.touch_listener()
            sub = mobilefanout.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                backlog = mobilefanout.events_since(since)
                for row in backlog:
                    chunk = ("data: " + json.dumps(row, ensure_ascii=False) + "\n\n").encode("utf-8")
                    self.wfile.write(chunk)
                    since = max(since, int(row.get("seq") or 0))
                self.wfile.flush()
                while True:
                    try:
                        ev = sub.get(timeout=20.0)
                    except queue.Empty:
                        mobilefanout.touch_listener()
                        self.wfile.write(b": hb\n\n")
                        self.wfile.flush()
                        continue
                    seq = int(ev.get("seq") or 0)
                    if seq <= since:
                        continue
                    since = seq
                    chunk = ("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode("utf-8")
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                mobilefanout.unsubscribe(sub)

    return Handler


def start_server(port: int = 8797) -> ThreadingHTTPServer:
    """起本地查看页服务；返回 server 对象（便于自测用临时端口）。"""
    srv = ThreadingHTTPServer(("127.0.0.1", port), _make_handler())
    threading.Thread(target=srv.serve_forever, daemon=True,
                     name="gb-shots-page").start()
    return srv
