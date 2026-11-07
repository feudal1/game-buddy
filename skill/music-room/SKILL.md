---
name: music-room
description: 控制 B 站听歌房的背景音乐（工作助手 ts-assistant）：看现在在放什么歌、切歌/下一首、暂停/继续/停止、让 AI 选一首、按歌名或歌手点歌播放。当用户说「切歌 / 换首歌 / 下一首 / 暂停音乐 / 继续放歌 / 停止音乐 / 现在放的什么歌 / 放首XXX的歌 / 来点歌」等，或对话里需要操控背景音乐时使用。
---

# 听歌房音乐控制（B站背景音乐）

音乐播放实体 = 浏览器里 ts-assistant 的「B 站听歌房」页（常驻 `<video>`，关掉页签也继续放）。
所有控制走工作助手 chat-proxy(8787) 的 `/api/music-room/*`；听歌房页约 1.5s 轮询取走命令执行。

## 当前在放什么

```bash
curl -s http://127.0.0.1:8787/api/music-room/state
```

`state.nowPlaying` = `{bvid,title,songName,author,durationSec,startedAt,chosenBy}`；`null` = 没在放。
也可以用 gamebuddy MCP 工具 `music_state`（同一份数据，更省事）。

## 控制命令

```bash
curl -s -X POST http://127.0.0.1:8787/api/music-room/cmd -H "Content-Type: application/json" -d '{"action":"skip","by":"zcode"}'
```

`action`：
- `skip` — 当作听完切下一首；连播（autoNext）开着时 AI 自动选下一首播放，没开时停在那、右下角弹候选窗等用户挑
- `pause` / `resume` / `toggle` — 暂停 / 继续 / 切换
- `stop` — 停止播放并清服务器状态
- `pick` — 让 GLM 选一首直接播（约十几秒出声）
- `play` — 指定歌曲播放，body 额外带 `song` 对象

也可以用 gamebuddy MCP 工具 `music_cmd`（`{"action":"skip"}` 等，同一条道）。

## 点歌播放（play）

两步：先搜，再播。搜到的条目原样回传即可：

```bash
curl -s "http://127.0.0.1:8787/api/music-room/bili-search?q=关键词"
# 从 list 里挑适合听的：时长 45s~25min、避开标题带「直播/录播/回放」的，取第一个合格的，
# 再把该条目（bvid/title/author/durationSec/cover 原样）作为 song 回传：
curl -s -X POST http://127.0.0.1:8787/api/music-room/cmd -H "Content-Type: application/json" \
  -d '{"action":"play","by":"zcode","song":<选中的条目>}'
```

B 站搜索有全局限流（最小间隔 5s），点歌后解析直链也要几秒～十几秒，**命令受理 ≠ 已出声**，回复用户时如实说「在放/在切」，别承诺立刻响。

## 注意

- 听歌房页**从没打开过**时命令只在服务器留 60 秒：用户还没开过听歌房就如实说「去工作助手开一次听歌房页」，命令会等它打开后执行。
- 「切歌」语义 = `skip`：取决于连播开关，AI 选的下一首可能要等十几秒；用户要的是「马上有歌」，就用 `pick` 或 `play`。
- 暂停/继续对页面外同样生效（命令由听歌房页对 `<video>` 执行）。
