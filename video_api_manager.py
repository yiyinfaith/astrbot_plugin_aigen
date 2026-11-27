"""Six explicit video protocols with one paid submission and bounded polling."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import aiohttp
from astrbot.api import logger
from PIL import Image

from .api_manager import ApiManager
from .billing import track
from .config_manager import media_attempts
from .generation_capabilities import prune_template_parameters, validate_options
from .utils import (
    MAX_IMAGE_BYTES,
    UnsafeUrlError,
    concise_error_detail,
    ensure_safe_artifact_url,
    read_api_response,
)
from .video_router import (
    InvalidMediaError,
    VideoError,
    VideoOptions,
    integer,
    select_route,
)

VIDEO_MODES = (
    "openai_video",
    "minimax",
    "autodl_native",
    "dashscope",
    "seedance",
    "custom_endpoint",
)
CREATE_PATHS = {
    "openai_video": "/v1/videos",
    "minimax": "/v2/video_generation",
    "autodl_native": "/api/v1/comfyui/comfyui_workflow/{model}",
    "dashscope": "/api/v1/services/aigc/image2video/video-synthesis",
    "seedance": "/api/v3/contents/generations/tasks",
}
QUERY_PATHS = {
    "openai_video": "/v1/videos/{task_id}",
    "minimax": "/v2/query/video_generation/{task_id}",
    "autodl_native": "/api/v1/comfyui/comfyui_workflow/result/{task_id}",
    "dashscope": "/api/v1/tasks/{task_id}",
    "seedance": "/api/v3/contents/generations/tasks/{task_id}",
}

# image min/max, audio min/max, video count, max seconds, resolution group
WORKFLOWS = {
    "minimax_h3_z0903": (1, 6, 1, 3, 0, 15, "A"),
    "minimax_h3_z0902": (1, 6, 0, 0, 0, 15, "A"),
    "minimax_h3_z0901": (0, 0, 0, 0, 0, 15, "B"),
    "minimax_h3_zm_u24": (1, 9, 0, 3, 0, 15, "C"),
    "minimax_h3_zm_u08": (1, 9, 0, 3, 0, 15, "C"),
    "minimax_h3_b99_002": (2, 2, 0, 0, 0, 15, "D"),
    "minimax_h3_b99_001": (0, 0, 0, 0, 0, 15, "D"),
    "minimax_h3_b99_003_12s": (1, 9, 0, 0, 0, 12, "D"),
    "wan2.2animate-v4-motion_retargeting": (1, 1, 0, 0, 1, 0, "E"),
    "minimax_h3_image_audio_to_video_v2_15s": (0, 9, 0, 3, 0, 15, "F"),
    "minimax_h3_lightx2v_v5_15s": (1, 9, 0, 0, 0, 15, "G"),
    "minimax_h3_image_audio_to_video_v2": (0, 9, 0, 3, 0, 10, "H"),
    "minimax_h3_image_audio_to_video": (1, 1, 1, 1, 0, 15, "H"),
    "minimax_h3_lightx2v_v5": (1, 9, 0, 0, 0, 10, "I"),
    "minimax_h3_lightx2v_no_pic": (0, 0, 0, 0, 0, 15, "G"),
    "minimax_h3_lightx2v": (2, 2, 0, 0, 0, 15, "G"),
}
RESOLUTIONS = {
    "A": ("480p", "768p", "1088p", "1440p"),
    "B": ("480p", "768p", "1088p", "1440p"),
    "C": ("480p", "768p"),
    "D": ("736p",),
    "E": ("832p", "464p"),
    "F": ("480p", "768p"),
    "G": ("480p", "768p"),
    "H": ("480p", "768p", "1080p"),
    "I": ("480p", "768p", "1080p"),
}
FRAME_MODELS = {"minimax_h3_lightx2v", "minimax_h3_b99_002"}
NO_TEXT_MODELS = {
    "wan2.2animate-v4-motion_retargeting",
    "wan2.2-animate-move",
    "minimax_h3_image_audio_to_video",
}
NO_SEED_MODELS = {"minimax_h3_lightx2v_no_pic", "minimax_h3_image_audio_to_video"}


@dataclass
class VideoResult:
    path: Path
    task_id: str
    model: str
    # The upstream artifact URL is kept for delivery fallback.  It is never
    # used for the normal path while the downloaded MP4 is available.
    url: str = ""
    url_expires_at: str = ""


class VideoDownloadError(VideoError):
    """The paid task completed, but the local artifact could not be fetched."""

    def __init__(self, message: str, url: str, url_expires_at: str = ""):
        super().__init__(message)
        self.url = url
        self.url_expires_at = url_expires_at


class VideoHttpError(VideoError):
    """Expose the HTTP status so polling can distinguish permanent failures."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def json_path(value, path: str):
    for part in str(path).split("."):
        if isinstance(value, list) and part.isdigit():
            value = value[int(part)] if int(part) < len(value) else None
        elif isinstance(value, dict):
            value = value.get(part)
        else:
            return None
    return value


def _url_expiry(data: dict, url: str) -> str:
    """Extract an upstream expiry hint without inventing a TTL.

    AutoDL-compatible endpoints do not share one response schema.  Keep the
    value as returned when it is textual; convert Unix timestamps to an
    unambiguous UTC ISO value.  Signed URLs without an explicit expiry remain
    unknown and are reported as such by the sender.
    """
    if not isinstance(data, dict):
        data = {}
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
                if value.get(key) not in (None, ""):
                    return value[key]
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

    value = find(data)
    if value in (None, "") and url:
        query = urlsplit(url).query
        for part in query.split("&"):
            name, _, item = part.partition("=")
            if name.lower() in {"expires", "expire", "expires_at", "expire_at"}:
                value = item
                break
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)) or str(value).isdigit():
        number = float(value)
        if number >= 1_000_000_000:
            try:
                return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(number))
            except (OverflowError, OSError, ValueError):
                return str(value)
    return str(value)


def endpoint(base: str, path: str) -> str:
    if not base.strip():
        raise VideoError("请先配置生视频接口地址。")
    parsed = urlsplit(base.strip())
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
    ):
        raise VideoError("生视频接口地址必须是完整 HTTP(S) 地址。")
    if urlsplit(path).scheme or urlsplit(path).netloc:
        raise VideoError("接口路径请填写相对路径；域名统一在接口地址中配置。")
    root = parsed.path.rstrip("/")
    # Accept a root, version prefix, or known complete endpoint, preserving
    # reverse-proxy prefixes. No heuristic removes arbitrary custom paths.
    for suffix in sorted(CREATE_PATHS.values(), key=len, reverse=True):
        pattern = re.escape(suffix).replace(re.escape("{model}"), "[^/]+")
        root = re.sub(pattern + r"$", "", root)
    root = re.sub(r"/(?:api/)?v[123]$", "", root)
    return urlunsplit(
        (parsed.scheme, parsed.netloc, root + "/" + path.lstrip("/"), "", "")
    )


def image_data_url(raw: bytes) -> str:
    try:
        with Image.open(io.BytesIO(raw)) as image:
            image.verify()
            mime = Image.MIME.get(image.format)
    except Exception as exc:
        raise VideoError("参考图片格式无法识别。") from exc
    if mime not in {"image/png", "image/jpeg", "image/webp"}:
        with Image.open(io.BytesIO(raw)) as image:
            out = io.BytesIO()
            image.convert("RGB").save(out, format="PNG")
            raw, mime = out.getvalue(), "image/png"
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def local_media_path(source: str) -> Path:
    """Decode file URIs without dropping the leading slash on Linux."""
    if not source.startswith("file://"):
        return Path(source)
    parsed = urlsplit(source)
    local_path = unquote(parsed.path)
    if parsed.netloc and parsed.netloc != "localhost":
        local_path = f"//{parsed.netloc}{local_path}"
    if len(local_path) > 2 and local_path[0] == "/" and local_path[2] == ":":
        local_path = local_path[1:]
    return Path(local_path)


def image_source(value: bytes | str) -> str:
    """Normalize QQ image URLs, bytes, and downloaded local image paths."""
    if isinstance(value, (bytes, bytearray)):
        return image_data_url(bytes(value))
    source = str(value or "").strip()
    if source.startswith(("http://", "https://", "data:image/")):
        return source
    if source.startswith("base64://"):
        b64_part = source[9:]
        if len(b64_part) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
            raise VideoError("参考图片超过 100MB 上限。")
        try:
            raw = base64.b64decode(b64_part, validate=True)
        except ValueError as exc:
            raise VideoError("参考图片 Base64 无效。") from exc
        if len(raw) > MAX_IMAGE_BYTES:
            raise VideoError("参考图片超过 100MB 上限。")
        return image_data_url(raw)
    path = local_media_path(source)
    try:
        if path.is_file():
            if path.stat().st_size > MAX_IMAGE_BYTES:
                raise VideoError("参考图片超过 100MB 上限。")
            return image_data_url(path.read_bytes())
    except OSError as exc:
        raise VideoError("无法读取 QQ 参考图片；未提交生成任务。") from exc
    raise VideoError(
        "QQ 参考图片没有解析成可用链接或本地图片；请重新发送或引用图片，未提交生成任务。"
    )


def media_sources(value: str, kind: str = "") -> list[str]:
    # Commas are part of Data URLs: split on newlines/whitespace only.
    sources = [part for part in re.split(r"\s+", str(value or "").strip()) if part]
    for source in sources:
        if not (
            source.startswith(("https://", "http://"))
            or re.fullmatch(
                r"data:(?:audio|video)/[\w.+-]+;base64,[A-Za-z0-9+/]+=*", source
            )
        ):
            raise VideoError("参考音频/视频请提供 HTTP(S) URL 或标准 Data URL。")
        if source.startswith(("http://", "https://")) and not urlsplit(source).hostname:
            raise VideoError("参考媒体 URL 缺少有效域名。")
        if source.startswith("data:"):
            try:
                raw = base64.b64decode(source.split(",", 1)[1], validate=True)
            except ValueError as exc:
                raise VideoError("参考媒体 Data URL 的 Base64 数据无效。") from exc
            if not raw or len(raw) > 20 * 1024 * 1024:
                raise VideoError("参考媒体 Data URL 为空或超过 20MB，请使用公开 URL。")
        if (
            kind
            and source.startswith("data:")
            and not source.startswith("data:" + kind + "/")
        ):
            raise VideoError(f"参考{kind}的 Data URL 类型不匹配。")
    return sources


def video_params(prompt: str, config: dict, duration: int = 0) -> dict:
    raw_duration = duration or config.get("duration", 5)
    if config.get("model") in {
        "wan2.2-animate-move",
        "wan2.2animate-v4-motion_retargeting",
    } or config.get("_allow_fractional_duration"):
        if isinstance(raw_duration, bool):
            raise VideoError("视频时长必须是有效数字。")
        try:
            seconds = float(raw_duration)
        except (TypeError, ValueError) as exc:
            raise VideoError("视频时长必须是有效数字。") from exc
        if not math.isfinite(seconds) or not 1 <= seconds <= 3600:
            raise VideoError("动作迁移声明时长必须为 1–3600 秒。")
        seconds = int(seconds) if seconds.is_integer() else seconds
    else:
        seconds = integer(raw_duration, "视频时长", 1)
    from .model_capabilities import allows, has_range

    match = re.search(
        r"(?<![\d.])(-?\d+(?:\.\d+)?)\s*(?:秒|seconds?\b|s\b)", prompt, re.IGNORECASE
    )
    if not duration and match and not config.get("_duration_explicit"):
        seconds = integer(match.group(1), "视频时长", 1)
    resolution = str(config.get("resolution", "480p")).lower()
    match = re.search(r"(?<!\w)(\d{3,4})[pP](?!\w)", prompt)
    if match and not config.get("_resolution_explicit"):
        resolution = match.group(1) + "p"
    if not re.fullmatch(r"\d{3,4}p", resolution):
        raise VideoError("视频分辨率请填写 480p、768p 等档位。")
    ratio = str(config.get("aspect_ratio", "16:9"))
    match = re.search(r"(?<!\d)(\d{1,3})[:：](\d{1,3})(?!\d)", prompt)
    if match and not config.get("_ratio_explicit"):
        ratio = match.group(1) + ":" + match.group(2)
    if has_range(config, "output_aspect_ratio"):
        valid_ratios = set(config["supported_ranges"]["output_aspect_ratio"].split(","))
    else:
        valid_ratios = {"adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"}
    if ratio not in valid_ratios:
        raise VideoError("视频比例必须是 adaptive、21:9、16:9、4:3、1:1、3:4 或 9:16。")
    if has_range(config, "output_resolution") and not allows(
        config, "output_resolution", resolution
    ):
        raise VideoError(
            f"模型 {config.get('model', '')} 不支持 {resolution}；请使用已配置的输出分辨率。"
        )
    if has_range(config, "output_seconds") and not allows(
        config, "output_seconds", seconds
    ):
        raise VideoError(
            f"模型 {config.get('model', '')} 不支持 {seconds} 秒；请使用已配置的输出秒数范围。"
        )
    if ratio == "adaptive" and not config.get("_has_reference", True):
        raise VideoError("文生视频必须选择具体比例，不能使用 adaptive。")
    return {
        "duration": seconds,
        "resolution": resolution,
        "ratio": ratio,
        "size": str(config.get("size", "") or "").strip(),
    }


def orientation(ratio: str) -> str:
    return (
        "square"
        if ratio == "1:1"
        else "portrait"
        if ratio in {"9:16", "3:4", "adaptive"}
        else "landscape"
    )


def native_resolution(
    group: str, resolution: str, ratio: str, supported_resolutions=None
) -> str:
    direction = orientation(ratio)
    supported = set(supported_resolutions or RESOLUTIONS[group])
    if resolution not in supported:
        raise VideoError(
            f"该工作流不支持 {resolution}，可用档位：{', '.join(RESOLUTIONS[group])}"
        )
    if direction == "square" and group not in {"C", "D", "G", "I"}:
        raise VideoError("该工作流不支持方形视频，请选择横向或竖向比例。")
    if group == "E":
        if (resolution, direction) not in {("832p", "portrait"), ("464p", "landscape")}:
            raise VideoError("图片＋视频路线仅支持 832p 竖向或 464p 横向。")
        return "464*832px(竖版)" if direction == "portrait" else "832*464px(横版)"
    if group in {"A", "B"}:
        width = int(resolution[:-1])
        height = {
            480: 864,
            768: 1376 if group == "A" else 1344,
            1088: 1920,
            1440: 2560,
        }.get(width, round(width * 16 / 9))
        return (
            f"{resolution}竖({width}*{height})"
            if direction == "portrait"
            else f"{resolution}横({height}*{width})"
        )
    return (
        resolution + {"portrait": "竖", "landscape": "横", "square": "(1:1)"}[direction]
    )


def render_template(value, values: dict):
    """Replace exact tokens as typed JSON values, embedded tokens as text."""
    if isinstance(value, str):
        if value in values:
            return values[value]
        for token, replacement in values.items():
            if isinstance(replacement, (str, int, float, bool)):
                value = value.replace(token, str(replacement))
        return value
    if isinstance(value, list):
        return [render_template(item, values) for item in value]
    if isinstance(value, dict):
        return {key: render_template(item, values) for key, item in value.items()}
    return value


class VideoApiManager(ApiManager):
    def __init__(self, config: dict, data_dir: Path):
        super().__init__(config)
        self.data_dir = Path(data_dir) / "video"
        self._route_key_managers = {}

    def prepare(self, prompt, images, audios, videos, duration=0, options=None):
        for kind, sources in (("audio", audios), ("video", videos)):
            for source in sources:
                media_sources(source, kind)
        options = options or VideoOptions(duration=duration)
        overrides = options.overrides()
        raw_dur = overrides.get("duration") or self.config.get("duration") or 5
        try:
            parsed_dur = float(raw_dur)
            req_duration = int(parsed_dur) if parsed_dur.is_integer() else parsed_dur
        except (TypeError, ValueError):
            req_duration = 5
        route, effective = select_route(
            self.config, images, audios, videos, req_duration, overrides, prompt
        )
        if (
            route not in {"motion_transfer", "audio_sync"}
            and not str(prompt or "").strip()
        ):
            raise VideoError("此类生视频需要提示词；请发送文字材料后再 /生成。")
        effective["_has_reference"] = bool(images or audios or videos)
        effective["_resolution_explicit"] = True
        effective["_ratio_explicit"] = True
        effective["_duration_explicit"] = True
        validate_options(
            "video",
            effective,
            {
                **effective.get("_provided_parameters", {}),
                **{
                    key: value
                    for key, value in overrides.items()
                    if key != "reference_mode"
                },
            },
            has_reference=effective["_has_reference"],
        )
        manager = VideoApiManager(effective, self.data_dir.parent)
        # Requests share the session and key pool while per-task configuration
        # remains independent under concurrent image/audio/video calls.
        manager._get_session = self._get_session
        keys = tuple(self._normalize_keys(effective.get("api_keys")))
        if keys == tuple(self._normalize_keys(self.config.get("api_keys"))):
            manager.get_key = self.get_key
        else:
            pool_key = (route, effective.get("model"), effective.get("base_url"), keys)
            pool = self._route_key_managers.get(pool_key)
            if pool is None:
                pool = ApiManager(effective)
                self._route_key_managers[pool_key] = pool
            manager.get_key = pool.get_key
        manager.build_request(
            prompt,
            [image_source(i) for i in images],
            audios,
            videos,
            overrides.get("duration", 0),
        )
        return route, manager

    def build_request(
        self,
        prompt: str,
        images: list[str],
        audios: list[str],
        videos: list[str],
        duration: int = 0,
    ) -> tuple[str, str, dict, dict]:
        c = self.config
        mode = c.get("interface_mode", "minimax")
        if mode not in VIDEO_MODES:
            raise VideoError("生视频接口模式无效。")
        model = str(c.get("model", "") or "").strip()
        if not model:
            raise VideoError("请配置生视频模型 ID。")
        if model in {"IndexTTS-2", "indextts2-v1"}:
            raise VideoError(
                "所选模型仅生成音频，请为生视频类别配置视频模型；未提交收费任务。"
            )
        # The selected protocol is an adapter, not a model allow-list.  A
        # provider may expose first-frame and other reference modes through
        # any of the six protocols, so leave that capability decision to the
        # provider instead of rejecting it by interface name here.
        p = video_params(prompt, c, duration)
        from .model_capabilities import has_range, values

        supported_resolutions = (
            values(c, "output_resolution")
            if has_range(c, "output_resolution")
            else None
        )
        caps = WORKFLOWS.get(model)
        if model == "wan2.2-animate-move":
            caps = WORKFLOWS["wan2.2animate-v4-motion_retargeting"]
        if model in NO_TEXT_MODELS and prompt.strip():
            raise VideoError(
                f"模型 {model} 不支持提示词，不能静默丢弃文字；请只发送对应媒体。"
            )
        if caps and mode in {"openai_video", "minimax", "autodl_native"}:
            imin, imax, amin, amax, vcount, max_seconds, group = caps
            from .model_capabilities import bounds, has_range

            configured_limits = {
                key: bounds(c, key)
                for key in (
                    "input_images",
                    "input_audios",
                    "input_videos",
                    "output_seconds",
                    "input_text",
                )
                if has_range(c, key)
            }
            if configured_limits.get("input_images"):
                imin, imax = map(int, configured_limits["input_images"])
            if configured_limits.get("input_audios"):
                amin, amax = map(int, configured_limits["input_audios"])
            if configured_limits.get("input_videos"):
                vmin, vmax = map(int, configured_limits["input_videos"])
            else:
                vmin = vmax = vcount
            if (
                not imin <= len(images) <= imax
                or not amin <= len(audios) <= amax
                or not vmin <= len(videos) <= vmax
            ):
                raise VideoError(
                    f"模型 {model} 需要图片 {imin}–{imax} 张、音频 {amin}–{amax} 段、视频 {vcount} 段；当前输入不符合要求。"
                )
            configured_seconds = configured_limits.get("output_seconds")
            if (
                configured_seconds
                and not configured_seconds[0] <= p["duration"] <= configured_seconds[1]
            ):
                raise VideoError(
                    f"模型 {model} 支持 {configured_seconds[0]:g}–{configured_seconds[1]:g} 秒；未提交付费任务。"
                )
            if not configured_seconds and max_seconds and p["duration"] > max_seconds:
                raise VideoError(
                    f"模型 {model} 最多支持 {max_seconds} 秒；未提交付费任务。"
                )
            if group == "E" and p["duration"] > 3600:
                raise VideoError("动作迁移声明时长最多 3600 秒；未提交付费任务。")
            if model not in NO_TEXT_MODELS and not prompt.strip():
                raise VideoError("请提供视频生成提示词。")
            if max_seconds or group == "E":
                validation_ratio = p["ratio"]
                if (
                    mode == "minimax"
                    and validation_ratio == "1:1"
                    and group not in {"C", "D", "G", "I"}
                ):
                    # MiniMax explicitly maps unavailable square output to the
                    # workflow's default portrait direction, as its API defines.
                    validation_ratio = "adaptive"
                native_resolution(
                    group,
                    p["resolution"],
                    validation_ratio,
                    supported_resolutions,
                )
            if p["size"] and mode == "openai_video":
                if group in {"C", "D", "E"}:
                    raise VideoError(
                        "该工作流不支持精确 size，请留空并使用分辨率/比例。"
                    )
                sizes = set()
                for resolution in supported_resolutions or RESOLUTIONS[group]:
                    match = re.fullmatch(r"(\d{3,4})p", str(resolution).strip().lower())
                    if not match:
                        continue
                    width = int(match.group(1))
                    height = (
                        864
                        if width == 480
                        else (1376 if group == "A" else 1344)
                        if width == 768
                        else 1920
                        if width in {1080, 1088}
                        else 2560
                    )
                    sizes.update({f"{width}x{height}", f"{height}x{width}"})
                    if group in {"G", "I"}:
                        sizes.add(f"{width}x{width}")
                if p["size"] not in sizes:
                    raise VideoError(
                        f"模型 {model} 不支持精确尺寸 {p['size']}；请留空或选择文档支持的尺寸。"
                    )
            text_limit = (
                2000000
                if model == "minimax_h3_lightx2v"
                else 500000
                if model in {"minimax_h3_lightx2v_v5", "minimax_h3_lightx2v_v5_15s"}
                else 200000
                if model == "minimax_h3_lightx2v_no_pic"
                else 10000
            )
            configured_text = configured_limits.get("input_text")
            if (
                configured_text
                and model not in NO_TEXT_MODELS
                and not configured_text[0] <= len(prompt) <= configured_text[1]
            ):
                raise VideoError(
                    f"模型 {model} 输入文本长度需为 {configured_text[0]:g}–{configured_text[1]:g} 字符；未提交收费任务。"
                )
            if (
                not configured_text
                and model not in NO_TEXT_MODELS
                and len(prompt) > text_limit
            ):
                raise VideoError(
                    f"模型 {model} 提示词最多 {text_limit} 字符，当前 {len(prompt)}；未提交收费任务。"
                )
        elif (
            not prompt.strip()
            and mode != "dashscope"
            and not (images or audios or videos)
        ):
            raise VideoError("请提供视频生成提示词。")
        headers = {
            "Accept": "application/json, text/event-stream"
            if c.get("use_stream")
            else "application/json"
        }
        seed = integer(
            c.get("seed", -1),
            "随机种子",
            -1,
            2147483647 if mode == "seedance" else 999999999999999,
        )
        if (
            seed == 0
            and caps
            and model not in {"minimax_h3_zm_u24", "minimax_h3_zm_u08"}
            and model not in NO_SEED_MODELS
        ):
            raise VideoError("该工作流随机种子最小为 1；-1 表示不发送种子。")
        if mode == "minimax" and model in {"MiniMax-H3", "MiniMax-H3-Max"}:
            allowed = {"768p", "1440p"} if model == "MiniMax-H3" else {"480p", "768p"}
            minimum = 4 if model == "MiniMax-H3" else 5
            if p["resolution"] not in allowed or not minimum <= p["duration"] <= 15:
                raise VideoError(
                    f"{model} 需要 {minimum}–15 秒和分辨率 {', '.join(sorted(allowed))}。"
                )
            if len(images) > 9 or len(audios) > 3 or videos or (audios and not images):
                raise VideoError(
                    f"{model} 最多 9 图、3 音频；不支持单独音频或参考视频。"
                )
            frames = c.get("reference_mode") == "first_last_frame"
            if frames:
                target = "minimax_h3_lightx2v"
            elif not images:
                target = (
                    "minimax_h3_z0901"
                    if model == "MiniMax-H3"
                    else "minimax_h3_lightx2v_no_pic"
                )
            elif model == "MiniMax-H3":
                target = (
                    "minimax_h3_zm_u24"
                    if len(images) > 6 or p["ratio"] == "1:1"
                    else "minimax_h3_z0903"
                    if audios
                    else "minimax_h3_z0902"
                )
            elif audios:
                target = (
                    "minimax_h3_zm_u08"
                    if p["ratio"] == "1:1"
                    else "minimax_h3_image_audio_to_video_v2_15s"
                    if p["duration"] > 10
                    else "minimax_h3_image_audio_to_video_v2"
                )
            else:
                target = (
                    "minimax_h3_lightx2v_v5_15s"
                    if p["duration"] > 10
                    else "minimax_h3_lightx2v_v5"
                )
            native_resolution(
                WORKFLOWS[target][6],
                p["resolution"],
                "adaptive" if frames else p["ratio"],
                supported_resolutions,
            )
        body = {}
        if mode == "openai_video":
            body = {"model": model}
            if model not in NO_TEXT_MODELS:
                body.update(prompt=prompt, seconds=p["duration"])
            elif model == "minimax_h3_image_audio_to_video":
                body["seconds"] = p["duration"]
            elif caps and caps[6] == "E":
                body["seconds"] = p["duration"]
                body.update(
                    resolution=p["resolution"], orientation=orientation(p["ratio"])
                )
            if not caps or caps[5]:
                if p["size"]:
                    body["size"] = p["size"]
                else:
                    body.update(
                        resolution=p["resolution"], orientation=orientation(p["ratio"])
                    )
            if images:
                refs = [{"image_url": image} for image in images]
                body["input_reference"] = refs[0] if len(refs) == 1 else refs
            if audios:
                body["audios"] = audios
            if videos:
                body["videos"] = videos
        elif mode in {"minimax", "seedance"}:
            content = []
            if model not in NO_TEXT_MODELS and prompt.strip():
                content.append({"type": "text", "text": prompt})
            frames = (
                model in FRAME_MODELS or c.get("reference_mode") == "first_last_frame"
            )
            single_frame = c.get("reference_mode", "reference") in {
                "first_frame",
                "last_frame",
            }
            if single_frame and model not in FRAME_MODELS:
                if len(images) != 1 or audios or videos:
                    raise VideoError(
                        "首帧/尾帧模式需要恰好一张图片，不混用音频或视频。"
                    )
                frames = False
            elif frames and (len(images) != 2 or audios or videos):
                raise VideoError("首尾帧模式需要恰好两张图片，不混用音频或视频。")
            for i, image in enumerate(images):
                role = (
                    c["reference_mode"]
                    if single_frame
                    else ("first_frame" if i == 0 else "last_frame")
                    if frames
                    else "reference_image"
                )
                content.append(
                    {"type": "image_url", "role": role, "image_url": {"url": image}}
                )
            for kind, sources in (("audio", audios), ("video", videos)):
                content.extend(
                    {
                        "type": kind + "_url",
                        "role": "reference_" + kind,
                        kind + "_url": {"url": source},
                    }
                    for source in sources
                )
            body = {"model": model, "content": content}
            if mode == "seedance":
                body.update(
                    duration=p["duration"],
                    resolution=p["resolution"],
                    ratio="adaptive" if frames else p["ratio"],
                    watermark=bool(c.get("watermark", False)),
                    generate_audio=bool(c.get("generate_audio", False)),
                )
                for name in (
                    "camera_fixed",
                    "return_last_frame",
                    "service_tier",
                    "draft",
                ):
                    if name in c:
                        body[name] = c[name]
            elif not caps or caps[5] or caps[6] == "E":
                body.update(
                    resolution={"480p": "480P", "768p": "768P", "1440p": "2K"}.get(
                        p["resolution"], p["resolution"]
                    ),
                    ratio="adaptive" if frames else p["ratio"],
                )
                # AutoDL 1.0.27's deployed MiniMax decoder requires this
                # workflow's audio_duration; the API document contains both
                # spellings. This is verified against the actual decoder.
                body[
                    "audio_duration"
                    if model == "minimax_h3_image_audio_to_video"
                    else "duration"
                ] = p["duration"]
        elif mode == "autodl_native":
            # Known AutoDL workflows retain their documented native mapping;
            # custom/forward-compatible workflow IDs use the same field names
            # without requiring membership in WORKFLOWS.
            actual_model = (
                "wan2.2animate-v4-motion_retargeting"
                if model == "wan2.2-animate-move"
                else model
            )
            model = actual_model
            if model not in NO_TEXT_MODELS:
                body["prompt"] = prompt
            if caps and caps[5]:
                body[
                    "audio_duration"
                    if model == "minimax_h3_image_audio_to_video"
                    else "duration"
                ] = p["duration"]
                body["resolution"] = native_resolution(
                    caps[6], p["resolution"], p["ratio"], supported_resolutions
                )
            elif caps and caps[6] == "E":
                body["resolution"] = native_resolution(
                    "E", p["resolution"], p["ratio"], supported_resolutions
                )
            else:
                body.update(duration=p["duration"], resolution=p["resolution"])
            if (
                c.get("reference_mode") in {"first_frame", "last_frame"}
                and len(images) == 1
            ):
                body[c["reference_mode"]] = images[0]
            elif model in FRAME_MODELS and len(images) == 2:
                body.update(first_frame=images[0], last_frame=images[1])
            elif caps and caps[4] and images and videos:
                body.update(ref_image=images[0], ref_video=videos[0])
            else:
                body.update({f"ref_image_{i}": value for i, value in enumerate(images)})
                body.update({f"ref_audio_{i}": value for i, value in enumerate(audios)})
                body.update({f"ref_video_{i}": value for i, value in enumerate(videos)})
        elif mode == "dashscope":
            headers["X-DashScope-Async"] = "enable"
            # DashScope Wan has several generations of request shapes.  Keep
            # the legacy action-move payload byte-compatible, while using the
            # current generic Wan input names for every other model/media mix.
            if (
                model == "wan2.2-animate-move"
                and len(images) == 1
                and len(videos) == 1
                and not audios
            ):
                body = {
                    "model": model,
                    "input": {
                        "image_url": images[0],
                        "video_url": videos[0],
                        "watermark": bool(c.get("watermark", False)),
                    },
                    "parameters": {"mode": "wan-std", "check_image": True},
                }
            else:
                input_body = {}
                if prompt.strip():
                    input_body["prompt"] = prompt
                if c.get("negative_prompt"):
                    input_body["negative_prompt"] = c["negative_prompt"]
                reference_mode = c.get("reference_mode", "reference")
                if reference_mode == "first_last_frame":
                    if len(images) != 2:
                        raise VideoError("首尾帧模式需要恰好两张图片。")
                    input_body.update(
                        first_frame_url=images[0], last_frame_url=images[1]
                    )
                elif reference_mode in {"first_frame", "last_frame"}:
                    if len(images) != 1:
                        raise VideoError("首帧/尾帧模式需要恰好一张图片。")
                    input_body[reference_mode + "_url"] = images[0]
                elif images:
                    input_body["img_url"] = images[0]
                    if len(images) > 1:
                        input_body["image_urls"] = images
                if videos:
                    input_body["video_url"] = videos[0]
                    if len(videos) > 1:
                        input_body["video_urls"] = videos
                if audios:
                    input_body["audio_url"] = audios[0]
                    if len(audios) > 1:
                        input_body["audio_urls"] = audios
                if not input_body:
                    raise VideoError("Wan 请求至少需要提示词或参考媒体。")
                parameters = {
                    "duration": p["duration"],
                    "resolution": p["resolution"],
                    "ratio": p["ratio"],
                    "watermark": bool(c.get("watermark", False)),
                }
                if seed >= 0:
                    parameters["seed"] = seed
                if "prompt_extend" in c:
                    parameters["prompt_extend"] = c["prompt_extend"]
                body = {"model": model, "input": input_body, "parameters": parameters}
        else:
            try:
                template = json.loads(c.get("custom_body_template", "{}"))
                extra_headers = json.loads(c.get("custom_headers", "{}"))
            except (ValueError, TypeError) as exc:
                raise VideoError(
                    "自定义请求模板和请求头必须是合法 JSON 对象。"
                ) from exc
            if (
                not isinstance(template, dict)
                or not template
                or not isinstance(extra_headers, dict)
            ):
                raise VideoError("自定义请求模板和请求头必须是 JSON 对象。")
            serialized = json.dumps(template)
            if prompt and "{prompt}" not in serialized:
                raise VideoError("自定义视频模板必须包含 {prompt}，不能丢弃提示词。")
            for kind, sources in (
                ("images", images),
                ("audios", audios),
                ("videos", videos),
            ):
                if sources and "{" + kind + "}" not in serialized:
                    if (
                        kind == "images"
                        and len(images) == 1
                        and "{image}" in serialized
                    ):
                        continue
                    raise VideoError(
                        f"自定义视频模板必须用 {{{kind}}} 传递全部参考材料。"
                    )
            template_values = {
                "{model}": model,
                "{prompt}": prompt,
                "{duration}": p["duration"],
                "{resolution}": p["resolution"],
                "{ratio}": p["ratio"],
                "{aspect_ratio}": p["ratio"],
                "{size}": p["size"],
                "{reference_mode}": c.get("reference_mode", "reference"),
                "{images}": images,
                "{image}": images[0] if images else "",
                "{audios}": audios,
                "{videos}": videos,
                "{stream}": bool(c.get("use_stream")),
                **{
                    "{" + key + "}": value
                    for key, value in c.items()
                    if key
                    in (
                        "seed",
                        "watermark",
                        "generate_audio",
                        "negative_prompt",
                        "prompt_extend",
                        "camera_fixed",
                        "return_last_frame",
                        "service_tier",
                        "draft",
                    )
                },
            }
            body = render_template(
                prune_template_parameters(template, "video", template_values),
                template_values,
            )
            headers.update({str(k): str(v) for k, v in extra_headers.items()})
        if (
            seed >= 0
            and mode not in {"dashscope", "custom_endpoint"}
            and model not in NO_SEED_MODELS
        ):
            body["seed"] = seed
        create = (
            c.get("custom_create_path", "/v1/videos")
            if mode == "custom_endpoint"
            else CREATE_PATHS[mode]
        )
        query = (
            c.get("custom_query_path", "/v1/videos/{task_id}")
            if mode == "custom_endpoint"
            else QUERY_PATHS[mode]
        )
        return create.replace("{model}", quote(model, safe="")), query, body, headers

    def parse_task(self, data: dict) -> tuple[str, str, str, str]:
        mode = self.config.get("interface_mode", "minimax")
        if mode == "custom_endpoint":
            paths = {
                name: self.config.get("custom_" + name + "_path", default)
                for name, default in (
                    ("id", "id"),
                    ("status", "status"),
                    ("url", "url"),
                    ("error", "error.message"),
                )
            }
            return tuple(
                str(json_path(data, paths[name]) or "")
                for name in ("id", "status", "url", "error")
            )
        if not isinstance(data, dict):
            raise VideoError("视频接口没有返回有效任务对象。")
        raw_node = (
            data.get("task", data)
            if mode == "minimax"
            else data.get("output", data)
            if mode == "dashscope"
            else data.get("data", data)
            if mode == "autodl_native"
            else data
        )
        node = raw_node if isinstance(raw_node, dict) else data
        if node.get("modality") == "audio":
            raise InvalidMediaError(
                "视频接口返回了音频产物，无法作为视频发送；请检查模型配置。"
            )
        task_id = node.get("id") or node.get("task_id") or ""
        status = node.get("status") or node.get("task_status") or ""
        url = node.get("url") or node.get("video_url") or ""
        content = node.get("content") or {}
        if isinstance(content, dict):
            url = url or content.get("video_url") or content.get("url") or ""
        results = node.get("results") or []
        if isinstance(results, dict):
            url = url or results.get("video_url") or results.get("url") or ""
        elif isinstance(results, list):
            url = url or next(
                (
                    item.get("url", "")
                    for item in results
                    if isinstance(item, dict) and item.get("type", "video") == "video"
                ),
                "",
            )
        error = (
            node.get("error") or node.get("fail_reason") or node.get("message") or ""
        )
        if isinstance(error, dict):
            error = error.get("message") or error.get("code") or "视频任务失败"
        return str(task_id), str(status), str(url), concise_error_detail(error)

    async def _json_request(
        self, method: str, url: str, key: str, headers: dict, body=None
    ) -> dict:
        session = await self._get_session()
        authorization = (
            key
            if self.config.get("interface_mode") == "autodl_native"
            else "Bearer " + key
        )
        request_headers = {**headers, "Authorization": authorization}
        if self.config.get("interface_mode") == "gemini_official":
            request_headers = {**headers, "x-goog-api-key": key}
        timeout = aiohttp.ClientTimeout(
            total=max(1, int(self.config.get("timeout", 120)))
        )
        if method == "POST":
            track(state="submitted")
        async with session.request(
            method,
            url,
            json=body,
            headers=request_headers,
            allow_redirects=False if "x-goog-api-key" in request_headers else True,
            timeout=timeout,
            proxy=self._get_request_proxy(
                url,
                self.config.get("proxy_url") if self.config.get("use_proxy") else None,
            ),
        ) as resp:
            # Redact diagnostics, never task IDs or signed artifact URLs.
            text = await read_api_response(resp)
            track(raw=text, status=resp.status if method == "POST" else 0)
            if resp.status >= 400:
                detail = text.replace(key, "[redacted]")
                try:
                    error_data = json.loads(detail)
                    error = error_data.get("error", error_data)
                    if isinstance(error, dict):
                        detail = (
                            f"{error.get('code', '')} {error.get('message', '')}".strip()
                            or detail
                        )
                except (ValueError, AttributeError):
                    pass
                lowered = detail.lower()
                if "model_price_error" in lowered:
                    reason = "模型价格未配置或计费规则无效，请联系管理员"
                elif (
                    "no_eligible_channel" in lowered
                    or "no available channel" in lowered
                ):
                    reason = "没有可用模型渠道，请检查模型、渠道和分组权限"
                elif any(
                    word in lowered
                    for word in ("insufficient", "quota", "balance", "余额", "配额")
                ):
                    reason = "余额或配额不足，请检查账户额度"
                else:
                    reason = {
                        401: "API Key 鉴权失败",
                        403: "接口或模型访问被拒绝",
                        400: "模型参数或媒体输入不符合接口要求",
                        422: "模型参数或媒体输入不符合接口要求",
                        404: "接口路径、模型或任务不存在",
                        410: "任务或结果地址已过期",
                        429: "上游限流或任务并发已满",
                    }.get(
                        resp.status,
                        "上游服务异常" if resp.status >= 500 else "视频接口请求失败",
                    )
                raise VideoHttpError(
                    f"{reason}（HTTP {resp.status}）：{concise_error_detail(detail)}",
                    resp.status,
                )
            try:
                if "text/event-stream" in resp.headers.get("Content-Type", "").lower():
                    messages = []
                    for line in text.splitlines():
                        stripped = line.strip()
                        if not stripped.startswith("data:"):
                            continue
                        payload = stripped[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        try:
                            messages.append(json.loads(payload))
                        except json.JSONDecodeError:
                            continue
                    # A heartbeat may follow the useful task object.
                    data = next(
                        (
                            item
                            for item in reversed(messages)
                            if isinstance(item, dict) and any(self.parse_task(item)[:3])
                        ),
                        None,
                    )
                else:
                    data = json.loads(text)
            except (ValueError, TypeError) as exc:
                raise VideoError("视频接口返回了无法解析的 JSON/SSE。") from exc
            if not isinstance(data, dict):
                raise VideoError("视频接口没有返回任务对象。")
            return data

    async def generate(
        self,
        prompt: str,
        images: list[bytes],
        audios: list[str] | None = None,
        videos: list[str] | None = None,
        duration: int = 0,
        options=None,
    ) -> VideoResult:
        _, manager = self.prepare(
            prompt, images, audios or [], videos or [], duration, options
        )
        return await manager._generate(
            prompt,
            images,
            audios or [],
            videos or [],
            (options.duration if options else duration),
        )

    async def _save_job_record(self, job: Path, info: dict) -> bool:
        """Persist task metadata without abandoning an already paid task.

        Args:
            job: Metadata file for this task.
            info: Public task ID and progress, without credentials or inputs.

        Returns:
            Whether this update was saved successfully.
        """
        content = json.dumps(info, ensure_ascii=False)

        def save():
            temporary = job.with_suffix(".tmp")
            try:
                temporary.write_text(content, "utf-8")
                temporary.replace(job)
            finally:
                temporary.unlink(missing_ok=True)

        try:
            await asyncio.to_thread(save)
        except OSError as exc:
            logger.warning(
                "Could not save video task %s; continuing with its in-memory ID: %s",
                info.get("task_id", ""),
                exc,
            )
            return False
        return True

    async def _generate(self, prompt, images, audios, videos, duration) -> VideoResult:
        create, query, body, headers = self.build_request(
            prompt,
            [image_source(i) for i in images],
            audios or [],
            videos or [],
            duration,
        )
        base = str(self.config.get("base_url", "") or "")
        create_url = endpoint(base, create)
        # Check the query template before spending money.
        if "{task_id}" not in query:
            raise VideoError("视频查询路径必须包含 {task_id}。")
        endpoint(base, query.replace("{task_id}", "check"))
        key = await self.get_key()
        if not key:
            raise VideoError("请配置生视频 API Key。")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        job = self.data_dir / (uuid.uuid4().hex + ".json")
        # No retries for POST: network ambiguity must not cause a second charge.
        try:
            data = await self._json_request("POST", create_url, key, headers, body)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise VideoError(
                "视频提交连接中断，任务可能已创建；请先核对上游任务记录，勿立即重复提交。"
            ) from exc
        task_id, status, url, error = self.parse_task(data)
        error = error.replace(key, "[redacted]")
        url_expires_at = _url_expiry(data, url)
        if not task_id and not url:
            if error:
                track(state="failed")
                raise VideoError(f"视频提交失败：{concise_error_detail(error)}")
            raise VideoError("接口没有返回任务 ID 或视频地址；请核对任务记录后再提交。")
        info = {
            "task_id": task_id,
            "mode": self.config.get("interface_mode"),
            "model": self.config.get("model"),
            "created_at": time.time(),
            "status": status,
        }
        record_saved = await self._save_job_record(job, info)
        deadline = time.monotonic() + max(1, int(self.config.get("poll_timeout", 900)))
        interval = max(1.0, float(self.config.get("poll_interval", 5)))
        success = {"completed", "succeeded", "success"}
        failure = {
            "failed",
            "failure",
            "cancelled",
            "canceled",
            "expired",
            "error",
            "timeout",
        }
        if self.config.get("interface_mode") == "custom_endpoint":
            success.update(
                s.strip().lower()
                for s in str(self.config.get("custom_success_status", "")).split(",")
                if s.strip()
            )
            failure.update(
                s.strip().lower()
                for s in str(self.config.get("custom_failure_status", "")).split(",")
                if s.strip()
            )
        transient_errors = 0
        while True:
            normalized = status.strip().lower()
            if normalized in failure:
                track(state="failed")
                info.update(status=status)
                await self._save_job_record(job, info)
                raise VideoError(
                    f"视频任务失败（ID：{task_id}）：{concise_error_detail(error or status)}"
                )
            if normalized in success or (url and not status):
                if not url:
                    raise VideoError(f"任务 {task_id} 已完成，但接口未返回视频地址。")
                break
            if not task_id:
                raise VideoError(
                    "接口未返回可查询的任务 ID："
                    + (concise_error_detail(error) or "请核对上游任务记录，勿重复提交。")
                )
            if time.monotonic() >= deadline:
                record_note = (
                    "任务记录已保留"
                    if record_saved
                    else "本地任务记录写入失败，请保存此任务 ID"
                )
                raise VideoError(
                    f"视频等待超时；任务 ID：{task_id}。{record_note}，请查询上游结果，勿重复提交。"
                )
            await asyncio.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            try:
                poll_url = endpoint(
                    base, query.replace("{task_id}", quote(task_id, safe=""))
                )
                remaining = max(0.01, deadline - time.monotonic())
                data = await asyncio.wait_for(
                    self._json_request("GET", poll_url, key, headers), remaining
                )
                _, status, url, error = self.parse_task(data)
                error = error.replace(key, "[redacted]")
                url_expires_at = _url_expiry(data, url) or url_expires_at
                transient_errors = 0
            except InvalidMediaError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, VideoError) as exc:
                if (
                    isinstance(exc, VideoHttpError)
                    and exc.status < 500
                    and exc.status not in {408, 429}
                ):
                    raise VideoError(
                        f"视频查询失败（任务 ID：{task_id}）：{concise_error_detail(exc)}。请核对原任务，勿重复提交。"
                    ) from exc
                transient_errors += 1
                if transient_errors > 3 or time.monotonic() >= deadline:
                    raise VideoError(
                        f"视频查询中断；任务 ID：{task_id}。任务仍可在上游查询，请勿重复提交。"
                    ) from exc
        track(state="completed")
        info.update(status="completed", url=url)
        if url_expires_at:
            info["url_expires_at"] = url_expires_at
        await self._save_job_record(job, info)
        try:
            path = await self.download_video(url, key, base)
        except InvalidMediaError:
            raise
        except (VideoError, OSError) as exc:
            raise VideoDownloadError(
                f"视频已完成但下载失败（ID：{task_id}）：{exc}。",
                url,
                url_expires_at,
            ) from exc
        info.update(status="completed", path=str(path))
        await self._save_job_record(job, info)
        return VideoResult(
            path,
            task_id,
            str(self.config.get("model")),
            url,
            url_expires_at,
        )

    async def download_video(self, url: str, key: str, base: str) -> Path:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username
            or parsed.password
        ):
            raise VideoError("视频结果必须是有效的 HTTP(S) 下载地址。")
        path = self.data_dir / (uuid.uuid4().hex + ".mp4")
        timeout = max(
            1,
            int(
                self.config.get("result_video_download_timeout")
                or self.config.get("timeout")
                or 300
            ),
        )
        attempts = media_attempts(self.config, "video")
        max_size = max(1, int(self.config.get("max_video_size_mb") or 100)) * 1024 * 1024
        # Public artifact URLs never receive the API key, even on the same host.
        # Authorization is reserved for the OpenAI ownership-checked /content URL.
        b = urlsplit(base)
        base_host = (b.hostname or "").lower()
        protected = (parsed.scheme, parsed.netloc) == (
            b.scheme,
            b.netloc,
        ) and re.search(r"/v1/videos/[^/]+/content$", parsed.path)
        headers = {"Authorization": "Bearer " + key} if protected else {}
        session = await self._get_session()
        use_proxy = (
            self.config.get("proxy_url")
            if self.config.get("use_proxy")
            else None
        )

        for attempt in range(attempts):
            try:
                current = url
                ensure_safe_artifact_url(current, base_host)
                downloaded = False
                for _hop in range(6):
                    cur_headers = headers if current == url else {}
                    cur_proxy = self._get_request_proxy(current, use_proxy)
                    async with session.get(
                        current,
                        headers=cur_headers,
                        timeout=aiohttp.ClientTimeout(total=timeout),
                        proxy=cur_proxy,
                        allow_redirects=False,
                    ) as resp:
                        if resp.status in {301, 302, 303, 307, 308}:
                            loc = resp.headers.get("Location")
                            if not loc:
                                raise aiohttp.ClientError("重定向缺少 Location")
                            current = urljoin(current, loc)
                            ensure_safe_artifact_url(current, base_host)
                            continue
                        resp.raise_for_status()
                        if resp.content_length and resp.content_length > max_size:
                            raise VideoError(
                                "视频超过下载大小上限，请在配置中调整最大视频大小。"
                            )
                        total = 0
                        with path.open("wb") as output:
                            async for chunk in resp.content.iter_chunked(64 * 1024):
                                total += len(chunk)
                                if total > max_size:
                                    raise VideoError("视频超过下载大小上限。")
                                output.write(chunk)
                        downloaded = True
                        break
                if not downloaded:
                    raise aiohttp.ClientError("视频下载重定向次数过多")
                with path.open("rb") as check:
                    head = check.read(64)
                if total < 12 or head[4:8] != b"ftyp":
                    track(state="failed")
                    raise InvalidMediaError(
                        "接口返回的结果不是有效 MP4 视频，本次生成失败。"
                    )
                return path
            except (InvalidMediaError, UnsafeUrlError, VideoError) as exc:
                path.unlink(missing_ok=True)
                if isinstance(exc, UnsafeUrlError):
                    track(state="failed")
                    raise InvalidMediaError(str(exc)) from exc
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                path.unlink(missing_ok=True)
                if attempt + 1 >= attempts:
                    raise VideoError(
                        "视频已生成，但下载失败；任务记录已保留，可从上游取回视频。"
                    ) from exc
                await asyncio.sleep(1)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        raise VideoError("视频下载失败。")
