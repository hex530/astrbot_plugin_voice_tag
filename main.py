# -*- coding: utf-8 -*-
"""astrbot_plugin_voice_tag —— 语音标签插件

作者：夕小柠

模型只要在回复正文里写【语音：xxx】，插件就会把标记内的那一小段转成语音
发出去：标记外的文字照常发，语音的位置完全由标记所在位置决定，模型不需要
调用任何工具，且与 AstrBot 自带的分段回复兼容。

机制：
  1. on_llm_request       往 System Prompt 注入标签使用说明
  2. on_decorating_result 按标签把整条回复切成 文字/语音 段
       标记外 -> Plain；标记内 -> 清洗(可选翻译) -> TTS -> Record
  3. speak 工具（可选，默认关）供模型主动发语音

清洗与双语直接坐在本插件自己的 TTS 出口上，不再包装 Provider，
避免与其它 TTS 插件叠加导致双重翻译。
"""

import re
import traceback
from pathlib import Path
from typing import Optional, List, Dict

import aiohttp

from astrbot.api.event import filter, AstrMessageEvent, MessageEventResult
from astrbot.api.event.filter import on_llm_request, on_decorating_result
from astrbot.api.star import Context, Star, register
from astrbot.api import logger
import astrbot.api.message_components as Comp
from astrbot.api.message_components import Plain, Record
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

# ============================================================
# 默认值
# ============================================================
DEFAULT_TAG_PATTERN = r"【语音[:：]\s*(.*?)\s*】"

DEFAULT_VOICE_PROMPT = (
    "你可以在回复里用【语音：内容】这个标记，把想让对方听到声音的少量字句包起来。"
    "例如：今天好想你呀【语音：今天好想你呀】。"
    "标记内的文字会被转成语音发出去，标记外的文字照常以文字发送。"
    "标记可以写在回复的任何位置，也可以出现多个，每条里放一两小句。"
    "标记必须写完整，以“【语音：”开头、以“】”结尾，不要在标记里再套标记。\n"
    "语音里的内容要像开口说话，不是写消息：\n"
    "- 用口语短句，一次一两句；不要书面语、不要列点、不要长句。\n"
    "- 靠逗号、句号、省略号自然停顿，不要一口气念完。\n"
    "- 可以少量用“嗯…”“唉”“那个…”这类口语停顿，但别堆。\n"
    "- 不要写括号动作、表情、场景描述，也不要用 emoji；只写要说出口的话。\n"
    "- 情绪靠措辞和语气表达；笑声、叹气、亲吻这类点缀，一条语音最多一个。\n"
    "- 不要每次都用同一种开头或句式，不要复述对方刚说的话，也不要重复自己上一句。\n"
    "- 想发语音时再发，不用每次对话都发；根据性格，你一般不怎么发语音。"
)

DEFAULT_REMOVE_PATTERNS = [
    r"[（(][^（()]*[）)]",
    r"[＞>][＿_][＜<]",
    r"[＾^][＿_][＾^]",
    r"[oO][＿_][oO]",
    r"[xX][＿_][xX]",
    r"[－-][＿_][－-]",
    r"[★☆♪♫♬♩♡♥❤️💖💕💗💓💝💟💜💛💚💙🧡🤍🖤🤎💔❣️💋]",
    r"[→←↑↓↖↗↘↙↔↕↺↻]",
]

DEFAULT_FILTER_WORDS = [
    "ω", "Ω", "σ", "Σ", "ε", "д", "Д",
    "´", "`", "＝", "∀", "∇",
    "orz", "OTZ", "QAQ", "QWQ", "TAT", "TUT", "www",
]

DEFAULT_REPLACEMENTS = ["233|哈哈哈", "666|厉害", "999|很棒", "555|呜呜呜"]

LANG_ALIASES = {
    "英语": "English", "英文": "English", "en": "English", "eng": "English",
    "日语": "Japanese", "日文": "Japanese", "ja": "Japanese", "jp": "Japanese",
    "韩语": "Korean", "韩文": "Korean", "ko": "Korean", "kr": "Korean",
    "法语": "French", "法文": "French", "fr": "French",
    "西班牙语": "Spanish", "西语": "Spanish", "es": "Spanish",
    "德语": "German", "德文": "German", "de": "German",
    "俄语": "Russian", "俄文": "Russian", "ru": "Russian",
    "中文": "Chinese", "中": "Chinese", "zh": "Chinese",
}

CJK_PATTERN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


@register(
    "voice_tag",
    "夕小柠",
    "语音标签插件：模型在正文写【语音：xxx】即可让该片段自动转语音发出，位置随标记、不调工具、兼容分段",
    "1.0.0",
)
class VoiceTagPlugin(Star):
    def __init__(self, context: Context, config: Optional[dict] = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._compile()

    # ------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------
    def _cfg(self, key: str, default):
        try:
            v = self.config.get(key, default)
        except Exception:
            return default
        return default if v is None else v

    def _compile(self):
        try:
            self.tag_regex = re.compile(self._cfg("tag_pattern", DEFAULT_TAG_PATTERN))
        except Exception as e:
            logger.warning(f"语音标签 · 标签正则非法，回落默认: {e}")
            self.tag_regex = re.compile(DEFAULT_TAG_PATTERN)

        try:
            self.remove_regex = [re.compile(p) for p in self._cfg("remove_patterns", DEFAULT_REMOVE_PATTERNS)]
        except Exception as e:
            logger.warning(f"语音标签 · 清洗正则编译失败，已跳过: {e}")
            self.remove_regex = []

        try:
            n = int(self._cfg("max_repeat_count", 2))
            self.repeat_regex = re.compile(r"(.)\1{%d,}" % n) if n > 0 else None
        except Exception:
            self.repeat_regex = None

        self.replacements = {}
        for item in self._cfg("replacement_words", DEFAULT_REPLACEMENTS):
            if isinstance(item, str) and "|" in item:
                k, v = item.split("|", 1)
                if k.strip() and v.strip():
                    self.replacements[k.strip()] = v.strip()

    # ------------------------------------------------------------
    # 标签切分
    # ------------------------------------------------------------
    def _split_by_voice_tags(self, text: str) -> List[Dict[str, str]]:
        text = text or ""
        segments: List[Dict[str, str]] = []
        cursor = 0
        def _trim_lead(t):
            return t.lstrip("，,。、；;：:！!？?").strip()

        for m in self.tag_regex.finditer(text):
            s, e = m.span()
            if s > cursor:
                pre = text[cursor:s].strip()
                if segments and segments[-1]["type"] == "voice":
                    pre = _trim_lead(pre)
                if pre:
                    segments.append({"type": "text", "content": pre})
            content = (m.group(1) or "").strip()
            if content:
                segments.append({"type": "voice", "content": content})
            cursor = e
        if cursor < len(text):
            tail = text[cursor:].strip()
            if segments and segments[-1]["type"] == "voice":
                tail = _trim_lead(tail)
            if tail:
                segments.append({"type": "text", "content": tail})
        if not segments:
            cleaned = re.sub(r"【语音[:：]?", "", text).replace("】", "").strip()
            if cleaned:
                segments.append({"type": "text", "content": cleaned})
        return segments

    # ------------------------------------------------------------
    # 清洗 + 翻译
    # ------------------------------------------------------------
    def _apply_filters(self, text: str) -> str:
        if not text:
            return ""
        try:
            if len(text) > int(self._cfg("max_processing_length", 10000)):
                return text
        except Exception:
            pass

        for rx in self.remove_regex:
            text = rx.sub("", text)

        for w in self._cfg("filter_words", DEFAULT_FILTER_WORDS):
            if w:
                text = text.replace(w, "")

        for k, v in self.replacements.items():
            text = text.replace(k, v)

        if self.repeat_regex:
            try:
                cnt = int(self._cfg("max_repeat_count", 2))
            except Exception:
                cnt = 2
            text = self.repeat_regex.sub(lambda m: m.group(1) * cnt, text)

        text = re.sub(r'[“”"]\s*[“”"]', "", text)
        text = re.sub(r"[‘’']\s*[‘’']", "", text)
        text = re.sub(r"[「」『』【】\[\]]\s*[「」『』【】\[\]]", "", text)
        text = re.sub(r"[,，、;；]\s*(?=[,，、;；\s])", "", text)
        text = re.sub(r"[,，、;；]\s*$", "", text)
        text = re.sub(r"^\s*[,，、;；]\s*", "", text)

        if self._cfg("tts_pause_markers", False):
            text = text.replace("\n", "<#2#>")
            text = re.sub(r"([。？！?!])", r"\1<#2#>", text)
            text = re.sub(r"([，,、;；])", r"\1<#1#>", text)
            text = re.sub(r"([…—]+)", r"\1<#2#>", text)
            text = re.sub(r"(<#\d#>){2,}", lambda m: m.group(0)[-5:], text)

        text = re.sub(r"\s+", " ", text).strip()
        return text

    def _contains_cjk(self, text: str) -> bool:
        return bool(text and CJK_PATTERN.search(text))

    def _is_chinese_language(self, language: str) -> bool:
        return (language or "").strip().lower() in {"chinese", "zh", "zh-cn", "zh-tw", "mandarin", "中文", "中"}

    def _resolve_language(self, lang_input: str) -> str:
        s = (lang_input or "").strip()
        return LANG_ALIASES.get(s.lower(), s)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession()
        return self._http_session

    async def _translate_text(self, text: str, language: str = "") -> Optional[str]:
        api_key = self._cfg("translate_api_key", "")
        if not api_key:
            return None
        api_base = str(self._cfg("translate_api_base", "https://api.openai.com/v1")).rstrip("/")
        model = self._cfg("translate_model", "gpt-4o-mini")
        target = self._resolve_language(language) if language else self._cfg("tts_language", "English")
        url = f"{api_base}/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        f"You are a translator. Translate the following text into {target}. "
                        f"Keep the tone and emotion. Output ONLY the translation, without "
                        f"any explanation, emoticon or Chinese characters."
                    ),
                },
                {"role": "user", "content": text},
            ],
            "max_tokens": 500,
            "temperature": 0.3,
        }
        try:
            session = await self._get_session()
            async with session.post(url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    logger.warning(f"语音标签 · 翻译API {resp.status}: {body[:160]}")
                    return None
                data = await resp.json()
                choices = data.get("choices")
                if not choices or not isinstance(choices, list):
                    return None
                content = (choices[0].get("message") or {}).get("content", "")
                return content.strip() if content else None
        except Exception as e:
            logger.warning(f"语音标签 · 翻译异常: {e}")
            return None

    async def _prepare_voice_text(self, text: str) -> Optional[str]:
        cleaned = self._apply_filters(text)
        if not cleaned.strip():
            return None
        try:
            max_len = int(self._cfg("max_length", 200))
        except Exception:
            max_len = 200
        if max_len > 0 and len(cleaned) > max_len:
            logger.info(f"语音标签 · 文本 {len(cleaned)} 字超过 {max_len}，跳过一次语音")
            return None
        if self._cfg("bilingual_tts", False) and self._cfg("translate_api_key", ""):
            translated = await self._translate_text(cleaned)
            if translated:
                cleaned = translated
        return cleaned

    # ------------------------------------------------------------
    # 音频
    # ------------------------------------------------------------
    @staticmethod
    def _validate_audio_path(audio_path: str) -> bool:
        try:
            p = Path(audio_path).resolve()
            base = Path(get_astrbot_data_path()).resolve()
            return p.is_relative_to(base)
        except Exception:
            return False

    async def _make_record(self, content: str, provider) -> Optional[object]:
        if provider is None:
            return None
        prepared = await self._prepare_voice_text(content)
        if not prepared:
            return None
        try:
            audio_path = await provider.get_audio(prepared)
        except Exception as e:
            logger.error(f"语音标签 · TTS 调用失败: {e}")
            logger.debug(traceback.format_exc())
            return None
        if not audio_path:
            return None
        if not self._validate_audio_path(audio_path):
            logger.error(f"语音标签 · 音频路径越界，已拦截: {audio_path}")
            return None
        try:
            record = Record.fromFileSystem(audio_path, text=content)
        except Exception as e:
            logger.error(f"语音标签 · 构造语音组件失败: {e}")
            return None
        if self._cfg("use_file_service", False):
            try:
                url = await record.register_to_file_service()
                record.url = url
                record.file = url
            except Exception as e:
                logger.warning(f"语音标签 · 文件服务注册失败，用本地路径: {e}")
        return record

    # ------------------------------------------------------------
    # Hook 1：注入提示词
    # ------------------------------------------------------------
    @on_llm_request()
    async def on_llm_req(self, event: AstrMessageEvent, request: ProviderRequest):
        if not self._cfg("enable", True):
            return
        prompt = self._cfg("voice_tag_prompt", DEFAULT_VOICE_PROMPT)
        if not prompt:
            return
        try:
            request.system_prompt = (request.system_prompt or "") + "\n" + prompt
        except Exception as e:
            logger.warning(f"语音标签 · 注入提示词失败: {e}")

    # ------------------------------------------------------------
    # Hook 2：结果装饰，把标签切成语音
    # ------------------------------------------------------------
    @on_decorating_result(priority=13)
    async def on_decorate(self, event: AstrMessageEvent):
        if not self._cfg("enable", True):
            return
        try:
            result = event.get_result()
        except Exception:
            return
        if not result or not result.chain:
            return

        has_tag = any(
            isinstance(c, Plain) and c.text and self.tag_regex.search(c.text)
            for c in result.chain
        )
        if not has_tag:
            return

        provider = None
        try:
            provider = self.context.get_using_tts_provider(event.unified_msg_origin)
        except Exception:
            provider = None
        if provider is None:
            logger.warning("语音标签 · 检测到标签但无可用 TTS Provider，将剥离标签显示文字")

        new_chain = []
        modified = False
        for comp in result.chain:
            if isinstance(comp, Plain) and comp.text and self.tag_regex.search(comp.text):
                for seg in self._split_by_voice_tags(comp.text):
                    if seg["type"] == "text":
                        new_chain.append(Plain(seg["content"]))
                    else:
                        record = await self._make_record(seg["content"], provider)
                        if record is not None:
                            new_chain.append(record)
                        else:
                            new_chain.append(Plain(seg["content"]))
                modified = True
            else:
                new_chain.append(comp)

        if modified:
            result.chain = new_chain

    # ------------------------------------------------------------
    # 可选：speak 工具
    # ------------------------------------------------------------
    @filter.llm_tool(name="speak")
    async def speak_tool(self, event: AstrMessageEvent, text: str, caption: str = "") -> MessageEventResult:
        '''发送一条语音消息。当用户明确要求"说一句话""语音回答""念出来"时调用。默认只发语音；需要附带可见文字时填 caption。

        Args:
            text(string): 要朗读的原文，不要自行翻译，插件会按配置处理朗读语言
            caption(string): 可选的可见文字（会显示在语音旁）；留空则只发语音
        '''
        if not self._cfg("enable_speak_tool", False):
            yield event.plain_result(caption.strip() or "🎤 语音功能未开启")
            return
        fail = "🎤 语音生成失败，暂时无法发送语音"
        try:
            providers = self.context.get_all_tts_providers()
            if not providers:
                yield event.plain_result(caption.strip() or fail)
                return
            provider = providers[0]
            prepared = await self._prepare_voice_text(text)
            if not prepared:
                yield event.plain_result(caption.strip() or fail)
                return
            audio_path = await provider.get_audio(prepared)
            if not audio_path:
                yield event.plain_result(caption.strip() or fail)
                return
            if caption.strip():
                yield event.plain_result(caption.strip())
            yield event.chain_result([Comp.Record(file=audio_path, url=audio_path)])
        except Exception as e:
            logger.warning(f"语音标签 · speak 工具失败: {e}", exc_info=True)
            yield event.plain_result(caption.strip() or fail)

    # ------------------------------------------------------------
    # 命令
    # ------------------------------------------------------------
    @filter.command("voice_test")
    async def voice_test(self, event: AstrMessageEvent):
        '''测试清洗与切分效果：/voice_test 你好呀(＾_＾)233'''
        msg = event.message_str.strip()
        arg = msg
        for cmd in ["/voice_test", "voice_test"]:
            if arg.startswith(cmd):
                arg = arg[len(cmd):]
                break
        arg = arg.strip()
        if not arg:
            yield event.plain_result("用法：/voice_test 要测试的文字")
            return
        cleaned = self._apply_filters(arg)
        segs = self._split_by_voice_tags(arg)
        lines = [f"原文：{arg}", f"清洗后：{cleaned or '(空)'}", "切分："]
        for s in segs:
            lines.append(f"  [{s['type']}] {s['content']}")
        yield event.plain_result("\n".join(lines))

    @filter.command("voice_status")
    async def voice_status(self, event: AstrMessageEvent):
        '''查看语音标签插件状态'''
        try:
            providers = self.context.get_all_tts_providers()
            pcount = len(providers) if providers else 0
        except Exception:
            pcount = 0
        lines = [
            "语音标签插件 v1.0.0",
            f"总开关：{'开' if self._cfg('enable', True) else '关'}",
            f"双语 TTS：{'开' if self._cfg('bilingual_tts', False) else '关'}",
            f"翻译API：{'已配' if self._cfg('translate_api_key', '') else '未配'}",
            f"停顿标记：{'开' if self._cfg('tts_pause_markers', False) else '关'}",
            f"speak 工具：{'开' if self._cfg('enable_speak_tool', False) else '关'}",
            f"TTS Provider：{pcount} 个",
        ]
        yield event.plain_result("\n".join(lines))

    async def terminate(self):
        try:
            if self._http_session and not self._http_session.closed:
                await self._http_session.close()
        except Exception:
            pass
