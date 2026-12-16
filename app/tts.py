"""TTS：把AI每段话念出来。阻塞式——speak() 返回即"读完了"，
这是连麦循环的节拍器（读完→读战况→继续说）。

provider：
  auto    依次试 gsvinfer → gsv（gsv-tts-lite /speak）→ gsvrole（api_role /ttsrole）
          → sapi（Windows SAPI，零依赖兜底）
  gsvinfer  py -3.12 子进程跑天津风 GSV 微调模型（tts_gsv_worker.py，
            配方同 phil_video/tts_batch.py），模型常驻、winsound 同步播放
  gsv / gsvrole / sapi / off   指定单个
"""
from __future__ import annotations

import json
import queue
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
READY_TIMEOUT_SEC = 240   # 首次模型加载（CPU）较慢
REPLY_TIMEOUT_SEC = 300   # 单句合成+播放上限
# 一个 TTS 服务挂住时，别让整条字幕队列卡在超时上（2026-12-15 踩过：
# gsv /infer 挂住后每段回复卡 600s×2，排在后面的派遣结果 1 小时 39 分才播出来）。
DEFAULT_GSV_TIMEOUT_SEC = 90.0
DEFAULT_ROLE_TIMEOUT_SEC = 60.0
DEFAULT_SAPI_TIMEOUT_SEC = 60.0
DEFAULT_PROVIDER_COOLDOWN_SEC = 300.0


def _log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] [tts] {msg}\n"
    try:
        with (APP_DIR / "game_buddy.log").open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def _err_body(e: urllib.error.HTTPError) -> str:
    """HTTPError 响应体里抠服务端真实错误（gsv-lite 返回 {"error": ...} JSON）。"""
    try:
        raw = e.read()
        obj = json.loads(raw.decode("utf-8", errors="replace"))
        return str(obj.get("error") or raw[:200])
    except Exception:
        return ""


class Speaker:
    def __init__(self, cfg: dict):
        self.cfg = cfg or {}
        self._working: str | None = None  # 本会话已验证可用的 provider
        self._down_until: dict[str, float] = {}  # provider 失败后的冷却截止时间
        self._gsv_lock = threading.Lock()
        self._gsv: dict = {}  # {proc, events}
        self._start_cb = None  # speak(on_start=...)：开始播放前一瞬回调一次（上字幕用）

    # ------------------------------------------------------------------

    def _cfg_float(self, key: str, default: float) -> float:
        try:
            return max(1.0, float(self.cfg.get(key, default)))
        except (TypeError, ValueError):
            return float(default)

    def _is_down(self, name: str) -> bool:
        """刚失败过的 provider 先跳过，等冷却结束再试，避免每句都卡同一处超时。"""
        until = self._down_until.get(name, 0.0)
        if until > time.time():
            return True
        self._down_until.pop(name, None)
        return False

    def _mark_failed(self, name: str) -> None:
        cooldown = self.cfg.get("provider_cooldown_sec", DEFAULT_PROVIDER_COOLDOWN_SEC)
        try:
            cooldown = max(0.0, float(cooldown))
        except (TypeError, ValueError):
            cooldown = DEFAULT_PROVIDER_COOLDOWN_SEC
        if cooldown:
            self._down_until[name] = time.time() + cooldown

    def _mark_ok(self, name: str) -> None:
        self._down_until.pop(name, None)

    def _fire_start(self) -> None:
        cb, self._start_cb = self._start_cb, None
        if cb:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    def speak(self, text: str, on_start=None) -> bool:
        """阻塞直到播完。返回是否成功发声。
        on_start：开始播放前一瞬回调（合成/请求期间不点），全 provider 只点一次。"""
        text = (text or "").strip()
        if not text:
            return False
        self._start_cb = on_start
        provider = self.cfg.get("provider", "auto")
        if provider == "off":
            return False

        if provider == "auto":
            order = [p for p in (self._working, "gsvinfer", "gsv", "gsvrole", "sapi") if p]
            seen: set[str] = set()
            order = [p for p in order if not (p in seen or seen.add(p))]
        else:
            # 显式 provider 失败也兜底 SAPI（比如游戏里 8791 显存挤爆连续 500），
            # 机器人声也比整局哑掉强；off/sapi 自身不变
            order = [provider] + ([] if provider in ("sapi",) else ["sapi"])

        last_err = ""
        for p in order:
            if self._is_down(p):
                last_err = f"{p}: 冷却中"
                continue
            try:
                fn = getattr(self, f"_speak_{p}")
                fn(text)
                self._mark_ok(p)
                # sapi 是兜底音色：记进 _working 会让 auto 模式一次临时失败
                # 永久降级机器人声，下次仍应从主力 provider 试起
                if p != "sapi":
                    self._working = p
                return True
            except Exception as e:  # noqa: BLE001
                last_err = f"{p}: {e}"
                self._mark_failed(p)
                _log(f"{last_err[:200]}，试下一个")
        _log(f"全部 TTS 失败（{last_err[:200]}）")
        return False

    def fetch_wav(self, text: str) -> bytes | None:
        """只合成 WAV，不播放（手机端复用同一段音频）。"""
        text = (text or "").strip()
        if not text:
            return None
        provider = self.cfg.get("provider", "auto")
        if provider == "off":
            return None
        if provider == "auto":
            order = [p for p in (self._working, "gsvinfer", "gsv", "gsvrole") if p]
            seen: set[str] = set()
            order = [p for p in order if not (p in seen or seen.add(p))]
        else:
            if provider == "gsv":
                order = ["gsv", "gsvinfer", "gsvrole"]
            else:
                order = [provider] if provider not in ("sapi", "off") else []
        for p in order:
            if self._is_down(p):
                continue
            fn = getattr(self, f"_fetch_wav_{p}", None)
            if not fn:
                continue
            try:
                wav = fn(text)
                if wav:
                    self._mark_ok(p)
                    if p != "sapi":
                        self._working = p
                    return wav
            except Exception as e:  # noqa: BLE001
                self._mark_failed(p)
                _log(f"fetch_wav {p}: {e}")
        return None

    def speak_wav(self, wav: bytes, on_start=None) -> bool:
        """播放已有 WAV（与 fetch_wav 配对，避免重复合成）。"""
        if not wav or len(wav) < 44:
            return False
        self._start_cb = on_start
        import winsound

        self._fire_start()
        winsound.PlaySound(wav, winsound.SND_MEMORY)
        return True

    # ------------------------------------------------------------------
    # 天津风 GSV 推理子进程（py -3.12）

    def _ensure_gsv_worker(self) -> dict:
        st = self._gsv
        if st and st["proc"].poll() is None and st["ready"].is_set():
            return st
        with self._gsv_lock:
            st = self._gsv
            if st and st["proc"].poll() is None and st["ready"].is_set():
                return st
            if st:
                self._kill_gsv_worker()
            gi = self.cfg.get("gsv_infer") or {}
            params = {
                "gpt_model": gi.get("gpt_model", ""),
                "sovits_model": gi.get("sovits_model", ""),
                "spk_audio": gi.get("spk_audio", ""),
                "prompt_audio": gi.get("prompt_audio", ""),
                "prompt_text": gi.get("prompt_text", "いい風ね。"),
            }
            if not params["gpt_model"] or not params["spk_audio"]:
                raise RuntimeError("gsv_infer 配置缺 gpt_model/spk_audio")
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", suffix=".json", delete=False
            ) as f:
                json.dump(params, f, ensure_ascii=False)
                params_file = f.name

            cmd = list(gi.get("python_cmd") or ["py", "-3.12"]) + [
                str(APP_DIR / "tts_gsv_worker.py"), params_file,
            ]
            _log(f"拉起 GSV 推理子进程: {' '.join(cmd)}")
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            events: "queue.Queue[dict]" = queue.Queue()
            st = {"proc": proc, "events": events, "ready": threading.Event(),
                  "params_file": params_file}
            self._gsv = st

            def _reader():
                assert proc.stdout is not None
                for ln in proc.stdout:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        ev = json.loads(ln)
                    except ValueError:
                        _log(f"GSV 子进程输出(非JSON): {ln[:160]}")
                        continue
                    if ev.get("event") == "ready":
                        st["ready"].set()
                        _log(f"GSV 子进程就绪（加载 {ev.get('load_sec')}s）")
                    events.put(ev)
                st["ready"].set()  # 进程退出也解除等待，后续调用会因 poll() 重建
                events.put({"event": "err", "message": "GSV 子进程已退出"})

            threading.Thread(target=_reader, daemon=True, name="gb-gsv-reader").start()

            if not st["ready"].wait(READY_TIMEOUT_SEC):
                raise RuntimeError("GSV 模型加载超时")
            if proc.poll() is not None:
                raise RuntimeError("GSV 子进程启动即退出")
            return st

    def _kill_gsv_worker(self) -> None:
        st = self._gsv
        if not st:
            return
        try:
            if st["proc"].poll() is None:
                st["proc"].kill()
        except OSError:
            pass
        try:
            Path(st.get("params_file", "")).unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        self._gsv = {}

    def _speak_gsvinfer(self, text: str) -> None:
        st = self._ensure_gsv_worker()
        proc = st["proc"]
        if proc.poll() is not None:
            raise RuntimeError("GSV 子进程已死")
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"text": text}, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        deadline = time.time() + REPLY_TIMEOUT_SEC
        while time.time() < deadline:
            try:
                ev = st["events"].get(timeout=max(1.0, deadline - time.time()))
            except queue.Empty:
                break
            if ev.get("event") == "playing":
                self._fire_start()
                continue
            if ev.get("event") == "done":
                return
            if ev.get("event") == "err":
                raise RuntimeError(str(ev.get("message", ""))[:160])
            # ready 等其他事件忽略
        raise RuntimeError("GSV 合成/播放超时")

    # ------------------------------------------------------------------
    # gsv-tts-lite（python-tools 常驻推理服务）：POST /speak，服务端播完才返回

    def _speak_gsv(self, text: str) -> None:
        # /infer 只合成返回 WAV，本进程播放 —— 输出设备跟着用户会话走，
        # 不受服务端启动时绑定的设备影响（服务端播放可能无声）
        url = self.cfg.get("gsv_url", "http://127.0.0.1:8791").rstrip("/") + "/infer"
        req_obj: dict = {"text": text}
        # 角色卡给的音色预设名（gsv.py PRESETS）；不带时服务端用自己的 gsv_character
        if self.cfg.get("gsv_preset"):
            req_obj["preset"] = self.cfg["gsv_preset"]
        body = json.dumps(req_obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(
                req, timeout=self._cfg_float("gsv_timeout_sec", DEFAULT_GSV_TIMEOUT_SEC)
            ) as r:
                raw = r.read()
                ct = r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"gsv /infer HTTP {e.code}: {_err_body(e)}") from e
        wav = raw
        if "json" in ct:  # 500 等错误以 JSON 返回
            obj = json.loads(raw.decode("utf-8"))
            raise RuntimeError(f"gsv /infer 失败: {str(obj)[:150]}")
        import winsound

        self._fire_start()  # WAV 到手、即将播放
        winsound.PlaySound(wav, winsound.SND_MEMORY)  # 同步：播完才返回

    def _fetch_wav_gsv(self, text: str) -> bytes:
        url = self.cfg.get("gsv_url", "http://127.0.0.1:8791").rstrip("/") + "/infer"
        req_obj: dict = {"text": text}
        if self.cfg.get("gsv_preset"):
            req_obj["preset"] = self.cfg["gsv_preset"]
        body = json.dumps(req_obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(
            req, timeout=self._cfg_float("gsv_timeout_sec", DEFAULT_GSV_TIMEOUT_SEC)
        ) as r:
            raw = r.read()
            ct = r.headers.get("Content-Type", "")
        if "json" in ct:
            obj = json.loads(raw.decode("utf-8"))
            raise RuntimeError(f"gsv /infer 失败: {str(obj)[:150]}")
        return raw

    def _fetch_wav_gsvrole(self, text: str) -> bytes:
        url = self.cfg.get("gsv_role_url", "http://127.0.0.1:9880").rstrip("/") + "/ttsrole"
        payload = {
            "text": text,
            "role": self.cfg.get("gsv_role", "mika"),
            "text_lang": self.cfg.get("gsv_text_lang", "zh"),
        }
        body = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
        with urllib.request.urlopen(
            req, timeout=self._cfg_float("ttsrole_timeout_sec", DEFAULT_ROLE_TIMEOUT_SEC)
        ) as r:
            raw = r.read()
            ct = r.headers.get("Content-Type", "")
        if "json" in ct:
            import base64

            obj = json.loads(raw.decode("utf-8"))
            audio = obj.get("audio")
            if not audio:
                raise RuntimeError(f"ttsrole 未返回音频: {str(obj)[:120]}")
            return base64.b64decode(audio)
        return raw

    def _fetch_wav_gsvinfer(self, text: str) -> bytes | None:
        # 子进程走播放链路，暂不拆纯 WAV
        return None

    # GPT-SoVITS api_role：POST /ttsrole 拿 wav，本进程同步播放
    def _speak_gsvrole(self, text: str) -> None:
        url = self.cfg.get("gsv_role_url", "http://127.0.0.1:9880").rstrip("/") + "/ttsrole"
        payload = {
            "text": text,
            "role": self.cfg.get("gsv_role", "mika"),
            "text_lang": self.cfg.get("gsv_text_lang", "zh"),
        }
        body = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
        try:
            with urllib.request.urlopen(
                req, timeout=self._cfg_float("ttsrole_timeout_sec", DEFAULT_ROLE_TIMEOUT_SEC)
            ) as r:
                raw = r.read()
                ct = r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"ttsrole HTTP {e.code}: {_err_body(e)}") from e
        wav = raw
        if "json" in ct:
            import base64

            obj = json.loads(raw.decode("utf-8"))
            audio = obj.get("audio")
            if not audio:
                raise RuntimeError(f"ttsrole 未返回音频: {str(obj)[:120]}")
            wav = base64.b64decode(audio)
        import winsound

        self._fire_start()  # WAV 到手、即将播放
        winsound.PlaySound(wav, winsound.SND_MEMORY)  # 同步：播完才返回

    # Windows SAPI（PowerShell，零依赖，读中文/英文系统音色）
    def _speak_sapi(self, text: str) -> None:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8-sig", suffix=".txt", delete=False
        ) as f:
            f.write(text)
            tmp = f.name
        try:
            rate = int(self.cfg.get("rate", 0))
            # Windows PowerShell 5.1 的 -Command 后面追加的参数不会进 $args[0]
            # （之前一直报 UnexpectedToken，SAPI 兜底形同虚设），把路径直接写进脚本。
            tmp_ps = tmp.replace("'", "''")
            ps = (
                "Add-Type -AssemblyName System.Speech;"
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                f"$s.Rate = {rate};"
                f"$t = Get-Content -LiteralPath '{tmp_ps}' -Raw -Encoding UTF8;"
                "$s.Speak($t.Trim())"
            )
            self._fire_start()  # SAPI 进程起来即开口（启动 ~0.3s，接近同步）
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                check=True, timeout=self._cfg_float("sapi_timeout_sec", DEFAULT_SAPI_TIMEOUT_SEC),
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        finally:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass
