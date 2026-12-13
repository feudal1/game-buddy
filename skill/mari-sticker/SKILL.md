---
name: mari-sticker
description: 用本机 Krea 2（ComfyUI 8199）画一张伊落玛丽（蔚蓝档案 / Iochi Mari）表情包贴纸，透明底 PNG，存到 C:\my_data\game_buddy\stickers。当用户说「画个玛丽表情包 / 来个玛丽表情 / 生成伊落玛丽表情包 / 玛丽害羞的图」等，或陪玩 AI 想发一张玛丽贴纸时使用。
---

# 伊落玛丽表情包（Krea 2 本机出图）

本机 ComfyUI（`H:\ai\ComfyUI`，端口 **8199**）+ Krea 2 turbo 模型画 Q 版玛丽贴纸，
背景抠成透明，输出 PNG。正本：`E:\code\game-buddy\app\maristicker.py`。

## 怎么调（首选 CLI）

```bash
cd E:/code/game-buddy/app
python -X utf8 maristicker.py 害羞
python -X utf8 maristicker.py 加油 --extra "举着扳手" --seed 1234
```

输出 JSON：`{"ok":true,"path":"C:\\my_data\\game_buddy\\stickers\\mari-害羞-….png","emotion":"害羞","elapsed":…}`。
把 `path` 给用户看即可（直接展示图片文件，不要读像素内容）。

## 情绪词

`开心 害羞 生气 惊讶 哭 无语 加油 晚安 比心 点赞 吃瓜 抱抱`
（同义词会归一：高兴→开心、难过→哭、困→晚安、赞→点赞…）
也可以写 `害羞，捂脸` 这种「情绪，附加动作」，附加动作会拼进提示词。

## 在陪玩 AI 里怎么触发

陪玩回复里写一行 `<表情>害羞</表情>` 就会后台画一张、画好弹小窗（标签不显示不朗读）。
一次只发一个；画一张约 1~2 分钟。MCP 工具 `mari_sticker` 是同一实现（同步等结果）。

## 注意

- ComfyUI 没起会自动拉起（`mari_sticker.auto_start`），**冷启动要一两分钟**，13GB 模型加载中会等。
  手动起：`H:\ai\venv\Scripts\python.exe main.py --port 8199 --listen 127.0.0.1`（cwd `H:\ai\ComfyUI`）。
- 关掉整套能力：`config.json` 的 `mari_sticker.enabled=false`（陪玩不再注入规则、不解析标签）。
- 换角色/画风改 `maristicker.py` 顶部的 `MARI` 描述和 `EMOTIONS` 表；贴纸是否透明看 `transparent`。
- 图片是 AI 生成的角色二创，不商用；别拿它去冒充官方素材。
