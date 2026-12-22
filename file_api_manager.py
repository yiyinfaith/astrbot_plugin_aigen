"""Dual-mode file generation API manager (model built-in sandbox + local tools)."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import mimetypes
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import aiohttp
from astrbot.api import logger

from .billing import modality_tokens, track
from .config_manager import MEDIA_ATTEMPTS
from .file_inputs import CollectedFile, guess_mime_type, sanitize_upload_name
from .file_local_tools import FileLocalToolbox
from .file_router import (
    FILE_MODES,
    FileOptions,
    select_file_route,
)
from .utils import (
    UnsafeUrlError,
    artifact_session,
    concise_error_detail,
    read_api_response,
    redact_url_for_log,
    stream_lines,
)
from .video_api_manager import VideoApiManager, VideoHttpError
from .video_router import VideoError

_MARKDOWN_LINK_RE = re.compile(
    r"!?\[([^\]]*)\]\(([^)\s]+)\)",
    re.IGNORECASE,
)
_DATA_URL_RE = re.compile(
    r"data:([a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+)(?:;[^;,\s]+)*;base64,([A-Za-z0-9+/=]+)",
    re.IGNORECASE,
)
_DOWNLOADABLE_EXTS = {
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".pptx",
    ".ppt",
    ".pdf",
    ".csv",
    ".txt",
    ".md",
    ".json",
    ".xml",
    ".yaml",
    ".yml",
    ".html",
    ".zip",
    ".tar",
    ".gz",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".svg",
}


@dataclass
class FileResult:
    """Completed file generation / processing output with optional text summary."""

    paths: tuple[Path, ...] = ()
    preview_paths: tuple[Path, ...] = ()
    text: str = ""
    model: str = ""
    tool_mode: str = "builtin"
    task_id: str = ""
    fallback_urls: tuple[str, ...] = ()
    # (file name, link it was downloaded from): the link is given back if the file fails to send.
    source_urls: tuple[tuple[str, str], ...] = ()
    direct_local: bool = False
    completed: bool = True

    @property
    def path(self) -> Path | None:
        return self.paths[0] if self.paths else None


def _without_links(text: str, urls: set[str]) -> str:
    """Drop links to files already sent as attachments: a line that is only the link goes,
    a link inside a sentence keeps its label."""
    if not urls:
        return text

    def label(match: re.Match) -> str:
        return match.group(1) if match.group(2).strip() in urls else match.group(0)

    lines = []
    for line in text.splitlines():
        bare = _MARKDOWN_LINK_RE.fullmatch(line.strip())
        if bare and bare.group(2).strip() in urls:
            continue
        lines.append(_MARKDOWN_LINK_RE.sub(label, line))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _safe_nonneg_int(val: Any) -> int | None:
    if type(val) in (int, float) and math.isfinite(val) and 0 <= val <= 1e12:
        return int(val)
    return None


@dataclass
class _UsageAccumulator:
    """Sum upstream token usage across single or multi-turn tool-calling loops."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    cache_creation_tokens: int = 0
    input_image_tokens: int = 0
    input_audio_tokens: int = 0
    output_image_tokens: int = 0
    output_audio_tokens: int = 0
    cached_image_tokens: int = 0
    has_input: bool = False
    has_output: bool = False
    has_total: bool = False
    has_usage: bool = False
    task_id: str = ""

    def add_response(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        if not self.task_id:
            resp_obj = data.get("response") if isinstance(data.get("response"), dict) else {}
            tid = str(data.get("id") or resp_obj.get("id") or data.get("responseId") or "").strip()
            if tid:
                self.task_id = tid
        usage = (
            data.get("usage")
            or data.get("usageMetadata")
            or (data.get("response") or {}).get("usage")
            if isinstance(data.get("response"), dict)
            else data.get("usage") or data.get("usageMetadata")
        )
        if not isinstance(usage, dict):
            return
        inp = next(
            (
                v
                for k in ("input_tokens", "prompt_tokens", "promptTokenCount")
                if (v := _safe_nonneg_int(usage.get(k))) is not None
            ),
            None,
        )
        out = next(
            (
                v
                for k in ("output_tokens", "completion_tokens", "candidatesTokenCount")
                if (v := _safe_nonneg_int(usage.get(k))) is not None
            ),
            None,
        )
        cand = _safe_nonneg_int(usage.get("candidatesTokenCount"))
        thoughts = _safe_nonneg_int(usage.get("thoughtsTokenCount"))
        if cand is not None and thoughts is not None:
            out = cand + thoughts
        elif out is None and thoughts is not None:
            out = thoughts
        tot = next(
            (
                v
                for k in ("total_tokens", "totalTokenCount")
                if (v := _safe_nonneg_int(usage.get(k))) is not None
            ),
            None,
        )
        if inp is None and out is None and tot is None:
            return
        self.has_usage = True
        if inp is not None:
            self.has_input = True
            self.input_tokens += inp
        if out is not None:
            self.has_output = True
            self.output_tokens += out
        if tot is not None:
            self.has_total = True
            self.total_tokens += tot
        elif inp is not None or out is not None:
            self.has_total = True
            self.total_tokens += (inp or 0) + (out or 0)

        in_details = (
            usage.get("input_tokens_details")
            or usage.get("prompt_tokens_details")
            or {}
        )
        if isinstance(in_details, dict):
            if (v := _safe_nonneg_int(in_details.get("cached_tokens"))) is not None:
                self.cached_tokens += v
            if (v := _safe_nonneg_int(in_details.get("image_tokens"))) is not None:
                self.input_image_tokens += v
            if (v := _safe_nonneg_int(in_details.get("audio_tokens"))) is not None:
                self.input_audio_tokens += v
            cached_det = in_details.get("cached_tokens_details")
            if isinstance(cached_det, dict):
                if (v := _safe_nonneg_int(cached_det.get("image_tokens"))) is not None:
                    self.cached_image_tokens += v
        # Gemini reports cache hits and modalities outside the OpenAI-style details.
        if (v := _safe_nonneg_int(usage.get("cachedContentTokenCount"))) is not None:
            self.cached_tokens += v
        for attribute, field_name, modality in (
            ("input_image_tokens", "promptTokensDetails", "IMAGE"),
            ("input_audio_tokens", "promptTokensDetails", "AUDIO"),
            ("output_image_tokens", "candidatesTokensDetails", "IMAGE"),
            ("output_audio_tokens", "candidatesTokensDetails", "AUDIO"),
            ("cached_image_tokens", "cacheTokensDetails", "IMAGE"),
        ):
            if (v := modality_tokens(usage.get(field_name), modality)) is not None:
                setattr(self, attribute, getattr(self, attribute) + int(v))
        if (v := _safe_nonneg_int(usage.get("cache_creation_input_tokens"))) is not None:
            self.cache_creation_tokens += v

        out_details = (
            usage.get("output_tokens_details")
            or usage.get("completion_tokens_details")
            or {}
        )
        if isinstance(out_details, dict):
            if (v := _safe_nonneg_int(out_details.get("image_tokens"))) is not None:
                self.output_image_tokens += v
            if (v := _safe_nonneg_int(out_details.get("audio_tokens"))) is not None:
                self.output_audio_tokens += v

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.task_id:
            payload["id"] = self.task_id
        if not self.has_usage:
            return payload
        usage: dict[str, Any] = {}
        if self.has_input:
            usage["input_tokens"] = self.input_tokens
        if self.has_output:
            usage["output_tokens"] = self.output_tokens
        if self.has_total:
            usage["total_tokens"] = self.total_tokens
        elif self.has_input and self.has_output:
            usage["total_tokens"] = self.input_tokens + self.output_tokens

        in_det: dict[str, Any] = {}
        if self.cached_tokens:
            in_det["cached_tokens"] = self.cached_tokens
        if self.input_image_tokens:
            in_det["image_tokens"] = self.input_image_tokens
        if self.input_audio_tokens:
            in_det["audio_tokens"] = self.input_audio_tokens
        if self.cached_image_tokens:
            in_det["cached_tokens_details"] = {"image_tokens": self.cached_image_tokens}
        if in_det:
            usage["input_tokens_details"] = in_det

        out_det: dict[str, Any] = {}
        if self.output_image_tokens:
            out_det["image_tokens"] = self.output_image_tokens
        if self.output_audio_tokens:
            out_det["audio_tokens"] = self.output_audio_tokens
        if out_det:
            usage["output_tokens_details"] = out_det

        if self.cache_creation_tokens:
            usage["cache_creation_input_tokens"] = self.cache_creation_tokens
        payload["usage"] = usage
        return payload


def _ext_from_mime(mime: str) -> str:
    mime = str(mime or "").split(";", 1)[0].strip().lower()
    reverse = {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "application/msword": ".doc",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
        "application/vnd.ms-excel": ".xls",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
        "application/vnd.ms-powerpoint": ".ppt",
        "application/pdf": ".pdf",
        "text/csv": ".csv",
        "text/plain": ".txt",
        "text/markdown": ".md",
        "application/json": ".json",
        "application/zip": ".zip",
        "text/html": ".html",
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }
    if mime in reverse:
        return reverse[mime]
    guessed = mimetypes.guess_extension(mime) or ""
    return guessed if guessed else ".bin"


def _detect_image_mime(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _upstream_error(error: Any, secret: str = "") -> str:
    """Describe the ``error`` field of a response, or "" for an empty placeholder.

    The secret is removed first, because the description is shortened.
    """
    if secret and error:
        error = json.loads(
            json.dumps(error, ensure_ascii=False).replace(
                json.dumps(secret, ensure_ascii=False)[1:-1], "[redacted]"
            )
        )
    if isinstance(error, dict):
        if str(error.get("code")).lower() in {"0", "200", "ok", "success"} or not any(
            error.values()
        ):
            return ""
    elif not error or not str(error).strip():
        return ""
    return concise_error_detail(error) or "接口未提供具体原因。"


class FileApiManager(VideoApiManager):
    """Run file generation/processing via model built-in tools or local Office/PDF tools."""

    label = "生文件"
    # A sandbox turn writes and runs code (python-docx, LibreOffice...) before it answers:
    # minutes, not the global single-request timeout.
    request_timeout = 600

    def __init__(self, config: dict, data_dir: Path):
        super().__init__(
            {k: v for k, v in (config or {}).items() if v is not None},
            data_dir,
        )
        self.data_dir = Path(data_dir) / "files"

    def file_endpoint(self, effective: dict) -> str:
        """Build the upstream endpoint URL according to interface_mode."""
        mode = str(effective.get("interface_mode", "openai_chat") or "openai_chat")
        model = str(effective.get("model", "") or "").strip()
        base = str(effective.get("base_url", "") or "").strip()
        if not base and mode == "gemini_official":
            base = "https://generativelanguage.googleapis.com"
        parsed = urlsplit(base)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username
            or parsed.password
        ):
            raise VideoError(f"请配置完整的{self.label} HTTP(S) 接口地址。")
        if mode == "custom_endpoint":
            return base
        root = parsed.path.rstrip("/")
        root = re.sub(
            r"/(?:v1/chat/completions|v1/responses|v1beta/models/[^/]+:(?:stream)?generateContent)$",
            "",
            root,
        )
        root = re.sub(r"/(?:v1|v1beta)$", "", root)
        if mode == "openai_chat":
            path = "/v1/chat/completions"
        elif mode == "openai_response":
            path = "/v1/responses"
        elif mode == "gemini_official":
            if effective.get("use_stream"):
                # Server-sent events keep a long sandbox turn's connection alive.
                path = f"/v1beta/models/{quote(model, safe='')}:streamGenerateContent"
                return urlunsplit((parsed.scheme, parsed.netloc, root + path, "alt=sse", ""))
            path = f"/v1beta/models/{quote(model, safe='')}:generateContent"
        else:
            raise VideoError(f"不支持的{self.label}接口模式：{mode}")
        return urlunsplit((parsed.scheme, parsed.netloc, root + path, "", ""))

    def prepare(
        self,
        options: FileOptions,
        files: list[CollectedFile],
        images: list[bytes],
    ) -> tuple[str, dict]:
        """Validate route, parameters, endpoint and keys before billed submission."""
        tool_mode, effective = select_file_route(
            self.config, options, files, images, validate_materials=True
        )
        if not effective.get("_direct_local_conversion"):
            mode = effective.get("interface_mode", "openai_chat")
            if mode not in FILE_MODES:
                raise VideoError(f"不支持的生文件接口模式：{mode}")
            self.file_endpoint(effective)
            if not self._normalize_keys(effective.get("api_keys")):
                raise VideoError("请先在「全局设置」或「生文件设置」中填写 API Keys。")
        return tool_mode, effective

    async def generate(
        self,
        options: FileOptions,
        files: list[CollectedFile],
        images: list[bytes],
    ) -> FileResult:
        """Execute file generation/processing in builtin or local tool mode."""
        tool_mode, effective = self.prepare(options, files, images)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        task_id = uuid.uuid4().hex[:12]
        task_dir = self.data_dir / f"task_{task_id}"
        task_dir.mkdir(parents=True, exist_ok=True)
        try:
            direct = effective.get("_direct_local_conversion")
            if direct:
                toolbox = FileLocalToolbox(task_dir, effective, files, images)
                try:
                    direction, target = direct
                    outputs, summary = await toolbox.run_direct_conversion(direction, target)
                    previews = await toolbox.generate_previews(outputs)
                    return FileResult(
                        paths=tuple(outputs),
                        preview_paths=tuple(previews),
                        text=summary,
                        model="local-direct",
                        tool_mode="local",
                        task_id=task_id,
                        direct_local=True,
                        completed=True,
                    )
                finally:
                    toolbox.close()

            key = await self.get_key()
            if not key:
                raise VideoError("请先在「全局设置」或「生文件设置」中填写 API Keys。")

            if tool_mode == "builtin":
                return await self._run_builtin_mode(
                    task_id=task_id,
                    task_dir=task_dir,
                    effective=effective,
                    key=key,
                    options=options,
                    files=files,
                    images=images,
                )

            return await self._run_local_tool_mode(
                task_id=task_id,
                task_dir=task_dir,
                effective=effective,
                key=key,
                options=options,
                files=files,
                images=images,
            )
        except BaseException:
            shutil.rmtree(task_dir, ignore_errors=True)
            raise

    async def _post_model_json(
        self,
        url: str,
        effective: dict,
        key: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        """POST to the configured model API (supports JSON and SSE responses)."""
        mode = effective.get("interface_mode", "openai_chat")
        headers = {"Content-Type": "application/json"}
        if mode == "gemini_official":
            headers["x-goog-api-key"] = key
        else:
            headers["Authorization"] = f"Bearer {key}"

        proxy = self._get_request_proxy(
            url,
            effective.get("proxy_url") if effective.get("use_proxy") else None,
        )
        session = await self._get_session()
        track(state="submitted")
        async with session.post(
            url,
            json=body,
            headers=headers,
            proxy=proxy,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=self.request_timeout),
        ) as response:
            track(status=response.status)
            if 300 <= response.status < 400:
                raise VideoHttpError(
                    f"{self.label}接口返回意外重定向（HTTP {response.status}），请检查接口地址配置。",
                    response.status,
                )
            raw_text = await read_api_response(response)
            if response.status >= 400:
                detail = concise_error_detail(raw_text.replace(key, "[redacted]"))
                raise VideoHttpError(
                    f"{self.label}接口错误（HTTP {response.status}）：{detail}",
                    response.status,
                )
            content_type = str(response.headers.get("Content-Type") or "").lower()
            stripped = raw_text.lstrip()
            if "text/event-stream" in content_type or stripped.startswith(("data:", "event:")):
                return self._parse_sse_response(mode, raw_text, key)
            try:
                data = json.loads(raw_text)
            except ValueError as exc:
                raise VideoError(
                    f"{self.label}接口返回了非 JSON 响应："
                    + concise_error_detail(raw_text[:200])
                ) from exc
            if not isinstance(data, dict):
                raise VideoError(f"{self.label}接口返回格式异常（非 JSON 对象）。")
            if reason := _upstream_error(data.get("error"), key):
                # Some gateways report failures with HTTP 200.
                raise VideoError(f"{self.label}接口返回错误：{reason}")
            return data

    @staticmethod
    def _parse_sse_response(mode: str, raw_text: str, secret: str = "") -> dict[str, Any]:
        """Reassemble OpenAI Chat / Responses / Gemini SSE stream into one JSON payload."""
        chunks: list[dict[str, Any]] = []
        for line in stream_lines(raw_text):
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except ValueError:
                continue
            if isinstance(obj, dict):
                chunks.append(obj)
        if not chunks:
            raise VideoError("流式响应未返回有效内容。")
        for obj in chunks:
            # A failure after the first delta must not pass as a short answer.
            err = obj.get("error")
            failed = obj.get("type") in {"error", "response.failed"}
            if failed:
                err = err or (obj.get("response") or {}).get("error") or obj
            reason = _upstream_error(err, secret)
            if reason or failed:
                reason = reason or "接口未提供具体原因。"
                raise VideoError(f"流式接口返回错误：{reason}")

        if mode == "openai_response":
            delta_texts: list[str] = []
            finished: dict[int, dict[str, Any]] = {}
            response: dict[str, Any] = {}
            for obj in chunks:
                etype = str(obj.get("type") or "")
                if etype == "response.output_text.delta" and isinstance(obj.get("delta"), str):
                    delta_texts.append(obj["delta"])
                elif etype == "response.output_item.done" and isinstance(obj.get("item"), dict):
                    index = obj.get("output_index")
                    finished[index if type(index) is int else len(finished)] = obj["item"]
                elif etype in {"response.completed", "response.incomplete"} and isinstance(
                    obj.get("response"), dict
                ):
                    response = dict(obj["response"])
            # Some gateways send the final event without the items streamed before it.
            if not response.get("output") and finished:
                response["output"] = [finished[index] for index in sorted(finished)]
            if delta_texts:
                response["output_text"] = response.get("output_text") or "".join(delta_texts)
            return response or chunks[-1]

        if mode == "gemini_official":
            parts: list[dict[str, Any]] = []
            usage = None
            resp_id = ""
            for obj in chunks:
                resp_id = resp_id or str(obj.get("responseId") or obj.get("id") or "")
                if isinstance(obj.get("usageMetadata"), dict):
                    usage = obj["usageMetadata"]
                for cand in obj.get("candidates") or []:
                    for part in (cand.get("content") or {}).get("parts") or []:
                        if not isinstance(part, dict):
                            continue
                        if (
                            isinstance(part.get("text"), str)
                            and not part.get("thought")
                            and parts
                            and isinstance(parts[-1].get("text"), str)
                            and not parts[-1].get("thought")
                            and len(parts[-1]) == 1
                            and len(part) == 1
                        ):
                            parts[-1]["text"] += part["text"]
                        else:
                            parts.append(dict(part))
            return {
                **({"responseId": resp_id} if resp_id else {}),
                "candidates": [{"content": {"role": "model", "parts": parts}}],
                **({"usageMetadata": usage} if usage else {}),
            }

        # OpenAI Chat Completions SSE aggregation
        text_parts: list[str] = []
        images: list[Any] = []
        files: list[Any] = []
        tool_calls_by_idx: dict[int, dict[str, Any]] = {}
        usage = None
        resp_id = ""
        reasoning: list[str] = []
        for obj in chunks:
            resp_id = resp_id or str(obj.get("id") or "")
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            for choice in obj.get("choices") or []:
                delta = choice.get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                if isinstance(delta.get("content"), str):
                    text_parts.append(delta["content"])
                if isinstance(delta.get("reasoning_content"), str):
                    reasoning.append(delta["reasoning_content"])
                if isinstance(delta.get("images"), list):
                    images.extend(delta["images"])
                if isinstance(delta.get("files"), list):
                    files.extend(delta["files"])
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    try:
                        idx = int(tc["index"])
                    except (KeyError, TypeError, ValueError):
                        # No index: a new id starts a call, anything else continues the last one.
                        last = max(tool_calls_by_idx) if tool_calls_by_idx else -1
                        idx = last + 1 if tc.get("id") or last < 0 else last
                    entry = tool_calls_by_idx.setdefault(
                        idx,
                        {
                            "id": "",
                            "type": tc.get("type", "function"),
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    if isinstance(tc.get("extra_content"), dict):
                        # Gemini's thought signature must return with the call.
                        entry["extra_content"] = tc["extra_content"]
                    fn = tc.get("function") or {}
                    name = str(fn.get("name") or "")
                    # Some relays repeat the whole name in every delta.
                    if name and name != entry["function"]["name"]:
                        entry["function"]["name"] += name
                    if fn.get("arguments"):
                        entry["function"]["arguments"] += str(fn["arguments"])
        message: dict[str, Any] = {
            "role": "assistant",
            "content": "".join(text_parts),
        }
        if any(reasoning):
            message["reasoning_content"] = "".join(reasoning)
        if images:
            message["images"] = images
        if files:
            message["files"] = files
        if tool_calls_by_idx:
            message["tool_calls"] = [
                tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx)
            ]
        return {
            "id": resp_id,
            "choices": [{"index": 0, "message": message}],
            **({"usage": usage} if usage else {}),
        }

    # ------------------------------------------------------------------
    # Mode A: Built-in Model Tools / Sandbox (e.g. AVA gemini-4-hydrogen)
    # ------------------------------------------------------------------

    def _build_builtin_prompt(
        self, options: FileOptions, files: list[CollectedFile], images: list[bytes], effective: dict
    ) -> str:
        target = effective.get("target_format", "auto")
        parts: list[str] = []
        if target and target != "auto":
            parts.append(f"【目标格式】请输出或处理为 {target.upper()} 文件。")
        word_theme = str(effective.get("word_theme", "") or "").strip()
        if word_theme and word_theme != "default":
            parts.append(f"【排版风格】{word_theme}。")
        if files:
            parts.append(
                "【已附带文件】" + "、".join(f"{f.name} ({f.mime})" for f in files)
            )
        if options.prompt.strip():
            parts.append(options.prompt.strip())
        elif files:
            parts.append("请根据附带文件完成解析或处理，并输出整理后的结果文件与简明中文说明。")
        return "\n\n".join(parts)

    def _build_builtin_request_body(
        self,
        effective: dict,
        prompt_text: str,
        files: list[CollectedFile],
        images: list[bytes],
    ) -> dict[str, Any]:
        mode = effective.get("interface_mode", "openai_chat")
        model = effective["model"]
        use_stream = bool(effective.get("use_stream", False))

        system_hint = (
            "你是一个具备文件读取、代码执行与文档生成能力的 AI 助手。"
            "请直接使用你的内置工具/沙盒处理用户附带的文件并按要求生成高质量的 Word/Excel/PPT/PDF 或文本文件。"
            "生成的文件请保存在当前工作目录（不要放在 /tmp 等临时目录），"
            "并直接返回文件附件或可下载链接，附简洁中文说明。"
        )

        if mode == "gemini_official":
            parts: list[dict[str, Any]] = [{"text": prompt_text}]
            for img in images:
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": _detect_image_mime(img),
                            "data": base64.b64encode(img).decode("ascii"),
                        }
                    }
                )
            for f in files:
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": f.mime,
                            "data": base64.b64encode(f.data).decode("ascii"),
                            "displayName": f.name,
                        }
                    }
                )
            body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_hint}]},
                "contents": [{"role": "user", "parts": parts}],
            }
            gen_cfg: dict[str, Any] = {}
            for src, dst in (
                ("temperature", "temperature"),
                ("top_p", "topP"),
                ("max_tokens", "maxOutputTokens"),
            ):
                if src in effective and effective[src] is not None:
                    gen_cfg[dst] = effective[src]
            if gen_cfg:
                body["generationConfig"] = gen_cfg
            # Official Google Gemini endpoint benefits from native codeExecution tool.
            base = str(effective.get("base_url") or "").lower()
            if not base or "generativelanguage.googleapis.com" in base:
                body["tools"] = [{"codeExecution": {}}]
            return body

        if mode == "openai_response":
            content: list[dict[str, Any]] = [{"type": "input_text", "text": prompt_text}]
            for img in images:
                mime = _detect_image_mime(img)
                content.append(
                    {
                        "type": "input_image",
                        "image_url": f"data:{mime};base64,{base64.b64encode(img).decode('ascii')}",
                    }
                )
            for f in files:
                content.append(
                    {
                        "type": "input_file",
                        "filename": f.name,
                        "file_data": f.to_data_url(),
                    }
                )
            body = {
                "model": model,
                "instructions": system_hint,
                "input": [{"role": "user", "content": content}],
                "stream": use_stream,
            }
            for src, dst in (
                ("temperature", "temperature"),
                ("top_p", "top_p"),
                ("max_tokens", "max_output_tokens"),
            ):
                if src in effective and effective[src] is not None:
                    body[dst] = effective[src]
            return body

        # openai_chat & custom_endpoint (OpenAI Chat Completions compatible, incl. AVA!)
        content_blocks: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
        for img in images:
            mime = _detect_image_mime(img)
            content_blocks.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime};base64,{base64.b64encode(img).decode('ascii')}"
                    },
                }
            )
        for f in files:
            content_blocks.append(
                {
                    "type": "file",
                    "file": {
                        "filename": f.name,
                        "file_data": f.to_data_url(),
                    },
                }
            )
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_hint},
                {"role": "user", "content": content_blocks},
            ],
            "stream": use_stream,
        }
        if use_stream:
            body["stream_options"] = {"include_usage": True}
        for key in ("temperature", "top_p", "max_tokens"):
            if key in effective and effective[key] is not None:
                body[key] = effective[key]
        return body

    async def _run_builtin_mode(
        self,
        *,
        task_id: str,
        task_dir: Path,
        effective: dict,
        key: str,
        options: FileOptions,
        files: list[CollectedFile],
        images: list[bytes],
    ) -> FileResult:
        url = self.file_endpoint(effective)
        prompt_text = self._build_builtin_prompt(options, files, images, effective)
        body = self._build_builtin_request_body(effective, prompt_text, files, images)
        data = await self._post_model_json(url, effective, key, body)

        acc = _UsageAccumulator()
        acc.add_response(data)
        outputs_dir = task_dir / "outputs"
        outputs_dir.mkdir(parents=True, exist_ok=True)

        text, saved_paths, fallback_urls, source_urls = await self._extract_builtin_outputs(
            data=data,
            outputs_dir=outputs_dir,
            effective=effective,
        )
        if not saved_paths and not fallback_urls and not text.strip():
            track(state="failed")
            raise VideoError("模型未返回任何文件或文本结果，请检查模型配置或重试。")

        # Optional preview for returned PDF/Office files
        previews: list[Path] = []
        if saved_paths and effective.get("enable_preview"):
            toolbox = FileLocalToolbox(task_dir, effective, [], [])
            try:
                previews = await toolbox.generate_previews(saved_paths)
            finally:
                toolbox.close()

        track(state="completed", payload=acc.to_payload() or data)
        return FileResult(
            paths=tuple(saved_paths),
            preview_paths=tuple(previews),
            text=text.strip(),
            model=effective["model"],
            tool_mode="builtin",
            task_id=str(data.get("id") or task_id),
            fallback_urls=tuple(fallback_urls),
            source_urls=tuple(source_urls.items()),
            completed=True,
        )

    async def _extract_builtin_outputs(
        self,
        *,
        data: dict[str, Any],
        outputs_dir: Path,
        effective: dict,
    ) -> tuple[str, list[Path], list[str]]:
        """Extract assistant text and all inline/linked file artifacts from response."""
        mode = effective.get("interface_mode", "openai_chat")
        text_chunks: list[str] = []
        inline_items: list[tuple[str, str, bytes]] = []  # (name, mime, raw_bytes)
        # (hint_name, url, link was written by the model)
        remote_items: list[tuple[str, str, bool]] = []

        def collect_file_dict(obj: dict[str, Any]) -> None:
            if not isinstance(obj, dict):
                return
            name = str(
                obj.get("filename")
                or obj.get("name")
                or obj.get("displayName")
                or obj.get("title")
                or ""
            ).strip()
            mime = str(obj.get("mimeType") or obj.get("mime_type") or "").strip()
            for b64_key in ("file_data", "data", "b64_json", "bytesBase64Encoded", "result"):
                val = obj.get(b64_key)
                if isinstance(val, str) and len(val) > 16:
                    decoded = self._decode_inline_data(val, mime)
                    if decoded is not None:
                        raw, detected_mime = decoded
                        inline_items.append((name, detected_mime, raw))
                        return
            for url_key in ("url", "file_url", "download_url", "fileUri"):
                val = obj.get(url_key)
                if isinstance(val, str) and val.startswith(("http://", "https://")):
                    remote_items.append((name, val, False))
                    return
                if isinstance(val, str) and val.startswith("data:"):
                    decoded = self._decode_inline_data(val, mime)
                    if decoded is not None:
                        raw, detected_mime = decoded
                        inline_items.append((name, detected_mime, raw))
                        return

        if mode == "gemini_official":
            for cand in data.get("candidates") or []:
                for part in (cand.get("content") or {}).get("parts") or []:
                    if not isinstance(part, dict):
                        continue
                    if isinstance(part.get("text"), str) and not part.get("thought"):
                        text_chunks.append(part["text"])
                    inline = part.get("inlineData") or part.get("inline_data")
                    if isinstance(inline, dict):
                        collect_file_dict(inline)
                    fdata = part.get("fileData") or part.get("file_data")
                    if isinstance(fdata, dict):
                        collect_file_dict(fdata)
        elif mode == "openai_response":
            for item in data.get("output") or []:
                if not isinstance(item, dict):
                    continue
                itype = item.get("type", "")
                if itype in {"file", "output_file", "image_generation_call"}:
                    collect_file_dict(item)
                elif itype == "message":
                    for part in item.get("content") or []:
                        if not isinstance(part, dict):
                            continue
                        if isinstance(part.get("text"), str):
                            text_chunks.append(part["text"])
                        if part.get("type") in {"file", "output_file", "output_image"}:
                            collect_file_dict(part)
                        for ann in part.get("annotations") or []:
                            # url_citation points at a web page the model quoted.
                            if isinstance(ann, dict) and ann.get("type") != "url_citation":
                                collect_file_dict(ann)
            # The convenience field repeats the message text when both are present.
            if not any(text_chunks) and isinstance(data.get("output_text"), str):
                text_chunks.append(data["output_text"])
        else:
            # OpenAI Chat Completions (and custom_endpoint)
            for choice in data.get("choices") or []:
                msg = choice.get("message") or {}
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content")
                if isinstance(content, str):
                    text_chunks.append(content)
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, str):
                            text_chunks.append(part)
                        elif isinstance(part, dict):
                            if isinstance(part.get("text"), str):
                                text_chunks.append(part["text"])
                            if part.get("type") in {"file", "output_file", "file_url"}:
                                collect_file_dict(part.get("file") or part)
                            elif part.get("type") == "image_url":
                                iu = part.get("image_url")
                                collect_file_dict(
                                    iu if isinstance(iu, dict) else {"url": iu}
                                )
                for list_key in ("files", "attachments", "images"):
                    items = msg.get(list_key)
                    if isinstance(items, list):
                        for entry in items:
                            if isinstance(entry, str):
                                collect_file_dict({"url": entry})
                            elif isinstance(entry, dict):
                                if isinstance(entry.get("image_url"), dict):
                                    collect_file_dict(entry["image_url"])
                                elif isinstance(entry.get("file"), dict):
                                    collect_file_dict(entry["file"])
                                else:
                                    collect_file_dict(entry)

        full_text = "".join(c for c in text_chunks if c).strip()

        # Scan markdown links and bare data URLs inside text
        seen_data_urls: set[str] = set()
        for match in _MARKDOWN_LINK_RE.finditer(full_text):
            label, href = match.group(1).strip(), match.group(2).strip()
            if href.startswith("data:"):
                seen_data_urls.add(href)
                decoded = self._decode_inline_data(href, "")
                if decoded is not None:
                    raw, mime = decoded
                    inline_items.append((label, mime, raw))
            elif href.startswith(("http://", "https://")) and self._looks_like_artifact_url(
                href, label
            ):
                remote_items.append((label, href, True))

        for match in _DATA_URL_RE.finditer(full_text):
            raw_data_url = match.group(0)
            if raw_data_url in seen_data_urls:
                continue
            seen_data_urls.add(raw_data_url)
            decoded = self._decode_inline_data(raw_data_url, match.group(1))
            if decoded is not None:
                raw, mime = decoded
                inline_items.append(("", mime, raw))

        # Clean giant raw data URLs from user-facing text summary
        cleaned_text = _DATA_URL_RE.sub("[已附带生成文件]", full_text).strip()

        saved_paths: list[Path] = []
        fallback_urls: list[str] = []
        used_names: set[str] = set()
        seen_urls: set[str] = set()
        downloaded_urls: set[str] = set()
        source_urls: dict[str, str] = {}
        oversized: list[str] = []
        max_bytes = max(1, int(effective.get("max_file_size_mb", 20) or 20)) * 1024 * 1024

        def unique_path(hint_name: str, mime: str, idx: int) -> Path:
            ext = _ext_from_mime(mime)
            base = sanitize_upload_name(hint_name, fallback=f"generated_{idx}{ext}")
            # "v1.0 报告" or "下载 report.docx 文件" carry a dot but no usable suffix.
            if not re.fullmatch(r"\.(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{1,8}", Path(base).suffix):
                base += ext
            candidate = base
            counter = 2
            while candidate in used_names:
                stem, dot, suf = base.rpartition(".")
                candidate = f"{stem}_{counter}.{suf}" if dot else f"{base}_{counter}"
                counter += 1
            used_names.add(candidate)
            return outputs_dir / candidate

        for idx, (hint_name, mime, raw) in enumerate(inline_items, 1):
            if not raw:
                continue
            if len(raw) > max_bytes:
                oversized.append(hint_name or f"第 {idx} 个文件")
                continue
            final_mime = guess_mime_type(hint_name, raw, fallback=mime)
            path = unique_path(hint_name, final_mime, idx)
            await asyncio.to_thread(path.write_bytes, raw)
            saved_paths.append(path)

        for idx, (hint_name, remote_url, from_text) in enumerate(
            remote_items, len(inline_items) + 1
        ):
            if remote_url in seen_urls:
                continue
            seen_urls.add(remote_url)
            try:
                downloaded = await self._download_artifact(
                    remote_url, effective, max_bytes=max_bytes, strict=from_text
                )
            except UnsafeUrlError:
                continue
            if downloaded is None:
                fallback_urls.append(remote_url)
                continue
            raw, header_mime = downloaded
            url_name = unquote(Path(urlsplit(remote_url).path).name)
            chosen_name = (
                hint_name
                if Path(hint_name).suffix.lower() in _DOWNLOADABLE_EXTS
                else (url_name or hint_name)
            )
            final_mime = guess_mime_type(chosen_name, raw, fallback=header_mime)
            path = unique_path(chosen_name, final_mime, idx)
            await asyncio.to_thread(path.write_bytes, raw)
            saved_paths.append(path)
            downloaded_urls.add(remote_url)
            source_urls[path.name] = remote_url

        if oversized:
            cleaned_text = (
                cleaned_text
                + f"\n\n以下文件超过 {max_bytes // (1024 * 1024)}MB 上限，未能保存："
                + "、".join(oversized)
            ).strip()
        return (
            _without_links(cleaned_text, downloaded_urls),
            saved_paths,
            fallback_urls,
            source_urls,
        )

    @staticmethod
    def _decode_inline_data(value: str, fallback_mime: str = "") -> tuple[bytes, str] | None:
        text = value.strip()
        mime = fallback_mime
        if text.startswith("data:"):
            header, sep, b64 = text.partition(",")
            if not sep:
                return None
            mime = header[5:].split(";", 1)[0].strip().lower() or fallback_mime
            text = b64
        try:
            raw = base64.b64decode(re.sub(r"\s+", "", text), validate=True)
        except ValueError:
            return None
        return (raw, mime) if raw else None

    @staticmethod
    def _looks_like_artifact_url(url: str, label: str = "") -> bool:
        path = urlsplit(url).path.lower()
        if any(path.endswith(ext) for ext in _DOWNLOADABLE_EXTS):
            return True
        if any(token in path for token in ("/assets/", "/files/", "/download/", "/artifacts/")):
            return True
        if "." in label and any(label.lower().endswith(ext) for ext in _DOWNLOADABLE_EXTS):
            return True
        return False

    async def _download_artifact(
        self, url: str, effective: dict, *, max_bytes: int, strict: bool = True
    ) -> tuple[bytes, str] | None:
        timeout_sec = max(15, int(effective.get("timeout", 120) or 120))
        base_url = str(effective.get("base_url") or "")
        use_proxy = effective.get("proxy_url") if effective.get("use_proxy") else None
        session = await self._get_session()

        for attempt in range(MEDIA_ATTEMPTS):
            try:
                current = url
                for _hop in range(6):
                    hop_proxy = self._get_request_proxy(current, use_proxy)
                    async with artifact_session(
                        session, current, base_url, strict=strict, proxied=bool(hop_proxy)
                    ) as checked, checked.get(
                        current,
                        proxy=hop_proxy,
                        allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=timeout_sec),
                    ) as resp:
                        if resp.status in {301, 302, 303, 307, 308}:
                            loc = resp.headers.get("Location")
                            if not loc:
                                raise aiohttp.ClientError("重定向缺少 Location")
                            current = urljoin(current, loc)
                            continue
                        if resp.status >= 400:
                            raise aiohttp.ClientError(f"HTTP {resp.status}")
                        buf = bytearray()
                        async for chunk in resp.content.iter_chunked(65536):
                            buf.extend(chunk)
                            if len(buf) > max_bytes:
                                raise VideoError("返回文件超过大小上限。")
                        mime = str(resp.headers.get("Content-Type") or "").split(";", 1)[0]
                        return bytes(buf), mime
                raise aiohttp.ClientError("重定向次数过多")
            except UnsafeUrlError as exc:
                logger.warning(
                    "Artifact download blocked for %s: %s",
                    redact_url_for_log(url)[:120],
                    exc,
                )
                raise
            except VideoError as exc:
                logger.warning(
                    "Artifact download rejected for %s: %s",
                    redact_url_for_log(url)[:120],
                    exc,
                )
                return None
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Artifact download failed (attempt %d/%d) for %s: %s",
                    attempt + 1,
                    MEDIA_ATTEMPTS,
                    redact_url_for_log(url)[:120],
                    exc,
                )
                if attempt + 1 < MEDIA_ATTEMPTS:
                    await asyncio.sleep(min(1.0 * (attempt + 1), 3.0))
        return None

    # ------------------------------------------------------------------
    # Mode B: Local Office/PDF Tool Calling Loop
    # ------------------------------------------------------------------

    async def _run_local_tool_mode(
        self,
        *,
        task_id: str,
        task_dir: Path,
        effective: dict,
        key: str,
        options: FileOptions,
        files: list[CollectedFile],
        images: list[bytes],
    ) -> FileResult:
        toolbox = FileLocalToolbox(task_dir, effective, files, images)
        url = self.file_endpoint(effective)
        mode = effective.get("interface_mode", "openai_chat")
        max_turns = max(1, min(30, int(effective.get("max_tool_turns", 12) or 12)))
        acc = _UsageAccumulator()
        final_text: str | None = ""

        try:
            system_prompt = toolbox.build_system_prompt(
                target_format=effective.get("target_format", "auto"),
                word_theme=str(effective.get("word_theme", "") or ""),
            )
            user_prompt = options.prompt.strip() or (
                "请先读取已上传的文件并按目标格式完成整理、生成或转换。"
            )
            schemas = toolbox.tool_schemas()

            if mode == "gemini_official":
                final_text = await self._loop_gemini_tools(
                    url, effective, key, system_prompt, user_prompt, images, schemas, toolbox, max_turns, acc
                )
            elif mode == "openai_response":
                final_text = await self._loop_openai_responses_tools(
                    url, effective, key, system_prompt, user_prompt, images, schemas, toolbox, max_turns, acc
                )
            else:
                final_text = await self._loop_openai_chat_tools(
                    url, effective, key, system_prompt, user_prompt, images, schemas, toolbox, max_turns, acc
                )

            outputs = [p for p in toolbox.exported_paths if p.is_file()]
            if final_text is None:
                if not outputs:
                    track(state="failed")
                    raise VideoError(
                        f"已达到工具调用轮数上限（{max_turns} 轮），仍未生成文件。"
                        "请简化需求或拆成多次处理；管理员可在「生文件设置」中调大上限。"
                    )
                final_text = (
                    f"已达到工具调用轮数上限（{max_turns} 轮），处理提前结束，文件内容可能不完整，请检查。"
                )
            previews = await toolbox.generate_previews(outputs) if outputs else []
            if not outputs and not final_text.strip():
                track(state="failed")
                raise VideoError("本地工具处理完成，但模型未生成任何文件或说明文本。")

            track(state="completed", payload=acc.to_payload())
            return FileResult(
                paths=tuple(outputs),
                preview_paths=tuple(previews),
                text=final_text.strip(),
                model=effective["model"],
                tool_mode="local",
                task_id=task_id,
                completed=True,
            )
        finally:
            toolbox.close()

    async def _loop_openai_chat_tools(
        self,
        url: str,
        effective: dict,
        key: str,
        system_prompt: str,
        user_prompt: str,
        images: list[bytes],
        schemas: list[dict[str, Any]],
        toolbox: FileLocalToolbox,
        max_turns: int,
        acc: _UsageAccumulator,
    ) -> str | None:
        """Return the closing text, or None if the model was still calling tools."""
        if images:
            user_content: Any = [{"type": "text", "text": user_prompt}]
            for img in images:
                mime = _detect_image_mime(img)
                user_content.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime};base64,{base64.b64encode(img).decode('ascii')}"
                        },
                    }
                )
        else:
            user_content = user_prompt
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        oai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for t in schemas
        ]
        last_text = ""
        for turn in range(max_turns):
            toolbox.turns_left = max_turns - turn - 1
            body: dict[str, Any] = {
                "model": effective["model"],
                "messages": messages,
                "tools": oai_tools,
                "tool_choice": "auto",
                # Streamed, a long turn keeps the connection alive (a CDN in front of the
                # gateway cuts a silent one, e.g. Cloudflare after 100–125 s).
                "stream": bool(effective.get("use_stream", False)),
            }
            if body["stream"]:
                body["stream_options"] = {"include_usage": True}
            for opt in ("temperature", "top_p", "max_tokens"):
                if opt in effective and effective[opt] is not None:
                    body[opt] = effective[opt]
            data = await self._post_model_json(url, effective, key, body)
            acc.add_response(data)
            choices = data.get("choices") or []
            if not choices:
                return last_text
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                last_text = content.strip()
            elif isinstance(content, list):
                joined = "".join(
                    p.get("text", "")
                    for p in content
                    if isinstance(p, dict) and isinstance(p.get("text"), str)
                ).strip()
                if joined:
                    last_text = joined
            raw_tool_calls = msg.get("tool_calls") or []
            if not raw_tool_calls:
                return last_text

            normalized_calls: list[dict[str, Any]] = []
            for tc in raw_tool_calls:
                if not isinstance(tc, dict):
                    continue
                tc_copy = dict(tc)
                if not tc_copy.get("id"):
                    tc_copy["id"] = f"call_{uuid.uuid4().hex[:8]}"
                normalized_calls.append(tc_copy)
            if not normalized_calls:
                return last_text

            messages.append(
                {
                    "role": "assistant",
                    "content": content if isinstance(content, str) else "",
                    "tool_calls": normalized_calls,
                    # Thinking models (DeepSeek etc.) reject a tool turn without it.
                    **(
                        {"reasoning_content": msg["reasoning_content"]}
                        if isinstance(msg.get("reasoning_content"), str)
                        and msg["reasoning_content"]
                        else {}
                    ),
                }
            )
            for tc in normalized_calls:
                call_id = str(tc["id"])
                fn = tc.get("function") or {}
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments", "{}")
                parse_err = None
                parsed_args: dict[str, Any] = {}
                try:
                    loaded = (
                        json.loads(raw_args)
                        if isinstance(raw_args, str) and raw_args.strip()
                        else (raw_args if isinstance(raw_args, dict) else {})
                    )
                    if isinstance(loaded, dict):
                        parsed_args = loaded
                    else:
                        parse_err = "工具参数必须是 JSON 对象。"
                except ValueError as exc:
                    parse_err = f"工具参数 JSON 解析失败：{exc}"
                tool_out = (
                    json.dumps({"ok": False, "error": parse_err}, ensure_ascii=False)
                    if parse_err
                    else await toolbox.execute_tool(name, parsed_args)
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": tool_out,
                    }
                )
        return None

    async def _loop_openai_responses_tools(
        self,
        url: str,
        effective: dict,
        key: str,
        system_prompt: str,
        user_prompt: str,
        images: list[bytes],
        schemas: list[dict[str, Any]],
        toolbox: FileLocalToolbox,
        max_turns: int,
        acc: _UsageAccumulator,
    ) -> str | None:
        """Return the closing text, or None if the model was still calling tools."""
        user_parts: list[dict[str, Any]] = [{"type": "input_text", "text": user_prompt}]
        for img in images:
            mime = _detect_image_mime(img)
            user_parts.append(
                {
                    "type": "input_image",
                    "image_url": f"data:{mime};base64,{base64.b64encode(img).decode('ascii')}",
                }
            )
        items: list[dict[str, Any]] = [{"role": "user", "content": user_parts}]
        resp_tools = [
            {
                "type": "function",
                "name": t["name"],
                "description": t["description"],
                "parameters": t["parameters"],
            }
            for t in schemas
        ]
        last_text = ""
        for turn in range(max_turns):
            toolbox.turns_left = max_turns - turn - 1
            body: dict[str, Any] = {
                "model": effective["model"],
                "instructions": system_prompt,
                "input": items,
                "tools": resp_tools,
                "stream": bool(effective.get("use_stream", False)),
            }
            for src, dst in (
                ("temperature", "temperature"),
                ("top_p", "top_p"),
                ("max_tokens", "max_output_tokens"),
            ):
                if src in effective and effective[src] is not None:
                    body[dst] = effective[src]
            data = await self._post_model_json(url, effective, key, body)
            acc.add_response(data)
            outputs = data.get("output") or []
            calls = []
            turn_items = []
            turn_texts: list[str] = []
            for item in outputs:
                if not isinstance(item, dict):
                    continue
                itype = item.get("type")
                if itype == "function_call":
                    calls.append(item)
                    turn_items.append(item)
                elif itype == "reasoning":
                    turn_items.append(item)
                elif itype == "message":
                    for part in item.get("content") or []:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            turn_texts.append(part["text"])
            if not turn_texts and isinstance(data.get("output_text"), str):
                turn_texts.append(data["output_text"])
            if turn_texts:
                joined = "".join(turn_texts).strip()
                if joined:
                    last_text = joined
            if not calls:
                return last_text
            items.extend(turn_items)
            for call in calls:
                call_id = str(call.get("call_id") or call.get("id") or "")
                name = str(call.get("name") or "")
                raw_args = call.get("arguments", "{}")
                parse_err = None
                parsed_args: dict[str, Any] = {}
                try:
                    loaded = (
                        json.loads(raw_args)
                        if isinstance(raw_args, str) and raw_args.strip()
                        else (raw_args if isinstance(raw_args, dict) else {})
                    )
                    if isinstance(loaded, dict):
                        parsed_args = loaded
                    else:
                        parse_err = "工具参数必须是 JSON 对象。"
                except ValueError as exc:
                    parse_err = f"工具参数 JSON 解析失败：{exc}"
                tool_out = (
                    json.dumps({"ok": False, "error": parse_err}, ensure_ascii=False)
                    if parse_err
                    else await toolbox.execute_tool(name, parsed_args)
                )
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": tool_out,
                    }
                )
        return None

    async def _loop_gemini_tools(
        self,
        url: str,
        effective: dict,
        key: str,
        system_prompt: str,
        user_prompt: str,
        images: list[bytes],
        schemas: list[dict[str, Any]],
        toolbox: FileLocalToolbox,
        max_turns: int,
        acc: _UsageAccumulator,
    ) -> str | None:
        """Return the closing text, or None if the model was still calling tools."""
        first_parts: list[dict[str, Any]] = [{"text": user_prompt}]
        for img in images:
            first_parts.append(
                {
                    "inlineData": {
                        "mimeType": _detect_image_mime(img),
                        "data": base64.b64encode(img).decode("ascii"),
                    }
                }
            )
        contents: list[dict[str, Any]] = [{"role": "user", "parts": first_parts}]
        declarations = []
        for t in schemas:
            decl: dict[str, Any] = {
                "name": t["name"],
                "description": t["description"],
            }
            params = t.get("parameters") or {}
            if params.get("properties"):
                decl["parameters"] = params
            declarations.append(decl)
        last_text = ""
        for turn in range(max_turns):
            toolbox.turns_left = max_turns - turn - 1
            body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": contents,
                "tools": [{"functionDeclarations": declarations}],
            }
            gen_cfg: dict[str, Any] = {}
            for src, dst in (
                ("temperature", "temperature"),
                ("top_p", "topP"),
                ("max_tokens", "maxOutputTokens"),
            ):
                if src in effective and effective[src] is not None:
                    gen_cfg[dst] = effective[src]
            if gen_cfg:
                body["generationConfig"] = gen_cfg
            data = await self._post_model_json(url, effective, key, body)
            acc.add_response(data)
            cands = data.get("candidates") or []
            if not cands:
                return last_text
            model_parts = (cands[0].get("content") or {}).get("parts") or []
            calls = []
            turn_texts: list[str] = []
            for part in model_parts:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str) and not part.get("thought"):
                    turn_texts.append(part["text"])
                fc = part.get("functionCall") or part.get("function_call")
                if isinstance(fc, dict):
                    calls.append(fc)
            if turn_texts:
                joined = "".join(turn_texts).strip()
                if joined:
                    last_text = joined
            if not calls:
                return last_text
            contents.append({"role": "model", "parts": model_parts})
            resp_parts = []
            for fc in calls:
                name = str(fc.get("name") or "")
                parsed_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                tool_out = await toolbox.execute_tool(name, parsed_args)
                try:
                    resp_obj = json.loads(tool_out)
                except ValueError:
                    resp_obj = {"output": tool_out}
                func_resp: dict[str, Any] = {
                    "name": name,
                    "response": resp_obj,
                }
                if fc.get("id"):
                    func_resp["id"] = fc["id"]
                resp_parts.append({"functionResponse": func_resp})
            contents.append({"role": "user", "parts": resp_parts})
        return None
