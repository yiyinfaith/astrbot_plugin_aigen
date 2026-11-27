"""Collect document/office/code files and images from current or quoted messages."""

from __future__ import annotations

import asyncio
import base64
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

import aiohttp
from astrbot.api import logger

from .video_api_manager import local_media_path
from .video_inputs import IMAGE_EXTENSIONS, _component_source
from .video_router import VideoError

EXTRA_MIME_MAP = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pdf": "application/pdf",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".json": "application/json",
    ".xml": "application/xml",
    ".yaml": "application/x-yaml",
    ".yml": "application/x-yaml",
    ".html": "text/html",
    ".htm": "text/html",
    ".py": "text/x-python",
    ".js": "application/javascript",
    ".ts": "text/typescript",
    ".sql": "application/sql",
    ".zip": "application/zip",
    ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


@dataclass
class CollectedFile:
    """In-memory collected document/data file with sanitized name and MIME type."""

    name: str
    mime: str
    data: bytes
    source: str = ""

    @property
    def suffix(self) -> str:
        return Path(self.name).suffix.lower()

    def to_data_url(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime};base64,{encoded}"


def sanitize_upload_name(name: str, fallback: str = "attachment.bin") -> str:
    """Keep a clean single-segment filename without directory traversal."""
    raw = unquote(str(name or "").strip()).replace("\\", "/").split("/")[-1]
    cleaned = "".join(
        ch for ch in raw if ch.isalnum() or ch in (" ", "-", "_", ".", "(", ")")
    ).strip(" .")
    if not cleaned:
        return fallback
    if len(cleaned) > 160:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 16:
            cleaned = f"{stem[:140]}.{ext}"
        else:
            cleaned = cleaned[:160]
    return cleaned


def guess_mime_type(name: str, data: bytes = b"", fallback: str = "") -> str:
    """Infer MIME type from magic bytes, extension table, or stdlib mimetypes."""
    if data.startswith(b"%PDF"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    suffix = Path(name).suffix.lower()
    if suffix in EXTRA_MIME_MAP:
        return EXTRA_MIME_MAP[suffix]
    guessed, _ = mimetypes.guess_type(name)
    if guessed:
        return guessed
    if fallback:
        return str(fallback).split(";", 1)[0].strip().lower()
    return "application/octet-stream"


RASTER_IMAGE_MIMES = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "image/bmp",
}


def _is_image_file(seg, name: str) -> bool:
    mime = str(
        getattr(seg, "content_type", "") or getattr(seg, "mime_type", "") or ""
    ).split(";", 1)[0].strip().lower()
    if mime in RASTER_IMAGE_MIMES:
        return True
    if mime and mime.startswith("image/"):
        return False
    return Path(name).suffix.lower() in IMAGE_EXTENSIONS


async def _resolve_file_url_or_path(seg, event, image_manager) -> str:
    """Resolve a File component's downloadable URL, data URL, or local path."""
    source = _component_source(seg)
    if source.startswith(("http://", "https://", "data:", "base64://", "file://")):
        return source
    if source and Path(source).is_file():
        return source

    getter = getattr(seg, "get_file", None)
    if callable(getter):
        try:
            resolved = await asyncio.wait_for(getter(), timeout=30)
            if isinstance(resolved, str) and resolved.strip():
                return resolved.strip()
        except Exception as exc:  # noqa: BLE001
            logger.debug("File.get_file() failed: %s", exc)

    bot = await image_manager._resolve_bot_for_context(event)
    action = getattr(bot, "call_action", None) or getattr(
        getattr(bot, "api", None), "call_action", None
    )
    file_id = getattr(seg, "file_id", None) or getattr(seg, "id", None) or source
    if action and file_id:
        group = str(event.get_group_id() or "")
        actions = [("get_file", {"file_id": file_id})]
        actions.append(
            (
                "get_group_file_url",
                {
                    "group_id": int(group) if group.isdigit() else group,
                    "file_id": file_id,
                },
            )
            if group
            else ("get_private_file_url", {"file_id": file_id})
        )
        for action_name, params in actions:
            try:
                result = await asyncio.wait_for(
                    action(action_name, **params), timeout=30
                )
                result = result.get("data", result) if isinstance(result, dict) else {}
                url = str(result.get("url") or result.get("file") or "").strip()
                if url and (
                    url.startswith(("http://", "https://", "data:", "base64://"))
                    or local_media_path(url).is_file()
                ):
                    return url
            except Exception as exc:  # noqa: BLE001
                logger.debug("File lookup action %s failed: %s", action_name, exc)
    return source


async def _read_source_bytes(
    source: str,
    *,
    max_bytes: int,
    proxy: str | None = None,
    timeout: int = 60,
) -> tuple[bytes, str]:
    """Read bytes from data URL, base64, local path, or HTTP(S) URL with size cap."""
    source = str(source or "").strip()
    if not source:
        raise VideoError("无法读取文件内容：文件地址为空。")

    if source.startswith("data:"):
        header, _, b64 = source.partition(",")
        mime = header[5:].split(";", 1)[0].strip().lower()
        try:
            raw = base64.b64decode(b64, validate=True)
        except ValueError as exc:
            raise VideoError("文件 Base64 数据无效。") from exc
        if len(raw) > max_bytes:
            raise VideoError(f"文件大小超过上限（{max_bytes // (1024 * 1024)}MB）。")
        return raw, mime

    if source.startswith("base64://"):
        try:
            raw = base64.b64decode(source[9:], validate=True)
        except ValueError as exc:
            raise VideoError("文件 Base64 数据无效。") from exc
        if len(raw) > max_bytes:
            raise VideoError(f"文件大小超过上限（{max_bytes // (1024 * 1024)}MB）。")
        return raw, ""

    if source.startswith(("http://", "https://")):
        async with aiohttp.ClientSession() as session:
            async with session.get(
                source,
                proxy=proxy,
                timeout=aiohttp.ClientTimeout(total=max(5, int(timeout))),
            ) as resp:
                if resp.status >= 400:
                    raise VideoError(f"下载文件失败（HTTP {resp.status}）。")
                try:
                    declared = int(resp.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    declared = 0
                if declared > max_bytes:
                    raise VideoError(
                        f"文件大小超过上限（{max_bytes // (1024 * 1024)}MB）。"
                    )
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise VideoError(
                            f"文件大小超过上限（{max_bytes // (1024 * 1024)}MB）。"
                        )
                mime = str(resp.headers.get("Content-Type") or "").split(";", 1)[0]
                return bytes(buf), mime

    path = local_media_path(source)
    if not path.is_file():
        raise VideoError("平台无法读取文件，请重新发送文件。")
    if path.stat().st_size > max_bytes:
        raise VideoError(f"文件大小超过上限（{max_bytes // (1024 * 1024)}MB）。")
    raw = await asyncio.to_thread(path.read_bytes)
    return raw, ""


async def collect_file_materials(
    event,
    image_manager,
    *,
    ignore_id: str = "",
    max_file_size_mb: int = 20,
    timeout: int = 60,
    include_at_avatar: bool = False,
) -> tuple[list[CollectedFile], list[bytes]]:
    """Collect non-image files and images from the event and quoted replies."""
    max_bytes = max(1, int(max_file_size_mb or 20)) * 1024 * 1024
    proxy = getattr(image_manager, "proxy", None)
    collected_files: list[CollectedFile] = []
    collected_images: list[bytes] = []

    chain = list(image_manager._event_chain(event))
    message = getattr(event, "message_obj", None)
    raw = getattr(message, "raw_message", None)
    raw_chain = (
        raw.get("message", [])
        if isinstance(raw, dict)
        else getattr(raw, "message", [])
    )
    raw_files = (
        [
            item
            for item in raw_chain
            if isinstance(item, dict) and item.get("type") == "file"
        ]
        if isinstance(raw_chain, list)
        else []
    )
    files_in_chain = [seg for seg in chain if type(seg).__name__ == "File"]
    if len(raw_files) > len(files_in_chain):
        recovered = await image_manager._fetch_reply_components(
            event, getattr(message, "message_id", None)
        )
        recovered_files = (
            [seg for seg in recovered if type(seg).__name__ == "File"]
            if recovered
            else []
        )
        if len(recovered_files) > len(files_in_chain):
            # Replace only File segments so existing Reply / Image segments are preserved.
            chain = [seg for seg in chain if type(seg).__name__ != "File"] + recovered_files
        elif not files_in_chain:
            raise VideoError("平台未返回文件数据，请重新发送文件。")

    image_files: list = []

    async def visit(segments, visited_reply: bool = False):
        for seg in segments:
            seg_type = type(seg).__name__
            if seg_type == "Reply" and not visited_reply:
                nested = getattr(seg, "chain", None) or (
                    await image_manager._fetch_reply_components(
                        event, getattr(seg, "id", None)
                    )
                )
                if nested:
                    await visit(
                        [x for x in nested if type(x).__name__ != "Reply"],
                        visited_reply=True,
                    )
            elif seg_type == "File":
                # An image sent as a file is read once, by the image extraction below (it reads
                # such File segments too, possibly re-encoded, so byte comparison cannot pair them).
                is_image = getattr(image_manager, "_is_image_component", None)
                if callable(is_image) and is_image(seg) and await extraction_reads(seg):
                    image_files.append(seg)
                    continue
                await read_file(seg)

    async def extraction_reads(seg) -> bool:
        """Whether the image extraction can open this image file itself: a source that needs
        the platform's file lookup is read here, as a file."""
        source_of = getattr(image_manager, "_image_component_source", None)
        valid = getattr(image_manager, "_is_probably_valid_source", None)
        resolve = getattr(image_manager, "_resolve_image_source", None)
        if not (callable(source_of) and callable(valid)):
            return True
        try:
            source = source_of(seg)
            if source and not valid(source) and callable(resolve):
                source = await resolve(event, source)
            return bool(source and valid(source))
        except Exception:  # noqa: BLE001
            return False

    async def read_file(seg):
        """Read one File segment into the collected files or images."""
        source = await _resolve_file_url_or_path(seg, event, image_manager)
        explicit_name = (
            getattr(seg, "name", "")
            or getattr(seg, "file_name", "")
            or Path(urlsplit(_component_source(seg)).path).name
            or (
                Path(urlsplit(source).path).name
                if source and not source.startswith(("data:", "base64://"))
                else ""
            )
        )
        name = sanitize_upload_name(explicit_name, fallback="attachment.bin")
        if not source:
            raise VideoError(f"平台无法读取文件「{name}」，请重新发送。")
        raw_bytes, header_mime = await _read_source_bytes(
            source,
            max_bytes=max_bytes,
            proxy=proxy,
            timeout=timeout,
        )
        mime = guess_mime_type(
            name,
            raw_bytes,
            fallback=header_mime
            or getattr(seg, "content_type", "")
            or getattr(seg, "mime_type", ""),
        )
        if mime in RASTER_IMAGE_MIMES or (
            not mime.startswith("image/svg") and _is_image_file(seg, name)
        ):
            collected_images.append(raw_bytes)
        else:
            collected_files.append(
                CollectedFile(name=name, mime=mime, data=raw_bytes, source=source)
            )

    await visit(chain)

    # Extract Image components (and optional @ avatars) using ImageManager.
    try:
        event_images = await image_manager.extract_images_from_event(
            event,
            ignore_id=ignore_id,
            context=event,
            include_at_avatar=include_at_avatar,
            include_sender_avatar=False,
            extra_sources=[],
            strict=False,
        )
        if event_images:
            # Avoid duplicating image File components already extracted above.
            existing = set(collected_images)
            for img in event_images:
                if img not in existing:
                    collected_images.append(img)
                    existing.add(img)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Image extraction during file collection skipped: %s", exc)
        event_images = []
    # The extraction read none of them: read the image files as files, so none is lost.
    if image_files and not event_images:
        for seg in image_files:
            await read_file(seg)

    return collected_files, collected_images
