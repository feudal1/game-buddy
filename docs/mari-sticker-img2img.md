# 伊落玛丽贴纸 img2img 经验

> 2026-12-16 实测，本机 Krea 2（ComfyUI `H:\ai\ComfyUI`，8199，Krea 2 turbo int8 + `qwen3vl_4b` clip + `qwen_image_vae`）。
> 场景：把已有的 Q 版表情包/截图改成**伊落玛丽版本**，或在玛丽版上继续改神态（更困、更不屑…）。
> `app/maristicker.py` 只做文生图；改已有图要自己组 img2img 工作流，本文是这套流程的踩坑与参数结论。

## 一句话结论

- **换角色**（发色、眼睛、头纱、光环一起换）从**原图**出发，denoise **0.6~0.7**；要改神态（更困/更不屑）直接回到原图用 **0.7**，比在旧结果上 0.4 反复微调有效得多。
- 每次 prompt 都要写全玛丽特征，不能只写"玛丽"。
- 机器 16GB 内存 + RTX 4060 Ti 16GB，ComfyUI 冷加载约 3 分钟、首张 1024 图全程约 5.5 分钟；不要用 300s 的客户端超时判失败。

## 玛丽长什么样（别凭记忆）

官方设定：**橘色长发、蓝色眼睛**。日常修女服：白色修女头纱（顶上两个尖角，像猫耳）、金色发箍/额带、白色花饰、青色领巾、黑白修女服（白领、细金边）、头上一圈金色光环（六瓣/六角）。白花饰是她头上的"爱用品"。

第一次做的时候凭印象以为玛丽是薄荷绿发，结果原图（薄荷绿发 + 棕眼）反而更像"以为中的玛丽"。**动手前先看官方图/词条确认**：原图若不满足"橘发蓝眼+修女头纱+金环"，才需要"改成玛丽"。

## img2img 工作流

与 `H:\ai\wf_krea2_tomori.json` 同一套加载器，把空 latent 换成 `LoadImage → ImageScale → VAEEncode`：

```
UNETLoader(krea2_turbo_int8_convrot.safetensors)
CLIPLoader(qwen3vl_4b_int8_convrot.safetensors, type=krea2)
VAELoader(qwen_image_vae.safetensors)
CLIPTextEncode(正) / CLIPTextEncode(负 = "")
LoadImage(参考图) → ImageScale(1024×1024, lanczos, crop=disabled)
                 → VAEEncode → KSampler(steps=8, cfg=1.0, euler, simple, denoise=?)
                             → VAEDecode → SaveImage
```

- `denoise` 是本流程唯一要扫的参数：0.45≈只修细节；0.6≈换角色/配色；0.7≈明显改表情；0.8+ 构图开始漂。
- 参考图先用 PIL 补成正方形（底色用四角颜色），再交给 ImageScale；避免非正方形被拉伸。
- 上传参考图：`POST /upload/image`（multipart，字段名 `image`），或直接拷到 `H:\ai\ComfyUI\input\` 后 `LoadImage.image` 写文件名。
- 提交/取图：`POST /prompt` 拿 `prompt_id` → 轮询 `GET /history/<prompt_id>` → `GET /view?filename=...&type=output`。**轮询等 600~900s**；客户端早退也不影响 ComfyUI 跑完，结果仍在 `H:\ai\ComfyUI\output\` 和 `/history`。

可复用的最小脚本（实测跑通，保存到 `H:\ai\_mari_edit\gen.py` 这类工作目录，别进库）：

```python
import json, time, urllib.parse, urllib.request
from pathlib import Path

COMFY = "http://127.0.0.1:8199"
OUT = Path(r"H:\ai\_mari_edit")

def _json(url, payload=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def upload(path: Path, name: str):
    b = "----img2img" + str(int(time.time()))
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{name}\"\r\n"
            "Content-Type: image/png\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(COMFY + "/upload/image", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())["name"]

def graph(prompt, image, denoise, seed=20261217):
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "krea2_turbo_int8_convrot.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_4b_int8_convrot.safetensors", "type": "krea2", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_vae.safetensors"}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
        "6": {"class_type": "LoadImage", "inputs": {"image": image}},
        "7": {"class_type": "ImageScale", "inputs": {"image": ["6", 0], "upscale_method": "lanczos", "width": 1024, "height": 1024, "crop": "disabled"}},
        "8": {"class_type": "VAEEncode", "inputs": {"pixels": ["7", 0], "vae": ["3", 0]}},
        "9": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "seed": seed, "steps": 8, "cfg": 1.0,
              "sampler_name": "euler", "scheduler": "simple", "positive": ["4", 0], "negative": ["5", 0],
              "latent_image": ["8", 0], "denoise": denoise}},
        "10": {"class_type": "VAEDecode", "inputs": {"samples": ["9", 0], "vae": ["3", 0]}},
        "11": {"class_type": "SaveImage", "inputs": {"filename_prefix": "mari_img2img", "images": ["10", 0]}},
    }

def run(prompt, ref: Path, denoise: float, dest: str, seed=20261217):
    image = upload(ref, "mari_ref.png")
    pid = _json(COMFY + "/prompt", {"prompt": graph(prompt, image, denoise, seed),
                                    "client_id": "mari-img2img"}, timeout=60)["prompt_id"]
    t0 = time.time()
    while time.time() - t0 < 900:
        time.sleep(3)
        try:
            hist = _json(COMFY + "/history/" + pid, timeout=20)
        except Exception:
            continue
        d = hist.get(pid)
        if not d:
            continue
        if (d.get("status") or {}).get("status_str") in ("error", "failed"):
            raise RuntimeError(d["status"].get("messages"))
        imgs = [im for node in (d.get("outputs") or {}).values() for im in (node.get("images") or [])]
        if imgs:
            q = urllib.parse.urlencode({"filename": imgs[0]["filename"],
                                        "subfolder": imgs[0].get("subfolder", ""), "type": "output"})
            with urllib.request.urlopen(COMFY + "/view?" + q, timeout=120) as r:
                (OUT / dest).write_bytes(r.read())
            return OUT / dest
    raise TimeoutError("ComfyUI 还在排队/生成，去 output 目录或 /history 里捞")
```

## 提示词

角色描述（每轮都整段带上；和 `maristicker.py` 的 `MARI` 一致，但"long"更贴合官方立绘）：

```
Iochi Mari from Blue Archive, a gentle teenage nun: long light-orange hair with straight bangs,
clear blue eyes, a white nun veil with two pointed cat-ear-like peaks on top, a golden headband
with a small white flower ornament, a teal neckerchief, black nun habit with white collar and
thin gold trim, and a golden halo ring above her head.
```

画风固定段：

```
Anime chibi sticker, simple flat-color doodle style, close-up head shot, single character centered.
... Thick black hand-drawn outlines, bold flat cel shading, pale cream background,
no text, no speech bubble, no watermark.
```

表情——"更困、更不屑"实测有效的词：

```
Expression: extremely sleepy and unimpressed. Heavy flat upper eyelids drooping halfway over the
eyes, narrow half-lidded deadpan eyes, eyes looking down at the viewer with a disdainful
contemptuous look, bored, smug and scornful. A tiny flat frowning mouth, little pout, very low
energy. Big round chibi head, tiny pink blush on the cheeks.
```

第一版（中性、睡眼）只把 expression 换成 `droopy half-lidded sleepy eyes, flat upper eyelids, tiny pink blush, deadpan sleepy expression`。

## 2026-12-16 两次迭代记录

| 参考图 | denoise | 结果 |
|---|---|---|
| 原截图（薄荷绿发+棕眼） | 0.60 | 成功的玛丽版：橘发蓝眼、头纱、白花、金环、修女领，保留贴脸构图 |
| 第一版玛丽图 | 0.45 | 几乎没变（眼皮压不动） |
| 第一版玛丽图 | 0.60 | 略微更没表情，仍不够"不屑" |
| 原截图 | 0.70 | **"更困更不屑"最终版**：眼皮压到半睁、细小下撇嘴、眼神向下 |

结论：**改神态要换表情的"力度"，别在旧结果上低 denoise 磨**——回原图 0.7 一次到位比 0.45→0.6 链式修更明显。生成多档后人工看图挑。

## 服务与等待（坑）

- 启动：`cd H:\ai\ComfyUI && H:\ai\venv\Scripts\python.exe main.py --port 8199 --listen 127.0.0.1`；`maristicker.ensure_server()` 也能自动拉起。服务 ready 约 30~40s，**模型真正加载 2~3 分钟**（日志出现 `Model Initializing complete!` 后才开始出图）。
- 实测耗时（1024×1024、8 步）：首张总耗时约 5.5 分钟；之后单张 90s~5.5 分钟不等（有时会重新 staging 模型约 300s）。不要用 300s 客户端超时判失败，也不要在前台阻塞 5 分钟等图——容易被会话打断；用后台任务/短轮询。
- 在本 harness 里：ComfyUI 用 `run_in_background` 起（或被 `ensure_server` 起的进程），别在会被打断的前台调用里 `Start-Process` 再长等——前台调用被中断时子进程可能一起被收掉。任务做完把服务后台任务停掉，释放 GPU/内存（16GB 内存机器空闲只有 ~5GB）。
- 出图后别只看 ComfyUI 的 `SaveImage` 输出位置就删工作文件：`H:\ai\_mari_edit\` 留参考图和每次输出，方便对比/重跑。

## 交付尺寸

- 最终图存 `C:\my_data\game_buddy\stickers\`，命名带用途和尺寸（如 `mari-伊落玛丽版-困不屑-YYYYMMDD-HHMMSS-1024.png`）。
- 需要匹配原图尺寸时：按原图比例中心裁切后 LANCZOS 缩到 573×584 出一份。
- 大文件不写 `E:\`（按根仓库磁盘规则放 `H:\ai\` / `H:\video\`）。

## 参考

- 角色外观：[伊落玛丽_百度百科](https://wapbaike.baidu.com/item/%E4%BC%8A%E8%90%BD%E7%8E%9B%E4%B8%BD/63697204)（橘色长发、蓝色瞳孔、头纱白花饰、六瓣金色光环）
- 文生图正本：`app/maristicker.py`；Krea 2 参考工作流：`H:\ai\wf_krea2_tomori.json`
- 生成物是 AI 二次创作，不商用，别冒充官方素材。
