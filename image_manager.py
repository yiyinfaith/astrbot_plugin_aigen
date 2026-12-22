import io
import asyncio
import aiohttp
import base64
import re
import inspect
from typing import List, Optional
from pathlib import Path
from PIL import Image as PILImage
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import At, Image, Reply
from astrbot.api import logger
from contextvars import ContextVar
from urllib.parse import urljoin

from .utils import (
    MAX_IMAGE_BYTES,
    PublicResolver,
    ensure_public_url,
    read_image_response,
)
from .config_manager import MEDIA_ATTEMPTS

# Set while loading an image URL typed by a user, which must stay on the internet.
# The dict records why a URL was rejected so the user can be told.
_PUBLIC_ONLY: ContextVar[dict | None] = ContextVar("aigen_public_only", default=None)


class UnsafeImageUrlError(ValueError):
    """A user-supplied image URL was refused for safety reasons."""


class ImageManager:
    def __init__(self, config: dict):
        self.proxy = config.get("proxy_url") if config.get("use_proxy") else None
        self.max_retries = MEDIA_ATTEMPTS - 1
        self.timeout = config.get("timeout", 60)

    async def _download_image(
        self, url: str, timeout: Optional[int] = None
    ) -> bytes | None:
        """通用下载逻辑"""
        state = _PUBLIC_ONLY.get()
        if state is not None:
            return await self._download_public_image(url, timeout, state)
        for i in range(self.max_retries + 1):
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        url, proxy=self.proxy, timeout=timeout or self.timeout
                    ) as resp:
                        resp.raise_for_status()
                        return await read_image_response(resp)
            except ValueError:
                return None
            except Exception:
                if i < self.max_retries:
                    await asyncio.sleep(1)
        return None

    async def _download_public_image(
        self, url: str, timeout: Optional[int], state: dict
    ) -> bytes | None:
        """Download a user-typed URL, re-checking every redirect hop.

        Without a proxy the connector also filters resolved addresses, so a
        hostname cannot switch to a private IP between the check and connect.
        """
        for i in range(self.max_retries + 1):
            resolver = None if self.proxy else PublicResolver()
            try:
                connector = (
                    aiohttp.TCPConnector(resolver=resolver) if resolver else None
                )
                async with aiohttp.ClientSession(connector=connector) as session:
                    current = url
                    for _hop in range(6):
                        try:
                            await ensure_public_url(current, proxied=bool(self.proxy))
                        except ValueError as exc:
                            state["rejected"] = str(exc)
                            return None
                        async with session.get(
                            current,
                            proxy=self.proxy,
                            timeout=timeout or self.timeout,
                            allow_redirects=False,
                        ) as resp:
                            location = resp.headers.get("Location")
                            if resp.status in {301, 302, 303, 307, 308} and location:
                                current = urljoin(current, location)
                                continue
                            resp.raise_for_status()
                            return await read_image_response(resp)
                    state["rejected"] = "图片链接重定向次数过多。"
                    return None
            except ValueError as exc:
                state["rejected"] = str(exc)
                logger.warning("User image URL rejected: %s", exc)
                return None
            except Exception:
                if i < self.max_retries:
                    await asyncio.sleep(1)
            finally:
                if resolver is not None:
                    await resolver.close()
        return None

    async def load_user_url(self, src: str) -> bytes | None:
        """Load an image URL from message text with private addresses blocked.

        Raises:
            UnsafeImageUrlError: If the URL or a redirect points somewhere unsafe.
        """
        state: dict = {}
        token = _PUBLIC_ONLY.set(state)
        try:
            data = await self.load_bytes(src)
        finally:
            _PUBLIC_ONLY.reset(token)
        if data is None and state.get("rejected"):
            raise UnsafeImageUrlError(state["rejected"])
        return data

    def _optimize_output_image_sync(self, raw: bytes) -> bytes:
        """对结果图做更积极的发送前压缩，降低平台上传耗时。"""
        if not raw or len(raw) < 700_000:
            return raw

        try:
            with PILImage.open(io.BytesIO(raw)) as img:
                working = img.copy()
                width, height = working.size

                # 更积极地下采样，优先缩短上传时间
                max_side = 1600 if len(raw) < 3_000_000 else 1280
                if width > max_side or height > max_side:
                    working.thumbnail((max_side, max_side), PILImage.Resampling.LANCZOS)

                # 判断是否真的需要透明通道
                has_alpha_band = "A" in working.getbands()
                needs_alpha = False
                if has_alpha_band:
                    try:
                        alpha = working.getchannel("A")
                        alpha_min, alpha_max = alpha.getextrema()
                        needs_alpha = alpha_min < 255 or alpha_max < 255
                    except Exception:
                        needs_alpha = True

                candidates = []

                # 候选1：如果不需要透明，优先转 JPEG
                if not needs_alpha:
                    rgb = working.convert("RGB")
                    for quality in (85, 78, 72):
                        out = io.BytesIO()
                        rgb.save(
                            out,
                            format="JPEG",
                            quality=quality,
                            optimize=True,
                            progressive=True,
                            subsampling=1 if quality >= 80 else 2,
                        )
                        candidates.append(("JPEG", quality, out.getvalue()))
                else:
                    # 候选2：保留透明时，尽量压缩 PNG
                    rgba = working.convert("RGBA")
                    for compress_level in (9,):
                        out = io.BytesIO()
                        rgba.save(
                            out,
                            format="PNG",
                            optimize=True,
                            compress_level=compress_level,
                        )
                        candidates.append(("PNG", compress_level, out.getvalue()))

                if not candidates:
                    return raw

                # 先取最小候选
                best_format, best_level, best_data = min(
                    candidates, key=lambda x: len(x[2])
                )

                # 如果仍然偏大，再做一次更强缩放兜底
                target_limit = 900_000
                if len(best_data) > target_limit:
                    fallback = working.copy()
                    fallback.thumbnail((1280, 1280), PILImage.Resampling.LANCZOS)

                    if not needs_alpha:
                        fallback = fallback.convert("RGB")
                        out = io.BytesIO()
                        fallback.save(
                            out,
                            format="JPEG",
                            quality=68,
                            optimize=True,
                            progressive=True,
                            subsampling=2,
                        )
                        best_format, best_level, best_data = "JPEG", 68, out.getvalue()
                    else:
                        out = io.BytesIO()
                        fallback.convert("RGBA").save(
                            out,
                            format="PNG",
                            optimize=True,
                            compress_level=9,
                        )
                        best_format, best_level, best_data = "PNG", 9, out.getvalue()

                if best_data and len(best_data) < len(raw):
                    logger.info(
                        f"结果图发送前已压缩: {len(raw) / 1024:.1f}KB -> {len(best_data) / 1024:.1f}KB "
                        f"| format={best_format} level={best_level}"
                    )
                    return best_data
        except Exception as e:
            logger.warning(f"Output image optimize failed: {e}")

        return raw

    async def optimize_output_image(self, raw: bytes) -> bytes:
        return await asyncio.to_thread(self._optimize_output_image_sync, raw)

    def _extract_first_frame_sync(self, raw: bytes) -> bytes | None:
        """(同步) 提取第一帧、转PNG并压缩"""
        try:
            with PILImage.open(io.BytesIO(raw)) as img:
                # 统一转换为 RGBA PNG，解决很多兼容性问题
                if getattr(img, "is_animated", False):
                    img.seek(0)
                img_conv = img.convert("RGBA")

                # [新增] 限制最大边长为 1568 (Gemini/OpenAI Pro Vision 推荐值)
                # 超过此尺寸只会增加 Tokens 消耗和延迟，对生成质量帮助不大
                max_side = 1568
                w, h = img_conv.size
                if w > max_side or h > max_side:
                    ratio = min(max_side / w, max_side / h)
                    new_size = (max(1, int(w * ratio)), max(1, int(h * ratio)))
                    img_conv = img_conv.resize(new_size, PILImage.Resampling.LANCZOS)

                out = io.BytesIO()
                # 使用 PNG 压缩优化 (optimize=True 比较耗时，为了速度改为 False，仅依靠Resize减小体积)
                img_conv.save(out, format="PNG")
                return out.getvalue()
        except Exception as e:
            logger.warning(f"Image conversion/resize failed: {e}")
            return None

    def _is_avatar_source(self, src: str) -> bool:
        """判断一个来源是否明显是平台头像，而不是用户主动发送的图片"""
        if src is None:
            return False

        try:
            text = str(src).strip().lower()
        except Exception:
            return False

        if not text:
            return False

        avatar_keywords = [
            "qlogo.cn",
            "q1.qlogo.cn",
            "q2.qlogo.cn",
            "q3.qlogo.cn",
            "q4.qlogo.cn",
            "thirdqq.qlogo.cn",
            "headimg",
            "/avatar",
            "useravatar",
            "getavatar",
        ]
        return any(keyword in text for keyword in avatar_keywords)

    def _is_probably_valid_source(self, src: str) -> bool:
        """判断一个图片来源字符串是否值得继续尝试加载"""
        if src is None:
            return False

        try:
            src = str(src).strip()
        except Exception:
            return False

        if not src:
            return False

        if self._is_avatar_source(src):
            return False

        lower = src.lower()
        if lower.startswith(("http://", "https://", "base64://", "data:image/")):
            return True

        if lower.startswith("file://"):
            from .video_api_manager import local_media_path

            try:
                return local_media_path(src).is_file()
            except Exception:
                return False

        if len(src) < 512:
            try:
                return Path(src).is_file()
            except Exception:
                return False

        return False

    async def _resolve_bot_for_context(self, context):
        """兼容不同 AstrBot 版本的 Context/Bot 获取方式"""
        if not context:
            return None

        candidate_attrs = [
            "get_bot",
            "get_robot",
            "get_adapter",
            "get_client",
            "bot",
            "robot",
            "adapter",
            "client",
        ]

        for attr_name in candidate_attrs:
            if not hasattr(context, attr_name):
                continue

            try:
                target = getattr(context, attr_name)
                value = target() if callable(target) else target
                if inspect.isawaitable(value):
                    value = await value
                if value:
                    return value
            except Exception:
                continue

        return None

    async def _fetch_reply_components(self, context, reply_id) -> list:
        """尝试从上下文/机器人中获取被回复消息的组件列表"""
        if not context or not reply_id:
            return []

        bot = await self._resolve_bot_for_context(context)
        if not bot:
            return []

        action = getattr(bot, "call_action", None) or getattr(
            getattr(bot, "api", None), "call_action", None
        )
        if callable(action):
            try:
                msg_id = int(reply_id) if str(reply_id).lstrip("-").isdigit() else reply_id
                payload = await action("get_msg", message_id=msg_id)
                payload = (
                    payload.get("data")
                    if isinstance(payload, dict) and isinstance(payload.get("data"), dict)
                    else (payload if isinstance(payload, dict) else {})
                )
                from astrbot.api import message_components

                components = []
                for item in payload.get("message", []) or []:
                    if not isinstance(item, dict):
                        continue
                    seg_type = item.get("type")
                    cls = getattr(
                        message_components,
                        {
                            "image": "Image",
                            "record": "Record",
                            "video": "Video",
                            "file": "File",
                            "text": "Plain",
                            "at": "At",
                            "reply": "Reply",
                        }.get(seg_type, ""),
                        None,
                    )
                    if not cls:
                        continue
                    data = item.get("data") if isinstance(item.get("data"), dict) else {}
                    try:
                        if seg_type == "file":
                            file_id = data.get("file_id") or data.get("id")
                            url = str(data.get("url") or "")
                            if not url and file_id:
                                actions = [("get_file", {"file_id": file_id})]
                                group_id = getattr(
                                    context, "get_group_id", lambda: ""
                                )()
                                if group_id:
                                    actions.append(
                                        (
                                            "get_group_file_url",
                                            {
                                                "group_id": int(group_id)
                                                if str(group_id).isdigit()
                                                else group_id,
                                                "file_id": file_id,
                                            },
                                        )
                                    )
                                else:
                                    actions.append(
                                        ("get_private_file_url", {"file_id": file_id})
                                    )
                                for name, params in actions:
                                    try:
                                        result = await action(name, **params)
                                        result = (
                                            result.get("data")
                                            if isinstance(result, dict)
                                            and isinstance(result.get("data"), dict)
                                            else (
                                                result if isinstance(result, dict) else {}
                                            )
                                        )
                                        candidate = (
                                            result.get("url")
                                            or result.get("file")
                                            or ""
                                        )
                                        if candidate:
                                            url = str(candidate)
                                            break
                                    except Exception as exc:  # noqa: BLE001
                                        logger.debug(
                                            "Quoted file lookup failed: %s", exc
                                        )
                            components.append(
                                cls(
                                    name=data.get("name")
                                    or data.get("file_name")
                                    or data.get("file")
                                    or "file",
                                    url=url
                                    if url.startswith(("http://", "https://"))
                                    else "",
                                    file=""
                                    if url.startswith(("http://", "https://"))
                                    else (
                                        url or data.get("file") or str(file_id or "")
                                    ),
                                )
                            )
                        else:
                            try:
                                sig = inspect.signature(cls.__init__)
                                has_var_kw = any(
                                    p.kind == inspect.Parameter.VAR_KEYWORD
                                    for p in sig.parameters.values()
                                )
                                filtered = (
                                    data
                                    if has_var_kw
                                    else {
                                        k: v
                                        for k, v in data.items()
                                        if k in sig.parameters
                                    }
                                )
                                components.append(cls(**filtered))
                            except (ValueError, TypeError):
                                components.append(cls(**data))
                    except Exception as seg_exc:  # noqa: BLE001
                        logger.debug(
                            "Skipped OneBot segment type=%s: %s", seg_type, seg_exc
                        )
                return components
            except Exception as exc:
                logger.debug("Could not fetch OneBot quoted media: %s", exc)

        for method_name in (
            "get_message",
            "fetch_message",
            "get_msg",
            "get_reply_message",
        ):
            if not hasattr(bot, method_name):
                continue

            try:
                method = getattr(bot, method_name)
                result = method(reply_id)
                if inspect.isawaitable(result):
                    result = await result

                if not result:
                    continue

                if hasattr(result, "message_obj") and hasattr(
                    result.message_obj, "message"
                ):
                    return list(result.message_obj.message)
                if hasattr(result, "message"):
                    return list(result.message)
                if isinstance(result, list):
                    return result
            except Exception:
                continue

        return []

    @staticmethod
    def _image_component_source(segment) -> str:
        """Read an image URL while avoiding the async File.file downloader."""
        if type(segment).__name__ == "File":
            values = (getattr(segment, "url", ""), getattr(segment, "file_", ""))
        else:
            values = (
                getattr(segment, "url", ""),
                getattr(segment, "file", ""),
                getattr(segment, "path", ""),
            )
        return next((str(value).strip() for value in values if value), "")

    @classmethod
    def _is_image_component(cls, segment) -> bool:
        if isinstance(segment, Image):
            return True
        if type(segment).__name__ != "File":
            return False
        values = [
            getattr(segment, "name", ""),
            getattr(segment, "content_type", ""),
            getattr(segment, "mime_type", ""),
            cls._image_component_source(segment),
        ]
        return any(
            "image/" in str(value or "").lower()
            or re.search(
                r"\.(?:jpg|jpeg|png|gif|webp|bmp|avif)(?:[?#]|$)",
                str(value or "").lower(),
            )
            for value in values
        )

    async def _quoted_image_sources(self, event, reply, strict=False) -> list[str]:
        """Resolve quoted image tokens to URLs or AstrBot cache paths.

        Args:
            event: Incoming platform event used for media lookups.
            reply: Quoted message component.
            strict: Whether every extracted image must resolve successfully.

        Returns:
            Usable quoted image sources.

        Raises:
            ValueError: If a quoted image is unreadable in strict mode.
        """
        try:
            from astrbot.core.utils.quoted_message.image_resolver import ImageResolver
            from astrbot.core.utils.quoted_message_parser import (
                extract_quoted_message_images,
            )
        except (ImportError, ModuleNotFoundError):
            return []
        try:
            refs = list(await extract_quoted_message_images(event, reply))
            resolver = ImageResolver(event)
            if strict:
                sources = []
                # The host deduplicates batches, which would hide partial
                # failures or collapse distinct references to the same image.
                for ref in refs:
                    resolved = await resolver.resolve_for_llm([ref])
                    resolved = [
                        str(value).strip() for value in resolved if str(value).strip()
                    ]
                    if not resolved:
                        raise ValueError(
                            "有引用图片无法解析，请重新发送图片；未提交生成任务。"
                        )
                    sources.extend(resolved)
                return sources
            resolved = await resolver.resolve_for_llm(refs)
            return [str(ref).strip() for ref in resolved if str(ref).strip()]
        except ValueError:
            if strict:
                raise
            return []
        except Exception as exc:  # noqa: BLE001
            logger.debug("Quoted image URL resolution failed: %s", exc)
            return []

    async def _resolve_image_source(self, event, source: str) -> str:
        """Resolve QQ image/file identifiers to URLs or local cache paths.

        AstrBot's OneBot image resolver handles the several identifier shapes
        used by QQ (``file``, ``file_id``, ``id`` and bare tokens).  Reusing it
        for current-message components is important: quoted images already go
        through this resolver, while a directly sent image may expose only a
        token in ``Image.file``.
        """
        source = str(source or "").strip()
        if not source:
            return ""
        if source.startswith(("http://", "https://", "data:", "base64://", "file://")):
            return source
        try:
            if Path(source).is_file():
                return source
        except OSError:
            pass
        try:
            from astrbot.core.utils.quoted_message.image_resolver import ImageResolver

            resolved = await ImageResolver(event).resolve_for_llm([source])
            if resolved:
                return str(resolved[0]).strip()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Current image URL resolution failed: %s", exc)
        return ""

    async def extract_image_sources_from_event(
        self,
        event: AstrMessageEvent,
        ignore_id: str | None = None,
        context=None,
        include_at_avatar: bool = True,
        max_images: int | None = None,
        include_sender_avatar: bool = False,
        strict: bool = False,
        preserve_duplicates: bool = False,
    ) -> list[str]:
        """Collect usable image sources from components and quoted messages."""
        quoted: list[str] = []
        message: list[str] = []
        at_images: list[str] = []
        ordered: list[str] = []
        at_users: set[str] = set()
        seen_image_component = False
        ignore_id = str(ignore_id or "").strip()

        def add(target: list[str], source: str):
            source = str(source or "").strip()
            if source and (preserve_duplicates or source not in target):
                target.append(source)
                if preserve_duplicates or source not in ordered:
                    ordered.append(source)

        def add_at(user_id):
            qq = str(user_id or "").strip()
            if not qq or qq == ignore_id or qq in at_users or not include_at_avatar:
                return
            at_users.add(qq)
            add(at_images, f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640")

        async def collect(chain):
            nonlocal seen_image_component
            for seg in chain:
                if isinstance(seg, Reply):
                    found = False
                    nested = getattr(seg, "chain", None) or []
                    for child in nested:
                        if self._is_image_component(child):
                            seen_image_component = True
                            source = await self._resolve_image_source(
                                event, self._image_component_source(child)
                            )
                            if source:
                                add(quoted, source)
                                found = True
                            elif strict:
                                raise ValueError(
                                    "有参考图片无法解析，请重新发送图片；未提交生成任务。"
                                )
                        elif isinstance(child, At):
                            add_at(getattr(child, "qq", getattr(child, "user_id", "")))
                    if not found:
                        for source in await self._quoted_image_sources(
                            event, seg, strict=strict
                        ):
                            add(quoted, source)
                            found = True
                    if not found and context and getattr(seg, "id", None):
                        try:
                            components = await self._fetch_reply_components(
                                context, seg.id
                            )
                            for child in components:
                                if self._is_image_component(child):
                                    seen_image_component = True
                                    source = await self._resolve_image_source(
                                        event, self._image_component_source(child)
                                    )
                                    if source:
                                        add(quoted, source)
                                    elif strict:
                                        raise ValueError(
                                            "有引用图片无法解析，请重新发送图片；未提交生成任务。"
                                        )
                        except ValueError:
                            if strict:
                                raise
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("Quoted image component fetch failed: %s", exc)
                elif self._is_image_component(seg):
                    seen_image_component = True
                    source = await self._resolve_image_source(
                        event, self._image_component_source(seg)
                    )
                    if source:
                        add(message, source)
                    elif strict:
                        raise ValueError(
                            "有参考图片无法解析，请重新发送图片；未提交生成任务。"
                        )
                elif isinstance(seg, At):
                    add_at(getattr(seg, "qq", getattr(seg, "user_id", "")))

        await collect(self._event_chain(event))
        if max_images == 1:
            for bucket in (quoted, message, at_images):
                if bucket:
                    return bucket[:1]
            if strict and seen_image_component:
                raise ValueError(
                    "参考图片或 @头像读取失败，请检查媒体是否可访问；未提交生成任务。"
                )
            if include_sender_avatar:
                sender_id = str(event.get_sender_id() or "").strip()
                if sender_id:
                    return [f"https://q1.qlogo.cn/g?b=qq&nk={sender_id}&s=640"]
            return []
        result = ordered
        if max_images is not None and max_images > 0:
            result = result[:max_images]
        if strict and not result and seen_image_component:
            raise ValueError(
                "参考图片或 @头像读取失败，请检查媒体是否可访问；未提交生成任务。"
            )
        return result

    @staticmethod
    def _event_chain(event: AstrMessageEvent) -> list:
        """Read the message chain through the current AstrBot event API."""
        getter = getattr(event, "get_messages", None)
        if callable(getter):
            try:
                messages = getter()
                if messages is not None:
                    return list(messages)
            except (AttributeError, TypeError, RuntimeError, ValueError) as exc:
                logger.debug("Could not read event message chain: %s", exc)
        message_obj = getattr(event, "message_obj", None)
        messages = getattr(message_obj, "message", None)
        return list(messages or [])

    async def _load_quoted_image_refs(
        self, event: AstrMessageEvent, reply: Reply
    ) -> list[bytes]:
        """Resolve quoted-message image references using AstrBot's utilities.

        Newer AstrBot adapters intentionally leave ``Reply.chain`` empty.  The
        quoted-message parser and ``MediaResolver`` are the supported fallback;
        older installations simply return no references and use the existing
        context/bot fetch path below.
        """
        try:
            from astrbot.core.utils.media_utils import MediaResolver
            from astrbot.core.utils.quoted_message.image_resolver import ImageResolver
            from astrbot.core.utils.quoted_message_parser import (
                extract_quoted_message_images,
            )
        except (ImportError, ModuleNotFoundError):
            return []

        try:
            refs = list(await extract_quoted_message_images(event, reply))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Quoted image parser unavailable: %s", exc)
            return []
        if not refs:
            return []

        # OneBot may expose an opaque file token first and a downloadable URL
        # only after ImageResolver talks to the adapter.
        if getattr(event, "get_platform_name", lambda: "")() == "aiocqhttp":
            try:
                resolved_refs = await ImageResolver(event).resolve_for_llm(refs)
                if resolved_refs:
                    refs = list(resolved_refs)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Quoted image URL resolution failed: %s", exc)

        result: list[bytes] = []
        seen: set[str] = set()
        for ref in refs:
            if not ref or str(ref) in seen:
                continue
            seen.add(str(ref))
            try:
                raw = await MediaResolver(ref, media_type="image").to_bytes()
                if raw:
                    image = await asyncio.get_running_loop().run_in_executor(
                        None, self._extract_first_frame_sync, raw
                    )
                    if image:
                        result.append(image)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Quoted image reference could not be read: %s", exc)
                fallback = await self.load_bytes(str(ref))
                if fallback:
                    result.append(fallback)
        return result

    async def load_raw_bytes(self, src: str) -> bytes | None:
        """加载原始字节（本地/URL/Base64），不做图片解析或格式转换"""
        raw = None
        loop = asyncio.get_running_loop()

        try:
            src = str(src).strip()
            if not src:
                return None

            lower = src.lower()
            public_state = _PUBLIC_ONLY.get()
            if public_state is not None and not lower.startswith(("http://", "https://")):
                public_state["rejected"] = "图片链接必须是 http(s) 公网地址。"
                return None

            local_path: Path | None = None
            if lower.startswith("file://"):
                from .video_api_manager import local_media_path

                try:
                    candidate = local_media_path(src)
                    if candidate.is_file():
                        local_path = candidate
                except (OSError, ValueError):
                    pass
            elif (
                len(src) < 512
                and not lower.startswith(("http://", "https://", "base64://", "data:"))
            ):
                try:
                    candidate = Path(src)
                    if candidate.is_file():
                        local_path = candidate
                except (OSError, ValueError):
                    pass

            if lower.startswith(("http://", "https://")):
                raw = await self._download_image(src)
            elif lower.startswith("base64://"):
                if len(src) - 9 > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
                    raise ValueError("Inline image exceeds 100MB")
                raw = await loop.run_in_executor(None, base64.b64decode, src[9:])
            elif lower.startswith("data:image/") and ";base64," in lower:
                _, _, b64 = src.partition(",")
                if len(b64) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
                    raise ValueError("Inline image exceeds 100MB")
                raw = await loop.run_in_executor(None, base64.b64decode, b64)
            elif local_path is not None:
                if local_path.stat().st_size > MAX_IMAGE_BYTES:
                    raise ValueError("Local image exceeds 100MB")
                raw = await loop.run_in_executor(None, local_path.read_bytes)
            else:
                logger.debug(f"跳过无效图片来源: {src[:80]}")
                return None

            if raw is not None and len(raw) > MAX_IMAGE_BYTES:
                raise ValueError("Image exceeds 100MB")
            return raw
        except Exception as e:
            logger.error(f"Failed to load raw bytes from {src[:50]}...: {e}")
            return None

    async def load_bytes(self, src: str) -> bytes | None:
        """加载图片数据（本地/URL/Base64）- 纯异步封装"""
        loop = asyncio.get_running_loop()

        try:
            raw = await self.load_raw_bytes(src)
            if raw:
                # 图片处理(PIL)放入线程池，防止阻塞
                return await loop.run_in_executor(
                    None, self._extract_first_frame_sync, raw
                )
        except Exception as e:
            logger.error(f"Failed to load bytes from {src[:50]}...: {e}")

        return None

    async def get_avatar(self, user_id: str) -> bytes | None:
        if not user_id.isdigit():
            return None
        return await self._download_image(
            f"https://q1.qlogo.cn/g?b=qq&nk={user_id}&s=640"
        )

    async def extract_images_from_event(
        self,
        event: AstrMessageEvent,
        ignore_id: str = None,
        context=None,
        include_at_avatar: bool = True,
        max_images: int | None = None,
        include_sender_avatar: bool = False,
        extra_sources: List[str] | None = None,
        strict: bool = False,
    ) -> List[bytes]:
        """按请求类型收集图片，并保留消息中的参数顺序。

        ``max_images=1`` 用于预设关键词：引用图片、消息中发送的图片、
        @用户头像、发送者头像依次作为回退来源。多图请求不设置
        ``max_images``，引用图片、发送图片和 @头像按照组件在消息中的顺序
        收集，且不会自动加入发送者头像。
        """
        quoted_tasks = []
        message_tasks = []
        at_tasks = []
        ordered_tasks = []
        at_users: set[str] = set()
        pending_extra_sources = list(extra_sources or [])

        # 1. 规范化 ignore_id，确保是字符串且去除空白
        if ignore_id:
            ignore_id = str(ignore_id).strip()

        logger.debug(f"extract_images_from_event: ignore_id={ignore_id}")

        chain = self._event_chain(event)

        def add_image_task(source: str, bucket: list, *, user_text: bool = False):
            if not self._is_probably_valid_source(source):
                return False
            # Keep the loader lazy so lower-priority sources are not opened
            # when a higher-priority source already satisfied a single-image
            # request. URLs typed by users may only reach public addresses.
            loader = self.load_user_url if user_text else self.load_bytes
            task = lambda source=source, loader=loader: loader(source)
            bucket.append(task)
            ordered_tasks.append(task)
            return True

        def add_image_bytes(image: bytes, bucket: list):
            if not isinstance(image, bytes):
                return
            task = lambda image=image: asyncio.sleep(0, result=image)
            bucket.append(task)
            ordered_tasks.append(task)

        def add_at_user(user_id: str):
            qq = str(user_id or "").strip()
            if not qq or (ignore_id and qq == ignore_id) or qq in at_users:
                return
            at_users.add(qq)
            if not include_at_avatar:
                return
            task = lambda qq=qq: self.get_avatar(qq)
            at_tasks.append(task)
            ordered_tasks.append(task)

        def add_text_mentions(value):
            if value is None:
                return
            for match in re.finditer(r"@(\d+)", str(value)):
                add_at_user(match.group(1))

        def add_text_content(value):
            """Read textual @mentions and image URLs at their chain position."""
            if value is None:
                return
            text = str(value)
            add_text_mentions(text)
            for source in list(pending_extra_sources):
                if source and source in text:
                    add_image_task(source, message_tasks, user_text=True)
                    pending_extra_sources.remove(source)

        async def image_source(segment) -> str | None:
            source = self._image_component_source(segment)
            if source and not self._is_probably_valid_source(source):
                source = await self._resolve_image_source(event, source)
            if source and self._is_probably_valid_source(source):
                return source
            if strict:
                raise ValueError("有参考图片无法解析，请重新发送图片；未提交生成任务。")
            return None

        # 2. 收集引用图片、当前消息图片和 @头像。ordered_tasks 保留多图
        # 请求的真实组件顺序；单图请求稍后按来源类别选择。
        for seg in chain:
            if isinstance(seg, Reply):
                found_in_chain = False
                if seg.chain:
                    for s_chain in seg.chain:
                        if self._is_image_component(s_chain):
                            source = await image_source(s_chain)
                            if source and add_image_task(source, quoted_tasks):
                                found_in_chain = True
                        elif isinstance(s_chain, At):
                            add_at_user(
                                getattr(s_chain, "qq", getattr(s_chain, "user_id", ""))
                            )
                        else:
                            add_text_content(getattr(s_chain, "text", None))

                if not found_in_chain:
                    quoted_images = await self._load_quoted_image_refs(event, seg)
                    if quoted_images:
                        found_in_chain = True
                        for image in quoted_images:
                            add_image_bytes(image, quoted_tasks)

                if not found_in_chain and context and hasattr(seg, "id") and seg.id:
                    try:
                        logger.debug(
                            f"Reply chain empty/no-image, fetching message_id: {seg.id}"
                        )
                        components = await self._fetch_reply_components(context, seg.id)
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"Failed to fetch reply message {seg.id}: {e}")
                        components = []
                    for comp in components:
                        if self._is_image_component(comp):
                            # Strict requests must report unreadable quoted images.
                            source = await image_source(comp)
                            if source:
                                add_image_task(source, quoted_tasks)

            elif self._is_image_component(seg):
                source = await image_source(seg)
                if source:
                    add_image_task(source, message_tasks)
            elif isinstance(seg, At):
                add_at_user(getattr(seg, "qq", getattr(seg, "user_id", "")))
            else:
                add_text_content(getattr(seg, "text", None))

        # 3. 某些平台不会把 @ 序列化为 At 组件，补充规范化文本中的数字 QQ。
        # 已由组件读到的 ID 会去重；无法得知组件位置时按消息末尾处理。
        getter = getattr(event, "get_message_str", None)
        try:
            raw_event_text = (
                getter() if callable(getter) else getattr(event, "message_str", "")
            )
            event_text = str(raw_event_text or "")
        except (AttributeError, TypeError, RuntimeError, ValueError):
            event_text = str(getattr(event, "message_str", "") or "")
        add_text_content(event_text)
        if include_at_avatar and at_users:
            logger.debug(f"At users to fetch avatars: {at_users}")

        # 文本中的图片 URL 属于发送者主动提供的图片，加入“发送图片”来源。
        for source in pending_extra_sources:
            add_image_task(source, message_tasks, user_text=True)

        async def resolve(tasks: list) -> list[bytes]:
            if not tasks:
                return []
            coroutines = [task() if callable(task) else task for task in tasks]
            results = await asyncio.gather(*coroutines, return_exceptions=True)
            images = []
            for result in results:
                if isinstance(result, bytes):
                    images.append(result)
                elif isinstance(result, UnsafeImageUrlError):
                    # Always explain a refused link instead of a generic failure.
                    raise ValueError(f"{result}未提交生成任务。") from result
                elif isinstance(result, Exception):
                    logger.warning(f"Image extraction error: {result}")
                    if strict:
                        raise ValueError(
                            "参考图片或 @头像读取失败，请检查媒体是否可访问；未提交生成任务。"
                        ) from result
                elif strict:
                    raise ValueError(
                        "参考图片或 @头像读取失败，请检查媒体是否可访问；未提交生成任务。"
                    )
            return images

        if max_images == 1:
            # 预设关键词只接收一张图，并严格按：引用 > 发送图片 > @头像
            # > 发送者头像 选择第一个成功读取的来源。
            for tasks in (quoted_tasks, message_tasks, at_tasks):
                images = await resolve(tasks)
                if images:
                    return images[:1]
            if include_sender_avatar:
                sender_id = str(event.get_sender_id() or "").strip()
                sender_avatar = await self.get_avatar(sender_id)
                if isinstance(sender_avatar, bytes):
                    return [sender_avatar]
            return []

        images = await resolve(ordered_tasks)
        if max_images is not None and max_images > 0:
            return images[:max_images]
        return images
