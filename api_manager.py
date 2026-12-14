import asyncio
import base64
import ipaddress
import io
import json
import re
import socket
from datetime import datetime, timezone
from urllib.parse import quote
from urllib.parse import urljoin
from urllib.parse import urlparse
from urllib.parse import parse_qs, urlsplit
import aiohttp
from PIL import Image as PILImage
from typing import List, Dict
from astrbot.api import logger
from .billing import track
from .config_manager import media_attempts
from .generation_params import (
    detect_aspect_ratio_from_image,
    openai_size_for_generation,
    resolve_image_generation_params,
)
from .utils import (
    UnsafeUrlError,
    ensure_safe_artifact_url,
    normalize_api_root,
    read_api_response,
    read_image_response,
    redact_url_for_log,
)


def _decode_base64_image(raw_b64: str) -> bytes:
    """Decode standard or URL-safe base64 image payload with clean error handling."""
    cleaned = "".join(str(raw_b64 or "").split())
    if not cleaned:
        raise ValueError("Empty base64 payload")
    cleaned = cleaned.replace("-", "+").replace("_", "/")
    pad = len(cleaned) % 4
    if pad:
        cleaned += "=" * (4 - pad)
    return base64.b64decode(cleaned, validate=True)


class ImageResult(bytes):
    """Image bytes that retain the upstream URL for delivery fallback."""

    def __new__(cls, value: bytes, url: str = "", url_expires_at: str = ""):
        result = super().__new__(cls, value)
        result.url = str(url or "")
        result.url_expires_at = str(url_expires_at or "")
        return result


class ImageBatch:
    """Ordered image results, including recoverable download failures."""

    def __init__(self, images):
        self.images = tuple(images)


class ImageDownloadError(RuntimeError):
    """The image was generated, but its public artifact could not be fetched."""

    def __init__(self, message: str, url: str, url_expires_at: str = ""):
        super().__init__(message)
        self.url = str(url or "")
        self.url_expires_at = str(url_expires_at or "")


def _image_url_expiry(data: dict | None, url: str = "") -> str:
    """Read an upstream expiry hint without inventing a lifetime."""
    keys = (
        "expires_at",
        "expire_at",
        "expiration_time",
        "expiration",
        "expires",
        "expire_time",
        "expiry",
    )

    def find(value):
        if isinstance(value, dict):
            for key in keys:
                item = value.get(key)
                if item not in (None, ""):
                    return item
            for child in value.values():
                found = find(child)
                if found not in (None, ""):
                    return found
        elif isinstance(value, list):
            for child in value:
                found = find(child)
                if found not in (None, ""):
                    return found
        return None

    value = find(data or {})
    if value in (None, "") and url:
        query = {
            name.lower(): items for name, items in parse_qs(urlparse(url).query).items()
        }
        for name in ("expires", "expire", "expires_at", "expire_at"):
            if query.get(name):
                value = query[name][0]
                break
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)) or str(value).isdigit():
        number = float(value)
        if number >= 100_000_000_000:
            number /= 1000  # Millisecond timestamps.
        # Smaller numbers are lifetimes ("expires=3600"), not points in time.
        if number < 1_000_000_000:
            return ""
        try:
            return datetime.fromtimestamp(number, tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S UTC"
            )
        except (OverflowError, OSError, ValueError):
            return ""
    return str(value)


def _markdown_target(value: str) -> str:
    """Return the link of ``![alt](link "title")`` without its optional title."""
    target = value.strip()
    if target.startswith("<") and ">" in target:
        return target[1 : target.index(">")].strip()
    return re.sub(r"""\s+(?:"[^"]*"|'[^']*')$""", "", target)


class ApiManager:
    def __init__(self, config: dict):
        self.config = config
        self.key_lock = asyncio.Lock()
        self.unified_idx = 0
        self._session = None  # 保持 Session 持久化，复用 TCP/SSL 连接
        self._last_metrics = {}
        self._last_download_metrics = {}

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # 不在 Session 级别设置 Timeout，改在请求级别设置
            self._session = aiohttp.ClientSession()
        return self._session

    def _reset_metrics(self):
        self._last_metrics = {
            "upstream_duration": 0.0,
            "download_duration": 0.0,
            "total_duration": 0.0,
            "download_route": "",
        }
        self._last_download_metrics = {
            "download_duration": 0.0,
            "download_route": "",
        }

    def get_last_metrics(self) -> Dict:
        return dict(self._last_metrics or {})

    def _should_bypass_proxy(self, url: str) -> bool:
        """本地/内网地址不走代理，避免请求本地中转时反而绕远路。"""
        if not url:
            return False

        try:
            host = (urlparse(url).hostname or "").strip().lower()
        except Exception:
            return False

        if not host:
            return False

        if host in {"localhost", "127.0.0.1", "::1"}:
            return True

        if host.endswith(".local") or host.endswith(".lan"):
            return True

        try:
            ip_obj = ipaddress.ip_address(host)
            return any(
                [
                    ip_obj.is_private,
                    ip_obj.is_loopback,
                    ip_obj.is_link_local,
                    ip_obj.is_reserved,
                ]
            )
        except ValueError:
            return False

    def _get_request_proxy(self, url: str, proxy: str = None) -> str | None:
        if not proxy:
            return None
        if self._should_bypass_proxy(url):
            logger.info(f"检测到本地/内网地址，自动绕过代理: {url[:120]}")
            return None
        return proxy

    @staticmethod
    def _normalize_keys(keys) -> List[str]:
        """兼容配置面板的多行文本、逗号分隔文本和旧版 list。"""
        if not keys:
            return []
        if isinstance(keys, str):
            return [
                item.strip() for item in re.split(r"[\r\n,]+", keys) if item.strip()
            ]
        if isinstance(keys, (list, tuple, set)):
            return [str(item).strip() for item in keys if str(item).strip()]
        return [str(keys).strip()] if str(keys).strip() else []

    def _get_interface_mode(self) -> str:
        """Return the selected current interface mode."""
        mode = (
            str(self.config.get("interface_mode", "openai_image") or "openai_image")
            .strip()
            .lower()
        )
        valid_modes = {
            "openai_image",
            "openai_chat",
            "openai_response",
            "gemini_official",
            "custom_endpoint",
        }
        return mode if mode in valid_modes else "openai_image"

    def _get_base_url(self, mode: str) -> str:
        """Return the unified base URL configured for the plugin."""
        base_url = str(self.config.get("base_url", "") or "").strip()
        if not base_url and mode == "gemini_official":
            return "https://generativelanguage.googleapis.com"
        return base_url

    async def get_key(self) -> str | None:
        """获取统一 Key 池中的下一个 Key。"""
        async with self.key_lock:
            keys = self._normalize_keys(self.config.get("api_keys", []))
            if not keys:
                return None
            key = keys[self.unified_idx % len(keys)]
            self.unified_idx += 1
            return key

    def extract_image_url(self, data: Dict) -> str | None:
        """解析各种奇怪的 API 返回格式"""
        try:
            # ================== 1. OpenAI DALL-E Standard ==================
            # 格式: {"data": [{"url": "..."}, {"b64_json": "..."}]}
            if (
                "data" in data
                and isinstance(data["data"], list)
                and len(data["data"]) > 0
            ):
                item = data["data"][0]
                if isinstance(item, dict):
                    b64_val = item.get("b64_json")
                    if isinstance(b64_val, str) and b64_val.strip():
                        return f"data:image/png;base64,{b64_val.strip()}"
                    url_value = item.get("url")
                    if isinstance(url_value, str) and url_value.strip():
                        # 兼容某些接口把纯 base64 误放进 url 字段
                        pure_b64_match = re.fullmatch(
                            r"[A-Za-z0-9+/]{1000,}={0,2}", url_value.strip()
                        )
                        if pure_b64_match:
                            return f"data:image/jpeg;base64,{url_value.strip()}"
                        return url_value.strip()

            # ================== 2. OpenAI Chat Completion ==================
            # 格式: {"choices": [{"message": {"content": "..."}}]}
            content = None
            if (
                "choices" in data
                and isinstance(data["choices"], list)
                and len(data["choices"]) > 0
                and isinstance(data["choices"][0], dict)
            ):
                choice = data["choices"][0]
                message = choice.get("message") or {}
                if not isinstance(message, dict):
                    message = {}

                # 优先 1: 检查非标准 "images" 字段 (某些 OneAPI/中转站实现)
                if (
                    "images" in message
                    and isinstance(message["images"], list)
                    and len(message["images"]) > 0
                ):
                    img = message["images"][0]
                    if isinstance(img, str) and img.strip():
                        return img.strip()  # 可能是 URL
                    if isinstance(img, dict):
                        if isinstance(img.get("url"), str) and img["url"].strip():
                            return img["url"].strip()
                        # 修复: 兼容 {"type": "image_url", "image_url": {"url": "..."}} 结构
                        if "image_url" in img:
                            if isinstance(img["image_url"], str) and img["image_url"].strip():
                                return img["image_url"].strip()
                            if (
                                isinstance(img["image_url"], dict)
                                and isinstance(img["image_url"].get("url"), str)
                                and img["image_url"]["url"].strip()
                            ):
                                return img["image_url"]["url"].strip()

                # 优先 2: 检查 tool_calls (Function Calling 格式)
                if "tool_calls" in message and isinstance(message["tool_calls"], list):
                    for tool in message["tool_calls"]:
                        func_args = tool.get("function", {}).get("arguments", "")

                        # 尝试0: 解析 JSON，某些模型会把结构放在深处
                        try:
                            args = json.loads(func_args)
                            # 常见的参数名: url, image_url, images, file_url
                            for k in [
                                "url",
                                "image_url",
                                "file_url",
                                "link",
                                "b64_json",
                                "image",
                                "data",
                                "image_data",
                            ]:
                                if isinstance(args, dict) and isinstance(args.get(k), str) and args[k].strip():
                                    value = args[k].strip()
                                    if k == "b64_json":
                                        return f"data:image/png;base64,{value}"
                                    pure_b64_match = re.fullmatch(
                                        r"[A-Za-z0-9+/]{1000,}={0,2}", value
                                    )
                                    if pure_b64_match:
                                        return f"data:image/jpeg;base64,{value}"
                                    return value

                            # 尝试深度遍历寻找 base64 或 url
                            # 有的API返回 {"response": {"url": "..."}}
                            def find_url(d):
                                if isinstance(d, dict):
                                    for k, v in d.items():
                                        if k in [
                                            "url",
                                            "image_url",
                                            "b64_json",
                                            "image",
                                            "data",
                                            "link",
                                        ]:
                                            if isinstance(v, str):
                                                if k == "b64_json":
                                                    return f"data:image/png;base64,{v}"
                                                pure_b64_match = re.fullmatch(
                                                    r"[A-Za-z0-9+/]{1000,}={0,2}",
                                                    v.strip(),
                                                )
                                                if pure_b64_match:
                                                    return f"data:image/jpeg;base64,{v.strip()}"
                                                return v
                                        res = find_url(v)
                                        if res:
                                            return res
                                elif isinstance(d, list):
                                    for item in d:
                                        res = find_url(item)
                                        if res:
                                            return res
                                return None

                            deep_url = find_url(args)
                            if deep_url:
                                return deep_url
                        except Exception:  # noqa: BLE001
                            pass

                        # 尝试1: 字符串正则查找 base64 (优先找base64，因为它最明确)
                        if "base64" in func_args:
                            b64_match = re.search(
                                r"(data:image\/[\w\-\+\.]+(?:;base64)?,[\w\-\+\/=\s]+)",
                                func_args,
                            )
                            if b64_match:
                                found_b64 = (
                                    b64_match.group(1)
                                    .replace("\n", "")
                                    .replace("\r", "")
                                    .replace(" ", "")
                                    .replace("\\", "")
                                )
                                return found_b64

                        # 尝试2: 纯 base64 无前缀
                        pure_b64_match = re.search(
                            r'"([A-Za-z0-9+/]{1000,}={0,2})"', func_args
                        )
                        if pure_b64_match:
                            return f"data:image/png;base64,{pure_b64_match.group(1)}"

                        # 尝试3: 字符串正则直接解析 url/https
                        if "http" in func_args:
                            urls = re.findall(
                                r"(https?://[^\s<>\"'()\[\]\\]+)", func_args
                            )
                            if urls:
                                return urls[0].strip()

                # 优先 3: 标准 content
                if "content" in message:
                    content = message["content"]
                elif "text" in choice:  # Legacy completion
                    content = choice["text"]

            # ================== 3. Google Gemini Official ==================
            # 格式: {"candidates": [{"content": {"parts": [{"inlineData": ...}, {"text": ...}]}}]}
            if (
                "candidates" in data
                and isinstance(data["candidates"], list)
                and len(data["candidates"]) > 0
                and isinstance(data["candidates"][0], dict)
            ):
                candidate = data["candidates"][0]
                cand_content = candidate.get("content")
                if isinstance(cand_content, dict) and isinstance(cand_content.get("parts"), list):
                    parts = cand_content["parts"]
                    # 优先找 inlineData
                    for part in parts:
                        if not isinstance(part, dict):
                            continue
                        inline = part.get("inlineData") or part.get("inline_data")
                        if isinstance(inline, dict) and isinstance(inline.get("data"), str) and inline["data"].strip():
                            mime = inline.get("mimeType") or inline.get("mime_type") or "image/png"
                            return f"data:{mime};base64,{inline['data'].strip()}"

                    # 其次找 text 里的链接
                    texts = [
                        p["text"]
                        for p in parts
                        if isinstance(p, dict) and isinstance(p.get("text"), str)
                    ]
                    content = "\n".join(texts)

            # ================== Common Content Extraction ==================
            # 如果从 ChatCompletion 或 Gemini Text 中提取到了文本内容，尝试解析 URL 或 Base64
            if isinstance(content, list):
                text_pieces = []
                for part in content:
                    if isinstance(part, str):
                        text_pieces.append(part)
                    elif isinstance(part, dict):
                        iu = part.get("image_url")
                        if isinstance(iu, str) and iu.strip():
                            return iu.strip()
                        if isinstance(iu, dict) and isinstance(iu.get("url"), str) and iu["url"].strip():
                            return iu["url"].strip()
                        if isinstance(part.get("text"), str):
                            text_pieces.append(part["text"])
                content = "\n".join(text_pieces)
            if isinstance(content, str) and content:
                # 0. 尝试提取其中包含的 data URI (最宽泛的匹配策略)
                # 能够匹配 markdown 内部、纯文本、或者被截断的内容
                # [Fix] 增强正则兼容性: 允许 urlsafe base64 (-_), 允许 mime type 包含特殊字符
                b64_match = re.search(
                    r"(data:image\/[\w\-\+\.]+(?:;base64)?,[\w\-\+\/=\s]+)", content
                )
                if b64_match:
                    found_b64 = (
                        b64_match.group(1)
                        .replace("\n", "")
                        .replace("\r", "")
                        .replace(" ", "")
                    )
                    # 简单的有效性检查 (Base64 长度通常较长)
                    if len(found_b64) > 100:
                        return found_b64

                # 0.5 尝试匹配纯 base64 图片内容
                pure_b64_match = re.search(r"([A-Za-z0-9+/]{1000,}={0,2})", content)
                if pure_b64_match:
                    return f"data:image/jpeg;base64,{pure_b64_match.group(1)}"

                # 1. 尝试匹配 Markdown 图片语法 ![...](url) - 这种更精确
                # 匹配 ![description](http...)
                md_match = re.search(r"!\[.*?\]\((.*?)\)", content, re.DOTALL)
                if md_match:
                    url_part = _markdown_target(md_match.group(1))
                    # 去除可能存在的 <> 包裹 (e.g. ![img](<url>))
                    url_part = url_part.lstrip("<").rstrip(">")
                    # [Fix] 清理 URL
                    url_part = (
                        url_part.strip("'\"")
                        .replace("\n", "")
                        .replace("\r", "")
                        .replace(" ", "")
                    )
                    if "data:image" not in url_part and len(url_part) > 5:
                        return url_part

                # 2. (Legacy B64 Match Removed - replaced by step 0)

                # 3. 尝试匹配 HTTP/HTTPS URL
                # 这是一个比较宽泛的匹配
                url_match = re.search(r'(https?://[^\s<>")\]]+)', content)
                if url_match:
                    # 去掉末尾可能的标点
                    return url_match.group(1).rstrip(")>,'\".")

        except Exception as e:
            logger.error(f"Error parsing API response: {e}")
        return None

    @staticmethod
    def _parse_gemini_stream_response(response_text: str) -> Dict | None:
        """Merge Gemini ``streamGenerateContent`` SSE chunks into one response."""
        candidates = []
        for line in response_text.splitlines():
            line = line.strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line or line == "[DONE]":
                continue
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(chunk, dict):
                continue
            for candidate in chunk.get("candidates", []) or []:
                if isinstance(candidate, dict):
                    candidates.append(candidate)
        if not candidates:
            return None

        first = dict(candidates[0])
        merged_parts = []
        finish_reason = None
        for candidate in candidates:
            content = candidate.get("content") or {}
            parts = content.get("parts") or []
            if isinstance(parts, list):
                merged_parts.extend(part for part in parts if isinstance(part, dict))
            if candidate.get("finishReason"):
                finish_reason = candidate["finishReason"]
        if merged_parts:
            first["content"] = {"parts": merged_parts}
        if finish_reason:
            first["finishReason"] = finish_reason
        return {"candidates": [first]}

    @staticmethod
    def _parse_response_stream(response_text: str) -> Dict | None:
        """Collect image-generation items from Responses API SSE output."""
        response_data: Dict = {}
        output_items = []
        saw_json = False
        for line in response_text.splitlines():
            line = line.strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line or line == "[DONE]":
                continue
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(chunk, dict):
                continue
            saw_json = True
            if isinstance(chunk.get("response"), dict):
                response_data.update(chunk["response"])
            if isinstance(chunk.get("output"), list):
                output_items.extend(
                    item for item in chunk["output"] if isinstance(item, dict)
                )
            if isinstance(chunk.get("item"), dict):
                output_items.append(chunk["item"])
        if output_items and not response_data.get("output"):
            # Completed snapshots are authoritative. Repeated item events update
            # the same output instead of delivering a streaming image twice.
            merged = {}
            for index, item in enumerate(output_items):
                key = item.get("id") or ("event", index)
                merged[key] = {**merged.get(key, {}), **item}
            response_data["output"] = list(merged.values())
        return response_data if saw_json and response_data else None

    def extract_image_urls(self, data: Dict) -> list[str]:
        """Collect every generated image from standard provider response arrays."""
        if not isinstance(data, dict):
            return []
        images = []

        def entries(value):
            return value if isinstance(value, list) else []

        def add(value):
            if isinstance(value, str) and value.strip():
                images.append(value.strip())

        def content_images(content):
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    value = part.get("image_url")
                    add(value.get("url") if isinstance(value, dict) else value)
                    if part.get("type") in {"image", "output_image"}:
                        add(part.get("url"))
                    if isinstance(part.get("text"), str):
                        content_images(part["text"])
            elif isinstance(content, str):
                matches = re.findall(r"!\[[^\]]*\]\(([^\n]+?)\)", content)
                if matches:
                    for match in matches:
                        add(_markdown_target(match))
                else:
                    for match in re.findall(
                        r"data:image/[\w.+-]+;base64,[A-Za-z0-9+/=]+", content
                    ):
                        add(match)

        for item in entries(data.get("data")):
            if isinstance(item, dict):
                add(self.extract_image_url({"data": [item]}))
        if images:
            return images
        for item in entries(data.get("output")):
            if (
                not isinstance(item, dict)
                or item.get("type") != "image_generation_call"
            ):
                continue
            value = item.get("result")
            if isinstance(value, str) and value.strip():
                value = value.strip()
                add(
                    value
                    if value.startswith(("http://", "https://", "/", "data:"))
                    else "data:image/png;base64," + "".join(value.split())
                )
        if images:
            return images
        for choice in entries(data.get("choices")):
            if not isinstance(choice, dict):
                continue
            message = choice.get("message") or {}
            if not isinstance(message, dict):
                continue
            previous_count = len(images)
            direct = message.get("images")
            if isinstance(direct, list) and direct:
                for image in direct:
                    add(
                        self.extract_image_url(
                            {"choices": [{"message": {"images": [image]}}]}
                        )
                    )
            else:
                content_images(message.get("content"))
                if len(images) == previous_count:
                    add(self.extract_image_url({"choices": [choice]}))
        if images:
            return images
        for candidate in entries(data.get("candidates")):
            if not isinstance(candidate, dict):
                continue
            content = candidate.get("content") or {}
            parts = content.get("parts", []) if isinstance(content, dict) else []
            for part in entries(parts):
                if not isinstance(part, dict):
                    continue
                inline = part.get("inlineData") or part.get("inline_data") or {}
                if isinstance(inline, dict) and inline.get("data"):
                    mime = inline.get("mimeType", inline.get("mime_type", "image/png"))
                    if str(mime).startswith("image/"):
                        add(f"data:{mime};base64,{inline['data']}")
                else:
                    content_images(part.get("text"))
        if not images:
            add(self.extract_image_url(data))
        return images

    async def _load_image_results(self, sources, data, proxy=None, base_url=None):
        """Keep every output in order and preserve each failed download's URL."""
        results = []
        for source in sources:
            try:
                if source.startswith("data:"):
                    result = _decode_base64_image(source.split(",", 1)[1])
                else:
                    result = await self._download_result_image(
                        source, proxy, base_url, _image_url_expiry(data, source)
                    )
                results.append(result)
            except UnsafeUrlError as exc:
                track(state="failed")
                results.append(str(exc))
            except ImageDownloadError as exc:
                if len(sources) == 1:
                    raise
                results.append(exc)
            except (ValueError, TypeError, IndexError):
                results.append("接口返回了无法解码的图片数据。")
        return results[0] if len(results) == 1 else ImageBatch(results)

    def get_mime_type(self, data: bytes) -> str:
        """简单的 MIME 类型检测"""
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        elif data.startswith(b"\xff\xd8"):
            return "image/jpeg"
        elif data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
            return "image/gif"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            return "image/webp"
        return "image/png"  # 默认

    def _normalize_generic_chat_url(self, base_url: str) -> str:
        """忽略用户填写的版本/接口尾部，按 OpenAI Chat 模式统一补全。"""
        original_url = str(base_url or "").strip().rstrip("/")
        root = normalize_api_root(original_url)
        if not root:
            return ""

        normalized = f"{root}/v1/chat/completions"
        if normalized != original_url:
            logger.info(f"Generic API 地址已规范化为: {normalized}")
        return normalized

    def _convert_to_images_api_url(
        self, chat_url: str, has_input_image: bool = False
    ) -> str:
        """忽略用户填写的版本/接口尾部，按 OpenAI Images 模式统一补全。"""
        root = normalize_api_root(chat_url)
        if not root:
            return ""
        endpoint = "images/edits" if has_input_image else "images/generations"
        return f"{root}/v1/{endpoint}"

    def _build_gemini_api_url(self, base_url: str, model: str) -> str:
        """忽略用户填写的版本/接口尾部，按 Gemini 官方模式统一补全。"""
        root = normalize_api_root(base_url)
        if not root:
            return ""

        model_id = str(model or "").strip()
        if model_id.lower().startswith("models/"):
            model_id = model_id.split("/", 1)[1]
        return f"{root}/v1beta/models/{quote(model_id, safe='-._~')}:generateContent"

    def _build_candidate_generic_chat_urls(self, base_url: str) -> List[str]:
        """按所选 OpenAI Chat 模式构造唯一请求地址。"""
        normalized = self._normalize_generic_chat_url(base_url)
        return [normalized] if normalized else []

    def _build_candidate_generic_image_urls(
        self, base_url: str, has_input_image: bool = False
    ) -> List[str]:
        """按所选 OpenAI Images 模式构造唯一请求地址。"""
        normalized = self._convert_to_images_api_url(
            base_url, has_input_image=has_input_image
        )
        return [normalized] if normalized else []

    def _should_retry_images_api_with_multipart(
        self, error_msg: str, has_input_image: bool = False
    ) -> bool:
        """判断 Images API 是否需要回退为 multipart/form-data 方式"""
        if not has_input_image:
            return False
        if self._is_images_edits_unsupported_error(error_msg):
            return False
        error_lower = (error_msg or "").lower()
        keywords = [
            "multipart",
            "form-data",
            "unsupported media type",
            "image must be a file",
            "file upload",
            "use multipart",
            "expected uploadfile",
            "expected file",
        ]
        return any(keyword in error_lower for keyword in keywords)

    @staticmethod
    def _stream_rejected(status: int, body: str) -> bool:
        """Allow a new POST only for an explicit stream validation rejection.

        Args:
            status: The rejected HTTP response status.
            body: The provider's error response.

        Returns:
            Whether disabling streaming is a safe compatibility fallback.
        """
        if status not in {400, 422}:
            return False
        text = (body or "").lower()
        return any(
            re.search(pattern, text)
            for pattern in (
                r"\bstream(?:ing)?\b[\"'`\s]*(?:(?:is|are)\s+)?(?:unsupported|not\s+(?:supported|allowed|permitted))\b",
                r"\b(?:does\s+not|do\s+not|cannot|can't|doesn't)\s+support\s+(?:the\s+)?[\"'`]?stream(?:ing)?\b",
                r"\b(?:unknown|unsupported|unrecognized|unexpected)\s+(?:parameter|field|argument|option)\s*[:=]?\s*[\"'`]?stream\b",
            )
        )

    @staticmethod
    def _optional_image_count(value) -> int | None:
        """Return a valid optional OpenAI Images ``n`` value, if supplied."""
        if value in (None, "", 0, "0"):
            return None
        try:
            count = int(value)
        except (TypeError, ValueError):
            return None
        return count if 1 <= count <= 10 else None

    @staticmethod
    def _openai_model_capabilities(model: str) -> tuple[bool, bool, set[str], set[str]]:
        """Return model-specific Images API option support.

        The public tool accepts a broad, optional set of controls.  We only
        put fields on the wire when the selected OpenAI image family defines
        them, so an accidental cross-model option does not make the request
        fail validation.
        """
        lower = str(model or "").strip().lower()
        is_gpt_image = lower.startswith("gpt-image")
        is_dalle = lower.startswith("dall-e") or lower.startswith("dalle")
        if is_gpt_image:
            if "gpt-image-1-mini" in lower:
                fidelity = {"low"}
            elif "gpt-image-1" in lower:
                fidelity = {"low", "high"}
            else:
                # Current GPT Image 2+ schemas explicitly omit input_fidelity.
                fidelity = set()
            quality = {"auto", "low", "medium", "high", "xhigh", "max"}
        elif is_dalle:
            fidelity = set()
            quality = {"standard", "hd"}
        else:
            fidelity = set()
            quality = set()
        return is_gpt_image, is_dalle, quality, fidelity

    @staticmethod
    def _add_openai_image_options(
        target,
        options: Dict,
        multipart: bool = False,
        include_gpt_image_fields: bool = True,
        include_style: bool = True,
        include_input_fidelity: bool = False,
        include_response_tool_fields: bool = False,
        include_partial_images: bool = False,
        allowed_quality: set[str] | None = None,
        allowed_input_fidelity: set[str] | None = None,
    ):
        """Add optional official Images/Responses controls to a request.

        ``target`` is either a JSON payload or ``aiohttp.FormData``.  The
        controls are intentionally kept out of Gemini and Chat requests,
        whose official schemas use different names or do not define them.
        """
        if not options:
            return

        values = {
            "quality": str(options.get("quality") or "").strip().lower(),
            "background": str(options.get("background") or "").strip().lower(),
            "output_format": str(options.get("output_format") or "").strip().lower(),
            "moderation": str(options.get("moderation") or "").strip().lower(),
            "style": str(options.get("style") or "").strip().lower(),
            "input_fidelity": str(options.get("input_fidelity") or "").strip().lower(),
            "action": str(options.get("action") or "").strip().lower(),
        }
        allowed = {
            # ``None`` means use the generic default; an empty set means the
            # selected model family explicitly does not advertise the field.
            "quality": (allowed_quality if allowed_quality is not None else set()),
            "background": {"auto", "transparent", "opaque"},
            "output_format": {"png", "jpeg", "webp"},
            "moderation": {"auto", "low"},
            "style": {"vivid", "natural"},
            "input_fidelity": (
                allowed_input_fidelity
                if allowed_input_fidelity is not None
                else {"low", "high"}
            ),
            "action": {"auto", "generate", "edit"},
        }
        for name, value in values.items():
            if (
                name in {"background", "output_format", "moderation"}
                and not include_gpt_image_fields
            ):
                continue
            if name == "style" and not include_style:
                continue
            if name == "input_fidelity" and (
                not include_gpt_image_fields or not include_input_fidelity
            ):
                continue
            if name == "action" and not include_response_tool_fields:
                continue
            if value and value in allowed[name]:
                if multipart:
                    target.add_field(name, value)
                else:
                    target[name] = value

        try:
            partial_images = int(options.get("partial_images") or 0)
        except (TypeError, ValueError):
            partial_images = 0
        if (
            include_gpt_image_fields
            and include_partial_images
            and options.get("partial_images") is not None
            and 0 <= partial_images <= 3
        ):
            if multipart:
                target.add_field("partial_images", str(partial_images))
            else:
                target["partial_images"] = partial_images

        try:
            compression = int(options.get("output_compression") or 0)
        except (TypeError, ValueError):
            compression = 0
        if (
            (include_gpt_image_fields or include_response_tool_fields)
            and 0 <= compression <= 100
            and options.get("output_compression") is not None
        ):
            if multipart:
                target.add_field("output_compression", str(compression))
            else:
                target["output_compression"] = compression

        if include_response_tool_fields:
            # Responses calls name this control ``max_num_results``.  Accept
            # the more familiar Images API ``n`` alias as a convenience, but
            # keep the official field name on the wire.
            raw_max_results = options.get("max_num_results")
            if raw_max_results in (None, "", 0, "0"):
                raw_max_results = options.get("n")
            try:
                max_results = int(raw_max_results or 0)
            except (TypeError, ValueError):
                max_results = 0
            if 1 <= max_results <= 50:
                if multipart:
                    target.add_field("max_num_results", str(max_results))
                else:
                    target["max_num_results"] = max_results

    def _is_images_edits_unsupported_error(self, error_msg: str) -> bool:
        """Detect providers that do not implement /images/edits at all."""
        error_lower = (error_msg or "").lower()
        keywords = [
            "images/edits",
            "image edits",
            "not support this api",
            "api not supported",
            "unsupported endpoint",
            "unsupported api",
            "暂不支持该接口",
            "不支持该接口",
            "该接口暂不支持",
            "接口不支持",
        ]
        return any(keyword in error_lower for keyword in keywords)

    async def _parse_images_api_success_response(
        self, resp_text: str, proxy: str = None, base_url: str = None
    ) -> bytes | ImageBatch | str:
        """统一解析 Images API 成功响应"""
        try:
            res_data = json.loads(resp_text)
        except json.JSONDecodeError:
            # A few compatible Images endpoints return one JSON object per
            # ``data:`` SSE event when streaming is enabled.
            stream_items = []
            for line in resp_text.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    line = line[5:].strip()
                if not line or line == "[DONE]":
                    continue
                try:
                    stream_items.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            if not stream_items:
                return f"数据解析失败: 返回内容不是 JSON. 内容: {resp_text[:100]}..."
            res_data = next(
                (item for item in reversed(stream_items) if isinstance(item, dict)),
                None,
            )
            if not isinstance(res_data, dict):
                return f"数据解析失败: 返回内容不是 JSON 对象. 内容: {resp_text[:100]}..."
            completed = [
                item
                for item in stream_items
                if isinstance(item, dict)
                and item.get("type")
                in {"image_generation.completed", "image_edit.completed"}
                and item.get("b64_json")
            ]
            if completed:
                res_data = {**res_data, "data": completed}
            elif "data" not in res_data:
                generated = []
                for item in stream_items:
                    if isinstance(item, dict) and isinstance(item.get("data"), list):
                        generated.extend(item["data"])
                if generated:
                    res_data = {**res_data, "data": generated}

        if not isinstance(res_data, dict):
            return f"数据解析失败: 返回内容不是 JSON 对象. 内容: {resp_text[:100]}..."

        if res_data.get("error"):
            track(state="failed")
            return json.dumps(res_data["error"], ensure_ascii=False)

        sources = self.extract_image_urls(res_data)
        if not sources:
            return f"Images API 返回成功但未找到图片数据。Raw: {str(res_data)[:200]}..."
        return await self._load_image_results(sources, res_data, proxy, base_url)

    async def _call_images_api_multipart(
        self,
        images: List[bytes],
        prompt: str,
        model: str,
        key: str,
        base_url: str,
        proxy: str = None,
        generation_params: Dict = None,
        exact_endpoint: bool = False,
        stream: bool | None = None,
        image_options: Dict | None = None,
    ) -> bytes | ImageBatch | str:
        """Call the Images edits endpoint with multipart form data.

        Args:
            images: Input images used as editing references.
            prompt: Image editing instruction.
            model: Upstream model identifier.
            key: Bearer token used for authentication.
            base_url: Configured API base URL or complete endpoint URL.
            proxy: Optional HTTP proxy URL.
            generation_params: Resolved image generation parameters.
            exact_endpoint: Whether ``base_url`` is already the complete endpoint.

        Returns:
            Generated image bytes or a user-facing error message.
        """
        has_input_image = bool(images)
        if stream is None:
            stream = bool(self.config.get("use_stream", False))
        candidate_urls = (
            [base_url.rstrip("/")]
            if exact_endpoint
            else self._build_candidate_generic_image_urls(
                base_url, has_input_image=has_input_image
            )
        )
        logger.info(f"Images API multipart/form-data candidate URLs: {candidate_urls}")

        headers = {"Authorization": f"Bearer {key}"}

        generation_params = generation_params or resolve_image_generation_params(
            prompt, self.config.get("image_resolution", "1K")
        )
        image_options = image_options or {}
        is_gpt_image, is_dalle, quality_values, fidelity_values = (
            self._openai_model_capabilities(model)
        )
        res_set = generation_params["resolution"]
        final_prompt = (
            f"(Masterpiece, Best Quality, {res_set} Resolution), {prompt}"
            if res_set != "1K"
            else prompt
        )

        timeout_val = self.config.get("timeout", 120)
        timeout = aiohttp.ClientTimeout(total=timeout_val)
        session = await self._get_session()

        try:
            for idx, url in enumerate(candidate_urls):
                form = aiohttp.FormData()
                form.add_field("model", model)
                form.add_field("prompt", final_prompt)
                image_count = self._optional_image_count(image_options.get("n"))
                if image_count is not None:
                    form.add_field("n", str(image_count))
                form.add_field(
                    "size",
                    openai_size_for_generation(
                        generation_params, image_options.get("size")
                    ),
                )
                self._add_openai_image_options(
                    form,
                    image_options,
                    multipart=True,
                    include_gpt_image_fields=is_gpt_image,
                    include_style=is_dalle,
                    include_input_fidelity=bool(images),
                    include_partial_images=bool(stream),
                    allowed_quality=quality_values,
                    allowed_input_fidelity=fidelity_values,
                )
                if stream:
                    form.add_field("stream", "true")
                if not str(model).lower().startswith("gpt-image"):
                    form.add_field("response_format", "b64_json")

                for index, img in enumerate(images):
                    mime = self.get_mime_type(img)
                    ext = mime.split("/")[-1] if "/" in mime else "png"
                    filename = f"input_{index}.{ext}"
                    form.add_field(
                        "image[]" if len(images) > 1 else "image",
                        img,
                        filename=filename,
                        content_type=mime,
                    )

                current_proxy = self._get_request_proxy(url, proxy)
                track(state="submitted")
                async with session.post(
                    url,
                    data=form,
                    headers=headers,
                    proxy=current_proxy,
                    timeout=timeout,
                ) as resp:
                    resp_text = await read_api_response(resp)
                    track(raw=resp_text, status=resp.status)

                    if stream and self._stream_rejected(resp.status, resp_text):
                        logger.info(
                            "Images edits endpoint rejected stream mode; retrying once without stream"
                        )
                        return await self._call_images_api_multipart(
                            images,
                            prompt,
                            model,
                            key,
                            base_url,
                            proxy,
                            generation_params=generation_params,
                            exact_endpoint=exact_endpoint,
                            stream=False,
                            image_options=image_options,
                        )

                    if (
                        resp.status in {404, 405}
                        and "<html" in resp_text.lower()
                        and idx < len(candidate_urls) - 1
                    ):
                        logger.warning(
                            f"Images API multipart 返回 HTML 页面，尝试下一个候选地址: {candidate_urls[idx + 1]}"
                        )
                        continue

                    if resp.status != 200:
                        try:
                            err_json = json.loads(resp_text)
                            err_msg = json.dumps(err_json, ensure_ascii=False)
                            if (
                                has_input_image
                                and self._is_images_edits_unsupported_error(err_msg)
                            ):
                                if idx < len(candidate_urls) - 1:
                                    logger.warning(
                                        f"Images API multipart edits endpoint unsupported, trying next candidate: {candidate_urls[idx + 1]}"
                                    )
                                    continue
                                return f"Images API edits endpoint unsupported {resp.status}: {err_msg} | URL: {url}"
                            return f"Images API Multipart Error {resp.status}: {err_msg} | URL: {url}"
                        except Exception:  # noqa: BLE001
                            if (
                                has_input_image
                                and self._is_images_edits_unsupported_error(resp_text)
                            ):
                                if idx < len(candidate_urls) - 1:
                                    logger.warning(
                                        f"Images API multipart edits endpoint unsupported, trying next candidate: {candidate_urls[idx + 1]}"
                                    )
                                    continue
                                return f"Images API edits endpoint unsupported {resp.status}: {resp_text[:300]} | URL: {url}"
                            return f"HTTP {resp.status}: {resp_text[:200]} | URL: {url}"

                    if "<html" in resp_text.lower():
                        return (
                            f"HTTP 200: 服务端返回了网页而非图片接口数据 | URL: {url}"
                        )

                    return await self._parse_images_api_success_response(
                        resp_text, proxy, base_url
                    )

            return f"Images API Multipart Error: 未找到可用接口地址 | Candidates: {candidate_urls}"
        except UnsafeUrlError as exc:
            track(state="failed")
            return str(exc)
        except ImageDownloadError:
            raise
        except asyncio.TimeoutError:
            return f"请求超时 ({timeout_val}s)，请稍后再试或检查网络。"
        except Exception as e:
            import traceback

            logger.error(f"Images API Multipart Call Error: {traceback.format_exc()}")
            err_msg = str(e) or type(e).__name__
            return f"系统错误: {err_msg}"

    async def call_images_api(
        self,
        images: List[bytes],
        prompt: str,
        model: str,
        key: str,
        base_url: str,
        proxy: str = None,
        generation_params: Dict = None,
        exact_endpoint: bool = False,
        stream: bool = False,
        image_options: Dict | None = None,
    ) -> bytes | ImageBatch | str:
        """Call an OpenAI-compatible Images API endpoint.

        Text-to-image requests use a JSON ``images/generations`` request. Image
        edits in OpenAI Images mode use multipart form data directly, as required
        by the official ``images/edits`` API.

        Args:
            images: Optional input images used as editing references.
            prompt: Image generation or editing instruction.
            model: Upstream model identifier.
            key: Bearer token used for authentication.
            base_url: Configured API base URL or complete endpoint URL.
            proxy: Optional HTTP proxy URL.
            generation_params: Resolved image generation parameters.
            exact_endpoint: Whether ``base_url`` is already the complete endpoint.

        Returns:
            Generated image bytes or a user-facing error message.
        """

        has_input_image = bool(images)
        candidate_urls = (
            [base_url.rstrip("/")]
            if exact_endpoint
            else self._build_candidate_generic_image_urls(
                base_url, has_input_image=has_input_image
            )
        )
        logger.info(f"Images API candidate URLs: {candidate_urls}")

        if has_input_image and not exact_endpoint:
            return await self._call_images_api_multipart(
                images,
                prompt,
                model,
                key,
                base_url,
                proxy,
                generation_params=generation_params,
                stream=stream,
                image_options=image_options,
            )

        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}

        # 画质强化 Prompt
        generation_params = generation_params or resolve_image_generation_params(
            prompt, self.config.get("image_resolution", "1K")
        )
        image_options = image_options or {}
        is_gpt_image, is_dalle, quality_values, fidelity_values = (
            self._openai_model_capabilities(model)
        )
        res_set = generation_params["resolution"]
        final_prompt = (
            f"(Masterpiece, Best Quality, {res_set} Resolution), {prompt}"
            if res_set != "1K"
            else prompt
        )

        # 构造 Images API 请求
        payload = {
            "model": model,
            "prompt": final_prompt,
            "size": openai_size_for_generation(
                generation_params, image_options.get("size")
            ),
        }
        image_count = self._optional_image_count(image_options.get("n"))
        if image_count is not None:
            payload["n"] = image_count
        self._add_openai_image_options(
            payload,
            image_options,
            include_gpt_image_fields=is_gpt_image,
            include_style=is_dalle,
            include_input_fidelity=bool(images),
            include_partial_images=bool(stream),
            allowed_quality=quality_values,
            allowed_input_fidelity=fidelity_values,
        )
        if not is_gpt_image:
            payload["response_format"] = "b64_json"
        if stream:
            # Some compatible Images endpoints expose SSE as an optional
            # request flag; providers that do not support it still return a
            # normal error which is surfaced to the caller.
            payload["stream"] = True

        # 如果有输入图片，兼容不同 Images API 的字段要求
        # 一些服务要求 image_url；另一些只认 image / input_image / images
        if images:
            data_uris = [
                f"data:{self.get_mime_type(img)};base64,"
                + base64.b64encode(img).decode()
                for img in images
            ]
            if len(data_uris) == 1:
                payload["image"] = data_uris[0]
                payload["image_url"] = data_uris[0]
                payload["input_image"] = data_uris[0]
            payload["images"] = data_uris

        try:
            timeout_val = self.config.get("timeout", 120)
            timeout = aiohttp.ClientTimeout(total=timeout_val)
            session = await self._get_session()

            for idx, url in enumerate(candidate_urls):
                current_proxy = self._get_request_proxy(url, proxy)
                track(state="submitted")
                async with session.post(
                    url,
                    json=payload,
                    headers=headers,
                    proxy=current_proxy,
                    timeout=timeout,
                ) as resp:
                    resp_text = await read_api_response(resp)
                    track(raw=resp_text, status=resp.status)

                    if stream and self._stream_rejected(resp.status, resp_text):
                        logger.info(
                            "Images endpoint rejected stream mode; retrying once without stream"
                        )
                        return await self.call_images_api(
                            images,
                            prompt,
                            model,
                            key,
                            base_url,
                            proxy,
                            generation_params=generation_params,
                            exact_endpoint=exact_endpoint,
                            stream=False,
                            image_options=image_options,
                        )

                    if (
                        resp.status in {404, 405}
                        and "<html" in resp_text.lower()
                        and idx < len(candidate_urls) - 1
                    ):
                        logger.warning(
                            f"Images API 返回 HTML 页面，尝试下一个候选地址: {candidate_urls[idx + 1]}"
                        )
                        continue

                    if resp.status != 200:
                        err_msg = resp_text
                        try:
                            err_json = json.loads(resp_text)
                            if "error" in err_json:
                                err_msg = json.dumps(
                                    err_json["error"], ensure_ascii=False
                                )
                            else:
                                err_msg = json.dumps(err_json, ensure_ascii=False)
                        except Exception:  # noqa: BLE001
                            pass

                        if has_input_image and self._is_images_edits_unsupported_error(
                            err_msg
                        ):
                            if idx < len(candidate_urls) - 1:
                                logger.warning(
                                    f"Images API edits endpoint unsupported, trying next candidate: {candidate_urls[idx + 1]}"
                                )
                                continue
                            return f"Images API edits endpoint unsupported {resp.status}: {err_msg[:300]} | URL: {url}"

                        if resp.status in {
                            400,
                            415,
                            422,
                        } and self._should_retry_images_api_with_multipart(
                            err_msg, has_input_image
                        ):
                            logger.info(
                                "Images API JSON 请求失败，检测到服务端更偏好 multipart/form-data，自动重试"
                            )
                            return await self._call_images_api_multipart(
                                images,
                                prompt,
                                model,
                                key,
                                base_url,
                                proxy,
                                generation_params=generation_params,
                                exact_endpoint=exact_endpoint,
                                stream=stream,
                                image_options=image_options,
                            )

                        return f"Images API Error {resp.status}: {err_msg[:300]} | URL: {url}"

                    if "<html" in resp_text.lower():
                        return (
                            f"HTTP 200: 服务端返回了网页而非图片接口数据 | URL: {url}"
                        )

                    return await self._parse_images_api_success_response(
                        resp_text, proxy, base_url
                    )

            return (
                f"Images API Error: 未找到可用接口地址 | Candidates: {candidate_urls}"
            )

        except UnsafeUrlError as exc:
            track(state="failed")
            return str(exc)
        except ImageDownloadError:
            raise
        except asyncio.TimeoutError:
            timeout_val = self.config.get("timeout", 120)
            return f"请求超时 ({timeout_val}s)，请稍后再试或检查网络。"
        except Exception as e:
            import traceback

            logger.error(f"Images API Call Error: {traceback.format_exc()}")
            err_msg = str(e) or type(e).__name__
            return f"系统错误: {err_msg}"

    async def call_response_api(
        self,
        images: list[bytes],
        prompt: str,
        model: str,
        key: str,
        base_url: str,
        proxy: str = None,
        generation_params: dict | None = None,
        stream: bool = False,
        image_options: Dict | None = None,
    ) -> bytes | ImageBatch | str:
        """Call the official OpenAI Responses image-generation tool.

        Args:
            images: Input images used as image editing references.
            prompt: Image generation or editing instruction.
            model: Upstream model identifier.
            key: Bearer token used for authentication.
            base_url: Configured API base URL or complete endpoint URL.
            proxy: Optional HTTP proxy URL.
            generation_params: Resolved image generation parameters.

        Returns:
            Generated image bytes or a user-facing error message.
        """
        root = normalize_api_root(base_url)
        if not root:
            return "API URL 未配置"

        url = f"{root}/v1/responses"
        logger.info(f"OpenAI Response API endpoint: {url}")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        }

        generation_params = generation_params or resolve_image_generation_params(
            prompt, self.config.get("image_resolution", "1K")
        )
        image_options = image_options or {}
        _, _, quality_values, fidelity_values = self._openai_model_capabilities(model)
        if not quality_values:
            quality_values = {"auto", "low", "medium", "high", "xhigh", "max"}
        resolution = generation_params["resolution"]
        final_prompt = (
            f"(Masterpiece, Best Quality, {resolution} Resolution), {prompt}"
            if resolution != "1K"
            else prompt
        )

        content = [{"type": "input_text", "text": final_prompt}]
        for image in images:
            mime = self.get_mime_type(image)
            encoded_image = base64.b64encode(image).decode()
            content.append(
                {
                    "type": "input_image",
                    "image_url": f"data:{mime};base64,{encoded_image}",
                }
            )

        image_tool = {
            "type": "image_generation",
            "size": openai_size_for_generation(
                generation_params, image_options.get("size")
            ),
        }
        self._add_openai_image_options(
            image_tool,
            image_options,
            include_style=False,
            include_input_fidelity=bool(images),
            include_response_tool_fields=True,
            include_partial_images=bool(stream),
            allowed_quality=quality_values,
            allowed_input_fidelity=fidelity_values,
        )
        payload = {
            "model": model,
            "input": [{"role": "user", "content": content}],
            "tools": [image_tool],
        }
        if stream:
            payload["stream"] = True

        timeout_value = self.config.get("timeout", 120)
        timeout = aiohttp.ClientTimeout(total=timeout_value)
        session = await self._get_session()

        try:
            current_proxy = self._get_request_proxy(url, proxy)
            track(state="submitted")
            async with session.post(
                url,
                json=payload,
                headers=headers,
                proxy=current_proxy,
                timeout=timeout,
            ) as response:
                response_text = await read_api_response(response)
                track(raw=response_text, status=response.status)

                if response.status != 200:
                    if stream and self._stream_rejected(response.status, response_text):
                        logger.info(
                            "Responses endpoint rejected stream mode; retrying once without stream"
                        )
                        return await self.call_response_api(
                            images,
                            prompt,
                            model,
                            key,
                            base_url,
                            proxy,
                            generation_params=generation_params,
                            stream=False,
                            image_options=image_options,
                        )
                    error_message = response_text
                    try:
                        error_data = json.loads(response_text)
                        if isinstance(error_data, dict):
                            error_message = json.dumps(
                                error_data.get("error", error_data), ensure_ascii=False
                            )
                        else:
                            error_message = json.dumps(error_data, ensure_ascii=False)
                    except json.JSONDecodeError:
                        pass
                    return (
                        f"Response API Error {response.status}: "
                        f"{error_message[:300]} | URL: {redact_url_for_log(url)}"
                    )

                if "<html" in response_text.lower():
                    return f"HTTP 200: 服务端返回了网页而非图片接口数据 | URL: {redact_url_for_log(url)}"

                try:
                    response_data = json.loads(response_text)
                except json.JSONDecodeError:
                    response_data = self._parse_response_stream(response_text)
                    if response_data is None:
                        return (
                            "数据解析失败: 返回内容不是 JSON. "
                            f"内容: {response_text[:100]}..."
                        )

                if not isinstance(response_data, dict):
                    return (
                        "数据解析失败: 返回内容不是 JSON 对象. "
                        f"内容: {response_text[:100]}..."
                    )

                if response_data.get("error"):
                    track(state="failed")
                    return json.dumps(response_data["error"], ensure_ascii=False)

                sources = self.extract_image_urls(response_data)
                if sources:
                    return await self._load_image_results(
                        sources, response_data, proxy, base_url
                    )

                output_text = response_data.get("output_text")
                if isinstance(output_text, str) and output_text.strip():
                    return output_text.strip()

                return (
                    "Response API 请求成功但未找到图片数据。"
                    f"Raw: {str(response_data)[:300]}..."
                )
        except UnsafeUrlError as exc:
            track(state="failed")
            return str(exc)
        except ImageDownloadError:
            raise
        except asyncio.TimeoutError:
            return f"请求超时 ({timeout_value}s)，请稍后再试或检查网络。"
        except Exception as error:
            import traceback

            logger.error(f"OpenAI Response API call failed: {traceback.format_exc()}")
            error_message = str(error) or type(error).__name__
            return f"系统错误: {error_message}"

    def _is_chat_not_supported_error(self, error_msg: str) -> bool:
        """检查是否是 chat completions 不支持的错误"""
        error_lower = error_msg.lower()
        return any(
            keyword in error_lower
            for keyword in [
                "does not support chat completions",
                "not support chat",
                "chat completions not supported",
                "use images api",
                "images/generations",
                "not a chat model",
                "image generation model",
            ]
        )

    def _should_fallback_to_images_api(
        self, error_msg: str, has_input_image: bool = False
    ) -> bool:
        """检查是否应切换到 Images API，包括部分图片编辑/生图兼容报错"""
        error_lower = (error_msg or "").lower()
        fallback_keywords = [
            "does not support chat completions",
            "not support chat",
            "chat completions not supported",
            "use images api",
            "images/generations",
            "images/edits",
            "not a chat model",
            "image generation model",
            # 中文兼容层常见报错
            "暂不支持该接口",
            "不支持该接口",
            "当前接口不支持",
            "该接口暂不支持",
            "接口不支持",
            # 有些兼容层即使是文生图，也会错误地回这类 image edits / missing_image 提示
            "image_url is required for image edits",
            "missing_image",
            "image edits",
            "input_image",
            "image_url is required",
        ]

        # 无图时，如果错误点名 messages，也通常意味着 chat/completions 路径不适合当前模型
        if not has_input_image and '"param": "messages"' in error_lower:
            return True

        return any(keyword in error_lower for keyword in fallback_keywords)

    def _resolve_result_image_url(self, img_url: str, base_url: str = None) -> str:
        """将模型返回的结果图地址规范化为可下载的绝对 URL"""
        if not img_url:
            return img_url

        if img_url.startswith(("http://", "https://", "data:")):
            return img_url

        if base_url:
            normalized_chat_url = self._normalize_generic_chat_url(base_url)
            api_root = normalized_chat_url
            if "/chat/completions" in api_root:
                api_root = api_root.split("/chat/completions", 1)[0] + "/"
            elif not api_root.endswith("/"):
                api_root += "/"

            resolved = urljoin(api_root, img_url.lstrip("/"))
            logger.info(f"检测到相对结果图地址，已自动补全为绝对地址: {resolved}")
            return resolved

        return img_url

    async def _download_result_image(
        self,
        img_url: str,
        proxy: str = None,
        base_url: str = None,
        url_expires_at: str = "",
    ) -> ImageResult:
        """下载模型返回的结果图片，增加重试与容错，避免外链偶发重置导致整次任务失败"""
        if not img_url:
            raise ImageDownloadError("结果图片地址为空", "", url_expires_at)

        img_url = self._resolve_result_image_url(img_url, base_url)
        base_host = (urlsplit(str(base_url or "")).hostname or "").lower()
        try:
            ensure_safe_artifact_url(img_url, base_host)
        except UnsafeUrlError:
            track(state="failed")
            raise
        track(state="completed")
        proxy = self._get_request_proxy(img_url, proxy)

        session = await self._get_session()
        request_timeout = max(30, int(self.config.get("timeout", 120)))
        configured_timeout = int(
            self.config.get("result_image_download_timeout", 0) or 0
        )
        timeout_val = max(30, configured_timeout or request_timeout, request_timeout)
        attempts = media_attempts(self.config, "image")
        timeout = aiohttp.ClientTimeout(
            total=timeout_val,
            sock_read=timeout_val,
        )

        headers = {
            "User-Agent": self.config.get(
                "result_image_user_agent",
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
            ),
            "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
            "Connection": "keep-alive",
        }

        parsed = urlparse(img_url)
        host = (parsed.netloc or "").lower()

        should_try_dual_route = bool(proxy) and any(
            keyword in host
            for keyword in [
                "googleapis.com",
                "googleusercontent.com",
                "gstatic.com",
                "storage.googleapis.com",
            ]
        )

        should_try_ipv4_race = (not proxy) and any(
            keyword in host
            for keyword in [
                "googleapis.com",
                "googleusercontent.com",
                "gstatic.com",
                "storage.googleapis.com",
            ]
        )

        async def _download_once(
            current_proxy: str, route_name: str, current_session=None
        ):
            active_session = current_session or session
            route_start = asyncio.get_running_loop().time()
            try:
                current = img_url
                for _hop in range(6):
                    hop_proxy = self._get_request_proxy(current, current_proxy)
                    async with active_session.get(
                        current,
                        proxy=hop_proxy,
                        timeout=timeout,
                        headers=headers,
                        allow_redirects=False,
                    ) as img_resp:
                        if img_resp.status in {301, 302, 303, 307, 308}:
                            loc = img_resp.headers.get("Location")
                            if not loc:
                                return route_name, None, "下载结果图重定向缺少 Location"
                            current = urljoin(current, loc)
                            ensure_safe_artifact_url(current, base_host)
                            continue
                        if img_resp.status != 200:
                            return (
                                route_name,
                                None,
                                f"下载结果图失败，HTTP {img_resp.status}",
                            )

                        data = await read_image_response(img_resp)
                        if not data:
                            return route_name, None, "下载结果图失败，返回内容为空"

                        elapsed = asyncio.get_running_loop().time() - route_start
                        logger.info(
                            f"结果图下载成功 ({elapsed:.2f}s) | 路线: {route_name} | host: {host}"
                        )
                        self._last_download_metrics = {
                            "download_duration": elapsed,
                            "download_route": route_name,
                        }
                        return route_name, data, ""
                return route_name, None, "下载结果图重定向次数过多"
            except UnsafeUrlError:
                track(state="failed")
                raise
            except asyncio.TimeoutError:
                return route_name, None, f"下载结果图超时 ({timeout_val}s)"
            except Exception as e:
                return route_name, None, str(e) or type(e).__name__

        last_error = ""
        safe_log_url = redact_url_for_log(img_url)[:120]
        if should_try_dual_route:
            logger.info(f"结果图下载启用直连/代理并发抢跑: {safe_log_url}")
            for attempt in range(1, attempts + 1, 2):
                if attempt < attempts:
                    tasks = [
                        asyncio.create_task(_download_once(None, "direct")),
                        asyncio.create_task(_download_once(proxy, "proxy")),
                    ]
                else:
                    # Single remaining attempt: honor the user's configured proxy.
                    tasks = [asyncio.create_task(_download_once(proxy, "proxy"))]
                route_errors = {}
                try:
                    for completed in asyncio.as_completed(tasks):
                        route_name, data, error_text = await completed
                        if data:
                            for pending in tasks:
                                if not pending.done():
                                    pending.cancel()
                            if route_name == "direct":
                                logger.info(
                                    f"结果图下载通过直连优先成功: {safe_log_url}"
                                )
                            return ImageResult(
                                data,
                                img_url,
                                url_expires_at or _image_url_expiry({}, img_url),
                            )
                        route_errors[route_name] = error_text
                finally:
                    for pending in tasks:
                        if not pending.done():
                            pending.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

                last_error = (
                    route_errors.get("proxy")
                    or route_errors.get("direct")
                    or "未知下载错误"
                )
                if attempt + 1 < attempts:
                    logger.warning(
                        f"结果图并发下载失败，准备重试: {safe_log_url} | {route_errors}"
                    )
                    await asyncio.sleep(min(2 * attempt, 5))
        elif should_try_ipv4_race:
            logger.info(f"结果图下载启用默认直连/IPv4直连并发抢跑: {safe_log_url}")
            for attempt in range(1, attempts + 1, 2):
                ipv4_session = (
                    aiohttp.ClientSession(
                        connector=aiohttp.TCPConnector(family=socket.AF_INET)
                    )
                    if attempt < attempts
                    else None
                )
                tasks = [
                    asyncio.create_task(_download_once(None, "direct")),
                ]
                if ipv4_session is not None:
                    tasks.append(
                        asyncio.create_task(
                            _download_once(None, "direct-ipv4", ipv4_session)
                        )
                    )
                route_errors = {}
                try:
                    for completed in asyncio.as_completed(tasks):
                        route_name, data, error_text = await completed
                        if data:
                            for pending in tasks:
                                if not pending.done():
                                    pending.cancel()
                            if route_name == "direct-ipv4":
                                logger.info(
                                    f"结果图下载通过 IPv4 直连优先成功: {safe_log_url}"
                                )
                            return ImageResult(
                                data,
                                img_url,
                                url_expires_at or _image_url_expiry({}, img_url),
                            )
                        route_errors[route_name] = error_text
                finally:
                    for pending in tasks:
                        if not pending.done():
                            pending.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    if ipv4_session is not None:
                        await ipv4_session.close()

                last_error = (
                    route_errors.get("direct")
                    or route_errors.get("direct-ipv4")
                    or "未知下载错误"
                )
                if attempt + 1 < attempts:
                    logger.warning(
                        f"结果图直连/IPv4并发下载失败，准备重试: {safe_log_url} | {route_errors}"
                    )
                    await asyncio.sleep(min(2 * attempt, 5))
        else:
            route_name = "proxy" if proxy else "direct"
            for attempt in range(1, attempts + 1):
                _, data, error_text = await _download_once(proxy, route_name)
                if data:
                    return ImageResult(
                        data,
                        img_url,
                        url_expires_at or _image_url_expiry({}, img_url),
                    )
                last_error = error_text

                if attempt < attempts:
                    await asyncio.sleep(min(2 * attempt, 5))

        logger.error(f"结果图下载失败: {safe_log_url} | {last_error}")
        raise ImageDownloadError(
            f"结果图片下载失败: {last_error}",
            img_url,
            url_expires_at or _image_url_expiry({}, img_url),
        )

    async def call_api(
        self,
        images: List[bytes],
        prompt: str,
        model: str,
        proxy: str = None,
        aspect_ratio: str = None,
        resolution: str = None,
        image_options: Dict | None = None,
    ) -> bytes | ImageBatch | str:
        result = await self._call_api_once(
            images,
            prompt,
            model,
            proxy,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            image_options=image_options,
        )
        artifacts = list(result.images) if isinstance(result, ImageBatch) else [result]
        completed = 0
        for index, artifact in enumerate(artifacts):
            if isinstance(artifact, str):
                for key in self._normalize_keys(self.config.get("api_keys")):
                    artifact = artifact.replace(key, "[redacted]")
                artifacts[index] = artifact
                continue
            if isinstance(artifact, ImageDownloadError):
                completed += 1
                continue
            if not isinstance(artifact, bytes):
                continue

            def verify(raw=artifact):
                try:
                    with PILImage.open(io.BytesIO(raw)) as image:
                        image.load()
                    return True
                except Exception:  # noqa: BLE001
                    return False

            if not await asyncio.to_thread(verify):
                artifacts[index] = (
                    "接口未返回可识别的完整图片，请核对原任务，勿立即重复提交。"
                )
            else:
                completed += 1
        if isinstance(result, (bytes, ImageBatch)):
            track(
                state="completed" if completed else "failed",
                payload={"usage": {"image_count": completed}},
            )
        return ImageBatch(artifacts) if isinstance(result, ImageBatch) else artifacts[0]

    async def _call_api_once(
        self,
        images: List[bytes],
        prompt: str,
        model: str,
        proxy: str = None,
        aspect_ratio: str = None,
        resolution: str = None,
        image_options: Dict | None = None,
    ) -> bytes | ImageBatch | str:
        """核心生成逻辑"""

        self._reset_metrics()
        call_start = asyncio.get_running_loop().time()

        interface_mode = self._get_interface_mode()
        mode = "gemini_official" if interface_mode == "gemini_official" else "generic"

        # 1. 确定 URL
        base = self._get_base_url(interface_mode)

        if not base:
            return "API URL 未配置"

        # 2. 获取 Key
        key = await self.get_key()
        if not key:
            return "无可用 API Key"

        # 3. 构造请求
        headers = {"Content-Type": "application/json"}
        payload = {}
        url = base.rstrip("/")

        default_aspect_ratio = "4:3"
        if images:
            default_aspect_ratio = detect_aspect_ratio_from_image(
                images[0], default_aspect_ratio
            )

        generation_params = resolve_image_generation_params(
            prompt
            if (image_options or {}).get("_infer_prompt_parameters", True)
            else "",
            default_resolution=self.config.get("image_resolution", "1K"),
            default_aspect_ratio=default_aspect_ratio,
            resolution=resolution or (image_options or {}).get("resolution"),
            aspect_ratio=aspect_ratio or (image_options or {}).get("aspect_ratio"),
        )
        logger.info(
            f"图片参数已解析: aspect_ratio={generation_params['aspect_ratio']}, "
            f"resolution={generation_params['resolution']}, size={generation_params['size']}"
        )

        if interface_mode == "openai_response":
            return await self.call_response_api(
                images,
                prompt,
                model,
                key,
                base,
                proxy,
                generation_params=generation_params,
                stream=bool(self.config.get("use_stream", False)),
                image_options=image_options,
            )

        custom_kind = ""
        if interface_mode == "custom_endpoint":
            lower_url = url.lower()
            if "generatecontent" in lower_url:
                custom_kind = "gemini"
                mode = "gemini_official"
            elif "chat/completions" in lower_url:
                custom_kind = "chat"
                mode = "generic"
            else:
                custom_kind = "image"

        if interface_mode == "openai_image" or custom_kind == "image":
            return await self.call_images_api(
                images,
                prompt,
                model,
                key,
                base,
                proxy,
                generation_params=generation_params,
                exact_endpoint=(interface_mode == "custom_endpoint"),
                stream=bool(self.config.get("use_stream", False)),
                image_options=image_options,
            )

        # 画质强化 Prompt
        res_set = generation_params["resolution"]
        final_prompt = (
            f"(Masterpiece, Best Quality, {res_set} Resolution), {prompt}"
            if res_set != "1K"
            else prompt
        )

        if mode == "gemini_official":
            if interface_mode != "custom_endpoint":
                # 无论用户填了域名、v1、v1beta 还是完整接口路径，都先还原为基础地址，
                # 再由 gemini_official 模式统一补全官方 v1beta generateContent 路径。
                url = self._build_gemini_api_url(url, model)
                if self.config.get("use_stream", False):
                    url = url.replace(":generateContent", ":streamGenerateContent")
                    url += "&alt=sse" if "?" in url else "?alt=sse"
                logger.info(f"Gemini API 地址已按接口模式规范化为: {url}")
            headers["x-goog-api-key"] = key

            parts = [{"text": final_prompt}]
            for img in images:
                mime = self.get_mime_type(img)
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": mime,
                            "data": base64.b64encode(img).decode(),
                        }
                    }
                )

            payload = {
                "contents": [{"parts": parts}],
                "generationConfig": {
                    "responseModalities": ["IMAGE"],
                    "imageConfig": {
                        "aspectRatio": generation_params["aspect_ratio"],
                        "imageSize": generation_params["resolution"],
                    },
                },
                "safetySettings": [
                    {"category": c, "threshold": "BLOCK_NONE"}
                    for c in [
                        "HARM_CATEGORY_HARASSMENT",
                        "HARM_CATEGORY_HATE_SPEECH",
                        "HARM_CATEGORY_SEXUALLY_EXPLICIT",
                        "HARM_CATEGORY_DANGEROUS_CONTENT",
                        "HARM_CATEGORY_CIVIC_INTEGRITY",
                    ]
                ],  # 参考: 增加 CIVIC_INTEGRITY
            }
        else:
            # OpenAI / Generic 构造：允许用户只填写 Base URL，自动补全 chat/completions
            url = self._normalize_generic_chat_url(url)
            headers["Authorization"] = f"Bearer {key}"

            content_list = [{"type": "text", "text": final_prompt}]
            for img in images:
                b64 = base64.b64encode(img).decode()
                mime = self.get_mime_type(img)
                content_list.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    }
                )

            msgs = [{"role": "user", "content": content_list}]

            use_stream = bool(self.config.get("use_stream", False))
            pl = {
                "model": model,
                "messages": msgs,
            }
            if use_stream:
                pl["stream"] = True
            payload.update(pl)

            # Chat Completions keeps the official OpenAI request shape.  Some
            # gateways accept Gemini-specific ``modalities``/``image_config``
            # extensions, but those are deliberately confined to their own
            # custom endpoint mode rather than mixed into this protocol.

        for source, target in (
            ("temperature", "temperature"),
            ("top_p", "topP"),
            ("top_k", "topK"),
            ("seed", "seed"),
            ("max_tokens", "maxOutputTokens"),
        ):
            value = (image_options or {}).get(source)
            if value is not None:
                if mode == "gemini_official":
                    payload["generationConfig"][target] = value
                else:
                    payload[source] = value

        # Explicit opt-in for gateways which filter native Gemini SSE pings.
        # Convert before the only paid POST, never after a timeout/partial job.
        gateway_host = urlsplit(normalize_api_root(base)).hostname or ""
        if (
            interface_mode == "gemini_official"
            and self.config.get("use_stream", False)
            and self.config.get("gemini_stream_openai_compat", False)
            and not (
                gateway_host == "googleapis.com"
                or gateway_host.endswith(".googleapis.com")
            )
        ):
            if (image_options or {}).get("top_k") is not None:
                return "OpenAI 网关流式兼容不支持 top_k，请移除此参数或关闭兼容开关；未提交生成请求。"
            config = payload["generationConfig"]
            content = [{"type": "text", "text": final_prompt}]
            for image in images:
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:"
                            + self.get_mime_type(image)
                            + ";base64,"
                            + base64.b64encode(image).decode()
                        },
                    }
                )
            payload = {
                "model": model,
                "stream": True,
                "messages": [{"role": "user", "content": content}],
                "extra_body": {
                    "google": {
                        "image_config": {
                            "aspect_ratio": config["imageConfig"]["aspectRatio"],
                            "image_size": config["imageConfig"]["imageSize"],
                        }
                    }
                },
            }
            for src, dst in (
                ("temperature", "temperature"),
                ("topP", "top_p"),
                ("seed", "seed"),
                ("maxOutputTokens", "max_tokens"),
            ):
                if src in config:
                    payload[dst] = config[src]
            headers.pop("x-goog-api-key", None)
            headers["Authorization"] = f"Bearer {key}"
            url = self._normalize_generic_chat_url(base)
            mode = "generic"

        # 4. 发送请求
        try:
            timeout_val = self.config.get("timeout", 120)
            timeout = aiohttp.ClientTimeout(total=timeout_val)

            # 使用持久化 Session，避免重复的 TCP/SSL 握手开销
            session = await self._get_session()

            candidate_urls = [url]
            if interface_mode == "custom_endpoint":
                candidate_urls = [base.rstrip("/")]
            elif mode == "generic":
                candidate_urls = self._build_candidate_generic_chat_urls(base)

            logger.info(f"Generic API 候选地址: {candidate_urls}")

            resp_text = ""
            last_status = None
            active_url = url

            for idx, candidate_url in enumerate(candidate_urls):
                active_url = candidate_url
                current_proxy = self._get_request_proxy(active_url, proxy)
                track(state="submitted")
                async with session.post(
                    active_url,
                    json=payload,
                    headers=headers,
                    proxy=current_proxy,
                    allow_redirects=False if "x-goog-api-key" in headers else True,
                    timeout=timeout,
                ) as resp:
                    resp_text = await read_api_response(resp)
                    track(raw=resp_text, status=resp.status)
                    last_status = resp.status

                    # 如果返回 HTML，且后面还有候选地址，则继续尝试常见 API 前缀
                    if (
                        resp.status in {404, 405}
                        and "<html" in resp_text.lower()
                        and idx < len(candidate_urls) - 1
                    ):
                        logger.warning(
                            f"Generic API 地址返回了 HTML 页面，尝试下一个候选地址: {candidate_urls[idx + 1]}"
                        )
                        continue

                    if resp.status != 200:
                        try:
                            err_json = json.loads(resp_text)

                            # 兼容标准 OpenAI 错误结构: {"error": {...}}
                            if "error" in err_json:
                                err_msg = json.dumps(
                                    err_json["error"], ensure_ascii=False
                                )

                                if (
                                    interface_mode == "openai_chat"
                                    and resp.status in {400, 404, 405, 422}
                                    and self._should_fallback_to_images_api(
                                        err_msg, bool(images)
                                    )
                                ):
                                    logger.info(
                                        f"模型 {model} 当前错误适合切换到 Images API，自动回退处理"
                                    )
                                    return await self.call_images_api(
                                        images,
                                        prompt,
                                        model,
                                        key,
                                        base,
                                        proxy,
                                        generation_params=generation_params,
                                        stream=bool(
                                            self.config.get("use_stream", False)
                                        ),
                                        image_options=image_options,
                                    )

                                return f"API Error {resp.status}: {err_msg} | URL: {active_url}"

                            # 兼容顶层直接报错结构: {"message": "...", "type": "...", "code": "..."}
                            if any(
                                k in err_json
                                for k in ["message", "type", "code", "param"]
                            ):
                                err_msg = json.dumps(err_json, ensure_ascii=False)

                                if (
                                    interface_mode == "openai_chat"
                                    and resp.status in {400, 404, 405, 422}
                                    and self._should_fallback_to_images_api(
                                        err_msg, bool(images)
                                    )
                                ):
                                    logger.info(
                                        f"模型 {model} 返回顶层错误结构，自动回退到 Images API"
                                    )
                                    return await self.call_images_api(
                                        images,
                                        prompt,
                                        model,
                                        key,
                                        base,
                                        proxy,
                                        generation_params=generation_params,
                                        stream=bool(
                                            self.config.get("use_stream", False)
                                        ),
                                        image_options=image_options,
                                    )

                                return f"API Error {resp.status}: {err_msg} | URL: {active_url}"
                        except (ValueError, TypeError, KeyError, AttributeError):
                            pass

                        if "<html" in resp_text.lower():
                            if mode == "generic":
                                return (
                                    f"HTTP {resp.status}: 服务端返回了网页而非数据。当前尝试地址: {active_url}。\n"
                                    f"请填写 API 基础地址，而不是网站首页。例如应填写接口所在前缀，如 https://域名/api 或 https://域名/openai。"
                                )
                            return f"HTTP {resp.status}: 服务端返回了网页而非数据，请检查URL配置。"

                        if (
                            interface_mode == "openai_chat"
                            and resp.status in {400, 404, 405, 422}
                            and self._should_fallback_to_images_api(
                                resp_text, bool(images)
                            )
                        ):
                            logger.info(
                                f"模型 {model} 当前错误适合切换到 Images API，自动回退处理"
                            )
                            return await self.call_images_api(
                                images,
                                prompt,
                                model,
                                key,
                                base,
                                proxy,
                                generation_params=generation_params,
                                stream=bool(self.config.get("use_stream", False)),
                                image_options=image_options,
                            )

                        return (
                            f"HTTP {resp.status}: {resp_text[:200]} | URL: {active_url}"
                        )

                    # 命中成功候选地址，跳出循环
                    url = active_url
                    break

            if last_status is not None and last_status != 200:
                return f"HTTP {last_status}: {resp_text[:200]} | URL: {active_url}"

            try:
                res_data = json.loads(resp_text)
            except json.JSONDecodeError:
                # 兼容：处理被强制流式返回的情况 (SSE format)
                if mode == "gemini_official":
                    res_data = self._parse_gemini_stream_response(resp_text)
                    if res_data is None:
                        return f"数据解析失败: Gemini 流式响应无法解析. 内容: {resp_text[:100]}..."
                elif "data:" in resp_text:
                    full_content = ""
                    tool_calls_buffer = {}  # {index: "arguments"}

                    lines = resp_text.splitlines()
                    valid_stream = False
                    extracted_images = []
                    extracted_data_arr = []
                    extracted_urls = []

                    for line in lines:
                        line = line.strip()
                        if line.startswith("data:"):
                            chunk_str = line[5:].strip()
                            if not chunk_str or chunk_str == "[DONE]":
                                continue
                            try:
                                chunk = json.loads(chunk_str)
                                if not isinstance(chunk, dict):
                                    continue
                                valid_stream = True
                                choices = chunk.get("choices")
                                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                                    delta = choices[0].get("delta")
                                    if isinstance(delta, dict):
                                        d_content = delta.get("content")
                                        if isinstance(d_content, str):
                                            full_content += d_content
                                        elif isinstance(d_content, list):
                                            for part in d_content:
                                                if isinstance(part, dict):
                                                    if isinstance(part.get("text"), str):
                                                        full_content += part["text"]
                                                    iu = part.get("image_url")
                                                    if isinstance(iu, str) and iu.strip():
                                                        extracted_urls.append(iu.strip())
                                                    elif isinstance(iu, dict) and isinstance(iu.get("url"), str) and iu["url"].strip():
                                                        extracted_urls.append(iu["url"].strip())

                                        if isinstance(delta.get("tool_calls"), list):
                                            for tc in delta["tool_calls"]:
                                                if not isinstance(tc, dict):
                                                    continue
                                                idx = tc.get("index", 0)
                                                if idx not in tool_calls_buffer:
                                                    tool_calls_buffer[idx] = ""
                                                func = tc.get("function")
                                                if isinstance(func, dict) and isinstance(func.get("arguments"), str):
                                                    tool_calls_buffer[idx] += func["arguments"]

                                        if isinstance(delta.get("images"), list):
                                            extracted_images.extend(delta["images"])
                                        if isinstance(delta.get("data"), list):
                                            extracted_data_arr.extend(delta["data"])
                                        if "image_url" in delta:
                                            image_url = delta["image_url"]
                                            if isinstance(image_url, str) and image_url.strip():
                                                extracted_urls.append(image_url.strip())
                                            elif isinstance(image_url, dict) and isinstance(image_url.get("url"), str) and image_url["url"].strip():
                                                extracted_urls.append(image_url["url"].strip())
                                        if isinstance(delta.get("url"), str) and delta["url"].strip():
                                            extracted_urls.append(delta["url"].strip())

                                if isinstance(chunk.get("images"), list):
                                    extracted_images.extend(chunk["images"])
                                if isinstance(chunk.get("data"), list):
                                    extracted_data_arr.extend(chunk["data"])
                                if "image_url" in chunk:
                                    image_url = chunk["image_url"]
                                    if isinstance(image_url, str) and image_url.strip():
                                        extracted_urls.append(image_url.strip())
                                    elif isinstance(image_url, dict) and isinstance(image_url.get("url"), str) and image_url["url"].strip():
                                        extracted_urls.append(image_url["url"].strip())
                                if isinstance(chunk.get("url"), str) and chunk["url"].strip():
                                    extracted_urls.append(chunk["url"].strip())
                            except Exception:  # noqa: BLE001
                                pass

                    if valid_stream:
                        msg_obj = {"content": full_content, "role": "assistant"}

                        if tool_calls_buffer:
                            msg_obj["tool_calls"] = []
                            for idx in sorted(tool_calls_buffer.keys()):
                                msg_obj["tool_calls"].append(
                                    {"function": {"arguments": tool_calls_buffer[idx]}}
                                )

                        if extracted_images:
                            msg_obj["images"] = extracted_images
                        if extracted_urls:
                            msg_obj["images"] = msg_obj.get("images", [])
                            msg_obj["images"].extend(extracted_urls)

                        res_data = {
                            "choices": [{"message": msg_obj, "finish_reason": "stop"}]
                        }
                        if extracted_data_arr:
                            res_data["data"] = extracted_data_arr

                        if (
                            not full_content
                            and not tool_calls_buffer
                            and not extracted_images
                            and not extracted_data_arr
                            and not extracted_urls
                        ):
                            for line in lines:
                                if '"error"' in line:
                                    try:
                                        chunk = json.loads(
                                            line.lstrip()[5:].strip()
                                            if line.lstrip().startswith("data:")
                                            else line.strip()
                                        )
                                        if isinstance(chunk, dict) and chunk.get("error"):
                                            return json.dumps(
                                                chunk["error"], ensure_ascii=False
                                            )
                                    except Exception:  # noqa: BLE001
                                        pass
                    else:
                        return f"数据解析失败: 看起来是流式数据但无法解析. 内容: {resp_text[:100]}..."
                else:
                    b64_match = re.search(
                        r"(data:image\/[\w\-\+\.]+(?:;base64)?,[\w\-\+\/=\s]{100,})",
                        resp_text,
                    )
                    if b64_match:
                        logger.warning(
                            "在非JSON/非标准流解析失败分支中找到了base64，已挽救"
                        )
                        img_url = (
                            b64_match.group(1)
                            .replace("\\n", "")
                            .replace("\\r", "")
                            .replace(" ", "")
                            .replace("\\", "")
                        )
                        if img_url.startswith("data:"):
                            try:
                                return _decode_base64_image(img_url.split(",", 1)[-1])
                            except ValueError:
                                pass

                    pure_b64_match = re.search(
                        r'"([A-Za-z0-9+/]{1000,}={0,2})"', resp_text
                    )
                    if pure_b64_match:
                        logger.warning(
                            "在非JSON/非标准流解析失败分支中找到了纯base64，已挽救"
                        )
                        try:
                            return _decode_base64_image(pure_b64_match.group(1))
                        except ValueError:
                            pass

                    return f"数据解析失败: 返回内容不是 JSON. 内容: {resp_text[:100]}... | URL: {redact_url_for_log(active_url)}"

            if not isinstance(res_data, dict):
                return f"数据解析失败: 返回内容不是 JSON 对象. 内容: {resp_text[:100]}..."

            if res_data.get("error"):
                track(state="failed")
                return json.dumps(res_data["error"], ensure_ascii=False)

            sources = self.extract_image_urls(res_data)
            if len(sources) > 1:
                return await self._load_image_results(sources, res_data, proxy, base)

            img_url = sources[0] if sources else self.extract_image_url(res_data)

            # 终极 fallback，检查是否是那种直接放在外层的 tool_calls / images 遗漏
            if not img_url:
                raw_str = str(res_data)
                b64_match = re.search(
                    r"(data:image\/[\w\-\+\.]+(?:;base64)?,[\w\-\+\/=\s]{100,})",
                    raw_str,
                )
                if b64_match:
                    logger.warning("在报错分支的终极fallback中找到了base64，已挽救")
                    img_url = (
                        b64_match.group(1)
                        .replace("\\n", "")
                        .replace("\\r", "")
                        .replace(" ", "")
                        .replace("\\", "")
                    )

            if not img_url:
                raw_str = str(res_data)
                pure_b64_match = re.search(r'"([A-Za-z0-9+/]{1000,}={0,2})"', raw_str)
                if pure_b64_match:
                    logger.warning("在报错分支的终极fallback中找到了纯base64，已挽救")
                    img_url = f"data:image/png;base64,{pure_b64_match.group(1)}"

            if not img_url:
                raw_resp_b64_match = re.search(
                    r"(data:image\/[\w\-\+\.]+(?:;base64)?,[\w\-\+\/=\s]{100,})",
                    resp_text,
                )
                if raw_resp_b64_match:
                    logger.warning("在原始流响应中找到了base64，已挽救")
                    img_url = (
                        raw_resp_b64_match.group(1)
                        .replace("\\n", "")
                        .replace("\\r", "")
                        .replace(" ", "")
                        .replace("\\", "")
                    )

            if not img_url:
                # Gemini 特殊错误诊断 (原生 API)
                if "candidates" in res_data and res_data["candidates"]:
                    cand = res_data["candidates"][0]
                    finish_reason = cand.get("finishReason", "UNKNOWN")

                    if finish_reason not in ["STOP", "MAX_TOKENS"]:
                        return f"生成被终止，原因: {finish_reason} (通常是安全过滤导致)"

                    content_obj = cand.get("content") or {}
                    parts = content_obj.get("parts")
                    if not parts:
                        cand_str = json.dumps(cand, ensure_ascii=False)
                        logger.warning(f"Gemini API returned empty parts: {cand_str}")
                        return f"模型响应为空 (finishReason={finish_reason})。请确认使用的模型 ({model}) 是否支持生图，或者 Prompt 是否触发了隐性过滤。\nRaw: {cand_str[:100]}..."
                    else:
                        texts = [p.get("text", "") for p in parts if "text" in p]
                        if texts:
                            text_msg = "\n".join(texts).strip()
                            if text_msg:
                                return text_msg

                # OpenAI 格式错误诊断 (兼容 API)
                if (
                    "choices" in res_data
                    and isinstance(res_data["choices"], list)
                    and len(res_data["choices"]) > 0
                ):
                    choice = res_data["choices"][0]
                    finish_reason = choice.get("finish_reason", "UNKNOWN")
                    msg = choice.get("message", {})
                    content = msg.get("content")
                    has_tools = "tool_calls" in msg and bool(msg["tool_calls"])

                    if content is None and not has_tools:
                        refusal = msg.get("refusal")
                        if refusal:
                            return f"生成请求被拒绝: {refusal}"

                        choice_str = json.dumps(choice, ensure_ascii=False)
                        logger.warning(f"OpenAI API content is None: {choice_str}")
                        return f"API 返回内容为空。finish_reason: {finish_reason}。\nDEBUG: {choice_str[:200]}..."

                    if (
                        isinstance(content, str)
                        and not content.strip()
                        and not has_tools
                    ):
                        if finish_reason == "content_filter":
                            return "❌ 生成被拦截: 触发了安全过滤 (content_filter)。建议修改 Prompt 或重试。"

                        if (
                            "data:image/" in resp_text
                            or '"images"' in resp_text
                            or '"image_url"' in resp_text
                            or '"url"' in resp_text
                        ):
                            logger.warning(
                                "检测到空文本响应，但原始响应中仍包含疑似图片字段，已跳过空字符串误报"
                            )
                        else:
                            return f"API 返回内容为空字符串。finish_reason: {finish_reason}。"

                    if isinstance(content, str) and content.strip():
                        return content.strip()

                    if has_tools:
                        return "API返回了工具调用但无法解析出图片。请重试或检查接口。"

                return f"API请求成功但未找到图片数据。Raw: {str(res_data)[:300]}..."

            # 如果是 Base64 直接返回 Bytes
            if img_url.startswith("data:"):
                self._last_metrics = {
                    "upstream_duration": asyncio.get_running_loop().time() - call_start,
                    "download_duration": 0.0,
                    "total_duration": asyncio.get_running_loop().time() - call_start,
                    "download_route": "inline-base64",
                }
                try:
                    return _decode_base64_image(img_url.split(",", 1)[-1])
                except ValueError:
                    return "接口返回了无法解码的图片数据。"

            # 如果是 URL，需要再次下载（增加重试与容错，避免外链偶发失败）
            upstream_duration = asyncio.get_running_loop().time() - call_start
            result = await self._download_result_image(
                img_url, proxy, base, _image_url_expiry(res_data, img_url)
            )
            total_duration = asyncio.get_running_loop().time() - call_start
            self._last_metrics = {
                "upstream_duration": upstream_duration,
                "download_duration": float(
                    self._last_download_metrics.get("download_duration", 0.0) or 0.0
                ),
                "total_duration": total_duration,
                "download_route": self._last_download_metrics.get(
                    "download_route", "url-download"
                )
                or "url-download",
            }
            return result

        except UnsafeUrlError as exc:
            track(state="failed")
            return str(exc)
        except ImageDownloadError:
            raise
        except asyncio.TimeoutError:
            logger.error(f"API Call Timeout after {timeout_val}s")
            self._last_metrics["total_duration"] = (
                asyncio.get_running_loop().time() - call_start
            )
            return f"请求超时 ({timeout_val}s)，请稍后再试或检查网络。"

        except Exception as e:
            import traceback

            logger.error(f"API Call Error: {traceback.format_exc()}")
            self._last_metrics["total_duration"] = (
                asyncio.get_running_loop().time() - call_start
            )

            err_msg = str(e)
            if not err_msg:
                err_msg = type(e).__name__

            return f"系统错误: {err_msg}"
