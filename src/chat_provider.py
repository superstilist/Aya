"""
Aya Chat Provider Abstraction
Supports LM Studio (primary), Ollama, and OpenAI as fallbacks.
All providers use the OpenAI-compatible API format.
"""

import json
import time
import asyncio
import logging
from pathlib import Path
from typing import Optional, Dict, Any, AsyncGenerator, List
from dataclasses import dataclass, field

import httpx

from config import Config, LLMConfig, get_config

logger = logging.getLogger("aya.chat")


@dataclass
class Message:
    role: str  # "system", "user", "assistant", "tool"
    content: str
    tool_call_id: Optional[str] = None
    name: Optional[str] = None


@dataclass
class ToolCall:
    id: str
    index: int
    type: str = "function"
    function: Dict[str, str] = field(default_factory=dict)


@dataclass
class ChatResponse:
    id: str = ""
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    finish_reason: str = ""
    usage: Dict[str, int] = field(default_factory=dict)
    reasoning_content: Optional[str] = None
    provider: str = ""


@dataclass
class EmbeddingResponse:
    embedding: List[float] = field(default_factory=list)
    provider: str = ""


class ChatProvider:
    """OpenAI-compatible chat provider with multi-backend support."""

    def __init__(self, config: Optional[Config] = None):
        self.config = config or get_config()
        self._client: httpx.AsyncClient = httpx.AsyncClient(timeout=120.0)
        self._active_provider: str = self.config.llm.provider
        self._available_providers: List[str] = []

    async def initialize(self):
        """Check provider availability."""
        await self._discover_providers()

    async def _discover_providers(self):
        """Check which providers are available."""
        providers = [self.config.llm]
        for name, fb in self.config.fallback_providers.items():
            if fb.enabled and fb.endpoint:
                providers.append(LLMConfig(
                    provider=name,
                    endpoint=fb.endpoint,
                    model=fb.model,
                    api_key=fb.api_key,
                ))

        for provider in providers:
            try:
                resp = await self._client.get(f"{provider.endpoint}/models")
                if resp.status_code == 200:
                    self._available_providers.append(provider.provider)
                    logger.info(f"Provider available: {provider.provider} ({provider.endpoint})")
            except Exception:
                logger.debug(f"Provider unavailable: {provider.provider}")

        if self._active_provider not in self._available_providers:
            if self._available_providers:
                self._active_provider = self._available_providers[0]
                logger.warning(f"Primary provider unavailable, using: {self._active_provider}")
            else:
                logger.error("No providers available!")

    def _get_provider_config(self, provider_name: Optional[str] = None) -> LLMConfig:
        name = provider_name or self._active_provider
        if name == self.config.llm.provider:
            return self.config.llm
        fb = self.config.fallback_providers.get(name)
        if fb:
            return LLMConfig(
                provider=name,
                endpoint=fb.endpoint,
                model=fb.model,
                api_key=fb.api_key,
                temperature=self.config.llm.temperature,
                max_tokens=self.config.llm.max_tokens,
                top_p=self.config.llm.top_p,
            )
        return self.config.llm

    async def chat(
        self,
        messages: List[Message],
        tools: Optional[List[Dict]] = None,
        provider: Optional[str] = None,
    ) -> ChatResponse:
        """Non-streaming chat completion with automatic fallback."""
        providers_to_try = [provider or self._active_provider]
        for p in self._available_providers:
            if p not in providers_to_try:
                providers_to_try.append(p)

        last_error = None
        for provider_name in providers_to_try:
            try:
                return await self._chat_single(messages, tools, provider_name)
            except Exception as e:
                last_error = e
                logger.warning(f"Chat failed on {provider_name}: {e}")
                continue

        raise RuntimeError(f"All providers failed. Last error: {last_error}")

    async def _chat_single(
        self,
        messages: List[Message],
        tools: Optional[List[Dict]],
        provider_name: str,
    ) -> ChatResponse:
        config = self._get_provider_config(provider_name)

        body = {
            "model": config.model,
            "messages": [self._message_to_dict(m) for m in messages],
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
            "top_p": config.top_p,
            "frequency_penalty": config.frequency_penalty,
            "presence_penalty": config.presence_penalty,
        }

        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        }

        resp = await self._client.post(
            f"{config.endpoint}/chat/completions",
            json=body,
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()

        choice = data["choices"][0]
        message = choice["message"]

        tool_calls = []
        for tc in message.get("tool_calls", []):
            tool_calls.append(ToolCall(
                id=tc["id"],
                index=tc.get("index", 0),
                type=tc.get("type", "function"),
                function=tc["function"],
            ))

        return ChatResponse(
            id=data.get("id", ""),
            content=message.get("content", "") or "",
            tool_calls=tool_calls,
            finish_reason=choice.get("finish_reason", ""),
            usage=data.get("usage", {}),
            reasoning_content=message.get("reasoning_content"),
            provider=provider_name,
        )

    async def chat_streaming(
        self,
        messages: List[Message],
        tools: Optional[List[Dict]] = None,
        provider: Optional[str] = None,
    ) -> AsyncGenerator[Dict, None]:
        """Streaming chat completion with automatic fallback."""
        providers_to_try = [provider or self._active_provider]
        for p in self._available_providers:
            if p not in providers_to_try:
                providers_to_try.append(p)

        last_error = None
        for provider_name in providers_to_try:
            try:
                async for chunk in self._chat_streaming_single(messages, tools, provider_name):
                    yield chunk
                return
            except Exception as e:
                last_error = e
                logger.warning(f"Streaming chat failed on {provider_name}: {e}")
                continue

        raise RuntimeError(f"All providers failed. Last error: {last_error}")

    async def _chat_streaming_single(
        self,
        messages: List[Message],
        tools: Optional[List[Dict]],
        provider_name: str,
    ) -> AsyncGenerator[Dict, None]:
        config = self._get_provider_config(provider_name)

        body = {
            "model": config.model,
            "messages": [self._message_to_dict(m) for m in messages],
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
            "top_p": config.top_p,
            "frequency_penalty": config.frequency_penalty,
            "presence_penalty": config.presence_penalty,
            "stream": True,
        }

        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        }

        async with self._client.stream(
            "POST",
            f"{config.endpoint}/chat/completions",
            json=body,
            headers=headers,
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        yield {"type": "done"}
                        return
                    try:
                        data = json.loads(data_str)
                        yield {"type": "chunk", "data": data, "provider": provider_name}
                    except json.JSONDecodeError:
                        continue

    async def embedding(self, text: str, provider: Optional[str] = None) -> EmbeddingResponse:
        """Generate embedding vector for text."""
        providers_to_try = [provider or self.config.llm_embedding.provider]
        for p in self._available_providers:
            if p not in providers_to_try:
                providers_to_try.append(p)

        last_error = None
        for provider_name in providers_to_try:
            try:
                return await self._embedding_single(text, provider_name)
            except Exception as e:
                last_error = e
                logger.warning(f"Embedding failed on {provider_name}: {e}")
                continue

        raise RuntimeError(f"All embedding providers failed. Last error: {last_error}")

    async def _embedding_single(self, text: str, provider_name: str) -> EmbeddingResponse:
        config = self.config.llm_embedding
        if provider_name != self.config.llm_embedding.provider:
            fb = self.config.fallback_providers.get(provider_name)
            if fb and fb.enabled:
                config = LLMConfig(
                    provider=provider_name,
                    endpoint=fb.endpoint,
                    model=fb.model,
                    api_key=fb.api_key,
                )

        body = {
            "model": config.model,
            "input": text,
        }

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        }

        resp = await self._client.post(
            f"{config.endpoint}/embeddings",
            json=body,
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()

        return EmbeddingResponse(
            embedding=data["data"][0]["embedding"],
            provider=provider_name,
        )


    async def describe_image(self, image_path: str, prompt: str = "Describe this image briefly.") -> str:
        """Vision: caption an image using a multimodal chat completion."""
        config = self.config.vision
        import base64
        from pathlib import Path
        data = Path(image_path).read_bytes()
        b64 = base64.b64encode(data).decode("utf-8")
        body = {
            "model": config.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    ],
                }
            ],
            "max_tokens": 300,
        }
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {config.api_key}"}
        resp = await self._client.post(f"{config.endpoint}/chat/completions", json=body, headers=headers)
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"].get("content", "")
    def _message_to_dict(self, msg: Message) -> Dict[str, Any]:
        d = {"role": msg.role, "content": msg.content}
        if msg.tool_call_id:
            d["tool_call_id"] = msg.tool_call_id
        if msg.name:
            d["name"] = msg.name
        return d

    async def close(self):
        """Close HTTP client."""
        await self._client.aclose()
