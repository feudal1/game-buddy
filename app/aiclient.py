"""陪玩 AI 客户端：走工作助手 chat-proxy 的 /api/chat（plainCompletion 单轮）。

上下文策略：
  - history 只保留最近 N 条，且每 context_reset_minutes 分钟整体清空（用户要求的
    「一个小时重置一次上下文」）；战况数字每次调用都由状态文件现拼进 system，
    所以重置后AI依然「记得」今晚杀了多少怪。
"""
from __future__ import annotations

import json
import time
import urllib.request

HISTORY_KEEP = 12  # 重置前最多带多少条历史（user+assistant 合计）


class AIOnlineError(RuntimeError):
    """chat-proxy 不在线 / 请求失败。"""


def split_reply(reply: str) -> tuple[str, str]:
    """拆双语回复 → (中文字幕, 日语朗读)。

    约定格式：第一行中文，第二行以「日：」或「日:」开头。
    没有日语行时返回 (全文, "")。
    """
    lines = [ln.strip() for ln in (reply or "").strip().splitlines() if ln.strip()]
    ja = ""
    zh_lines = []
    for ln in lines:
        if ln.startswith(("日：", "日:", "日 ")) and not ja:
            ja = ln[2:].strip()
        else:
            if ln.startswith(("中：", "中:")):
                ln = ln[2:].strip()
            zh_lines.append(ln)
    zh = " ".join(zh_lines).strip()
    return (zh or reply.strip(), ja)


def split_seen_marker(reply: str) -> tuple[str, bool | None]:
    """抽出巡视回复里的「人：有/无」标记行（摄像头里有没有看到用户）。

    返回 (去掉标记行的回复, 看到人)；没有标记或说不清返回 (原文, None)。
    标记行不进字幕/朗读，所以要在 split_reply 之前抽掉。
    """
    kept: list[str] = []
    seen: bool | None = None
    found = False
    for ln in (reply or "").splitlines():
        s = ln.strip()
        if s.startswith(("人：", "人:")):
            found = True
            body = s[2:].strip()
            if seen is None and body.startswith("有"):
                seen = True
            elif seen is None and body.startswith(("无", "没")):
                seen = False
            continue
        kept.append(ln)
    if not found:
        return reply, None
    return "\n".join(kept).strip(), seen


def state_summary_for(state: dict | None) -> str:
    """按 game 字段选对应的战况摘要（gta5/mhw/l4d2）；空状态返回空串。"""
    if not state:
        return ""
    if state.get("game") == "mhw":
        from mhw_reader import mhw_state_summary
        return mhw_state_summary(state)
    if state.get("game") == "gta5":
        from gta5_reader import gta5_state_summary
        return gta5_state_summary(state)
    from watcher import state_summary
    return state_summary(state)


class DirectGLM:
    """智谱 GLM 直连（自动巡视用）：OpenAI 兼容 /chat/completions，支持图片。

    key 复用工作助手「AI 模型 Key 设置」写在本机的 zcode-config.json，
    每次调用现读（工作助手改 key 即时生效）；本仓库不存任何密钥。
    """

    def __init__(self, base_url: str, model: str, key_file: str):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.key_file = key_file

    def _load_key(self) -> str:
        try:
            import json as _json
            from pathlib import Path as _Path

            data = _json.loads(_Path(self.key_file).read_text(encoding="utf-8"))
            key = str(data.get("apiKey") or "").strip()
        except Exception as e:  # noqa: BLE001
            raise AIOnlineError(f"GLM key 文件读不到（{self.key_file}）: {e}") from e
        if not key:
            raise AIOnlineError(f"GLM key 文件里没有 apiKey（{self.key_file}）")
        return key

    def chat(self, text: str, images: list[str] | None = None) -> str:
        """一轮对话；images 是 JPEG base64 列表。失败抛 AIOnlineError。"""
        content: list[dict] = [{"type": "text", "text": text}]
        for b64 in images or []:
            content.append(
                {"type": "image_url",
                 "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
            )
        payload = json.dumps(
            {"model": self.model, "messages": [{"role": "user", "content": content}]},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._load_key()}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            raise AIOnlineError(f"GLM 直连失败: {e}") from e
        try:
            reply = (data["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError) as e:
            raise AIOnlineError(f"GLM 回复格式异常: {str(data)[:200]}") from e
        if not reply:
            raise AIOnlineError("GLM 回复为空")
        return reply


class BuddyBrain:
    def __init__(self, chat_url: str, persona: str, reset_minutes: int = 60,
                 provider: str = "zcode"):
        self.chat_url = chat_url
        self.persona = persona
        self.provider = provider
        self.reset_sec = reset_minutes * 60
        self.history: list[dict] = []
        self._epoch = time.monotonic()

    def _maybe_reset(self) -> None:
        if time.monotonic() - self._epoch >= self.reset_sec:
            self.history.clear()
            self._epoch = time.monotonic()

    def _system(self, state: dict | None) -> str:
        base = (
            f"{self.persona}\n"
            "输出固定两行：第一行中文字幕（一两句口语）；"
            "第二行以「日：」开头，是第一行内容的自然日语口语（供天津风语音朗读，短句）。"
            "两行意思一致。不要 markdown、不要括号注释。"
        )
        if state:
            base += f"\n\n[实时战况] {state_summary_for(state)}"
        return base

    def chat(
        self,
        user_text: str,
        state: dict | None = None,
        images: list[str] | None = None,
    ) -> str:
        """发一轮对话，返回回复文本；失败抛 AIOnlineError。

        images: JPEG base64 列表（框选截图）。带图时 chat-proxy 自动路由到
        通义 qwen-vl（OpenAI 兼容 content 数组）。
        """
        self._maybe_reset()
        if images:
            user_msg: dict = {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text or "（截图）看看现在什么情况"},
                ]
                + [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b}"},
                    }
                    for b in images
                ],
            }
        else:
            user_msg = {"role": "user", "content": user_text}
        messages = (
            [{"role": "system", "content": self._system(state)}]
            + self.history[-HISTORY_KEEP:]
            + [user_msg]
        )
        reply = self._request(messages)
        self.history.append(user_msg)
        self.history.append({"role": "assistant", "content": reply})
        return reply

    def _request(self, messages: list[dict]) -> str:
        payload = json.dumps(
            {
                "messages": messages,
                # 关掉 chat-proxy 的 Agent 工具循环 / 记忆注入：只要单轮闲聊
                "plainCompletion": True,
                "noMemoryInject": True,
                "disableTools": True,
                "chatSessionKey": "game-buddy",
                # 模型路由：zcode → 智谱 GLM-5.3-Flash（key 在工作助手设置页填）
                "provider": self.provider,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            self.chat_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                data = json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            raise AIOnlineError(f"chat-proxy 请求失败: {e}") from e
        reply = (data.get("reply") or "").strip()
        if not reply:
            raise AIOnlineError(f"chat-proxy 回复为空: {str(data)[:200]}")
        return reply
