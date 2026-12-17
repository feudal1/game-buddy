"""无头自测：假 chat-proxy + 假状态文件，验证 watcher/aiclient 管线（不起 GUI）。

跑法：cd app && python selftest.py     全绿输出 SELFTEST OK
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from aiclient import AIOnlineError, BuddyBrain, DirectGLM, split_reply
from watcher import Watcher, state_summary


class MockProxy(BaseHTTPRequestHandler):
    last_msg = None
    last_body = None

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        MockProxy.last_body = body
        msgs = body["messages"]
        assert msgs[0]["role"] == "system"
        assert body.get("plainCompletion") is True
        MockProxy.last_msg = msgs[-1]
        last_text = MockProxy.last_msg["content"]
        if isinstance(last_text, list):  # 视觉消息取 text 部件做回显
            last_text = next(p["text"] for p in last_text if p.get("type") == "text")
        reply = json.dumps(
            {"reply": f"收到：{last_text[:24]}"}, ensure_ascii=False
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *a):  # 静音
        pass


def write_state(path: Path, seq_events: list[dict], extra: dict | None = None) -> None:
    data = {
        "v": 1, "game": "l4d2", "ts": int(time.time()), "uptime": 600,
        "map": "c1m1_hotel",
        "totals": {"commons": 342, "specials": 28, "headshots": 120,
                   "witch": 2, "tank": 1},
        "map_totals": {"commons": 80, "specials": 6},
        "players": [
            {"n": "feudal", "bot": False, "hp": 76, "incap": False,
             "c": 210, "sp": 15, "hs": 90},
            {"n": "Rochelle", "bot": True, "hp": 0, "incap": True,
             "c": 66, "sp": 6, "hs": 10},
        ],
        "events": seq_events,
        "seq": seq_events[-1]["s"] if seq_events else 0,
    }
    if extra:
        data.update(extra)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def main() -> None:
    # DirectGLM：402/429（额度耗尽或限流）才 fallback，不能把鉴权/模型名错误吞成备用切换。
    class Resp:
        def __init__(self, payload): self.payload = payload
        def __enter__(self): return self
        def __exit__(self, *_a): return False
        def read(self): return json.dumps(self.payload).encode()

    import urllib.error
    from unittest.mock import patch

    key_file = Path(__file__).with_name("selftest-key.json")
    key_file.write_text('{"apiKey":"primary-test"}', encoding="utf-8")
    fallback = DirectGLM("https://primary.invalid/v1", "glm", str(key_file),
                         "https://fallback.invalid/v1", "gpt-6.1-luna", "fallback-test")
    calls = []
    def quota_then_ok(req, timeout):
        calls.append((req.full_url, req.get_header("Authorization")))
        if "primary.invalid" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 429, "quota", {},
                                         __import__("io").BytesIO(b'{"error":{"message":"5 hour usage limit reached"}}'))
        return Resp({"choices": [{"message": {"content": "ok"}}], "model": "gpt-6.1-luna"})
    with patch("urllib.request.urlopen", side_effect=quota_then_ok):
        assert fallback.chat("test", ["jpeg"]) == "ok"
    assert fallback.last_model == "gpt-6.1-luna" and len(calls) == 2, calls
    assert calls[1][1] == "Bearer fallback-test"
    assert fallback._primary_quota_exhausted is True
    def unauthorized(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "invalid key", {},
                                     __import__("io").BytesIO(b'{"error":"invalid api key"}'))
    with patch("urllib.request.urlopen", side_effect=unauthorized):
        try:
            fallback.chat("test")
            raise AssertionError("invalid key must not fallback")
        except AIOnlineError:
            pass
    # 纯限流 429（body/reason 都没有额度字样）也要切备用：限流是临时的，让备用顶上
    def rate_limited_then_ok(req, timeout):
        calls.append(req.full_url)
        if "primary.invalid" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 429, "TooManyRequests", {},
                                         __import__("io").BytesIO(b'{"error":{"message":"too many requests"}}'))
        return Resp({"choices": [{"message": {"content": "ok2"}}]})
    calls.clear()
    with patch("urllib.request.urlopen", side_effect=rate_limited_then_ok):
        assert fallback.chat("test", ["jpeg"]) == "ok2"
    assert len(calls) == 2 and "fallback.invalid" in calls[1], calls
    key_file.unlink(missing_ok=True)

    # 邮件通知这类一次性调用（vision_once）完全不带上下文：无历史、无 system/人设、无记忆注入。
    one_shot = {}

    class _OneShotResp:
        def __enter__(self): return self
        def __exit__(self, *_a): return False
        def read(self): return json.dumps({"reply": "ok", "model": "test"}).encode()

    def capture_once(req, timeout):
        one_shot["body"] = json.loads(req.data.decode("utf-8"))
        return _OneShotResp()

    brain_once = BuddyBrain("http://example.invalid/api/chat", "测试人设")
    brain_once.history = [{"role": "user", "content": "不该带上的旧上下文"},
                          {"role": "assistant", "content": "旧回复"}]
    with patch("urllib.request.urlopen", side_effect=capture_once):
        assert brain_once.vision_once("邮件正文", []) == "ok"
    sent = one_shot["body"]
    assert sent.get("plainCompletion") is True and sent.get("noMemoryInject") is True, sent
    assert len(sent["messages"]) == 1 and sent["messages"][0]["role"] == "user", sent["messages"]
    dumped = json.dumps(sent, ensure_ascii=False)
    assert "不该带上的旧上下文" not in dumped and "旧回复" not in dumped, dumped
    assert "测试人设" not in dumped, dumped

    # 1) mock chat-proxy
    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockProxy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/api/chat"

    # 2) watcher 连假状态文件
    with TemporaryDirectory() as td:
        state_path = Path(td) / "game_buddy_state.json"
        got_online, got_offline = [], []
        event_batches: list[list[str]] = []

        w = Watcher(
            str(state_path),
            on_events=lambda ph, st: event_batches.append(ph),
            on_online=lambda: got_online.append(1),
            on_offline=lambda: got_offline.append(1),
            poll_sec=0.2,
        )
        w.start()

        # 第一份文件：上线，吃掉历史事件（seq 只记录不触发）
        write_state(state_path, [
            {"s": 1, "t": 1, "e": "map_start", "a": "c1m1_hotel"},
            {"s": 2, "t": 2, "e": "special_down", "a": "Hunter"},
        ])
        deadline = time.time() + 3
        while not got_online and time.time() < deadline:
            time.sleep(0.05)
        assert got_online, "上线信号没来"
        assert not event_batches, "首次连接不应触发历史事件"

        # 新事件：坦克出现 + 倒地
        write_state(state_path, [
            {"s": 2, "t": 2, "e": "special_down", "a": "Hunter"},
            {"s": 3, "t": 3, "e": "tank_spawn", "a": ""},
            {"s": 4, "t": 4, "e": "tank_down", "a": "Tank"},
            {"s": 5, "t": 5, "e": "incap", "a": "Rochelle"},
        ])
        deadline = time.time() + 3
        while not event_batches and time.time() < deadline:
            time.sleep(0.05)
        assert event_batches, "新事件没触发回调"
        phrases = event_batches[0]
        assert "坦克出现了" in phrases and "坦克被放倒了" in phrases, phrases
        assert "Rochelle倒地了" in phrases, phrases
        assert not any("Hunter" in p for p in phrases), "旧事件/special_down 不应触发"

        # 同一文件再写一次（无新事件）→ 不触发
        n = len(event_batches)
        write_state(state_path, [
            {"s": 4, "t": 4, "e": "tank_down", "a": "Tank"},
            {"s": 5, "t": 5, "e": "incap", "a": "Rochelle"},
        ])
        time.sleep(0.8)
        assert len(event_batches) == n, "重复事件被重复触发"

        # 3) brain：真实摘要 + mock 回复 + 每小时重置（0 分钟 = 每次都重置）
        summary = state_summary(w.state)
        assert "c1m1_hotel" in summary and "普感342" in summary, summary
        assert "feudal" in summary and "机器人" in summary, summary

        brain = BuddyBrain(url, "测试人设", reset_minutes=60)
        r1 = brain.chat("（战况）坦克出现了", w.state)
        assert r1.startswith("收到："), r1
        assert MockProxy.last_body.get("provider") == "free", "默认应带 provider=free"
        assert MockProxy.last_body.get("reasoning_effort") == "none", "陪玩请求应关闭思考"
        assert len(brain.history) == 2, brain.history
        r2 = brain.chat("刚才那波帅不帅", w.state)
        assert len(brain.history) == 4
        assert any("坦克" in m["content"] for m in brain.history), "历史应保留上一轮"

        brain_fast = BuddyBrain(url, "测试人设", reset_minutes=0)  # 立即重置
        brain_fast.chat("第一句", None)
        time.sleep(0.02)
        brain_fast.chat("第二句", None)
        assert len(brain_fast.history) == 2, "应已重置只留最新一轮"

        # QQ 群：多条群消息由 qqbot_bridge 放进当次 prompt；不读也不写 BuddyBrain 共享历史。
        brain_group = BuddyBrain(url, "测试人设", reset_minutes=60)
        brain_group.history = [{"role": "user", "content": "不该带上的旧历史"},
                               {"role": "assistant", "content": "旧回复"}]
        r_group = brain_group.chat("群里的新消息", None, use_history=False)
        assert r_group.startswith("收到："), r_group
        assert len(brain_group.history) == 2, brain_group.history
        assert all("群里的新消息" not in str(m.get("content")) for m in brain_group.history), \
            brain_group.history
        sent_msgs = MockProxy.last_body["messages"]
        assert all("不该带上的旧历史" not in str(m.get("content")) for m in sent_msgs), sent_msgs
        assert any("群里的新消息" in str(m.get("content")) for m in sent_msgs), sent_msgs

        # 3.5) 视觉消息形状：images → OpenAI content 数组（image_url 部件）
        r3 = brain.chat("这波打得好吗", w.state, images=["QUJD"])  # QUJD = "ABC" 的 b64
        assert r3.startswith("收到："), r3
        content = MockProxy.last_msg["content"]
        assert isinstance(content, list), "带图时 content 应为数组"
        kinds = [p.get("type") for p in content]
        assert "text" in kinds and "image_url" in kinds, kinds
        img_part = next(p for p in content if p["type"] == "image_url")
        assert img_part["image_url"]["url"].startswith("data:image/jpeg;base64,QUJD")
        brain.inspect_game_text("QUJD")
        assert "识别这张 GTA5 游戏截图" in MockProxy.last_msg["content"][0]["text"]
        assert "只提取清晰可见" in MockProxy.last_body["messages"][0]["content"]

        # 3.6) TTS 关闭时不发声
        from tts import Speaker

        assert Speaker({"provider": "off"}).speak("测试") is False

        # 3.7) 双语回复拆分：「日：」日语本体 + 「中：」字幕翻译，顺序不限
        zh, ja = split_reply("这波打得太帅了\n日：今のは決まったね、すごいよ。")
        assert zh == "这波打得太帅了" and "決まった" in ja, (zh, ja)
        zh, ja = split_reply("中：稳住别浪\n日：落ち着いて、調子に乗らないで。")
        assert zh == "稳住别浪" and ja.startswith("落ち着いて"), (zh, ja)
        # 新约定：日：在前、中：在后
        zh, ja = split_reply("日：主さま、少しお休みくださいまし\n中：主上，去歇一会儿吧")
        assert zh == "主上，去歇一会儿吧" and ja.startswith("主さま"), (zh, ja)
        zh, ja = split_reply("没有日语行的回复")
        assert zh == "没有日语行的回复" and ja == "", (zh, ja)

        # 3.8) MHW AOB 引擎：通配 + RIP 相对寻址解析（合成字节验证）
        from mhw_reader import aob_search
        import struct as _struct

        aob = "48 8B 05 ?? ?? ?? ?? 48 8B 88"
        disp = 0x00123456
        needle = bytes.fromhex("488B05") + _struct.pack("<i", disp) + bytes.fromhex("488B88")
        hay = b"\x90" * 100 + needle + b"\xCC" * 50
        off = aob_search(hay, aob)
        assert off == 100, off
        got = _struct.unpack_from("<i", hay, off + 3)[0]
        target = off + 3 + 4 + got  # RIP 相对目标
        assert target == 100 + 7 + disp

        # 3.9) MHW 状态摘要
        from mhw_reader import mhw_state_summary

        s = mhw_state_summary({
            "session_slain": 2,
            "monsters": [
                {"em": "em/em105_00", "hp": 3000.0, "max_hp": 12000.0},
                {"em": "em/em107_01", "hp": 0.0, "max_hp": 9000.0},
            ],
        })
        assert "已讨伐:2只" in s and "25%" in s and "已讨伐" in s, s

        # 3.10) ZCode CLI：命令拼装 + 输出解析（去 ANSI、取最后段落）
        from zcode_cli import build_cmd, parse_output

        cmd = build_cmd("看下报错", "D:/z.cjs", "E:/code", ["C:/a.jpg", "C:/b.jpg"])
        assert cmd[:2] == ["node", "D:/z.cjs"]
        assert cmd[cmd.index("--prompt") + 1] == "看下报错"
        assert cmd[cmd.index("--cwd") + 1] == "E:/code"
        att = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--attach"]
        assert att == ["C:/a.jpg", "C:/b.jpg"], att
        assert parse_output("步骤1...\n\n步骤2...\n\n收到") == "收到"
        assert parse_output("\x1b[32m绿色\x1b[0m\n\n最终答案") == "最终答案"
        assert parse_output("") == ""

        # 3.11) GTA5 数据源：假状态文件 → 事件出台词 + 摘要 + aiclient 路由
        from gta5_reader import Gta5Watcher, gta5_state_summary

        gta5_path = Path(td) / "game_buddy_state_gta5.json"
        g_online, g_batches = [], []

        def write_gta5_state(events: list[dict]) -> None:
            data = {
                "v": 1, "game": "gta5", "ts": int(time.time()), "uptime": 1200,
                "player": {"char": "Michael", "hp": 85, "armor": 40,
                           "money": 512340, "wanted": 2, "dead": False, "busted": False},
                "vehicle": {"in": True, "name": "ZENTORNO", "speed_kmh": 132, "body": 640},
                "place": {"zone": "Vinewood Hills", "street": "North Rockford Dr"},
                "events": events,
                "seq": events[-1]["s"] if events else 0,
            }
            gta5_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        gw = Gta5Watcher(
            str(gta5_path),
            on_events=lambda ph, st: g_batches.append(ph),
            on_online=lambda: g_online.append(1),
            on_offline=lambda: None,
            poll_sec=0.2,
        )
        gw.start()

        # 首连：吃历史
        write_gta5_state([{"s": 1, "t": 1, "e": "vehicle_enter", "a": "ZENTORNO"}])
        deadline = time.time() + 3
        while not g_online and time.time() < deadline:
            time.sleep(0.05)
        assert g_online, "GTA5 上线信号没来"
        assert not g_batches, "GTA5 首连不应触发历史事件"

        # 新事件：通缉升级
        write_gta5_state([
            {"s": 1, "t": 1, "e": "vehicle_enter", "a": "ZENTORNO"},
            {"s": 2, "t": 2, "e": "wanted_rise", "a": "3"},
        ])
        deadline = time.time() + 3
        while not g_batches and time.time() < deadline:
            time.sleep(0.05)
        assert g_batches, "GTA5 新事件没触发"
        assert "通缉升级到 3 星" in g_batches[0], g_batches
        assert "Wasted" not in g_batches[0], "未发生的事件不应出现"

        gs = gta5_state_summary(gw.state)
        assert "游戏:GTA5剧情" in gs and "麦克" in gs, gs
        assert "512340" in gs and "ZENTORNO" in gs and "通缉2星" in gs, gs
        assert "Vinewood Hills" in gs, gs

        # aiclient 路由：game=gta5 → gta5 摘要进 system
        brain_gta5 = BuddyBrain(url, "测试人设", reset_minutes=60)
        brain_gta5.chat("现在啥情况", gw.state)
        sysmsg = MockProxy.last_body["messages"][0]["content"]
        assert "游戏:GTA5剧情" in sysmsg and "ZENTORNO" in sysmsg, sysmsg
        gw.stop()

        # 3.11b) RE4 数据源：假状态文件 → 事件出台词 + 摘要 + aiclient 路由
        from re4_reader import Re4Watcher, re4_state_summary

        re4_path = Path(td) / "re4_game_buddy_state.json"
        r_online, r_batches = [], []

        def write_re4_state(events: list[dict]) -> None:
            data = {
                "v": 1, "game": "re4", "ts": int(time.time()), "uptime": 600,
                "player": {"name": "里昂", "kind": 200000, "hp": 640.0, "max": 1200.0, "dead": False},
                "partner": {"name": "艾什莉", "hp": 500.0, "max": 600.0},
                "money": 53200,
                "weapon": {"name": "SG-09 R", "ammo": 9, "cap": 12},
                "scene": "st40_100",
                "enemies": [{"name": "Ch4faz0", "kind": 400001, "hp": 8000.0, "max": 20000.0, "boss": True}],
                "enemies_alive": 5,
                "kills": 12,
                "events": events,
                "seq": events[-1]["s"] if events else 0,
            }
            re4_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        rw = Re4Watcher(
            str(re4_path),
            on_events=lambda ph, st: r_batches.append(ph),
            on_online=lambda: r_online.append(1),
            on_offline=lambda: None,
            poll_sec=0.2,
        )
        rw.start()

        # 首连：吃历史
        write_re4_state([{"s": 1, "t": 1, "e": "boss_engage", "a": "Ch4faz0"}])
        deadline = time.time() + 3
        while not r_online and time.time() < deadline:
            time.sleep(0.05)
        assert r_online, "RE4 上线信号没来"
        assert not r_batches, "RE4 首连不应触发历史事件"

        # 新事件：强敌倒下
        write_re4_state([
            {"s": 1, "t": 1, "e": "boss_engage", "a": "Ch4faz0"},
            {"s": 2, "t": 2, "e": "boss_down", "a": "Ch4faz0"},
        ])
        deadline = time.time() + 3
        while not r_batches and time.time() < deadline:
            time.sleep(0.05)
        assert r_batches, "RE4 新事件没触发"
        assert "Ch4faz0被击杀了" in r_batches[0], r_batches
        assert "强敌出现" not in r_batches[0], "旧事件不应重复出现"

        rs = re4_state_summary(rw.state)
        assert "游戏:生化危机4重制版" in rs and "里昂" in rs, rs
        assert "53%" in rs and "SG-09 R" in rs and "强敌:Ch4faz0(40%)" in rs, rs
        assert "53200ptas" in rs and "本节已杀:12" in rs, rs

        brain_re4 = BuddyBrain(url, "测试人设", reset_minutes=60)
        brain_re4.chat("现在啥情况", rw.state)
        sysmsg = MockProxy.last_body["messages"][0]["content"]
        assert "游戏:生化危机4重制版" in sysmsg and "里昂" in sysmsg, sysmsg
        rw.stop()

        # 3.12) 自动巡视：全屏抓图 + 配置项 + GLM 直连错误路径
        import base64 as _b64mod

        from config import DEFAULTS as _DEFAULT_CFG
        from config import load as _load_cfg
        assert _DEFAULT_CFG["ai_mode"] == "buddy", \
            "默认应走陪玩 AI supervisor，legacy zcode/swe 才会直连 CLI"
        assert _load_cfg()["auto_chat_minutes"] >= 0, "配置应含 auto_chat_minutes"
        from snip import grab_screen_b64

        shot = grab_screen_b64()
        raw = _b64mod.b64decode(shot)
        assert raw[:3] == b"\xff\xd8\xff" and len(raw) > 10_000, "应为有效 JPEG"

        # 「闲时看」窗口选择（对话窗下拉框）：窗口清单 + 按 exe 重找
        from snip import grab_window_b64, list_app_windows, resolve_watch_window

        wins = list_app_windows()
        assert isinstance(wins, list) and all(
            {"hwnd", "exe", "title"} <= set(w) for w in wins), \
            "窗口清单项应有 hwnd/exe/title"
        assert resolve_watch_window({"type": "window", "exe": "no_such_proc_xyz.exe"}) \
            == (None, ""), "找不到的 exe 应返回 (None,'')"
        assert resolve_watch_window({"type": "screen"}) == (None, ""), \
            "整屏模式不该去解析窗口"

        # 进游戏自动切游戏窗口：game_window / grab_game_window_only_b64
        # （无游戏进程时应返回空而不是回落整屏，回落与否由调用方决定）
        from snip import game_window, grab_game_window_only_b64

        gw = game_window()
        assert gw is None or {"hwnd", "exe", "title", "rect"} <= set(gw), \
            "game_window 应返回 hwnd/exe/title/rect 或 None"
        gimg, gtitle = grab_game_window_only_b64()
        if gw is None:
            assert gimg == "" and gtitle == "", "没游戏窗口应返回空（不回落整屏）"
        else:
            assert _b64mod.b64decode(gimg)[:3] == b"\xff\xd8\xff", "有游戏窗口应出 JPEG"

        from aiclient import DirectGLM as _DirectGLM

        glm_bad = _DirectGLM(base_url="http://127.0.0.1:1", model="m",
                            key_file=str(Path(td) / "no_key.json"))
        try:
            glm_bad.chat("hi")
            raise AssertionError("key 文件缺失应抛 AIOnlineError")
        except AIOnlineError:
            pass
        glm_dead = _DirectGLM(base_url="http://127.0.0.1:1", model="m",
                             key_file=str(Path(td) / "k.json"))
        (Path(td) / "k.json").write_text('{"apiKey":"test"}', encoding="utf-8")
        try:
            glm_dead.chat("hi")
            raise AssertionError("连接失败应抛 AIOnlineError")
        except AIOnlineError:
            pass

        # 3.12b) AI陪玩统一自适应节奏：看到 ÷2 / 没看到 ×2，「第一次」变化回 pivot 20 分钟，
        #        用户说话 = 看到，夹 [1 分钟, 12 小时]
        from cadence import AdaptiveCadence

        cad = AdaptiveCadence(start=1200)
        assert cad.gap == 1200 and cad.last_seen is None
        assert cad.observe(False) == 2400, "开机第一次没看到：无上一轮不算变化，直接 ×2"
        assert cad.observe(False) == 4800, "连续没看到：×2"
        assert cad.observe(False) == 9600
        assert cad.observe(None) == 9600 and cad.last_seen is False, "没拍到/不确定：频率不变"
        assert cad.observe(True) == 1200, "刚从没看到变看到：回到 pivot"
        assert cad.observe(True) == 600, "连续看到：÷2"
        assert cad.observe(True) == 300
        assert cad.observe(True) == 150
        assert cad.observe(True) == 75
        assert cad.observe(True) == 60, "÷2 后夹到最快 1 分钟"
        assert cad.observe(True) == 60, "已经最快就停在 1 分钟"
        assert cad.observe(False) == 1200, "刚从看到变没看到：又回到 pivot"
        assert cad.user_spoke() == 600 and cad.last_seen is True, "用户说话即使首次变化也减半，并记为看到"
        assert cad.user_spoke() == 300, "再说话：÷2"
        for _ in range(20):
            cad.observe(False)
        assert cad.gap == 43200, "×2 最慢夹到 12 小时"
        assert cad.observe(True) == 1200, "12 小时后看到人：回到 pivot"
        assert AdaptiveCadence(start=0).gap == 60, "起始值也要夹到最快 1 分钟"
        assert AdaptiveCadence(start=99999).gap == 43200, "起始值也要夹到最慢 12 小时"
        small = AdaptiveCadence(start=300, min_gap=60, max_gap=600, pivot=1200)
        assert small.pivot == 600, "pivot 超出范围时夹进 [min, max]"
        fc = AdaptiveCadence(start=1200)
        assert not fc.is_first_change(True) and not fc.is_first_change(False), "开机首次判断（无上一轮）不算变化"
        assert not fc.is_first_change(None), "没拍到/不确定不算变化"
        fc.observe(True)
        assert not fc.is_first_change(True) and fc.is_first_change(False), "只有看到↔没看到翻转才算「第一次」"
        # observe_simple（闲时键鼠调频，main._idle_screen_look 用）：
        # 不判「第一次变化」、不回 pivot、不切挡，纯 ÷2/×2
        idle = AdaptiveCadence(start=300)
        assert idle.observe_simple(False) == 600, "闲时没在动：×2，不回 pivot"
        assert idle.observe_simple(False) == 1200
        assert idle.observe_simple(True) == 600, "人回来在动：÷2，也不回 pivot"
        assert idle.observe_simple(True) == 300
        assert idle.last_seen is True
        assert idle.observe_simple(None) == 300 and idle.last_seen is True, "没判断不调"

        # 3.12b-2) 活跃度挡位（任务栏「活跃度」弹窗）：set_band 把间隔夹进挡位区间内自适应，
        #          挡位边界与任务栏配色分档（≤300 high / ≤2400 medium）对齐；
        #          2026-11-03 全距「自动」挡已移除（main 在第一次变化时自动切中挡），
        #          set_band(None) 仅作纯计算能力保留
        from cadence import ACTIVITY_BANDS

        assert ACTIVITY_BANDS["high"] == (60, 300), "高挡 1~5 分钟"
        assert ACTIVITY_BANDS["medium"] == (600, 2400), "中挡 10~40 分钟"
        assert ACTIVITY_BANDS["low"] == (3600, 43200), "低挡 1~12 小时"
        hi = AdaptiveCadence(start=1200)
        hi.set_band(ACTIVITY_BANDS["high"])
        assert hi.gap == 300, "切到高挡：当前间隔立即夹进挡内"
        assert hi.observe(False) == 300, "开机首次判断不算变化：×2 夹挡顶"
        assert hi.observe(False) == 300, "挡内没看到：×2 但不出挡"
        assert hi.observe(True) == 300, "刚变看到：回 pivot，仍夹在挡内"
        assert hi.observe(True) == 150, "挡内连续看到：÷2"
        assert hi.observe(True) == 75
        assert hi.observe(True) == 60, "÷2 夹到挡底（=全距最快 1 分钟）"
        hi.set_band(None)
        assert hi.gap == 60 and hi._band is None, "不限挡（纯计算能力，main 已不用）：区间清掉，当前间隔不动"
        assert hi.observe(False) == 1200, "不限挡：第一次变化回 pivot"
        lo = AdaptiveCadence(start=1200)
        lo.set_band(ACTIVITY_BANDS["low"])
        assert lo.gap == 3600, "切到低挡：夹到 1 小时起步"
        assert lo.observe(False) == 7200, "开机首次判断不算变化：×2"
        assert lo.observe(False) == 14400, "低挡内没看到：继续放慢"
        assert lo.observe(False) == 28800
        for _ in range(20):
            lo.observe(False)
        assert lo.gap == 43200, "低挡上限 = 全距上限 12 小时"
        assert lo.observe(True) == 3600, "低挡内看到人：回 pivot 后夹到挡底，不出挡"
        mid = AdaptiveCadence(start=60)
        mid.set_band(ACTIVITY_BANDS["medium"])
        assert mid.gap == 600, "切到中挡：60 秒夹到 10 分钟起步"
        narrow = AdaptiveCadence(start=1200, min_gap=3600, max_gap=7200)
        narrow.set_band(ACTIVITY_BANDS["high"])
        assert narrow.gap == 3600, "配置全距和挡位不相交：区间收敛成单点，不出 lo>hi"

        # 3.12c) 巡视回复第三行「人：有/无/不确定」：抽出来不进字幕，且不从台词衣服描述推标签
        from aiclient import split_seen_marker

        body, seen = split_seen_marker("椅背挂着黑衣服，用户不在座位。\n日：上着が椅子に掛かってる。\n人：无")
        assert seen is False and "衣服" in body, "不能从台词/衣服描述代替显式人身标签"
        assert split_reply(body) == ("椅背挂着黑衣服，用户不在座位。", "上着が椅子に掛かってる。")
        assert split_seen_marker("看见用户本人。\n日：人が見える。\n人:有")[1] is True
        assert split_seen_marker("背景里有东西，但无法判断是不是人。\n日：\n人：不确定")[1] is None
        assert split_seen_marker("a\n日：b\n人：没有")[1] is False
        assert split_seen_marker("只有两行\n日：にぎょう") == ("只有两行\n日：にぎょう", None), "无标记原样返回"
        assert split_seen_marker("a\n人：看不清") == ("a", None), "不确定：抽掉标记行但频率不调"

        # 3.12c-2) 多段回复（2026-11-16）：日：行起新段，中：/无标记行并入本段字幕，
        #          一段一组逐段上字幕+朗读；旧式单行日：+中： 仍是一段
        from aiclient import split_reply_segments

        assert split_reply_segments("日：あ。\n中：第一句。\n日：い。\n中：第二句。") == \
            [("第一句。", "あ。"), ("第二句。", "い。")], "两段日：/中：对拆两段"
        assert split_reply_segments("日：あ。\n中：就一句。") == [("就一句。", "あ。")], \
            "旧式单行仍一段，与 split_reply 口径一致"
        assert split_reply_segments("前面没标记\n日：あ。\n中：字幕") == \
            [("前面没标记", "あ。"), ("字幕", "")], \
            "日：前的无标记行和日：配成倒序对（字幕随朗读）；末尾中文行单成一段"
        assert split_reply_segments("中：就一句\n日：あ。") == [("就一句", "あ。")], \
            "中：在前日：在后也配一段"
        assert split_reply_segments("日：あ。\n日：い。\n中：只给第二段字幕") == \
            [("", "あ。"), ("只给第二段字幕", "い。")], "没中：的段字幕给空，朗读照旧"
        assert split_reply_segments("纯中文没有日语行") == [("纯中文没有日语行", "")]
        assert split_reply("日：あ。\n中：一。\n日：い。\n中：二。") == ("一。 二。", "あ。 い。"), \
            "split_reply 把多段合并成一条（记录/历史用）"

        # 3.12d) AI陪玩开关：默认开；save_key 只回写一个键，坏 JSON 不覆盖
        import config as _cfgmod

        defaults = _load_cfg()
        assert defaults["ai_buddy"] in (True, False), "配置应含 ai_buddy 开关"
        assert _cfgmod.DEFAULTS["idle_watch"]["exe"] == "msedge.exe", \
            "闲时看默认应是 Edge 窗口（用户 2026-11-16 定）"
        assert {"min_gap_sec", "max_gap_sec", "pivot_sec"} <= set(defaults["buddy_cadence"])
        assert _cfgmod.DEFAULTS["buddy_activity_level"] == "medium", \
            "挡位默认中挡（全距自动挡已移除；config.load 是默认+本机 config.json 合并值，别在这断言具体挡位）"
        assert "auto_chat_adaptive" not in defaults, "旧的 auto_chat_adaptive 已并入 buddy_cadence"
        real_cfg_path = _cfgmod.CONFIG_PATH
        try:
            _cfgmod.CONFIG_PATH = Path(td) / "cfg.json"
            _cfgmod.CONFIG_PATH.write_text('{"auto_chat_minutes": 1}', encoding="utf-8")
            _cfgmod.save_key("ai_buddy", False)
            assert json.loads(_cfgmod.CONFIG_PATH.read_text(encoding="utf-8")) == \
                {"auto_chat_minutes": 1, "ai_buddy": False}, "只加 ai_buddy，不写默认值"
            assert _cfgmod.load()["ai_buddy"] is False
            _cfgmod.CONFIG_PATH.write_text("{坏的", encoding="utf-8")
            try:
                _cfgmod.save_key("ai_buddy", True)
                raise AssertionError("坏 JSON 应抛 ValueError")
            except ValueError:
                pass
            assert _cfgmod.CONFIG_PATH.read_text(encoding="utf-8") == "{坏的", "坏 JSON 不能被覆盖"

            # 3.12e) 角色卡（characters.py + config "character"）：默认玛丽，卡片垫底合并
            from characters import DEFAULT_CHARACTER, card as _card
            assert "先生" in _card("mari")["voice_style"], "玛丽卡要称用户「先生」"
            assert "主さま" in _card("kokkoro")["voice_style"], "可可萝卡要称用户「主さま」"
            assert _card("不存在") is _card(DEFAULT_CHARACTER), "未知卡名回默认卡"
            gi = _card("mari")["tts"]["gsv_infer"]
            assert Path(gi["gpt_model"]).exists() and Path(gi["sovits_model"]).exists(), \
                "玛丽模型文件缺失（mari_ckpt/）"
            assert Path(gi["spk_audio"]).exists(), "玛丽参照音缺失（mari_wav/）"
            _cfgmod.CONFIG_PATH.write_text('{"auto_chat_minutes": 1}', encoding="utf-8")
            assert "先生" in _cfgmod.load()["voice_style"], "默认角色卡 = 玛丽"
            _cfgmod.CONFIG_PATH.write_text('{"character": "kokkoro"}', encoding="utf-8")
            k = _cfgmod.load()
            assert "主さま" in k["voice_style"] and k["tts"]["gsv_preset"] == "kokkoro"
            assert "kokkoro-e10" in k["tts"]["gsv_infer"]["gpt_model"]
            _cfgmod.CONFIG_PATH.write_text(
                '{"character": "mari", "voice_style": "自定义口风",'
                ' "tts": {"gsv_preset": "amatsukaze"}}', encoding="utf-8")
            m = _cfgmod.load()
            assert m["voice_style"] == "自定义口风" and m["tts"]["gsv_preset"] == "amatsukaze", \
                "config.json 显式键要压住卡片值"
            assert "mari-e10" in m["tts"]["gsv_infer"]["gpt_model"], "没显式写的 tts 键仍吃卡片"
        finally:
            _cfgmod.CONFIG_PATH = real_cfg_path

        # 3.13) 陪玩记录：落盘 + 页面接口（DIR 指到临时目录，不碰真实数据）
        import io as _io
        import urllib.request as _ureq

        import autoshots

        autoshots.DIR = Path(td) / "shots"
        autoshots.HISTORY = autoshots.DIR / "history.json"
        jpeg_b64 = _b64mod.b64encode(raw).decode("ascii")
        autoshots.record(jpeg_b64, "这波走得妙", "日：ナイス判断。", "gta5",
                         "游戏:GTA5剧情；角色:富兰克林",
                         person_img_b64=jpeg_b64, person_present=True,
                         person_label_source="glm", person_label_model="gpt-6.1-luna")
        autoshots.record(jpeg_b64, "椅背挂着衣服", "日：", "gta5", "",
                         person_img_b64=jpeg_b64, person_present=False,
                         person_label_source="glm", person_label_model="gpt-6.1-luna")
        autoshots.record("", "不确定", "", "gta5", "",
                         person_img_b64=jpeg_b64, person_label_source="glm_maybe",
                         person_label_model="gpt-6.1-luna")
        assert autoshots.person_label_stats()["present"] == 1
        assert autoshots.person_label_stats()["absent"] == 1
        assert autoshots.person_label_stats()["maybe_relabel"] == 1
        assert autoshots.person_label_stats()["by_model"]["gpt-6.1-luna"] == {"present": 1, "absent": 1}
        from autoshots import PAGE as _shots_page
        assert "椅背上的衣服" not in _shots_page  # 标注要求写在视觉提示词，不泄漏/依赖旧台词文本
        autoshots.record("", "只有文字的一条", "", "mhw", "")
        srv2 = autoshots.start_server(port=0)
        port2 = srv2.server_address[1]
        entries = json.loads(_ureq.urlopen(
            f"http://127.0.0.1:{port2}/api/entries", timeout=10).read())
        assert entries[0]["zh"] == "只有文字的一条", entries[:2]
        assert entries[2]["img"].endswith(".jpg"), entries
        assert entries[2]["person_present"] is False and entries[2]["person_label_source"] == "glm"
        assert Path(autoshots.DIR / entries[2]["person_img"]).exists()
        labels_resp = json.loads(_ureq.urlopen(f"http://127.0.0.1:{port2}/api/person-labels", timeout=10).read())
        assert (labels_resp["present"], labels_resp["absent"], labels_resp["maybe_relabel"]) == (1, 1, 1), labels_resp
        img_bytes = _ureq.urlopen(
            f"http://127.0.0.1:{port2}/img/{entries[2]['img']}", timeout=10).read()
        assert img_bytes[:3] == b"\xff\xd8\xff", "图片接口应返回 JPEG"
        page = _ureq.urlopen(f"http://127.0.0.1:{port2}/", timeout=10).read()
        assert "陪玩记录".encode() in page, "页面应可访问"
        # 目录穿越被 basename 消化：逃不出 DIR，外面的文件 404
        try:
            _ureq.urlopen(f"http://127.0.0.1:{port2}/img/..%2F..%2Fwin.ini", timeout=10)
            raise AssertionError("穿越请求应 404")
        except _ureq.HTTPError as e:
            assert e.code == 404, e.code
        # /api/idle-cam：provider 注入 + CORS（任务栏活跃度/倒计时读这个）
        autoshots.set_status_provider(lambda: {"gap_sec": 1200, "activity": "medium", "busy": False})
        resp = _ureq.urlopen(f"http://127.0.0.1:{port2}/api/idle-cam", timeout=10)
        assert resp.headers.get("Access-Control-Allow-Origin") == "*", "接口应放开跨域"
        assert json.loads(resp.read())["gap_sec"] == 1200
        autoshots.set_status_provider(None)
        assert json.loads(_ureq.urlopen(
            f"http://127.0.0.1:{port2}/api/idle-cam", timeout=10).read()) == {"enabled": False}
        # /api/devin-progress：Devin/爬楼看守状态透传（任务栏/排查页可直接读）
        autoshots.set_devin_provider(lambda: {"enabled": True, "training_text": "训练停了"})
        assert json.loads(_ureq.urlopen(
            f"http://127.0.0.1:{port2}/api/devin-progress", timeout=10).read())["training_text"] == "训练停了"
        autoshots.set_devin_provider(None)
        assert json.loads(_ureq.urlopen(
            f"http://127.0.0.1:{port2}/api/devin-progress", timeout=10).read()) == {"enabled": False}

        autoshots.set_chat_handler(lambda payload: {
            "ok": True,
            "reply": "网页你好",
            "echo": payload.get("text"),
            "images": len(payload.get("images") or []),
        })
        chat_req = _ureq.Request(
            f"http://127.0.0.1:{port2}/api/chat",
            data=json.dumps({"text": "你好", "images": ["a"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        chat_resp = json.loads(_ureq.urlopen(chat_req, timeout=10).read())
        assert chat_resp["ok"] and chat_resp["echo"] == "你好" and chat_resp["images"] == 1, chat_resp
        autoshots.set_chat_handler(None)
        try:
            _ureq.urlopen(chat_req, timeout=10)
            raise AssertionError("未注入聊天 handler 时应 503")
        except _ureq.HTTPError as e:
            assert e.code == 503, e.code

        # /context + /api/context-monitor：上下文构成监控页与摘要/详情接口
        import contextmon

        mon_entries = contextmon.entries(20)
        assert any(e.get("kind") == "buddy_chat" for e in mon_entries), "BuddyBrain 调用应被监控记录"
        ctx_page = _ureq.urlopen(f"http://127.0.0.1:{port2}/context", timeout=10).read()
        assert "AI陪玩上下文监控".encode() in ctx_page
        mon_api = json.loads(_ureq.urlopen(
            f"http://127.0.0.1:{port2}/api/context-monitor?limit=20", timeout=10).read())
        assert mon_api["stats"]["count"] >= 1 and mon_api["entries"], mon_api
        first = next(e for e in mon_api["entries"] if e.get("kind") == "buddy_chat")
        assert "messages" not in first["composition"], "摘要接口不应带完整原始消息"
        detail = json.loads(_ureq.urlopen(
            f"http://127.0.0.1:{port2}/api/context-monitor/{first['id']}", timeout=10).read())
        assert detail["composition"]["messages"], "详情接口应带脱敏原始消息"
        assert detail["composition"]["total_chars"] >= detail["composition"]["system_chars"]
        assert "data:image/jpeg;base64" not in json.dumps(detail, ensure_ascii=False), "图片 base64 不应进监控"
        labels = [p["label"] for p in detail["composition"]["system_parts"]]
        assert any("人设" in x or "格式" in x or "口风" in x for x in labels), labels
        import mobilefanout

        mobilefanout.publish_subtitle(zh="手机字幕", ja="テスト", sub_id=9, audio_id="")
        poll = json.loads(_ureq.urlopen(
            f"http://127.0.0.1:{port2}/api/mobile/poll?since=0&wait=0", timeout=10).read())
        assert any(e.get("zh") == "手机字幕" for e in poll.get("events", [])), poll
        aid = mobilefanout.store_audio(b"RIFF" + b"\x00" * 40)
        assert aid and mobilefanout.read_audio(aid), aid
        wav_http = _ureq.urlopen(
            f"http://127.0.0.1:{port2}/api/mobile/audio/{aid}", timeout=10).read()
        assert wav_http.startswith(b"RIFF"), wav_http[:8]

        srv2.shutdown()

        # 3.14) 闲时看一眼：假舵机板（/snap /move）+ 半路断连重试 + busy/掉线错误路径
        from http.server import BaseHTTPRequestHandler as _BH, HTTPServer as _HS

        from camera import CameraError, snap_b64

        board = {"snaps": 0, "moves": [], "busy": False, "truncate_first": True}

        class FakeBoard(_BH):
            def log_message(self, *_a):  # noqa: D102
                pass

            def _json(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                if not self.path.startswith("/snap"):
                    return self._json(404, {"ok": False, "message": "not found"})
                board["snaps"] += 1
                if board["busy"]:
                    return self._json(503, {"ok": False, "message": "camera busy; stop stream first"})
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if board["truncate_first"]:
                    board["truncate_first"] = False
                    self.wfile.write(raw[: len(raw) // 2])  # 模拟板子发一半就 close
                    return
                self.wfile.write(raw)

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(n) or b"{}")
                if self.path != "/move":
                    return self._json(404, {"ok": False, "message": "not found"})
                board["moves"].append(payload)
                self._json(200, {"ok": True, "angle": payload.get("angle")})

        fb = _HS(("127.0.0.1", 0), FakeBoard)
        threading.Thread(target=fb.serve_forever, daemon=True).start()
        fb_base = f"http://127.0.0.1:{fb.server_address[1]}"
        # 第一张半路断连 → 自动重试一次成功
        got = _b64mod.b64decode(snap_b64(fb_base, None, timeout=5))
        assert got == raw and board["snaps"] == 2, ("断连应重试", board)
        # 给了角度：先 POST /move 再拍；speed 默认 5°/s（用户要求 ≤5），可传
        snap_b64(fb_base, 90, timeout=5)
        snap_b64(fb_base, 30, timeout=5, speed=3)
        assert board["moves"] == [{"angle": 90, "speed": 5}, {"angle": 30, "speed": 3}], board["moves"]
        # 推流占用 → 503，不重试，报 camera busy
        board["busy"], before = True, board["snaps"]
        try:
            snap_b64(fb_base, None, timeout=5)
            raise AssertionError("busy 应抛 CameraError")
        except CameraError as e:
            assert "camera busy" in str(e) and board["snaps"] == before + 1, (e, board)
        board["busy"] = False
        fb.shutdown()
        # 板子掉线 → CameraError（重试后仍失败）
        try:
            snap_b64("http://127.0.0.1:1", None, timeout=2)
            raise AssertionError("掉线应抛 CameraError")
        except CameraError as e:
            assert "不通" in str(e), e
        idle_cfg = _load_cfg()["idle_cam"]
        assert {"minutes", "url", "angle"} <= set(idle_cfg), idle_cfg

        # AI 不在线
        brain_dead = BuddyBrain("http://127.0.0.1:1/api/chat", "x")
        try:
            brain_dead.chat("hi", None)
            raise AssertionError("离线应抛 AIOnlineError")
        except AIOnlineError:
            pass

        # 4) 下线检测：删文件 + 等 20s 判定 —— 用时间作弊代替真等
        state_path.unlink()
        w._mtime = time.time() - 25  # 模拟早就停更
        w._tick()
        assert got_offline, "停更后应报下线"

        w.stop()
        srv.shutdown()

        # 3.13) aiped：动行抽取 + 事件节流 + HTTP 口端到端（假 buddy，不 import main）
        import aiped as _aiped
        import queue as _queue

        kept, cmds = _aiped.extract_commands('好啊\n日：はい\n动：[{"action":"wander"}]')
        assert cmds == [{"action": "wander"}], cmds
        assert "动：" not in kept and "好啊" in kept, kept
        kept2, cmds2 = _aiped.extract_commands("就跟着你\n日：ついていくよ")
        assert cmds2 == [] and "跟着" in kept2, (kept2, cmds2)
        _, bad = _aiped.extract_commands("动：[坏的")
        assert bad == [], bad

        _aiped._last_llm = 0.0
        txt, need = _aiped.build_user_text(
            {"you": {"health": 99}, "events": [{"type": "user_text", "text": "你好"}]})
        assert need and "你好" in txt and "当前局势" in txt, (need, txt)
        story_txt, story_need = _aiped.build_user_text({
            "context": {"source": "gta5-story", "cutscene": False},
            "events": [{"type": "user_text", "text": "刚才他说什么"}],
        })
        assert story_need and "字幕" in story_txt and "不能据此猜任务内容" in story_txt
        assert _aiped.STORY_OCR_INTERVAL_SEC == 10
        _, cutscene_need = _aiped.build_user_text({
            "context": {"source": "gta5-story", "cutscene": True}, "events": []})
        assert not cutscene_need, "过场期间只采 OCR，不触发自主对话"
        _aiped._story_flow.clear()
        _aiped._story_last_text = ""
        _aiped._record_story_text("  Franklin: Let's go.  ")
        _aiped._record_story_text("Franklin: Let's go.")
        _aiped._record_story_text("NONE")
        assert [line for _, line in _aiped._story_flow] == ["Franklin: Let's go."]
        flow_text, _ = _aiped.build_user_text({
            "context": {"source": "gta5-story"},
            "events": [{"type": "user_text", "text": "刚才发生了什么"}],
        })
        assert "Franklin: Let's go." in flow_text
        fivem_txt, _ = _aiped.build_user_text({
            "context": {"source": "fivem", "weapon_help": "x", "shoot_help": "y",
                        "shoot_ped_help": "z"},
            "events": [{"type": "user_text", "text": "给我枪"}],
        })
        assert "give_weapon" in fivem_txt and '"action":"shoot"' in fivem_txt
        assert "shoot_ped" in fivem_txt and "last_action" in fivem_txt
        bare_txt, _ = _aiped.build_user_text({
            "context": {"source": "fivem"},
            "events": [{"type": "user_text", "text": "hi"}],
        })
        assert "give_weapon" not in bare_txt and "shoot_help" not in bare_txt
        assert "shoot_ped" not in bare_txt
        fw_txt, fw_need = _aiped.build_user_text({
            "context": {"source": "feudalworld", "same_vehicle": False},
            "events": [{"type": "user_text", "text": "跳一下"}],
        })
        assert fw_need and "FeudalWorld" in fw_txt and "可用 action 只有" in fw_txt
        assert "jump" in fw_txt and "follow" in fw_txt
        assert "give_weapon" not in fw_txt and "last_action" not in fw_txt
        _aiped._last_llm = time.monotonic()  # 模拟 handle_state 刚成功对话过
        _, need = _aiped.build_user_text({"events": []})
        assert not need, "刚说过话，无事件不应触发"
        _aiped._last_llm = time.monotonic() - _aiped.AUTO_TICK_SEC - 1
        _, need = _aiped.build_user_text({"events": []})
        assert need, "超时应自主活跃"
        _aiped._last_llm = time.monotonic() - 1
        _, need = _aiped.build_user_text(
            {"events": [{"type": "damage", "who": "you", "amount": 10}]})
        assert not need, "受伤在冷却内不应触发"
        assert _aiped.extract_wait("好\n日：はい\n等：600") == ("好\n日：はい", 600)
        assert _aiped.extract_wait("等：2")[1] == 30
        assert _aiped.extract_wait("等：99999")[1] == 3600
        assert _aiped.extract_wait("等：无效")[1] == _aiped.AUTO_TICK_SEC
        _aiped._next_auto_at = time.monotonic() + 600
        _aiped._last_llm = time.monotonic() - 200
        assert not _aiped.build_user_text({"events": []})[1]
        assert _aiped.build_user_text({"events": [{"type": "user_text", "text": "上车"}]})[1]
        _aiped._next_auto_at = time.monotonic() - 1
        assert _aiped.build_user_text({"events": []})[1]
        veh_txt, veh_need = _aiped.build_user_text(
            {"events": [{"type": "board_vehicle", "who": "you", "vehicle": "BUFFALO"}]})
        assert veh_need and "BUFFALO" in veh_txt and "上车" in veh_txt, (veh_need, veh_txt)
        exit_txt, exit_need = _aiped.build_user_text(
            {"events": [{"type": "exit_vehicle", "who": "you", "vehicle": "BUFFALO"}]})
        assert exit_need and "BUFFALO" in exit_txt and "下车" in exit_txt, (exit_need, exit_txt)
        _aiped._last_llm = time.monotonic() - 100  # 出开车冷却窗口
        prox_txt, prox_need = _aiped.build_user_text(
            {"events": [{"type": "vehicle_close", "who": "you",
                         "meters": 4.2, "speed_kmh": 32}]})
        assert prox_need and "车" in prox_txt and "4.2" in prox_txt and "32" in prox_txt, (prox_need, prox_txt)
        close_txt, close_need = _aiped.build_user_text(
            {"events": [{"type": "too_close", "who": "you", "meters": 1.5}]})
        assert close_need and "太近" in close_txt, (close_need, close_txt)
        _aiped._last_llm = time.monotonic()  # 冷却内：条件持续也不再触发
        _, prox_blocked = _aiped.build_user_text(
            {"events": [{"type": "vehicle_close", "who": "you", "meters": 3.0}]})
        assert not prox_blocked, "距离事件冷却内不应触发"
        _aiped._next_auto_at = 0.0

        class _FakeAipedBrain:
            def __init__(self):
                self.calls = 0
                self.last_model_label = "fake-model"

            def chat(self, t, images=None, origin="", meta_out=None):
                self.calls += 1
                self.last_text = t
                self.last_images = images
                self.last_origin = origin
                if meta_out is not None:
                    meta_out["assistant_idx"] = 0
                return "收到啦，跟着你\n日：ついていく\n动：[{\"action\":\"follow\"}]\n等：600"

        class _FakeBuddy:
            def __init__(self):
                self.brain = _FakeAipedBrain()
                self.ui = _queue.Queue()
                self.speak_q = _queue.Queue()
                self._seg_seq = 0

            def _emit_segments(self, segments, *, model_label="", source=None,
                               brain_idx=None):
                """与 main._emit_segments 同形：发首段 text+speak，余段只排 speak。"""
                segs = [(z, j) for z, j in segments if (z or j)]
                if not segs:
                    return 0
                self._seg_seq += 1
                sid = self._seg_seq
                zh, ja = segs[0]
                self.ui.put(("text", {"text": zh, "sub_id": sid,
                                      "wait_voice": bool(ja),
                                      "model": model_label, "source": source}))
                self.speak_q.put((sid, ja))
                for _zh2, ja2 in segs[1:]:
                    self.speak_q.put((sid, ja2))
                return sid

        fb = _FakeBuddy()
        original_capture = _aiped.capture_game_screen
        _aiped.capture_game_screen = lambda: "fake-game-screen"
        asrv = _aiped.start_server(fb, 0, log=lambda m: None)
        aport = asrv.server_address[1]

        def _aiped_post(body: bytes) -> dict:
            req = urllib.request.Request(
                f"http://127.0.0.1:{aport}/aiped/state", data=body,
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode("utf-8"))

        _aiped._last_llm = 0.0
        resp = _aiped_post(json.dumps(
            {"you": {"health": 100},
             "context": {"source": "gta5-story"},
             "events": [{"type": "user_text", "text": "跟我走"}]},
            ensure_ascii=False).encode("utf-8"))
        assert resp["say"] == "收到啦，跟着你", resp
        assert resp["commands"] == [{"action": "follow"}], resp
        assert resp["user"] is True, resp
        assert fb.brain.last_images == ["fake-game-screen"], "GTA5 人物短对话也应带图以读取剧情字幕"
        assert abs(_aiped._next_auto_at - _aiped._last_llm - 300) < 0.01
        wake = _aiped.wake_status()
        assert wake and abs(wake["next_at"] - time.time()
                            - (_aiped._next_auto_at - time.monotonic())) < 2, wake
        assert wake["source"] == "gta5-story", wake
        user_event = fb.ui.get_nowait()
        assert user_event in (("chat_user", "跟我走"),
                              ("chat_user", {"text": "跟我走", "source": "gta5-story"}))
        sub = fb.ui.get_nowait()
        assert sub[0] == "text" and sub[1]["text"] == "收到啦，跟着你", sub
        assert sub[1].get("model") == "fake-model", sub  # 模型名随字幕透出给 8797/overlay
        assert fb.speak_q.get_nowait() == (sub[1]["sub_id"], "ついていく")
        resp2 = _aiped_post(b'{"events": []}')
        assert resp2 == {"say": "", "commands": []}, resp2
        assert fb.brain.calls == 1, fb.brain.calls  # 节流生效，没再调 brain
        # Ctrl+Alt+G follows the live ped route; commands return on its next heartbeat.
        assert _aiped.queue_manual_text("现在请跟我上车", "user-selected-screen")
        resp3 = _aiped_post(b'{"events": []}')
        assert resp3["commands"] == [{"action": "follow"}], resp3
        assert resp3["user"] is True, resp3
        assert fb.brain.calls == 2
        assert "上车" in fb.brain.last_text
        assert "enter_vehicle" in fb.brain.last_text
        assert fb.brain.last_images == ["user-selected-screen"]
        for message, expected in (("一二三四五", None), ("一二三四五六", ["fake-game-screen"])):
            assert _aiped.queue_manual_text(message)
            _aiped_post(b'{"events": []}')
            assert fb.brain.last_images == expected
        calls_after_input = fb.brain.calls
        _aiped_post(b'{"events": []}')
        assert fb.brain.calls == calls_after_input  # queued input consumed exactly once
        _aiped._last_llm = time.monotonic() - 181
        _aiped._next_auto_at = time.monotonic() - 1
        _aiped_post(b'{"events": []}')
        assert fb.brain.last_images == ["fake-game-screen"]
        _aiped._last_llm = time.monotonic() - 60
        _aiped._next_auto_at = time.monotonic() - 1
        _aiped_post(b'{"events": []}')
        assert fb.brain.last_images is None
        calls_before_off = fb.brain.calls
        fb._ai_buddy = False
        _aiped._next_auto_at = time.monotonic() - 1
        _aiped_post(b'{"events": []}')
        assert fb.brain.calls == calls_before_off  # global switch gates autonomous speech
        fb._ai_buddy = True
        _aiped._last_state_at = time.monotonic() - 11
        assert not _aiped.queue_manual_text("普通陪聊")
        with _aiped._dialogue_lock:
            assert _aiped.queue_manual_text("AI思考期间仍交给人物")
            assert _aiped.wake_status()["busy"]
        _aiped._manual_texts.clear()
        try:
            _aiped_post("{坏的".encode("utf-8"))
            raise AssertionError("坏 JSON 应 400")
        except urllib.error.HTTPError as e:
            assert e.code == 400, e.code
        asrv.shutdown()
        _aiped.capture_game_screen = original_capture

    # screenwatch：灭屏+锁屏两路信号汇总，只有翻转才回调
    from screenwatch import ScreenState

    flips: list[tuple[bool, str]] = []
    st = ScreenState(lambda awake, why: flips.append((awake, why)))
    st.feed_display(0)                        # 显示器灭 → 暂停
    assert flips == [(False, "屏幕灭")], flips
    st.feed_session(7)                        # 灭屏后再锁屏不重复回调
    assert len(flips) == 1
    st.feed_display(1)                        # 屏亮但还锁着 → 不恢复
    assert len(flips) == 1
    st.feed_session(8)                        # 解锁 → 恢复
    assert flips[-1] == (True, "解锁"), flips
    st.feed_display(2)                        # 变暗也当灭
    assert flips[-1] == (False, "屏幕灭"), flips
    st.feed_display(0)
    assert len(flips) == 3                    # 重复灭屏不再回调
    st.feed_display(99)                       # 未知值不管
    assert len(flips) == 3 and not st.awake
    st.feed_display(1)
    assert flips[-1] == (True, "屏幕亮"), flips

    # devintasks：<devin> 标签抽取 + 派遣/并发上限（mock run_swe，不真呼叫）
    import devintasks

    clean, tasks = devintasks.extract_devin_tasks(
        "日：任せてください。\n中：交给我吧。\n<devin>去 E:/code/game-dev 查同伴下车后走路朝向</devin>")
    assert "<devin>" not in clean and "交给我吧" in clean, clean
    assert tasks == ["去 E:/code/game-dev 查同伴下车后走路朝向"], tasks
    clean2, tasks2 = devintasks.extract_devin_tasks("日：はい。\n中：好的。")
    assert not tasks2 and clean2.strip().startswith("日："), (clean2, tasks2)

    done_events = []
    with patch("swe_cli.run_swe", return_value="修好了，下车朝向已校正") as _rs, \
         patch("swe_cli.blocked_remaining", return_value=0.0):
        ok, err = devintasks.launch_devin_task(
            "测试任务", lambda t, o, r: done_events.append((t, o, r)), log=lambda _m: None)
        assert ok, err
        deadline = time.time() + 5
        while not done_events and time.time() < deadline:
            time.sleep(0.02)
        assert done_events and done_events[0][1] is True, done_events
        assert "修好了" in done_events[0][2]
        # 提示词要求自包含与中文口语汇报
        sent_prompt = _rs.call_args[0][0]
        assert "委派" in sent_prompt and "转述给用户" in sent_prompt, sent_prompt[:300]
    assert devintasks.active_count() == 0
    bad_ok, bad_err = devintasks.launch_devin_task("", lambda *a: None, log=lambda _m: None)
    assert not bad_ok and bad_err

    # dshtasks：<dsh> 标签抽取 + 中转选话题 + DSH 输出解析（全程 mock，不真呼叫）
    import dshtasks

    clean, dsh_tasks = dshtasks.extract_dsh_tasks(
        "日：見てきます。\n中：我去看看。\n<dsh>去 E:/code/game-buddy 查 selftest 失败原因</dsh>")
    assert "<dsh>" not in clean and "我去看看" in clean, clean
    assert dsh_tasks == ["去 E:/code/game-buddy 查 selftest 失败原因"], dsh_tasks
    no_task_clean, no_tasks = dshtasks.extract_dsh_tasks("日：はい。\n中：好的。")
    assert not no_tasks and no_task_clean.strip().startswith("日："), (no_task_clean, no_tasks)

    _fake_topics = [
        {"id": "session-aaa", "title": "四足机器人", "last_prompt_at": 0, "prompt": "", "response": ""},
        {"id": "session-bbb", "title": "视频投稿", "last_prompt_at": 0, "prompt": "", "response": ""},
    ]
    with patch("dshtasks._plain_completion", return_value='{"pick": 1, "reason": "同话题"}'):
        pick = dshtasks.pick_dsh_topic("找四足模型", chat_url="http://x/api/chat",
                                       topics=_fake_topics)
    assert pick["session_id"] == "session-aaa", pick
    with patch("dshtasks._plain_completion",
               return_value='```json\n{"pick": 0, "reason": "都不相关"}\n```'):
        pick = dshtasks.pick_dsh_topic("新事情", chat_url="http://x/api/chat",
                                       topics=_fake_topics)
    assert pick["session_id"] == "", pick

    # 话题目录读取（Node 脚本真实扫会话文件由外部测试；这里 mock 读取结果）
    with patch("dshtasks._read_topics_via_node", return_value=[
        {"id": "session-b", "title": "后", "last_prompt_at": 2, "prompt": "", "response": ""},
        {"id": "session-a", "title": "前", "last_prompt_at": 1, "prompt": "", "response": ""},
    ]):
        listed = dshtasks.list_dsh_topics(cwd="E:/code", limit=1)
    assert [t["id"] for t in listed] == ["session-b"], listed

    dsh_done = []
    with patch("dshtasks._pick_and_run",
               return_value=("查完了，是缓存没清", "session-x")):
        ok, err = dshtasks.launch_dsh_task(
            "测试 DSH 任务", lambda t, o, r: dsh_done.append((t, o, r)),
            cfg={"cwd": "E:/code", "router": False}, log=lambda _m: None)
        assert ok, err
        deadline = time.time() + 5
        while not dsh_done and time.time() < deadline:
            time.sleep(0.02)
        assert dsh_done and dsh_done[0][1] is True and "缓存" in dsh_done[0][2], dsh_done
    assert dshtasks.active_count() == 0
    bad_ok, bad_err = dshtasks.launch_dsh_task("", lambda *a: None, log=lambda _m: None)
    assert not bad_ok and bad_err

    with TemporaryDirectory() as tdt:
        fake = Path(tdt) / "fake_acp.py"
        fake.write_text(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if not line:\n"
            "        continue\n"
            "    try:\n"
            "        msg = json.loads(line)\n"
            "    except Exception:\n"
            "        continue\n"
            "    mid = msg.get('id')\n"
            "    method = msg.get('method')\n"
            "    if method == 'initialize':\n"
            "        result = {'protocolVersion': 1}\n"
            "    elif method == 'session/new':\n"
            "        result = {'sessionId': 'session-new', 'configOptions': []}\n"
            "    elif method == 'session/resume':\n"
            "        result = {'configOptions': []}\n"
            "    elif method == 'session/prompt':\n"
            "        sid = (msg.get('params') or {}).get('sessionId')\n"
            "        notif = {'jsonrpc': '2.0', 'method': 'session/update', 'params': {\n"
            "            'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk',\n"
            "            'content': {'type': 'text', 'text': 'done'}}}}\n"
            "        sys.stdout.write(json.dumps(notif) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "        result = {'stopReason': 'end_turn'}\n"
            "    else:\n"
            "        result = {}\n"
            "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': result}) + '\\n')\n"
            "    sys.stdout.flush()\n",
            encoding="utf-8",
        )
        reply, sid = dshtasks.run_dsh_task(
            "测试", dsh_bin=str(fake), node=sys.executable, cwd=tdt,
            log=lambda _m: None, timeout_sec=30)
        assert reply == "done" and sid == "session-new", (reply, sid)
        reply2, sid2 = dshtasks.run_dsh_task(
            "测试续", session_id="session-old", dsh_bin=str(fake), node=sys.executable,
            cwd=tdt, log=lambda _m: None, timeout_sec=30)
        assert reply2 == "done" and sid2 == "session-old", (reply2, sid2)

    # DSH 派遣规则随配置开关；关掉时 system 里不该出现
    import config as _dsh_cfgmod

    assert any(p["key"] == "dsh_rules"
               for p in BuddyBrain(url, "测试人设")._system_parts(None))
    assert not any(p["key"] == "dsh_rules"
                   for p in BuddyBrain(url, "测试人设", dsh_context=False)._system_parts(None))
    assert _dsh_cfgmod.dsh_buddy_context_enabled({"dsh_buddy": {"context": False}}) is False
    assert _dsh_cfgmod.dsh_buddy_context_enabled({"dsh_buddy": {"context": True}}) is True
    assert _dsh_cfgmod.dsh_buddy_context_enabled({}) is True

    # topics：话题台账开/停/续/结/记 + 「题：」行抽取（临时 STORE，不碰真台账）
    import topics as _topics

    with TemporaryDirectory() as tdt:
        old_store = _topics.STORE
        _topics.STORE = Path(tdt) / "topics.json"
        try:
            t = _topics.open_topic("调查走路朝向问题")
            assert t["id"] == 1 and t["status"] == "active", t
            assert "调查走路朝向" in _topics.format_for_prompt()
            # 重复开同题不新增
            assert _topics.open_topic("调查走路朝向问题")["id"] == 1
            clean, res = _topics.extract_topic_cmds(
                "日：少し待ってください。\n中：请稍等。\n题：停 1\n题：记 1 等用户确认复现步骤")
            assert "题：" not in clean and "请稍等" in clean, clean
            assert any("挂起" in r for r in res), res
            assert any("已记" in r for r in res), res
            cur = _topics.list_topics()[0]
            assert cur["status"] == "paused" and cur["notes"][-1].startswith("等用户"), cur
            # 暂停话题仍留在台账里（等人解决），了结后才消失
            assert "挂起" in _topics.format_for_prompt()
            clean2, res2 = _topics.extract_topic_cmds("日：はい\n中：好的\n题：续 1\n题：结 1")
            assert any("进行中" in r for r in res2) and any("已了结" in r for r in res2), res2
            assert not _topics.list_topics() and not _topics.format_for_prompt()
            # 无题行的回复原样保留
            c3, r3 = _topics.extract_topic_cmds("日：はい。\n中：好的。")
            assert not r3 and "好的" in c3
        finally:
            _topics.STORE = old_store

    import schedulectl as _sched

    sample = (
        "日：わかりました。\n中：好，我帮你排今天。\n"
        '<schedule>{"date":"2026-01-01","summary":"测试","items":'
        '[{"start":"09:00","end":"10:00","title":"学习","category":"study"}]}</schedule>'
    )
    clean, data = _sched.extract_schedule_tag(sample)
    assert "<schedule>" not in clean and "好，我帮你排" in clean, clean
    assert data and data.get("date") == "2026-01-01", data
    norm = _sched.normalize_schedule(data, "2026-01-01")
    assert norm["generatedBy"] == "game-buddy" and len(norm["items"]) == 1, norm
    merged = _sched.merge_preserve_done(
        [{"start": "09:00", "title": "学习", "done": True}],
        [{"start": "09:00", "title": "学习", "category": "study"}],
    )
    assert merged[0].get("done") is True, merged

    # devinwatch：训练结果扫描、进程归类、状态文案（不真启动训练、不读真实 sessions.db）
    import sqlite3

    import devinwatch

    with TemporaryDirectory() as tdw:
        root = Path(tdw)
        repo = root / "quadruped-stairs"
        runs = repo / "sim" / "runs"
        seeds = repo / "seeds"
        runs.mkdir(parents=True)
        seeds.mkdir()
        seed_data = {"score": -2.5, "best_reach": {"peak_climb_m": 0.386}}
        (seeds / "quadreal-r1445.json").write_text(
            json.dumps(seed_data), encoding="utf-8")
        cold = devinwatch.collect_training_status(repo, processes=[])
        assert cold["state"] == "never_started", cold
        assert devinwatch.format_training_status(cold).startswith("四足爬楼梯训练：还没开始")
        result = dict(seed_data)
        result["best_reach"] = {"peak_climb_m": 0.75}
        (runs / "quadreal-r1446.json").write_text(
            json.dumps(result), encoding="utf-8")
        stopped = devinwatch.collect_training_status(repo, processes=[])
        assert stopped["state"] == "stopped", stopped
        prof = stopped["profiles"]["realquad"]
        assert prof["latest"]["round"] == 1446 and prof["latest"]["climb"] == 0.75
        fake_proc = {"pid": 123, "name": "python.exe",
                     "cmdline": r"python sim\autopilot_realquad.py",
                     "profile": devinwatch.process_profile(r"python sim\autopilot_realquad.py")}
        assert fake_proc["profile"] == "realquad"
        assert devinwatch.process_profile('python -c "print(\'autopilot_realquad.py\')"') == ""
        running = devinwatch.collect_training_status(repo, processes=[fake_proc])
        assert running["state"] == "running" and running["profiles"]["realquad"]["running"]
        result["best_reach"] = {"peak_climb_m": 1.40}
        (runs / "quadreal-r1447.json").write_text(
            json.dumps(result), encoding="utf-8")
        complete = devinwatch.collect_training_status(repo, processes=[])
        assert complete["state"] == "complete", complete
        assert "1.400/1.32m" in devinwatch.format_training_status(complete)

        # 本地 Devin sessions.db 最小表结构：tool 结尾且无锁 = interrupted；标题命中爬楼关键词。
        db = root / "sessions.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE sessions (id TEXT, working_directory TEXT, backend_type TEXT, model TEXT, agent_mode TEXT, created_at REAL, last_activity_at REAL, title TEXT, main_chain_id INTEGER, hidden INTEGER, metadata TEXT, workspace_dirs TEXT)")
        con.execute("CREATE TABLE message_nodes (session_id TEXT, node_id INTEGER, parent_node_id INTEGER, chat_message TEXT, created_at REAL, metadata TEXT)")
        now = time.time()
        con.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("sess-a", r"E:\code", "local", "swe", "code", now, now,
                     "继续四足机器人爬楼梯训练", 1, 0, "{}", "[]"))
        chat = {"role": "tool", "content": "训练输出摘要", "tool_calls": []}
        con.execute("INSERT INTO message_nodes VALUES (?,?,?,?,?,?)",
                    ("sess-a", 1, None, json.dumps(chat, ensure_ascii=False), now, "{}"))
        con.commit(); con.close()
        sessions = devinwatch.read_devin_sessions(
            limit=3, db_path=db, lock_dir=root / "no-locks")
        assert sessions["available"] and sessions["sessions"][0]["status"] == "interrupted", sessions
        assert sessions["sessions"][0]["relevant_training"] is True
        assert "爬楼相关" in devinwatch.format_devin_sessions(sessions)

        # swe_cli：ACP 自动认证读取 windsurf_api_key，看守专用 smart 权限模式确实传进去（mock 不真呼叫）
        import swe_cli

        old_credentials = swe_cli.CREDENTIALS
        swe_cli.CREDENTIALS = root / "credentials.toml"
        swe_cli.CREDENTIALS.write_text('windsurf_api_key = "test-key"', encoding="utf-8")

        try:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WINDSURF_API_KEY", None)
                assert swe_cli._read_windsurf_api_key() == "test-key"
                seen = {}

                def fake_acp(prompt, cwd, cli, timeout_sec, permission_mode=None):
                    seen.update(prompt=prompt, cwd=cwd, permission_mode=permission_mode)
                    return "恢复好了"

                with patch.object(swe_cli, "_run_swe_acp", side_effect=fake_acp):
                    assert swe_cli.run_swe("去看看", permission_mode="smart") == "恢复好了"
                assert seen["permission_mode"] == "smart" and seen["cwd"] == swe_cli.DEFAULT_CWD, seen
        finally:
            swe_cli.CREDENTIALS = old_credentials

        # 看守主循环：停稳后只叫一次 Devin；已有相关 Devin 工作中时不重复叫。
        events = []
        launches = []
        cfg = {"auto_restart": True, "stop_grace_sec": 0.01,
               "launch_cooldown_sec": 0, "max_launches_per_day": 2,
               "speak_events": True, "permission_mode": "smart"}
        devin_empty = {"available": True, "sessions": [], "error": ""}

        def fake_launch(self, status_text):
            launches.append(status_text)
            self._launching = False

        with patch.object(devinwatch, "collect_training_status", return_value=cold), \
             patch.object(devinwatch, "read_devin_sessions", return_value=devin_empty), \
             patch.object(devinwatch, "stair_topic_paused", return_value=False), \
             patch.object(devinwatch.DevinWatchdog, "_launch_devin", fake_launch):
            watch = devinwatch.DevinWatchdog(
                cfg, {}, emit=lambda k, zh, ja: events.append((k, zh)),
                log=lambda _m: None, repo=repo,
                state_path=root / "watch-state.json",
                status_path=root / "watch-status.json")
            watch.poll_once()       # 第一次只记录“开始停着”
            assert not launches
            time.sleep(0.02)
            watch.poll_once()       # 超过 stop_grace_sec → 后台叫 Devin
            deadline = time.time() + 2
            while not launches and time.time() < deadline:
                time.sleep(0.01)
            assert len(launches) == 1, launches

        active_devin = {"available": True, "error": "", "sessions": [
            {"id": "x", "title": "四足爬楼梯训练", "status": "working",
             "relevant_training": True}]}
        with patch.object(devinwatch, "collect_training_status", return_value=cold), \
             patch.object(devinwatch, "read_devin_sessions", return_value=active_devin), \
             patch.object(devinwatch, "stair_topic_paused", return_value=False), \
             patch.object(devinwatch.DevinWatchdog, "_launch_devin", fake_launch):
            before = len(launches)
            watch2 = devinwatch.DevinWatchdog(
                cfg, {}, emit=lambda k, zh, ja: None,
                log=lambda _m: None, repo=repo,
                state_path=root / "watch-state2.json",
                status_path=root / "watch-status2.json")
            watch2.poll_once()
            time.sleep(0.02)
            watch2.poll_once()
            time.sleep(0.05)
            assert len(launches) == before, "已有相关 Devin 工作中时不应重复呼叫"

        # Devin 登录/额度失败时仍要把训练本地拉起来（先尝试 Devin，再 fallback）。
        fallback_events = []
        watch3 = devinwatch.DevinWatchdog(
            cfg, {}, emit=lambda k, zh, ja: fallback_events.append((k, zh)),
            log=lambda _m: None, repo=repo,
            state_path=root / "watch-state3.json",
            status_path=root / "watch-status3.json")
        with patch("swe_cli.run_swe", side_effect=RuntimeError("Not logged in")), \
             patch("swe_cli.blocked_remaining", return_value=0), \
             patch.object(devinwatch, "stair_topic_paused", return_value=False), \
             patch.object(devinwatch, "start_training",
                          return_value={"ok": True, "started": True, "pid": 456}) as start_mock:
            watch3._launch_devin("训练停着")
        assert start_mock.called, "Devin 失败时应本地 fallback 启动训练"
        assert any(e[0] == "fallback_started" for e in fallback_events), fallback_events

        # 进展指标 + 卡住检测 + round 静默 + 话题台账联动（临时 topics.STORE）
        import topics as _tp

        rows = [{"round": n, "climb": (0.5 if n <= 100 else 0.5), "score": 0.0, "mtime": 1.0}
                for n in range(1, 131)]
        rows[99]["climb"] = 0.8  # r100 是最后一次创新高
        pm = devinwatch.progress_metrics({"rows": rows})
        assert pm["latest_round"] == 130 and pm["rounds_since_best"] == 30, pm
        assert pm["best_climb"] == 0.8

        old_store = _tp.STORE
        _tp.STORE = root / "topics-test.json"
        try:
            running_training = {
                "state": "running", "primary": "realquad", "processes": [{"pid": 1}],
                "profiles": {"realquad": {
                    "latest": {"round": 130, "climb": 0.8}, "target_climb": 1.32,
                    "rows": rows, "best_climb": 0.8}},
            }
            stuck_events = []
            cfg2 = {"speak_events": True, "stuck_rounds": 25, "review_interval_sec": 99999}
            with patch.object(devinwatch, "collect_training_status", return_value=running_training), \
                 patch.object(devinwatch, "read_devin_sessions", return_value=devin_empty):
                watch4 = devinwatch.DevinWatchdog(
                    cfg2, {}, emit=lambda k, zh, ja: stuck_events.append((k, zh)),
                    log=lambda _m: None, repo=repo,
                    state_path=root / "watch-state4.json",
                    status_path=root / "watch-status4.json")
                watch4.poll_once()
            kinds = [k for k, _ in stuck_events]
            assert "stuck" in kinds, stuck_events  # 30 轮没创新高 → 卡住挂起
            assert "round" not in kinds, kinds      # round 事件默认静默不播报
            tt = [t for t in _tp.list_topics() if "爬楼" in t["title"]]
            assert tt and tt[0]["status"] == "paused", tt
            assert any("创新高" in n for n in tt[0]["notes"]), tt[0]["notes"]

            # 恢复创新高 → 自动解除挂起
            rows2 = rows + [{"round": 131, "climb": 0.95, "score": 0.0, "mtime": 2.0}]
            running_training["profiles"]["realquad"]["rows"] = rows2
            running_training["profiles"]["realquad"]["latest"] = {"round": 131, "climb": 0.95}
            stuck_events.clear()
            with patch.object(devinwatch, "collect_training_status", return_value=running_training), \
                 patch.object(devinwatch, "read_devin_sessions", return_value=devin_empty):
                watch4.poll_once()
            assert "unstuck" in [k for k, _ in stuck_events], stuck_events
            assert _tp.list_topics()[0]["status"] == "active"

            # 挂起语义：话题 paused 时超过 grace 也不自动续训
            _tp.set_status("1", "paused")
            with patch.object(devinwatch, "collect_training_status", return_value=cold), \
                 patch.object(devinwatch, "read_devin_sessions", return_value=devin_empty), \
                 patch.object(devinwatch.DevinWatchdog, "_launch_devin", fake_launch):
                launches_before = len(launches)
                watch5 = devinwatch.DevinWatchdog(
                    cfg, {}, emit=lambda k, zh, ja: None,
                    log=lambda _m: None, repo=repo,
                    state_path=root / "watch-state5.json",
                    status_path=root / "watch-status5.json")
                watch5.poll_once()
                time.sleep(0.02)
                watch5.poll_once()
                time.sleep(0.05)
                assert len(launches) == launches_before, "话题挂起中不应自动续训"
                assert watch5._topic_paused is True

            # 挂起中训练还在跑 → 看守强制停训（执法）
            with patch.object(devinwatch, "collect_training_status", return_value=running_training), \
                 patch.object(devinwatch, "read_devin_sessions", return_value=devin_empty), \
                 patch.object(devinwatch, "stop_training",
                              return_value={"ok": True, "killed": [1], "errors": []}) as stop_mock:
                watch5.poll_once()
            assert stop_mock.called, "挂起中训练还在跑应被看守杀掉"

            # 恢复话题（paused→active）→ 记录卡住基线轮 = 当前最新轮
            _tp.set_status("1", "active")
            with patch.object(devinwatch, "collect_training_status", return_value=running_training), \
                 patch.object(devinwatch, "read_devin_sessions", return_value=devin_empty), \
                 patch.object(devinwatch, "stop_training",
                              return_value={"ok": True, "killed": [], "errors": []}):
                watch5.poll_once()
            assert watch5.state.get("stuck_baseline_round") == 131, watch5.state

            # 基线生效：历史累计 30 轮没创新高，但基线后只过 5 轮 → 不再立刻判卡住
            stuckish = {
                "state": "running", "primary": "realquad", "processes": [{"pid": 1}],
                "profiles": {"realquad": {
                    "latest": {"round": 130, "climb": 0.8}, "target_climb": 1.32,
                    "rows": rows, "best_climb": 0.8}},
            }
            stuck_events2 = []
            with patch.object(devinwatch, "collect_training_status", return_value=stuckish), \
                 patch.object(devinwatch, "read_devin_sessions", return_value=devin_empty):
                watch6 = devinwatch.DevinWatchdog(
                    cfg2, {}, emit=lambda k, zh, ja: stuck_events2.append(k),
                    log=lambda _m: None, repo=repo,
                    state_path=root / "watch-state6.json",
                    status_path=root / "watch-status6.json")
                watch6.state["stuck_baseline_round"] = 125
                watch6.poll_once()
            assert "stuck" not in stuck_events2, stuck_events2
            # 不挂基线的对照：同样的数据会判卡住
            stuck_events3 = []
            with patch.object(devinwatch, "collect_training_status", return_value=stuckish), \
                 patch.object(devinwatch, "read_devin_sessions", return_value=devin_empty):
                watch7 = devinwatch.DevinWatchdog(
                    cfg2, {}, emit=lambda k, zh, ja: stuck_events3.append(k),
                    log=lambda _m: None, repo=repo,
                    state_path=root / "watch-state7.json",
                    status_path=root / "watch-status7.json")
                watch7.poll_once()
            assert "stuck" in stuck_events3, stuck_events3
            _tp.set_status("1", "active")  # 对照组又挂起了，恢复回来继续后面测试

            # training_control：stop 杀进程+挂话题；start 恢复话题+启动
            with patch.object(devinwatch, "scan_training_processes", return_value=[]), \
                 patch.object(devinwatch, "stop_training",
                              return_value={"ok": True, "killed": [9], "errors": [], "message": "已停"}):
                res = devinwatch.training_control("stop", repo)
            assert res.get("paused") is True and res.get("killed") == [9], res
            assert _tp.list_topics()[0]["status"] == "paused"
            with patch.object(devinwatch, "scan_training_processes", return_value=[]), \
                 patch.object(devinwatch, "start_training",
                              return_value={"ok": True, "started": True, "pid": 1, "message": "起了"}):
                res = devinwatch.training_control("start", repo)
            assert res.get("ok") and res.get("started"), res
            assert _tp.list_topics()[0]["status"] == "active"
            bad = devinwatch.training_control("bogus", repo)
            assert not bad.get("ok") and "status/start/stop" in str(bad.get("error"))

            # 复盘：interval=0 必触发；画面模型 mock 掉，台账要写进复盘备注
            with patch.object(devinwatch, "collect_training_status", return_value=running_training), \
                 patch.object(devinwatch, "read_devin_sessions", return_value=devin_empty), \
                 patch.object(devinwatch, "extract_latest_frame_b64", return_value=""), \
                 patch.object(devinwatch.DevinWatchdog, "_glm_client", return_value=None):
                watch4.cfg["review_interval_sec"] = 0
                watch4._last_review_at = 0
                notes_before = len(_tp.list_topics()[0]["notes"])
                watch4.poll_once()
                notes_after = _tp.list_topics()[0]["notes"]
                assert len(notes_after) > notes_before and "第 131 轮" in notes_after[-1], notes_after
        finally:
            _tp.STORE = old_store

    # MCP：Devin/陪玩会话能发现训练状态与控制工具（这里只验证注册，不触发 start）
    import gb_mcp_server

    tool_names = {t["name"] for t in gb_mcp_server.TOOLS}
    assert {"devin_progress", "quadruped_training", "quadruped_training_control"} <= tool_names
    assert "mari_sticker" in tool_names

    # 玛丽表情包：<表情> 标签抽取 / 情绪归一（不真画图，ComfyUI 不参与自验）
    import maristicker

    stripped, reqs = maristicker.extract_sticker_tag("好呀～<表情>害羞，捂脸</表情>")
    assert stripped == "好呀～" and reqs == ["害羞，捂脸"], (stripped, reqs)
    stripped, reqs = maristicker.extract_sticker_tag("嘿嘿\n表情：吃瓜")
    assert stripped == "嘿嘿" and reqs == ["吃瓜"], (stripped, reqs)
    assert maristicker.extract_sticker_tag("没有标签") == ("没有标签", [])
    assert maristicker.normalize_emotion("难过") == ("哭", "")
    assert maristicker.normalize_emotion("比心，双手举高") == ("比心", "双手举高")
    assert maristicker.normalize_emotion("完全看不懂的词")[0] == "开心"
    assert "Iochi Mari" in maristicker.build_prompt("害羞")


    # QQ/微信这类远端调用只回一句，不许触发主动巡视调频（用户 2026-12-12 要求）。
    # 不实例化窗口：直接用假的 self 调 BuddyApp.web_chat。
    import types
    import main as gb_main

    gb_main.log = lambda *_a, **_k: None  # 别往真实 game_buddy.log 写测试行

    class _WebChatStub:
        def __init__(self):
            self.spoke = 0
            self.call_kwargs = []
            self.ui = types.SimpleNamespace(put=lambda *_a, **_k: None)
            self.brain = types.SimpleNamespace(last_model_label="")

        def _user_spoke(self):
            self.spoke += 1

        def _call(self, *_a, **k):
            self.call_kwargs.append(k)
            return "日：はい\n中：在的"

    for remote in ("qq", "wechat", "qqgroup"):
        stub = _WebChatStub()
        out = gb_main.BuddyApp.web_chat(stub, {"text": "在吗", "source": remote})
        assert out.get("ok") is True and stub.spoke == 0, (remote, stub.spoke, out)
        assert out.get("reply") == "在的", (remote, out)
        assert stub.call_kwargs[-1].get("use_history") is (remote != "qqgroup"), \
            (remote, stub.call_kwargs)
    stub = _WebChatStub()
    out = gb_main.BuddyApp.web_chat(stub, {"text": "在吗", "source": "webchat"})
    assert out.get("ok") is True and stub.spoke == 1, (stub.spoke, out)
    assert stub.call_kwargs[-1].get("use_history") is True, stub.call_kwargs

    # 邮件/纯文本通知优先走 chat-proxy（当前 opencode-go 秒回），不要先等 GLM 直连失败。
    class _AutoChatStub:
        def __init__(self):
            self.calls = []
            self.ui = types.SimpleNamespace(put=lambda *_a, **_k: None)
            self.glm = types.SimpleNamespace(
                last_model="glm-model",
                chat=lambda text, images=None, origin="": self.calls.append("glm") or "日：はい\n中：好的")
            self.brain = types.SimpleNamespace(
                last_model_label="opencode-go/deepseek-v4.1-flash", history=[],
                vision_once=lambda text, images=None, origin="": self.calls.append("chat-proxy") or "日：はい\n中：好的")
            self.cfg = {}

        def _emit_segments(self, *_a, **_k):
            pass

        def _snapshot(self):
            return {}

    with patch("autoshots.record"):
        auto_stub = _AutoChatStub()
        gb_main.BuddyApp._autochat_call_inner(
            auto_stub, "邮件正文", "", "163邮件", None, False, False, None, None,
            prefer_chat_proxy=True)
        assert auto_stub.calls == ["chat-proxy"], auto_stub.calls

        auto_stub = _AutoChatStub()
        gb_main.BuddyApp._autochat_call_inner(
            auto_stub, "邮件正文", "", "163邮件", None, False, False, None, None)
        assert auto_stub.calls == ["glm"], auto_stub.calls

    # 邮件只在当前这轮提醒里用；不进 brain.history，后续对话不再携带邮件内容。
    body_token = "邮件正文-UNIQUE-9f3a"
    email_prompt = gb_main.build_email_notice(f"主题：测试\n正文：{body_token}")
    assert body_token in email_prompt, "本轮提醒必须拿得到完整正文"
    auto_stub = _AutoChatStub()
    with patch("autoshots.record"):
        gb_main.BuddyApp._autochat_call_inner(
            auto_stub, email_prompt, "", "163邮件", None, False, False,
            None, None, prefer_chat_proxy=True)
    assert auto_stub.brain.history == [], auto_stub.brain.history

    # 回忆模式：默认关 + 历史取样/检索 + 归档 + 开关只写 recall_mode 一个键
    import random

    import recall

    assert _cfgmod.DEFAULTS["recall_mode"] is False, "回忆模式必须默认关闭"
    old_recall_paths = (recall.CHAT_LOG, recall.AUTOSHOTS_HISTORY, recall.ARCHIVE)
    old_cfg_path = _cfgmod.CONFIG_PATH
    with TemporaryDirectory() as rtd:
        rp = Path(rtd)
        recall.CHAT_LOG = rp / "chat_history.jsonl"
        recall.AUTOSHOTS_HISTORY = rp / "autoshots" / "history.json"
        recall.ARCHIVE = rp / "recall_history.jsonl"
        recall.AUTOSHOTS_HISTORY.parent.mkdir(parents=True, exist_ok=True)
        try:
            recall.clear_recent()
            old_stamp = time.strftime("%Y-%m-%d %H:%M:%S",
                                      time.localtime(time.time() - 3 * 86400))
            fresh_stamp = time.strftime("%Y-%m-%d %H:%M:%S",
                                        time.localtime(time.time() - 30))
            rows = [
                {"time": old_stamp, "role": "我",
                 "text": "上次我们聊到的那部电影，后来看了吗？"},
                {"time": old_stamp, "role": "AI",
                 "text": "先生之前提过的电影，我很期待呢。"},
                {"time": fresh_stamp, "role": "我",
                 "text": "刚刚这句还热乎着，不能当过去的回忆翻出来"},
            ]
            recall.CHAT_LOG.write_text(
                "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                encoding="utf-8")
            recall.AUTOSHOTS_HISTORY.write_text(json.dumps([
                {"time": old_stamp, "zh": "先生，B站上有人回复了关于电视的那条评论哦。",
                 "ja": "x", "game": "闲时·看屏幕"},
                # 同一句回复在记录页又出现一次（时间差几秒）→ 去重只留一条
                {"time": old_stamp, "zh": "先生之前提过的电影，我很期待呢。",
                 "ja": "x", "game": "闲时·看屏幕"},
            ], ensure_ascii=False), encoding="utf-8")

            records = recall.load_records()
            assert len(records) == 4 and len({r["text"] for r in records}) == 4, records
            block = recall.build_topic_block(count=2, rng=random.Random(1))
            assert "[回忆模式]" in block and old_stamp in block, block
            assert "刚刚这句还热乎着" not in block, "1 小时内的记录不算过去"
            assert "电影" in block or "电视" in block, block
            block2 = recall.build_topic_block(count=2, rng=random.Random(2))
            assert block2 and "[回忆模式]" in block2, block2
            assert recall.maybe_search_block("普通聊天没问题") == ""
            search = recall.maybe_search_block("还记得那部电影吗")
            assert "电影" in search and "[回忆模式]" in search, search
            search2 = recall.maybe_search_block("那部电影叫什么来着")
            assert "电影" in search2 and "[回忆模式]" in search2, search2
            assert recall.maybe_search_block("[回忆模式]还记得电影") == ""
            recall.append_archive("AI", "归档测试条目", old_stamp)
            recall.append_archive("🖼", "表情不该归档", old_stamp)
            archived = recall.ARCHIVE.read_text(encoding="utf-8")
            assert "归档测试条目" in archived and "表情不该归档" not in archived

            class _RecallStub:
                def __init__(self):
                    self._recall_mode = False
                    self.cfg = {}
                    self.ui = types.SimpleNamespace(put=lambda *_a, **_k: None)

            stub = _RecallStub()
            assert gb_main.BuddyApp._recall_topic_block(stub) == ""
            stub._recall_mode = True
            assert "[回忆模式]" in gb_main.BuddyApp._recall_topic_block(stub)
            _cfgmod.CONFIG_PATH = rp / "cfg.json"
            _cfgmod.CONFIG_PATH.write_text('{"ai_buddy": true}', encoding="utf-8")
            gb_main.BuddyApp._set_recall_mode(stub, True)
            assert stub._recall_mode is True and stub.cfg["recall_mode"] is True
            assert json.loads(_cfgmod.CONFIG_PATH.read_text(encoding="utf-8")) == \
                {"ai_buddy": True, "recall_mode": True}, "只回写 recall_mode，不写默认值"
        finally:
            recall.CHAT_LOG, recall.AUTOSHOTS_HISTORY, recall.ARCHIVE = old_recall_paths
            recall.clear_recent()
            _cfgmod.CONFIG_PATH = old_cfg_path

    print("SELFTEST OK")


if __name__ == "__main__":
    main()
