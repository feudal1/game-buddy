"""陪玩 AI 客户端：走工作助手 chat-proxy 的 /api/chat（plainCompletion 单轮）。

上下文策略：
  - history 只保留最近 N 条，且每 context_reset_minutes 分钟整体清空（用户要求的
    「一个小时重置一次上下文」）；战况数字每次调用都由状态文件现拼进 system，
    所以重置后AI依然「记得」今晚杀了多少怪。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

from characters import DEFAULT_CHARACTER
from characters import card as _character_card

HISTORY_KEEP = 12  # 重置前最多带多少条历史（user+assistant 合计）

# 每轮 user 消息末尾的格式提醒：system 里的两行约定会被长上下文/指令行冲淡，
# 模型一旦在历史里学到无「日：」的回复就会连续掉格式（语音全哑），
# 把要求放在用户消息最后一行利用近因效应稳住输出。
_FORMAT_TAIL = (
    "\n回复格式：「日：」开头写日语台词（供语音朗读），下一行「中：」开头写"
    "它的中文字幕翻译，口语自然不逐字硬译；一段一组两行，一次回复可以写十几组。"
)

# 「日：」朗读行是本体（先写日语，中文行是它的翻译字幕）。
# 人物口风由角色卡给（app/characters.py，config.json "character" 选卡，默认玛丽），
# JA_VOICE_STYLE 只是默认卡的兜底——正常从 cfg["voice_style"] 进 BuddyBrain/prompt。
JA_VOICE_STYLE = str(_character_card(DEFAULT_CHARACTER)["voice_style"])


def _monitor_start(**kwargs) -> int:
    try:
        import contextmon

        return contextmon.start_capture(**kwargs)
    except Exception:  # noqa: BLE001
        return 0


def _monitor_finish(entry_id: int, **kwargs) -> None:
    if not entry_id:
        return
    try:
        import contextmon

        contextmon.finish_capture(entry_id, **kwargs)
    except Exception:  # noqa: BLE001
        pass


class AIOnlineError(RuntimeError):
    """chat-proxy 不在线 / 请求失败。"""


def _log_usage(model: str, usage) -> None:
    """每次 chat-proxy 调用记一笔 token 用量到 app/llm_usage.jsonl（费用追踪用，gitignored）。"""
    if not isinstance(usage, dict) or not usage:
        return
    try:
        from pathlib import Path as _P

        rec = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "model": model,
            "prompt": int(usage.get("prompt_tokens") or 0),
            "completion": int(usage.get("completion_tokens") or 0),
            "total": int(usage.get("total_tokens") or 0),
        }
        with open(_P(__file__).parent / "llm_usage.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def split_reply_segments(reply: str) -> list[tuple[str, str]]:
    """双语回复 → [(中文字幕, 日语朗读), ...]，支持一次多段（2026-11-16）。

    分段规则：每段最多一行「日：」（日语朗读锚点）。「日：」行落在还没日语的
    当前段（中：/无标记行在前 = 先字幕后朗读的倒序对，照配）；当前段已有日语
    再起新段。中：/无标记行优先补当前段的空字幕（日：在前 = 先朗读后字幕的
    正序对，照配）；当前段日+中都已有时起新段（只有字幕的下一段，可能配到
    下一个日：）。旧式单行日：+中： = 一段；完全没有「日：」= [(全文, "")]。
    """
    segs: list[dict] = []

    def _cur() -> dict:
        if not segs or (segs[-1]["ja"] and segs[-1]["zh"]):
            segs.append({"zh": [], "ja": ""})
        return segs[-1]

    for raw in (reply or "").strip().splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith(("日：", "日:", "日 ")):
            seg = _cur()
            if seg["ja"]:  # 理论上 _cur 不会给有 ja 的段，兜底
                segs.append({"zh": [], "ja": ""})
                seg = segs[-1]
            seg["ja"] = s[2:].strip()
            continue
        if s.startswith(("中：", "中:")):
            s = s[2:].strip()
        _cur()["zh"].append(s)
    out = [(" ".join(seg["zh"]).strip(), seg["ja"]) for seg in segs]
    if not out:
        text = (reply or "").strip()
        return [(text, "")] if text else []
    return out


def split_reply(reply: str) -> tuple[str, str]:
    """拆双语回复 → (中文字幕, 日语朗读)。

    约定格式：「日：」开头的行是日语朗读，「中：」开头的行是中文字幕；
    两行顺序不限（现约定日：在前），无标记行并入中文字幕。
    没有日语行时返回 (全文, "")。多段回复的各段字幕/朗读各自用空格合并成一条。
    """
    segs = split_reply_segments(reply)
    zh = " ".join(z for z, _ in segs if z).strip()
    ja = " ".join(j for _, j in segs if j).strip()
    return (zh or (reply or "").strip(), ja)


def split_seen_marker(reply: str) -> tuple[str, bool | None]:
    """抽出巡视回复里的「人：有/无/不确定」标签行，不允许从台词内容推断。"""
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
    if state.get("game") == "re4":
        from re4_reader import re4_state_summary
        return re4_state_summary(state)
    from watcher import state_summary
    return state_summary(state)


class DirectGLM:
    """主视觉模型 + 可选备用 OpenAI 兼容模型；主端点 402/429 时切备用。"""

    def __init__(self, base_url: str, model: str, key_file: str,
                 fallback_base_url: str = "", fallback_model: str = "",
                 fallback_api_key: str = "", on_fallback=None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.key_file = key_file
        self.fallback_base_url = fallback_base_url.rstrip("/")
        self.fallback_model = fallback_model
        self.fallback_api_key = fallback_api_key.strip()
        self.on_fallback = on_fallback
        self.last_model = self.model
        self._primary_quota_exhausted = False

    def _load_key(self) -> str:
        try:
            from pathlib import Path as _Path

            data = json.loads(_Path(self.key_file).read_text(encoding="utf-8"))
            key = str(data.get("apiKey") or "").strip()
        except Exception as e:  # noqa: BLE001
            raise AIOnlineError(f"GLM key 文件读不到（{self.key_file}）: {e}") from e
        if not key:
            raise AIOnlineError(f"GLM key 文件里没有 apiKey（{self.key_file}）")
        return key

    @staticmethod
    def _is_quota_exhausted(error: Exception) -> bool:
        """402/429（额度耗尽或限流，都是临时性「这家不行」）切备用；鉴权、模型名错误不切，避免掩盖配置问题。"""
        if isinstance(error, urllib.error.HTTPError):
            try:
                body = error.read(8192).decode("utf-8", "replace").lower()
            except Exception:
                body = ""
            text = f"{body} {error.reason}".lower()
            if error.code in (402, 429):
                return True
            # 401 only qualifies when the body explicitly identifies exhausted quota/credit, not an invalid key.
            if error.code == 401 and any(word in text for word in ("quota exhausted", "credits exhausted", "额度耗尽", "余额耗尽")):
                return True
            return error.code == 400 and any(
                word in text for word in ("insufficient_quota", "quota exceeded", "额度不足", "余额不足", "余额已用尽", "使用上限")
            )
        text = str(error).lower()
        return any(word in text for word in ("insufficient_quota", "quota exceeded", "额度不足", "余额不足", "余额已用尽", "使用上限", "限额将在"))

    @staticmethod
    def _content_text(content) -> str:
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            return "".join(str(x.get("text") or "") for x in content if isinstance(x, dict)).strip()
        return ""

    def _post(self, base_url: str, model: str, key: str, content: list[dict]) -> str:
        payload = json.dumps(
            {"model": model, "messages": [{"role": "user", "content": content}]},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url.rstrip('/')}/chat/completions",
            data=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read().decode("utf-8"))
        try:
            reply = self._content_text(data["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError) as e:
            raise AIOnlineError(f"GLM 回复格式异常: {str(data)[:200]}") from e
        if not reply:
            raise AIOnlineError("GLM 回复为空")
        return reply

    def chat(self, text: str, images: list[str] | None = None, origin: str = "") -> str:
        """一轮视觉对话；主端点 402/429（额度/限流）时才切 fallback_api 备用。"""
        content: list[dict] = [{"type": "text", "text": text}]
        for b64 in images or []:
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
        monitor_id = _monitor_start(
            kind="direct_vision",
            origin=origin,
            system_parts=[],
            history=[],
            user_text=text,
            images=images,
            messages=[{"role": "user", "content": content}],
            meta={"route": "DirectGLM", "primary_model": self.model,
                  "fallback_model": self.fallback_model},
        )
        self.last_model = self.model
        self._primary_quota_exhausted = False
        try:
            reply = self._post(self.base_url, self.model, self._load_key(), content)
            _monitor_finish(monitor_id, reply=reply, model=self.last_model)
            return reply
        except Exception as e:  # noqa: BLE001
            if not self.fallback_base_url or not self.fallback_model or not self.fallback_api_key \
                    or not self._is_quota_exhausted(e):
                err = e if isinstance(e, AIOnlineError) else AIOnlineError(f"GLM 直连失败: {e}")
                _monitor_finish(monitor_id, model=self.last_model, error=str(err))
                if isinstance(e, AIOnlineError):
                    raise
                raise err from e
            self.last_model = self.fallback_model
            self._primary_quota_exhausted = True
            if self.on_fallback:
                try:
                    self.on_fallback(f"主模型 {self.model} 不可用（{e}）；切换备用模型 {self.fallback_model}")
                except Exception:
                    pass
            try:
                reply = self._post(self.fallback_base_url, self.fallback_model,
                                   self.fallback_api_key, content)
                _monitor_finish(monitor_id, reply=reply, model=self.last_model)
                return reply
            except Exception as fallback_error:  # noqa: BLE001
                err = AIOnlineError(f"主 GLM 不可用；备用 {self.fallback_model} 也失败: {fallback_error}")
                _monitor_finish(monitor_id, model=self.last_model, error=str(err))
                raise err from fallback_error


class BuddyBrain:
    def __init__(self, chat_url: str, persona: str, reset_minutes: int = 60,
                 provider: str = "free", voice_style: str = "",
                 devin_context: bool = True, cursor_context: bool = False,
                 chat_model: str = "", opencode_context: bool = True,
                 sticker_context: bool = True):
        self.chat_url = chat_url
        self.persona = persona
        self.provider = provider
        self.voice_style = voice_style or JA_VOICE_STYLE
        self.devin_context = bool(devin_context)
        self.cursor_context = bool(cursor_context)
        self.opencode_context = bool(opencode_context)
        self.sticker_context = bool(sticker_context)
        self.chat_model = str(chat_model or "").strip()
        self.reset_sec = reset_minutes * 60
        self.history: list[dict] = []
        self._epoch = time.monotonic()
        # 最近一次回复实际走的上游（chat-proxy 回包 model 字段，如 zcode/glm-5.3-flash、
        # rab/glm-5.2、default/deepseek-chat）；旧版 chat-proxy 没这字段时退回 provider 名
        self.last_model_label = provider
        self._lock = threading.RLock()
        # main 可挂一个动态上下文 provider（Devin/四足爬楼看守近况）；
        # 每轮 system 现取，不进历史、不增加常驻状态。
        self.extra_context_provider = None

    def _maybe_reset(self) -> None:
        if time.monotonic() - self._epoch >= self.reset_sec:
            self.history.clear()
            self._epoch = time.monotonic()

    def _system_parts(self, state: dict | None) -> list[dict]:
        parts: list[dict] = []

        def add(key: str, label: str, text: str) -> None:
            if text:
                parts.append({"key": key, "label": label, "text": text})

        add("persona", "角色人设", f"{self.persona}\n")
        add(
            "format",
            "双语输出格式",
            "输出双语行对：每段一组——「日：」开头写日语台词短句（供语音朗读），"
            "下一行「中：」开头写它的中文字幕翻译；一次回复可以写十几组，每组一两句口语。"
            "日语是本体、中文只做翻译，意思严格一致。不要 markdown、不要括号注释。\n",
        )
        add("voice_style", "角色口风", self.voice_style)
        if state:
            add("game_state", "实时战况", f"\n\n[实时战况] {state_summary_for(state)}")
        try:
            from musicctl import now_playing_brief
            music = now_playing_brief()
        except Exception:  # noqa: BLE001
            music = ""
        if music:
            add("music", "背景音乐", f"\n[背景音乐] B站听歌房正在放《{music}》")
        try:
            extra = str(self.extra_context_provider() or "") if self.extra_context_provider else ""
        except Exception:  # noqa: BLE001
            extra = ""
        if self.devin_context and extra:
            add("devinwatch", "Devin/四足爬楼训练", f"\n[Devin/四足爬楼训练] {extra}")
        try:
            from topics import format_for_prompt
            topics_text = format_for_prompt()
        except Exception:  # noqa: BLE001
            topics_text = ""
        if topics_text:
            add("topics", "话题台账内容", f"\n[话题台账] {topics_text}")
        add(
            "topic_rules",
            "话题台账操作规则",
            "\n话题台账：用户交代过需要跟进的事（修问题、盯进度、等结果）记在台账里，"
            "换了上下文也不会忘。该开新话题就在回复里单独加一行「题：开 标题」；"
            "事情了结加「题：结 编号」；卡住要等人解决加「题：停 编号」并口头跟用户说清等什么；"
            "人回来能继续了加「题：续 编号」；要补进展加「题：记 编号 内容」。"
            "「题：」行不显示也不朗读，操作用台账里的编号。闲聊一次就完的事不用开；"
            "台账里已有的事别重复开。了结/挂起/恢复时台词里自然提一句。",
        )
        add(
            "music_rules",
            "音乐控制规则",
            "\n音乐控制：用户让你切歌/换首歌/暂停/继续/停止音乐，或点名放某首歌时，"
            "回复最后单独加一行「歌：下一首/暂停/继续/停止/选一首/放《歌名或歌手》」真正执行；"
            "「歌：」行不显示也不朗读。问现在放什么歌就看[背景音乐]回答，没有就是没在放。",
        )
        try:
            from schedulectl import format_schedule_context, schedule_rules_text

            sched_ctx = format_schedule_context()
            add("daily_schedule_rules", "日程生成规则", schedule_rules_text())
        except Exception:  # noqa: BLE001
            sched_ctx = ""
        if sched_ctx:
            add("daily_schedule", "今日日程", f"\n[今日日程] {sched_ctx}")
        if self.sticker_context:
            add(
                "sticker_rules",
                "玛丽表情包规则",
                "\n表情包：想发一张伊落玛丽表情包时，在回复末尾单独加 <表情>情绪</表情>"
                "（例：<表情>害羞</表情>），标签不显示也不朗读，后台会画一张弹小窗给用户看。"
                "可用情绪：开心、害羞、生气、惊讶、哭、无语、加油、晚安、比心、点赞、吃瓜、抱抱；"
                "也能写「<表情>害羞，捂脸</表情>」补充动作。画一张要一两分钟，一次只发一个，"
                "用户要表情包、问你有没有表情包、或气氛到了想逗一下时才用；普通聊天不要每次都带。",
            )
        if self.opencode_context:
            if self.cursor_context:
                devin_hint = "用户点名 Cursor 时才改用 <cursor>；同一件事只派一个。"
            elif self.devin_context:
                devin_hint = (
                    "用户点名 Devin、或要长期盯 Devin 训练/会话进度时才改用 <devin>；"
                    "同一件事只派一个。"
                )
            else:
                devin_hint = ""
            add(
                "opencode_rules",
                "OpenCode派遣规则",
                "\nOpenCode 派遣：用户让你改/查代码仓库、修 bug、跑命令、看项目进度这类开发任务，"
                "或者让你查资料（搜论文/查最新进展/读网页/查某个技术细节/整理论文清单）时，"
                "在回复末尾单独加 <opencode>任务描述</opencode> 派本机 OpenCode 后台去做，"
                "标签不显示也不朗读。任务描述必须自包含——OpenCode 看不到这段对话，"
                "要把用户原话、涉及的仓库名/路径或要查的主题关键词（如 arXiv、论文名、技术名词）、"
                "现象、目标都写清楚。"
                "你本身没有联网搜索能力，别说「我打不开网页/把链接发给我」，"
                "要查什么就直接派出去。"
                "派遣时台词里自然带一句「我让 OpenCode 去看看」之类的话。"
                "之后你会收到（OpenCode回报）消息，到时用口语向用户转述结果。"
                + devin_hint +
                "闲聊、看图、音乐绝不派；一次最多派一个。",
            )
        if self.cursor_context:
            add(
                "cursor_rules",
                "Cursor派遣规则",
                "\nCursor 派遣：用户让你改/查代码仓库、修 bug、看进度、做开发监控时，"
                "在回复末尾单独加 <cursor>任务描述</cursor> 派本机 Cursor Agent 后台去做，"
                "标签不显示也不朗读。任务必须自包含——Cursor 看不到对话，要写清路径/现象/目标。"
                "台词里自然带一句「我让 Cursor 去看看」。之后你会收到（Cursor回报）消息，"
                "用口语转述结果。闲聊、看图、音乐绝不派；用户没提开发需求绝不派；一次最多派一个。",
            )
        elif self.devin_context:
            devin_scope = (
                "用户点名 Devin、或要长期盯训练/Devin 会话进度、做开发监控类任务时"
                if self.opencode_context else
                "用户让你盯/查/修代码仓库里的问题、看训练或开发进度、做开发监控类任务时"
            )
            add(
                "devin_rules",
                "Devin派遣规则",
                f"\nDevin 派遣：{devin_scope}，"
                "在回复末尾单独加 <devin>任务描述</devin> 真正派 Devin 后台去做，标签不显示也不朗读。"
                "任务描述必须自包含——Devin 看不到这段对话，要把用户原话、涉及的仓库名/路径、现象、"
                "目标都写清楚。派遣时你的台词里自然带一句「我让人去看看」之类的话。"
                "之后你会收到（Devin回报）消息，到时用口语向用户转述结果。"
                "用户明确点名让 Devin 改/查/做时必须派；闲聊、看图、音乐绝不派；"
                "用户没提开发/监控需求绝不派；一次最多派一个。",
            )
        return parts

    def _system(self, state: dict | None) -> str:
        return "".join(str(p.get("text") or "") for p in self._system_parts(state))

    def chat(
        self,
        user_text: str,
        state: dict | None = None,
        images: list[str] | None = None,
        origin: str = "",
        meta_out: dict | None = None,
    ) -> str:
        with self._lock:
            return self._chat_unlocked(user_text, state, images=images, origin=origin,
                                       meta_out=meta_out)

    def _chat_unlocked(
        self,
        user_text: str,
        state: dict | None = None,
        images: list[str] | None = None,
        origin: str = "",
        meta_out: dict | None = None,
    ) -> str:
        """发一轮对话，返回回复文本；失败抛 AIOnlineError。

        images: JPEG base64 列表（框选截图）。带图时 chat-proxy 自动路由到
        通义 qwen-vl（OpenAI 兼容 content 数组）。
        """
        self._maybe_reset()
        input_text = user_text or ("（截图）看看现在什么情况" if images else "")
        if images:
            user_msg: dict = {
                "role": "user",
                "content": [
                    {"type": "text", "text": input_text + _FORMAT_TAIL},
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
            user_msg = {"role": "user", "content": input_text + _FORMAT_TAIL}
        system_parts = self._system_parts(state)
        system_text = "".join(str(p.get("text") or "") for p in system_parts)
        history_slice = self.history[-HISTORY_KEEP:]
        messages = (
            [{"role": "system", "content": system_text}]
            + history_slice
            + [user_msg]
        )
        monitor_id = _monitor_start(
            kind="buddy_chat",
            origin=origin,
            system_parts=system_parts,
            history=history_slice,
            user_text=input_text,
            format_tail=_FORMAT_TAIL,
            images=images,
            messages=messages,
            meta={
                "route": "BuddyBrain/chat-proxy",
                "provider": self.provider,
                "state_game": str((state or {}).get("game") or ""),
                "history_keep": HISTORY_KEEP,
                "history_total": len(self.history),
                "reset_minutes": round(self.reset_sec / 60, 2),
                "reset_in_sec": max(0, round(self.reset_sec - (time.monotonic() - self._epoch))),
            },
        )
        try:
            reply = self._request(messages)
        except Exception as e:  # noqa: BLE001
            _monitor_finish(monitor_id, model=self.last_model_label, error=str(e))
            raise
        _monitor_finish(monitor_id, reply=reply, model=self.last_model_label)
        # 入历史的是瘦身版 user 消息：剥掉 base64 图片（否则之后每轮都重发图片、
        # chat-proxy 按历史里有 image_url 全程误判视觉路由）和格式尾注
        # （同一句话在 12 条历史里重复五六遍的指令噪音）；发送版保持原样。
        store_text = input_text + (f"\n[截图×{len(images)}]" if images else "")
        self.history.append({"role": "user", "content": store_text})
        self.history.append({"role": "assistant", "content": reply})
        if meta_out is not None:
            meta_out["assistant_idx"] = len(self.history) - 1
        return reply

    def _request(self, messages: list[dict]) -> str:
        body: dict = {
            "messages": messages,
            "plainCompletion": True,
            "noMemoryInject": True,
            "disableTools": True,
            "chatSessionKey": "game-buddy",
            "reasoning_effort": "none",
            "provider": self.provider,
        }
        if self.chat_model:
            body["model"] = self.chat_model
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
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
        model = str(data.get("model") or "").strip()
        if model:
            self.last_model_label = model
        _log_usage(model, data.get("usage"))
        return reply

    def vision_once(self, text: str, images: list[str], origin: str = "") -> str:
        """一次性带图对话（不进 history）：直连 GLM 全挂时走 chat-proxy 供应商回退链兜底。"""
        content: list[dict] = [{"type": "text", "text": text}]
        content += [
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}}
            for b in images
        ]
        messages = [{"role": "user", "content": content}]
        monitor_id = _monitor_start(
            kind="vision_once",
            origin=origin,
            system_parts=[],
            history=[],
            user_text=text,
            images=images,
            messages=messages,
            meta={"route": "BuddyBrain/chat-proxy vision fallback", "provider": self.provider},
        )
        try:
            reply = self._request(messages)
        except Exception as e:  # noqa: BLE001
            _monitor_finish(monitor_id, model=self.last_model_label, error=str(e))
            raise
        _monitor_finish(monitor_id, reply=reply, model=self.last_model_label)
        return reply

    def inspect_game_text(self, image: str) -> str:
        """One-shot visual OCR for game subtitles/objectives; does not touch chat history."""
        system_text = (
            "你是游戏画面文字识别器。只提取清晰可见的对白字幕、任务目标和屏幕提示，"
            "尽量保留原文；不要解释、续写或猜测。没有可读文字时只输出 NONE。最多输出 500 字。"
        )
        user_text = "识别这张 GTA5 游戏截图里的字幕和任务文字。"
        messages = [
            {"role": "system", "content": system_text},
            {"role": "user", "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}},
            ]},
        ]
        monitor_id = _monitor_start(
            kind="ocr",
            origin="GTA5剧情OCR",
            system_parts=[{"key": "ocr", "label": "OCR 识别规则", "text": system_text}],
            history=[],
            user_text=user_text,
            images=[image],
            messages=messages,
            meta={"route": "BuddyBrain/chat-proxy OCR", "provider": self.provider},
        )
        try:
            reply = self._request(messages)
        except Exception as e:  # noqa: BLE001
            _monitor_finish(monitor_id, model=self.last_model_label, error=str(e))
            raise
        _monitor_finish(monitor_id, reply=reply, model=self.last_model_label)
        return reply
