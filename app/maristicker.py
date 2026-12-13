# -*- coding: utf-8 -*-
"""伊落玛丽表情包生成（本机 Krea 2 / ComfyUI 8199）。

陪玩 AI 在回复里写一行 ``<表情>开心</表情>`` 就会后台画一张玛丽表情包，
画好弹小窗显示，同时存进 ``C:\\my_data\\game_buddy\\stickers``。

也供 MCP 工具 ``mari_sticker`` 与 ZCode skill ``mari-sticker`` 调用。
零第三方依赖（urllib + PIL 可选：PIL 只用于抠背景，缺了也能出图）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

# ---- 默认配置（config.json 的 mari_sticker 段可覆盖） ----
DEFAULTS = {
    "comfy_url": "http://127.0.0.1:8199",
    "comfy_dir": r"H:\ai\ComfyUI",
    "comfy_python": r"H:\ai\venv\Scripts\python.exe",
    "out_dir": r"C:\my_data\game_buddy\stickers",
    "timeout_sec": 300,
    "steps": 8,
    "auto_start": True,
    "transparent": True,
}

UNET = "krea2_turbo_int8_convrot.safetensors"
CLIP = "qwen3vl_4b_int8_convrot.safetensors"
VAE = "qwen_image_vae.safetensors"

# 角色描述（伊落玛丽 / Blue Archive）。改角色只改这一段。
MARI = (
    "Iochi Mari from Blue Archive, a gentle teenage nun: short light-orange hair with M-shaped bangs, "
    "clear blue eyes, a small white hair ornament, black and white nun habit with a white collar and "
    "thin gold trim, a golden halo ring with six rounded bumps above her head"
)

# 情绪 → 表情/动作提示。键就是陪玩 AI 在 <表情> 里写的词。
EMOTIONS: dict[str, str] = {
    "开心": "bright cheerful smile, sparkling eyes, both hands raised in joy, little sparkles",
    "害羞": "blushing shyly, looking away, hands held near her chest, tiny sweat drop",
    "生气": "cute pouting anger, puffed cheeks, frowning, small anger vein mark",
    "惊讶": "surprised wide eyes, open mouth, small exclamation marks",
    "哭": "teary eyes, crying softly, sad eyebrows, a tear",
    "无语": "deadpan flat stare, unimpressed half-lidded eyes, a long sigh",
    "加油": "determined grin, clenched fist raised, energetic pose",
    "晚安": "sleepy half-closed eyes, yawning, hugging a pillow, little zzz",
    "比心": "sweet smile, making a heart shape with both hands",
    "点赞": "proud smile, giving a thumbs up",
    "吃瓜": "amused grin, eating popcorn, leaning forward",
    "抱抱": "open arms, warm gentle smile, welcoming hug pose",
}

_EMO_ALIASES = {
    "高兴": "开心", "笑": "开心", "兴奋": "开心", "得意": "点赞",
    "难过": "哭", "伤心": "哭", "哭泣": "哭", "流泪": "哭",
    "害羞了": "害羞", "脸红": "害羞",
    "愤怒": "生气", "气": "生气", "恼": "生气",
    "吃惊": "惊讶", "震惊": "惊讶",
    "无奈": "无语", "汗": "无语", "沉默": "无语",
    "努力": "加油", "冲": "加油", "打气": "加油",
    "睡了": "晚安", "困": "晚安", "睡觉": "晚安",
    "爱心": "比心", "心": "比心",
    "赞": "点赞", "好耶": "点赞",
    "围观": "吃瓜", "吃瓜群众": "吃瓜",
    "拥抱": "抱抱", "抱": "抱抱",
}

TAG_RE = re.compile(r"<\s*表情\s*>([^<]{0,200})<\s*/\s*表情\s*>", re.S)
LINE_RE = re.compile(r"^[ \t]*表情[：:][ \t]*(.+?)[ \t]*$", re.M)


def _cfg() -> dict:
    out = dict(DEFAULTS)
    try:
        import config as cfgmod

        c = cfgmod.load().get("mari_sticker")
        if isinstance(c, dict):
            out.update({k: v for k, v in c.items() if k in DEFAULTS})
    except Exception:  # noqa: BLE001 - 独立跑（skill/MCP）时没有 config 也能用
        pass
    return out


def normalize_emotion(text: str) -> tuple[str, str]:
    """「害羞，捂脸」→ ("害羞", "捂脸")；认不出的词原样当附加描述。"""
    raw = (text or "").strip()
    raw = raw.strip("，,。.！!~～ ")
    if not raw:
        return "开心", ""
    head, _, tail = raw.partition("，")
    if not tail:
        head, _, tail = raw.partition(",")
    head = head.strip()
    emo = head if head in EMOTIONS else _EMO_ALIASES.get(head, "")
    if emo:
        return emo, tail.strip()
    for key in list(EMOTIONS) + list(_EMO_ALIASES):
        if key and key in raw:
            return _EMO_ALIASES.get(key, key), raw.replace(key, "", 1).strip("，, 。")
    return "开心", raw


def build_prompt(emotion: str, extra: str = "") -> str:
    expr = EMOTIONS.get(emotion, EMOTIONS["开心"])
    tail = f" Extra: {extra}." if extra else ""
    return (
        "Anime chibi sticker, square 1:1, single character centered, thick clean white sticker outline. "
        f"{MARI}. Expression: {expr}.{tail} "
        "Upper body, big head chibi proportions, bold flat cel shading, simple flat cream background, "
        "no text, no speech bubble, no watermark."
    )


def _http_json(url: str, payload: dict | None = None, timeout: float = 30) -> dict:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def server_up(cfg: dict | None = None) -> bool:
    cfg = cfg or _cfg()
    try:
        _http_json(cfg["comfy_url"] + "/system_stats", timeout=4)
        return True
    except Exception:  # noqa: BLE001
        return False


def ensure_server(cfg: dict | None = None, wait_sec: float = 150) -> tuple[bool, str]:
    """ComfyUI 没起就后台拉起（Krea 2 模型冷加载要一两分钟）。"""
    cfg = cfg or _cfg()
    if server_up(cfg):
        return True, "already running"
    if not cfg.get("auto_start", True):
        return False, "ComfyUI 没在跑，且 mari_sticker.auto_start 关着"
    py, cdir = cfg["comfy_python"], cfg["comfy_dir"]
    if not (os.path.isfile(py) and os.path.isdir(cdir)):
        return False, f"找不到 ComfyUI（{cdir} / {py}）"
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(
            [py, "main.py", "--port", "8199", "--listen", "127.0.0.1"],
            cwd=cdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except Exception as e:  # noqa: BLE001
        return False, f"拉起 ComfyUI 失败：{e}"
    deadline = time.time() + max(30, wait_sec)
    while time.time() < deadline:
        if server_up(cfg):
            return True, "started"
        time.sleep(3)
    return False, "ComfyUI 起来了但没就绪（多半在加载 13GB 模型，稍后再试）"


def _workflow(prompt: str, seed: int, steps: int) -> dict:
    return {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": UNET, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": CLIP, "type": "krea2", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
        "6": {"class_type": "EmptySD3LatentImage",
              "inputs": {"width": 1024, "height": 1024, "batch_size": 1}},
        "7": {"class_type": "KSampler",
              "inputs": {"model": ["1", 0], "seed": int(seed), "steps": int(steps), "cfg": 1.0,
                         "sampler_name": "euler", "scheduler": "simple",
                         "positive": ["4", 0], "negative": ["5", 0],
                         "latent_image": ["6", 0], "denoise": 1.0}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
        "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "mari_sticker", "images": ["8", 0]}},
    }


def _strip_background(path: Path) -> bool:
    """把四周纯色底抠成透明（贴纸感）。PIL 缺失或底色不纯时保持原图。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:  # noqa: BLE001
        return False
    try:
        im = Image.open(path).convert("RGBA")
        w, h = im.size
        # 从四角泛洪：底色接近就填透明
        for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
            ImageDraw.floodfill(im, xy, (0, 0, 0, 0), thresh=36)
        px = im.load()
        # 边角还残留不透明 = 底色不纯，放弃抠图
        opaque = sum(1 for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))
                     if px[x, y][3] > 40)
        if opaque >= 3:
            return False
        im.save(path, "PNG")
        return True
    except Exception:  # noqa: BLE001
        return False


def generate(emotion: str, extra: str = "", seed: int | None = None) -> dict:
    """画一张表情包。返回 {ok, path, emotion, prompt, elapsed, error}。"""
    t0 = time.time()
    cfg = _cfg()
    emo, rest = normalize_emotion(emotion)
    extra_all = "，".join(x for x in (rest, extra.strip()) if x)
    prompt = build_prompt(emo, extra_all)
    ok, note = ensure_server(cfg)
    if not ok:
        return {"ok": False, "error": note, "emotion": emo, "prompt": prompt}

    seed = int(seed if seed is not None else int(time.time()) % 100000)
    try:
        r = _http_json(cfg["comfy_url"] + "/prompt",
                       {"prompt": _workflow(prompt, seed, cfg.get("steps", 8)),
                        "client_id": "game-buddy-sticker"}, timeout=60)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:400]
        return {"ok": False, "error": f"提交失败 {e.code}: {body}", "emotion": emo, "prompt": prompt}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"提交失败：{e}", "emotion": emo, "prompt": prompt}

    pid = r.get("prompt_id")
    if not pid:
        return {"ok": False, "error": f"没拿到 prompt_id：{r}", "emotion": emo, "prompt": prompt}

    deadline = time.time() + float(cfg.get("timeout_sec", 300))
    images: list[dict] = []
    while time.time() < deadline:
        time.sleep(2)
        try:
            hist = _http_json(cfg["comfy_url"] + "/history/" + pid, timeout=20)
        except Exception:  # noqa: BLE001
            continue
        d = hist.get(pid)
        if not d:
            continue
        st = d.get("status") or {}
        if st.get("status_str") in ("error", "failed"):
            return {"ok": False, "error": "ComfyUI 执行失败：" + json.dumps(
                st.get("messages", []), ensure_ascii=False)[:300], "emotion": emo, "prompt": prompt}
        for node in (d.get("outputs") or {}).values():
            images.extend(node.get("images") or [])
        if images or st.get("completed"):
            break

    if not images:
        return {"ok": False, "error": "等图超时", "emotion": emo, "prompt": prompt}

    out_dir = Path(cfg["out_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    im0 = images[0]
    q = urllib.parse.urlencode({"filename": im0["filename"],
                                "subfolder": im0.get("subfolder", ""),
                                "type": im0.get("type", "output")})
    dest = out_dir / f"mari-{emo}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}.png"
    try:
        with urllib.request.urlopen(cfg["comfy_url"] + "/view?" + q, timeout=120) as resp:
            dest.write_bytes(resp.read())
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"取图失败：{e}", "emotion": emo, "prompt": prompt}

    if cfg.get("transparent", True):
        _strip_background(dest)

    return {"ok": True, "path": str(dest), "emotion": emo, "prompt": prompt,
            "elapsed": round(time.time() - t0, 1)}


def extract_sticker_tag(reply: str) -> tuple[str, list[str]]:
    """抽出 <表情>…</表情> 与「表情：…」行；标签不显示不朗读。"""
    reqs: list[str] = []

    def take_tag(m: re.Match) -> str:
        reqs.append(m.group(1).strip())
        return ""

    out = TAG_RE.sub(take_tag, reply or "")
    if not reqs:
        def take_line(m: re.Match) -> str:
            reqs.append(m.group(1).strip())
            return ""
        out = LINE_RE.sub(take_line, out)
    return out.strip(), reqs


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="画一张伊洛玛丽表情包")
    ap.add_argument("emotion", nargs="?", default="开心")
    ap.add_argument("--extra", default="")
    ap.add_argument("--seed", type=int, default=None)
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(json.dumps(generate(a.emotion, a.extra, a.seed), ensure_ascii=False, indent=2))
