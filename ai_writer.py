#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# =============================================================================
#  tg_wash — AI 话术生成器
#  License: MIT (see LICENSE)
#
#  通过 OpenAI 兼容的 /chat/completions 接口生成一句话术；
#  未配置 api_key / 请求失败 / 超时时返回 None，由引擎自动降级到本地话术池。
#  相关配置：config.json -> ai.*
# =============================================================================
"""
AI 话术生成器：OpenAI 兼容 /chat/completions 接口
仅使用固定类型说明，历史文本只在本地校验，不进入外部请求。
"""

import re
import httpx

TYPE_HINTS = {
    "greet": "像刚进群的新人随口打个招呼或冒泡，1句话",
    "agree": "顺着上面群友的话表示认同或补充，1句话",
    "question": "针对当前话题提一个自然的小问题，1句话",
    "share": "分享一点自己的经验或看法，1句话",
    "light": "轻松接梗或短评，口语化，1句话",
    "followup": "承接前面的话题继续追问或补充，1句话",
    "hype": "针对上一条群友发言做出自然回应，赞同/追问/补充，1句话",
}


class AIWriter:
    """AI 话术生成器（OpenAI 兼容 /chat/completions）。

    设计要点：
    - 不发送人设、聊天记录、风格画像、示例或发言人信息；
    - 输出清理：去引号/编号/列表/前缀/换行；
    - 输出校验：长度、去重、敏感词、身份暴露正则、客服腔正则；
    - 失败重试一次；仍失败返回 None，由引擎降级到本地话术池；
    - 不把原始异常抛给上层，只打印一行日志。
    """

    # 身份暴露/客服腔兜底正则（配置无法关闭）
    _HARD_PATTERNS = (
        r"作为(一个)?(AI|人工智能|语言模型|助手|机器人|程序)",
        r"我是(一个)?(AI|人工智能|语言模型|助手|机器人|程序)",
        r"(AI|人工智能|模型|机器人|助手)(生成|回复|回答|写的)",
        r"自动回复",
        r"很高兴为您服务|请问还有什么可以帮您|希望这对您有帮助|如有需要请随时",
        r"^(好的|当然|没问题)[，,。]",
    )

    def __init__(self, cfg):
        """读取服务配置；请求前另行检查密钥。"""
        self.cfg = cfg or {}
        self.enabled = bool(self.cfg.get("enabled"))
        self.base_url = self.cfg.get("base_url", "https://api.openai.com/v1").rstrip("/")
        self.api_key = self.cfg.get("api_key", "")
        self.model = self.cfg.get("model", "gpt-4o-mini")
        self.temperature = float(self.cfg.get("temperature", 0.9))
        self.max_tokens = int(self.cfg.get("max_tokens", 60))
        self.timeout = float(self.cfg.get("timeout_sec", 20))
        self.banned_words = list(self.cfg.get("banned_words") or [])
        self.extra_banned = list(self.cfg.get("extra_banned_words") or [])
        # 默认兜底词：即使配置里没写，也拦截明显的身份暴露
        for w in ("AI", "人工智能", "语言模型", "机器人", "自动回复", "助手", "ChatGPT", "GPT"):
            if w not in self.banned_words:
                self.banned_words.append(w)
        self._client = httpx.AsyncClient(timeout=self.timeout)

    async def close(self):
        """关闭底层 httpx 异步客户端。"""
        await self._client.aclose()

    # ------------------------------------------------------------------ prompt
    @staticmethod
    def _build_prompt(msg_type):
        # 禁止直接插入可由外部数据控制的名称或自由文本。
        hint = TYPE_HINTS.get(msg_type, "简短的问候")
        return "请起草一句简短的中文示例，不包含个人信息。", hint

    # ------------------------------------------------------------------ output
    @staticmethod
    def _clean(text):
        """清理模型输出：去引号/编号/列表/前缀/换行，压缩空白。"""
        text = (text or "").strip()
        text = re.sub(r"^[\"'“”‘’]+|[\"'“”‘’]+$", "", text)
        text = re.sub(r"^\d+[\.、\)]\s*", "", text)
        text = re.sub(r"^[-*•]\s*", "", text)
        text = re.sub(r"^[（(]?[^）)]{0,6}[）)]?[:：]\s*", "", text)
        text = text.replace("\n", " ").strip()
        text = re.sub(r"\s{2,}", " ", text)
        return text

    def _valid(self, text, used_set):
        """校验生成文本：非空、长度合理、不含敏感词/身份暴露词、未在已用集合中。"""
        if not text or len(text) > 120:
            return False
        if text in used_set:
            return False
        for w in self.banned_words:
            if w and w in text:
                return False
        for w in self.extra_banned:
            if w and w in text:
                return False
        for pat in self._HARD_PATTERNS:
            if re.search(pat, text, re.IGNORECASE):
                return False
        return True

    # ------------------------------------------------------------------ request
    def _payload(self, system, user):
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }

    def _headers(self):
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    async def _request(self, payload):
        """发一次请求并返回清理后的文本；异常返回 None。"""
        try:
            resp = await self._client.post(
                f"{self.base_url}/chat/completions",
                headers=self._headers(),
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
            msg = data["choices"][0]["message"]
            return self._clean(msg.get("content") or "")
        except Exception:
            print("[AI] 请求未完成")
            return None

    async def generate(self, msg_type, context=None, used_lines=None, last_speaker=None):
        """调用 /chat/completions 生成一条话术；未启用/超时/失败/校验不过返回 None（由调用方降级到话术池）。"""
        if not self.enabled or not self.api_key or self.api_key == "YOUR_API_KEY":
            return None
        # 保留旧接口兼容性，忽略传入的原始上下文和发言人。
        system, user = self._build_prompt(msg_type)
        payload = self._payload(system, user)
        used_set = set(used_lines or [])
        for _ in range(2):
            text = await self._request(payload)
            if not text:
                continue
            if not self._valid(text, used_set):
                continue
            return text
        return None
