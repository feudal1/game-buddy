# 一张表情包改成伊落玛丽：ComfyUI + Krea 2 img2img 全流程与 denoise 实测

> CSDN 发布地址：<https://blog.csdn.net/njsgcs/article/details/172570093>
>
> 环境：Windows 11、RTX 4060 Ti 16GB、16GB 内存、ComfyUI（端口 8199，只用核心节点）。  
> 模型：`krea2_turbo_int8_convrot` + `qwen3vl_4b_int8_convrot`（CLIP）+ `qwen_image_vae`。  
> 输出：1024×1024，8 步，cfg 1.0，euler/simple；comfy 默认文生图工作流只改了 latent 输入。

前阵子拿到一张 Q 版贴脸表情包：薄荷绿头发、半睁的睡眼、小腮红、领口一点深蓝缎带。我想把它改成《蔚蓝档案》的**伊落玛丽**，后来又要“更困、更不屑一点”。最后用 ComfyUI 的 img2img 做了两轮，结果如下：

![三版对比：原图 → 玛丽版 → 更困更不屑](images/csdn-krea2-mari/comparison.jpg)

这篇把工作流、提示词、denoise 的实测数据和几个坑记下来，照抄就能跑。

---

## 一、先确认角色设定，别凭记忆

我一开始以为玛丽是**薄荷绿发**，差点直接把原图当成玛丽了。查了[伊落玛丽_百度百科](https://wapbaike.baidu.com/item/%E4%BC%8A%E8%90%BD%E7%8E%9B%E4%B8%BD/63697204) 才知道官方设定是：

- **橘色长发 + 蓝色眼睛**
- 白色修女头纱，顶上两个尖角（远看像猫耳，其实是头纱造型）
- 金色发箍/额带，侧面一朵白色花饰
- 青色领巾、黑白修女服（白领、细金边）
- 金色六瓣光环

所以原图（绿发棕眼）不是玛丽，得把发色、瞳色、头纱、光环、领巾一起换掉。**冷门/记不清的角色先看官方立绘或百科**，否则 prompt 写错，img2img 会把发色往错误方向拉，越改越怪。

---

## 二、img2img 工作流：只改 latent 输入

文生图工作流（`EmptySD3LatentImage` → KSampler）改成 img2img，只要把空 latent 换成 `LoadImage → ImageScale → VAEEncode`：

```text
UNETLoader(krea2_turbo_int8_convrot.safetensors)
CLIPLoader(qwen3vl_4b_int8_convrot.safetensors, type=krea2)
VAELoader(qwen_image_vae.safetensors)
CLIPTextEncode(正) / CLIPTextEncode(负 = "")

LoadImage(参考图)
  → ImageScale(1024×1024, lanczos, crop=disabled)
  → VAEEncode
  → KSampler(steps=8, cfg=1.0, euler, simple, denoise=?)
  → VAEDecode
  → SaveImage
```

几个注意点：

- 参考图先用 PIL **补成正方形**（底色取四角颜色），再交给 `ImageScale`。`crop=disabled` 是直接拉伸到宽高，非正方形会被拉变形。
- `denoise` 是这套流程唯一需要扫的参数（下文有实测）。
- 负提示词留空，cfg 固定 1.0（turbo 模型按原工作流用法即可）。

用 ComfyUI HTTP API 跑的完整脚本（`requests`，上传 → 提交 → 轮询 → 下载）：

```python
import time
import requests

BASE = "http://127.0.0.1:8199"


def build_graph(prompt, image, denoise, seed=20261217):
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "krea2_turbo_int8_convrot.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_4b_int8_convrot.safetensors", "type": "krea2", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_vae.safetensors"}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
        "6": {"class_type": "LoadImage", "inputs": {"image": image}},
        "7": {"class_type": "ImageScale", "inputs": {"image": ["6", 0], "upscale_method": "lanczos",
                                                     "width": 1024, "height": 1024, "crop": "disabled"}},
        "8": {"class_type": "VAEEncode", "inputs": {"pixels": ["7", 0], "vae": ["3", 0]}},
        "9": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "seed": seed, "steps": 8, "cfg": 1.0,
                                                   "sampler_name": "euler", "scheduler": "simple",
                                                   "positive": ["4", 0], "negative": ["5", 0],
                                                   "latent_image": ["8", 0], "denoise": denoise}},
        "10": {"class_type": "VAEDecode", "inputs": {"samples": ["9", 0], "vae": ["3", 0]}},
        "11": {"class_type": "SaveImage", "inputs": {"filename_prefix": "mari_img2img", "images": ["10", 0]}},
    }


if __name__ == "__main__":
    # 1) 上传参考图到 ComfyUI 的 input 目录
    with open("ref.png", "rb") as f:
        image = requests.post(BASE + "/upload/image",
                              files={"image": ("ref.png", f, "image/png")},
                              timeout=60).json()["name"]

    # 2) 提交工作流
    prompt = "（见下一节）"
    graph = build_graph(prompt, image, denoise=0.7)
    pid = requests.post(BASE + "/prompt",
                        json={"prompt": graph, "client_id": "mari-img2img"},
                        timeout=60).json()["prompt_id"]

    # 3) 轮询（要等够久，见坑）
    for _ in range(300):
        time.sleep(3)
        d = requests.get(BASE + "/history/" + pid, timeout=20).json().get(pid)
        if not d or not d.get("outputs"):
            continue
        img = next(iter(d["outputs"].values()))["images"][0]
        r = requests.get(BASE + "/view", params={
            "filename": img["filename"],
            "subfolder": img.get("subfolder", ""),
            "type": "output",
        }, timeout=120)
        open("out.png", "wb").write(r.content)
        print("saved out.png")
        break
```

---

## 三、提示词：角色和画风每轮都写全

角色描述（每轮都整段带上，写全才压得住原图的绿发）：

```text
Iochi Mari from Blue Archive, a gentle teenage nun: long light-orange hair with straight bangs,
clear blue eyes, a white nun veil with two pointed cat-ear-like peaks on top, a golden headband
with a small white flower ornament, a teal neckerchief, black nun habit with white collar and
thin gold trim, and a golden halo ring above her head.
```

画风固定段：

```text
Anime chibi sticker, simple flat-color doodle style, close-up head shot, single character centered.
... Thick black hand-drawn outlines, bold flat cel shading, pale cream background,
no text, no speech bubble, no watermark.
```

表情——“更困、更不屑”实测有效的词：

```text
Expression: extremely sleepy and unimpressed. Heavy flat upper eyelids drooping halfway over the
eyes, narrow half-lidded deadpan eyes, eyes looking down at the viewer with a disdainful
contemptuous look, bored, smug and scornful. A tiny flat frowning mouth, little pout, very low
energy. Big round chibi head, tiny pink blush on the cheeks.
```

第一版（中性、睡眼）只把 expression 换成 `droopy half-lidded sleepy eyes, flat upper eyelids, tiny pink blush, deadpan sleepy expression`。

另：头纱的“猫耳”要写成 `pointed cat-ear-like peaks on top [of the veil]`，别直接写 cat ears，否则模型可能真给她加一对猫耳。

---

## 四、denoise 实测：改角色用 0.6，改神态回原图用 0.7

| 参考图 | denoise | 结果 |
|---|---|---|
| 原图（薄荷绿发 + 棕眼） | 0.60 | 成功的玛丽版：橘发蓝眼、头纱、白花、金环、修女领，贴脸构图保留 |
| 第一版玛丽图 | 0.45 | 几乎没变（眼皮压不动） |
| 第一版玛丽图 | 0.60 | 略微更没表情，仍不够“不屑” |
| 原图 | 0.70 | **“更困更不屑”最终版**：眼皮压到半睁、细小下撇嘴、眼神向下 |

最终版：

![最终版：更困更不屑](images/csdn-krea2-mari/mari-v2.jpg)

结论：

- **换角色**（发色、瞳色、服饰一起换）用 0.6~0.7；低于 0.5 基本只修细节，发色改不动。
- **改神态**别在旧结果上 0.4 低 denoise 磨，回原图用 0.7 一次到位，效果明显得多。
- 0.8 以上构图/脸型开始漂，不建议。
- 一次生成 0.6、0.7 两个档，人眼挑，不比盲调快。

---

## 五、耗时与踩坑

本机实测（RTX 4060 Ti 16GB / 16GB 内存 / Krea 2 int8）：

- ComfyUI 服务本身 30~40 秒就绪，但模型真正加载要 **2~3 分钟**（日志出现 `Model Initializing complete!` 才开始出图）。
- 第一张 1024×1024、8 步总耗时约 **5.5 分钟**；之后单张 **90 秒~5.5 分钟**不等（有时会重新 staging 模型，再花约 300 秒）。
- 16GB 内存很紧：模型 staging 时系统空闲物理内存只剩 1~2GB。**一次只提交一个任务**，关掉其他吃内存的程序；出完图把 ComfyUI 服务停掉，释放显存/内存。
- **客户端超时 != 出图失败**。我第一次把轮询上限设成 300 秒，脚本报超时，但 ComfyUI 队列还在跑，几秒后结果照样保存在 `ComfyUI/output/`。轮询建议等 600~900 秒，超时了去 `/history/<prompt_id>` 和输出目录捞。
- 用 `Start-Process` 从某个终端启动 ComfyUI 时，让终端一直开着，或者用后台服务/任务的方式启动并重定向日志。终端被关掉/调用被中断时，子进程可能一起被收走。
- 参考图上传走 `POST /upload/image`（multipart，字段名 `image`），返回的 `name` 填 `LoadImage.image`；也可以直接拷到 `ComfyUI/input/` 目录。
- 生成的 1024 图如果要用回原图的 573×584，按原图比例中心裁切后 LANCZOS 缩放即可，别直接拉伸。

---

## 六、小结

这套流程本质是“文生图模型 + VAE 编码参考图 + 适度加噪重绘”：参考图只负责构图和大致明暗，角色特征靠 prompt 和 denoise 拉过去。要**换角色**就把 denoise 拉到 0.6~0.7、prompt 把服饰写全；要**改表情**别链式低 denoise 微调，回原图加 denoise 一次到位。实测 Krea 2 turbo 在 16GB 显存的卡上 8 步就能出可用的 Q 版贴纸图，慢主要在模型加载和 staging，不在采样。

源码与更详细的经验记录在 [game-buddy（Gitee）](https://gitee.com/feudal_1/game-buddy) 的 `docs/mari-sticker-img2img.md`。本文的生成物是 AI 二次创作，不商用，也别当成官方素材。

---

## 标签建议

`ComfyUI` `Krea2` `img2img` `AI绘画` `蔚蓝档案` `伊落玛丽` `Python`
