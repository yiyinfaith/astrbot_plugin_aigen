"""Text generation through AstrBot chat models or a dedicated model API."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

import aiohttp
from astrbot.api import logger

from .billing import track
from .chat_history import clamp
from .file_api_manager import FileApiManager, file_request_timeout
from .generation_capabilities import parameter_defaults, validate_options
from .model_capabilities import allows, has_range, merge_model_ranges
from .video_api_manager import VideoHttpError
from .video_router import VideoError

PROVIDER_MODE = "astrbot_provider"
API_MODES = {"openai_chat", "openai_response", "gemini_official", "custom_endpoint"}
RETRY_STATUSES = {429, 500, 502, 503, 504}


@dataclass
class TextResult:
    """One completed text answer."""

    text: str
    model: str
    completed: bool = True


class TextApiManager(FileApiManager):
    """Send one system prompt and one user message, then return the answer."""

    label = "生文字"

    def __init__(self, config: dict, data_dir: Path, context=None):
        super().__init__(config, data_dir)
        self.context = context

    def prepare(self, umo: str | None = None) -> dict:
        """Resolve the model and validate settings before anything is billed.

        Args:
            umo: Session whose current AstrBot chat model is used by default.

        Returns:
            The effective configuration, including the final model ID.

        Raises:
            VideoError: If the section is not usable as configured.
        """
        effective = dict(self.config)
        mode = str(effective.get("interface_mode") or PROVIDER_MODE)
        effective["interface_mode"] = mode
        if mode == PROVIDER_MODE:
            provider_id = str(effective.get("provider_id") or "").strip()
            provider = (
                self.context.get_provider_by_id(provider_id)
                if provider_id
                else self.context.get_using_provider(umo=umo)
            )
            if not callable(getattr(provider, "text_chat", None)):
                raise VideoError(
                    f"「生文字设置」中选择的 AstrBot 对话模型 {provider_id} 不存在或未启用。"
                    if provider_id
                    else "AstrBot 当前没有可用的对话模型，请先配置模型提供商，或在「生文字设置」中改用其他接口模式。"
                )
            effective["_provider"] = provider
            effective["model"] = str(provider.get_model() or "").strip()
            return merge_model_ranges(effective, effective["model"])
        if mode not in API_MODES:
            raise VideoError(f"不支持的生文字接口模式：{mode}")
        model = str(effective.get("model") or "").strip()
        if not model:
            raise VideoError("请先在「生文字设置」中配置默认生文字模型。")
        effective["model"] = model
        effective = merge_model_ranges(effective, model)
        effective.update(
            validate_options("text", effective, parameter_defaults(effective))
        )
        self.file_endpoint(effective)
        if not self._normalize_keys(effective.get("api_keys")):
            raise VideoError("请先在「生文字设置」中配置 API Keys。")
        return effective

    @staticmethod
    def check_length(effective: dict, length: int) -> None:
        """Apply the model's configured input text range."""
        if has_range(effective, "input_text") and not allows(
            effective, "input_text", length
        ):
            raise VideoError(
                f"模型 {effective['model']} 的输入文本范围不包含当前输入 {length} 字，请减少查询轮数或联系管理员调整。"
            )

    async def generate(self, effective: dict, system: str, prompt: str) -> TextResult:
        """Return the model's text, retrying only failures that produced none."""
        if effective["interface_mode"] == PROVIDER_MODE:
            text = await self._ask_provider(effective, system, prompt)
        else:
            text = await self._ask_api(effective, system, prompt)
        # Some gateways put the reasoning of thinking models into the answer.
        text = re.sub(r"^\s*<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        if not text:
            track(state="failed")
            raise VideoError("模型未返回文字内容，请稍后重试或检查模型配置。")
        track(state="completed")
        return TextResult(text, effective["model"])

    async def _ask_provider(self, effective: dict, system: str, prompt: str) -> str:
        provider = effective["_provider"]
        request = {"prompt": prompt, "system_prompt": system}

        async def ask():
            if effective.get("use_stream"):
                final = None
                try:
                    async for response in provider.text_chat_stream(**request):
                        if not response.is_chunk:
                            final = response
                except NotImplementedError:
                    final = None
                else:
                    return final
            return await provider.text_chat(**request)

        track(state="submitted")
        try:
            response = await asyncio.wait_for(ask(), file_request_timeout(effective))
        except asyncio.TimeoutError as exc:
            raise VideoError("等待模型回复超时。") from exc
        if response is None:
            return ""
        text = str(response.completion_text or "")
        if response.role == "err":
            raise VideoError(text or "对话模型返回错误。")
        usage = getattr(response, "usage", None)
        if usage is not None and usage.total:
            track(
                payload={
                    "id": response.id or "",
                    "usage": {
                        "input_tokens": usage.input,
                        "output_tokens": usage.output,
                        "input_tokens_details": {"cached_tokens": usage.input_cached},
                    },
                }
            )
        return text

    async def _ask_api(self, effective: dict, system: str, prompt: str) -> str:
        url = self.file_endpoint(effective)
        body = self._build_body(effective, system, prompt)
        retries = clamp(effective.get("retry_times", 2), 2, 0, 5)
        for attempt in range(retries + 1):
            key = await self.get_key()
            try:
                data = await self._post_model_json(url, effective, key, body)
            except asyncio.TimeoutError as exc:
                raise VideoError("等待模型回复超时。") from exc
            except (VideoHttpError, aiohttp.ClientConnectionError) as exc:
                status = getattr(exc, "status", None)
                if attempt >= retries or (
                    status is not None and status not in RETRY_STATUSES
                ):
                    raise
                logger.warning(
                    "Text request failed (%d/%d), retrying: %s",
                    attempt + 1,
                    retries + 1,
                    exc,
                )
                await asyncio.sleep(min(1.0 * (attempt + 1), 3.0))
                continue
            track(payload=data)
            return self._answer(effective["interface_mode"], data)
        return ""

    @staticmethod
    def _build_body(effective: dict, system: str, prompt: str) -> dict:
        mode = effective["interface_mode"]
        stream = bool(effective.get("use_stream", False))
        options = {
            key: effective[key]
            for key in ("temperature", "top_p", "max_tokens")
            if effective.get(key) is not None
        }
        if mode == "gemini_official":
            names = {"top_p": "topP", "max_tokens": "maxOutputTokens"}
            config = {names.get(key, key): value for key, value in options.items()}
            return {
                **(
                    {"systemInstruction": {"parts": [{"text": system}]}}
                    if system
                    else {}
                ),
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                **({"generationConfig": config} if config else {}),
            }
        if mode == "openai_response":
            if "max_tokens" in options:
                options["max_output_tokens"] = options.pop("max_tokens")
            return {
                "model": effective["model"],
                **({"instructions": system} if system else {}),
                "input": [
                    {
                        "role": "user",
                        "content": [{"type": "input_text", "text": prompt}],
                    }
                ],
                "stream": stream,
                **options,
            }
        messages = [{"role": "system", "content": system}] if system else []
        return {
            "model": effective["model"],
            "messages": [*messages, {"role": "user", "content": prompt}],
            "stream": stream,
            **({"stream_options": {"include_usage": True}} if stream else {}),
            **options,
        }

    @staticmethod
    def _answer(mode: str, data: dict) -> str:
        """Join the visible answer parts of one parsed response."""

        def texts(parts):
            if isinstance(parts, str):
                return parts
            return "".join(
                part["text"]
                for part in parts or []
                if isinstance(part, dict)
                and isinstance(part.get("text"), str)
                and not part.get("thought")
            )

        if mode == "gemini_official":
            return "".join(
                texts((item.get("content") or {}).get("parts"))
                for item in (data.get("candidates") or [])[:1]
            )
        if mode == "openai_response":
            answer = "".join(
                texts(item.get("content"))
                for item in data.get("output") or []
                if isinstance(item, dict) and item.get("type") == "message"
            )
            return answer or str(data.get("output_text") or "")
        return "".join(
            texts((choice.get("message") or {}).get("content"))
            for choice in (data.get("choices") or [])[:1]
        )
