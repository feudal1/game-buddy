"""TTS：把小悠每段话念出来。阻塞式——speak() 返回即"读完了"，
这是连麦循环的节拍器（读完→读战况→继续说）。

provider：
  auto    先试 gsv（gsv-tts-lite /speak，服务端本机播放、阻塞到播完），
          再试 gsvrole（GPT-SoVITS api_role /ttsrole，拿 wav 自己播），
          最后 Windows SAPI（PowerShell System.Speech，零依赖兜底）
  gsv / gsvrole / sapi / off   指定单个
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path


def _log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] [tts] {msg}\n"
    try:
        with Path(__file__).with_name("game_buddy.log").open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


class Speaker:
    def __init__(self, cfg: dict):
        self.cfg = cfg or {}
        self._working: str | None = None  # 本会话已验证可用的 provider

    # ------------------------------------------------------------------

    def speak(self, text: str) -> bool:
        """阻塞直到播完。返回是否成功发声。"""
        text = (text or "").strip()
        if not text:
            return True
        provider = self.cfg.get("provider", "auto")
        if provider == "off":
            return False

        if provider == "auto":
            order = [p for p in (self._working, "gsv", "gsvrole", "sapi") if p]
            seen: set[str] = set()
            order = [p for p in order if not (p in seen or seen.add(p))]
        else:
            order = [provider]

        last_err = ""
        for p in order:
            try:
                fn = getattr(self, f"_speak_{p}")
                fn(text)
                self._working = p
                return True
            except Exception as e:  # noqa: BLE001
                last_err = f"{p}: {e}"
                _log(f"{last_err}，试下一个")
        _log(f"全部 TTS 失败（{last_err}）")
        return False

    # ------------------------------------------------------------------
    # gsv-tts-lite（python-tools 常驻推理服务）：POST /speak，服务端播完才返回

    def _speak_gsv(self, text: str) -> None:
        url = self.cfg.get("gsv_url", "http://127.0.0.1:8790").rstrip("/") + "/speak"
        body = urllib.parse.urlencode({"text": text}).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
        with urllib.request.urlopen(req, timeout=600) as r:
            r.read()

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
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
            ct = r.headers.get("Content-Type", "")
        wav = raw
        if "json" in ct:
            import base64
            import json

            obj = json.loads(raw.decode("utf-8"))
            audio = obj.get("audio")
            if not audio:
                raise RuntimeError(f"ttsrole 未返回音频: {str(obj)[:120]}")
            wav = base64.b64decode(audio)
        import winsound

        winsound.PlaySound(wav, winsound.SND_MEMORY)  # 同步：播完才返回

    # Windows SAPI（PowerShell，零依赖，读中文系统音色）
    def _speak_sapi(self, text: str) -> None:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8-sig", suffix=".txt", delete=False
        ) as f:
            f.write(text)
            tmp = f.name
        try:
            rate = int(self.cfg.get("rate", 0))
            ps = (
                "Add-Type -AssemblyName System.Speech;"
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                f"$s.Rate = {rate};"
                "$t = Get-Content -LiteralPath $args[0] -Raw -Encoding UTF8;"
                "$s.Speak($t.Trim())"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps, tmp],
                check=True, timeout=120,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        finally:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass
