"""天津风 GPT-SoVITS 推理子进程（必须用 py -3.12 跑：gsv_tts/torch 只装在 3.12）。

主 App（3.10）通过 stdin/stdout 的 JSON 行协议复用本进程（模型只加载一次）：
  启动: py -3.12 tts_gsv_worker.py <params.json>
        params = {gpt_model, sovits_model, spk_audio, prompt_audio, prompt_text}
  就绪: {"event":"ready","load_sec":N}
  请求: {"text":"…"}            （一行 JSON，写进 stdin）
  应答: {"event":"done","sec":播放秒数,"infer_sec":N} 或 {"event":"err","message":"…"}

配方完全照搬 phil_video/tts_batch.py：天津风微调 GPT(e10) + ProPlus 底模 +
短提示（181-Sec1「いい風ね。」——长 LibIntro 会吃 GPT 预算导致长句截尾）。
"""
from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path


def _emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def main() -> None:
    if len(sys.argv) < 2:
        _emit({"event": "err", "message": "usage: tts_gsv_worker.py <params.json>"})
        return
    params = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))

    import numpy as np
    import soundfile as sf
    import winsound
    from gsv_tts import TTS

    t0 = time.time()
    tts = TTS(use_bert=False, use_flash_attn=False)
    tts.load_gpt_model(params["gpt_model"])
    sovits = str(Path(str(params.get("sovits_model") or "")).expanduser()).strip()
    if sovits:
        tts.load_sovits_model(sovits)
    else:
        tts.load_sovits_model()
    _emit({"event": "ready", "load_sec": round(time.time() - t0, 1)})

    infer_kw = {
        "spk_audio_path": params["spk_audio"],
        "prompt_audio_path": params["prompt_audio"],
        "prompt_audio_text": params["prompt_text"],
        "gpt_model": params["gpt_model"],
    }
    if sovits:
        infer_kw["sovits_model"] = sovits

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            text = str(json.loads(line).get("text", "")).strip()
            if not text:
                _emit({"event": "done", "sec": 0, "infer_sec": 0})
                continue
            t1 = time.time()
            audio = tts.infer(text=text, **infer_kw)
            data = np.asarray(audio.audio_data, dtype=np.float32)
            if data.ndim > 1:
                data = data[:, 0]
            sr = int(audio.samplerate)
            buf = io.BytesIO()
            sf.write(buf, data.copy(), sr, format="WAV")
            _emit({"event": "playing"})  # 开始播放：主进程此时才上字幕
            winsound.PlaySound(buf.getvalue(), winsound.SND_MEMORY)  # 同步：播完才返回
            _emit({
                "event": "done",
                "sec": round(len(data) / sr, 2),
                "infer_sec": round(time.time() - t1, 1),
            })
        except Exception as e:  # noqa: BLE001
            _emit({"event": "err", "message": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    main()
