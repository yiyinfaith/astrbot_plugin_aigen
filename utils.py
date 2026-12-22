import asyncio
import ipaddress
import json
import re
import socket
from contextlib import asynccontextmanager
from time import monotonic
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import aiohttp.abc

_API_VERSION_SEGMENT = re.compile(r"^v\d+(?:(?:alpha|beta)\d*)?$", re.IGNORECASE)
MAX_IMAGE_BYTES = 100 * 1024 * 1024
MAX_API_RESPONSE_BYTES = 150 * 1024 * 1024


def stream_lines(text: str) -> list[str]:
    """Split an SSE body at line ends only; ``splitlines`` also breaks at U+2028 inside JSON."""
    return re.split(r"\r\n|\n|\r", text)


def concise_error_detail(value: Any, limit: int = 220, _depth: int = 0) -> str:
    """Extract a short, credential-safe explanation from an upstream error."""
    if _depth > 6:
        return ""
    if isinstance(value, dict):
        code = value.get("code") or value.get("type") or ""
        message = next(
            (
                value.get(key)
                for key in ("message", "detail", "reason", "status_msg", "error")
                if isinstance(value.get(key), (str, dict, list)) and value.get(key)
            ),
            "",
        )
        if isinstance(message, (dict, list)):
            message = concise_error_detail(message, limit, _depth + 1)
        text = f"{code}: {message}" if code and message else str(message or code)
    elif isinstance(value, list):
        parts = [
            detail
            for item in value[:5]
            if (detail := concise_error_detail(item, limit, _depth + 1))
        ]
        text = "; ".join(parts)
    else:
        text = str(value or "")
        if isinstance(value, str):
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                return concise_error_detail(parsed, limit, _depth + 1)
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"(?i)bearer\s+[^\s,;]+", "Bearer [redacted]", text)
    text = re.sub(
        r"(?i)\b(api[_ -]?key|token|secret|password)\s*[:=]\s*[^\s,;]+",
        r"\1=[redacted]",
        text,
    )
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}\b", "[redacted]", text)
    lines = [
        re.sub(r"\s+", " ", line).strip()
        for line in text.splitlines()
        if line.strip()
        and not re.search(r"(?i)(traceback|file \".*\", line \d+| at .+\(.+\))", line)
    ]
    text = " ".join(lines)
    text = re.sub(r"\s+", " ", text).strip(" \t\r\n{}\"'")
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def error_text(error: Any) -> str:
    """Describe an error in words; timeouts and some network errors carry no text."""
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return "等待接口响应超时，上游可能仍在处理并计费；请先核对上游记录，不要立即重复提交。"
    if isinstance(error, BaseException):
        return str(error).strip() or type(error).__name__
    return str(error or "")


def friendly_generation_error(kind: str, error: Any, guidance: str) -> str:
    """Keep a useful error detail and append one actionable next step."""
    detail = concise_error_detail(
        error_text(error) if isinstance(error, BaseException) else error
    )
    message = f"{kind}生成未能继续：{detail or '接口未提供具体原因。'}"
    if guidance:
        message += "\n" + guidance
    return message


async def read_api_response(response) -> str:
    """Drain real response traffic while discarding SSE comment heartbeats.

    Heartbeats must originate at the server/gateway. Reading chunks keeps the
    socket active without accumulating comments or treating them as a result.
    The caller's configured total timeout and cancellation remain authoritative.
    """
    if not callable(getattr(getattr(response, "content", None), "iter_any", None)):
        return await response.text()  # Compatibility with host response wrappers.
    is_sse = "text/event-stream" in response.headers.get("Content-Type", "").lower()
    data = bytearray()
    line_start = True
    comment = False

    def append(chunk):
        if len(data) + len(chunk) > MAX_API_RESPONSE_BYTES:
            raise ValueError("API 响应超过 150MB 上限；已提交的生成请求不会自动重试。")
        data.extend(chunk)

    async for chunk in response.content.iter_any():
        if not is_sse:
            append(chunk)
            continue
        # Split only the new chunk: repeatedly scanning a growing base64 line
        # makes large generated images quadratic in size.
        pieces = chunk.split(b"\n")
        for index, piece in enumerate(pieces):
            piece = piece.rstrip(b"\r")
            if line_start and piece:
                comment = piece.startswith(b":")
                line_start = False
            if not comment and piece:
                append(piece)
            if index < len(pieces) - 1:
                if not line_start and not comment:
                    append(b"\n")
                line_start = True
                comment = False
    return data.decode(response.charset or "utf-8", errors="replace")


async def read_image_response(response) -> bytes:
    """Bound downloads even when Content-Length is absent or incorrect.

    Args:
        response: The HTTP response supplying image bytes.

    Returns:
        Downloaded bytes within the image size limit.

    Raises:
        ValueError: If the image exceeds the size limit.
    """
    if response.content_length and response.content_length > MAX_IMAGE_BYTES:
        raise ValueError("图片超过 100MB 下载上限。")
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        if len(data) + len(chunk) > MAX_IMAGE_BYTES:
            raise ValueError("图片超过 100MB 下载上限。")
        data.extend(chunk)
    return bytes(data)


def is_public_ip(value: str) -> bool:
    """Return whether an address is globally routable (not loopback/LAN/etc.)."""
    try:
        address = ipaddress.ip_address(str(value).split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return address.is_global and not address.is_multicast


# Clash, sing-box and similar tools answer DNS queries with addresses from this
# range and connect to the real host themselves.
_FAKE_IP_RANGE = ipaddress.ip_network("198.18.0.0/15")
_LAN_SUFFIXES = (".lan", ".home", ".corp", ".intranet", ".home.arpa")
_FAKE_IPV6_RANGE = ipaddress.ip_network("fc00::/7")


_fake_ip_state = {"until": 0.0, "active": False}


async def _fake_ip_dns() -> bool:
    """Return whether this host's DNS hands out fake addresses, checked every 10 minutes.

    Elsewhere the range may hold real internal services, so it is not public by itself.
    """
    if monotonic() >= _fake_ip_state["until"]:
        keep = 600
        try:
            infos = await asyncio.get_running_loop().getaddrinfo("example.com", 443)
            active = any(ipaddress.ip_address(info[4][0]) in _FAKE_IP_RANGE for info in infos)
        except (OSError, ValueError):
            keep, active = 5, bool(_fake_ip_state["active"])
        _fake_ip_state.update(until=monotonic() + keep, active=active)
    return bool(_fake_ip_state["active"])


async def _public_addresses(values: list[str], *, proxied: bool = False) -> list[str]:
    """Keep the addresses of a hostname that are safe to connect to.

    With fake-IP DNS the tool behind it connects to the real host, so its addresses
    count as public. Its private IPv6 ones do not if a proxy might use them itself.
    """

    def within(value: str, network) -> bool:
        return ipaddress.ip_address(value.split("%", 1)[0]) in network

    fake = any(within(value, _FAKE_IP_RANGE) for value in values) and await _fake_ip_dns()
    return [
        value
        for value in values
        if is_public_ip(value)
        or (fake and within(value, _FAKE_IP_RANGE))
        or (fake and not proxied and within(value, _FAKE_IPV6_RANGE))
    ]


class UnsafeUrlError(ValueError):
    """Raised when a URL resolves to a local, private, or disallowed address."""


def redact_url_for_log(url: Any) -> str:
    """Return URL without credentials or query string for safe logging/errors."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if not parts.scheme or not parts.netloc:
            return raw.split("?", 1)[0]
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port else host
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return raw.split("?", 1)[0]


def ensure_safe_artifact_url(url: str, allowed_host: str = "") -> bool:
    """Validate an upstream-returned artifact URL against SSRF targets.

    Allows the administrator-configured API host (``allowed_host``) and public
    domains (including when local TUN/proxy Fake-IP DNS is active), while
    blocking non-HTTP(S) schemes, embedded credentials, ``localhost``/internal
    hostnames, and literal private/loopback/link-local/metadata IP addresses.

    Returns ``True`` when the URL targets ``allowed_host`` directly.
    """
    parts = urlsplit(str(url or ""))
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if parts.scheme not in {"http", "https"} or not host or parts.username or parts.password:
        raise UnsafeUrlError("返回产物链接协议或认证格式不受支持。")
    clean_allowed = (allowed_host or "").strip().lower().rstrip(".")
    if clean_allowed and host == clean_allowed:
        return True
    if host in {"localhost", "ip6-localhost", "ip6-loopback"} or host.endswith(
        (".localhost", ".local", ".internal")
    ):
        raise UnsafeUrlError("出于安全考虑，拒绝访问指向本机或内网域名的产物链接。")
    host_no_zone = host.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(host_no_zone)
    except ValueError:
        try:
            addr = ipaddress.IPv4Address(socket.inet_aton(host_no_zone))
        except OSError:
            return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    if not (addr.is_global and not addr.is_multicast):
        raise UnsafeUrlError("出于安全考虑，拒绝访问指向本机或内网 IP 的产物链接。")
    return False


async def check_artifact_url(
    url: str, base_url: str = "", *, strict: bool = False, proxied: bool = False
) -> None:
    """Validate an artifact URL, including the addresses its hostname resolves to.

    Images, audio and video are only delivered when their content is valid media,
    and self-hosted gateways often serve them from a private storage name, so for
    those only the bot host itself is off limits. A link the model wrote in its
    answer may point anywhere and the file may hold anything: ``strict`` admits
    public addresses only, plus the exact API service.

    Args:
        url: The artifact URL or a redirect target.
        base_url: The configured API address.
        strict: Reject every private address and other services on the API host.
        proxied: The request goes through a proxy, which resolves the name itself.
            Strict checks still look at the local result, because the proxy may run
            on the same network.

    Raises:
        UnsafeUrlError: If the URL is not allowed.
        aiohttp.ClientError: If a media host resolves to the bot host itself.
    """

    def port(value) -> int:
        return value.port or (443 if value.scheme == "https" else 80)

    parts, base = urlsplit(str(url or "")), urlsplit(str(base_url or ""))
    if ensure_safe_artifact_url(url, base.hostname or ""):
        if not strict or port(parts) == port(base):
            return
        ensure_safe_artifact_url(url)
    if proxied and not strict:
        return
    host = (parts.hostname or "").lower().rstrip(".")
    if strict and (("." not in host and ":" not in host) or host.endswith(_LAN_SUFFIXES)):
        # A proxy may know such a name even if this host does not.
        raise UnsafeUrlError("出于安全考虑，拒绝访问指向内网主机名的产物链接。")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            parts.hostname, port(parts), type=socket.SOCK_STREAM
        )
    except (OSError, UnicodeError) as exc:
        if strict and proxied:
            # Possibly an internal name that only the proxy's network knows.
            raise UnsafeUrlError("产物链接的域名无法解析，未自动下载。") from exc
        return  # The download itself reports an unknown host.
    addresses = [str(info[4][0]) for info in infos]
    if strict:
        if await _public_addresses(addresses, proxied=proxied) != addresses:
            raise UnsafeUrlError("出于安全考虑，拒绝访问指向本机或内网地址的产物链接。")
        return
    parsed = [ipaddress.ip_address(value.split("%", 1)[0]) for value in addresses]
    parsed = [getattr(value, "ipv4_mapped", None) or value for value in parsed]
    if any(value.is_loopback or value.is_link_local or value.is_unspecified for value in parsed):
        # Filtering DNS servers answer blocked public names like this, too. The result
        # exists, so this is a failed download that still offers its public link.
        raise aiohttp.ClientError("产物域名在服务器上解析到了本机地址，无法下载")


async def ensure_public_url(url: str, *, proxied: bool = False) -> None:
    """Reject user-supplied URLs that point at the bot host or a private network.

    Args:
        url: An HTTP(S) URL taken from untrusted message text.
        proxied: The request goes through a proxy.

    Raises:
        UnsafeUrlError: If the scheme is unsupported or any resolved address is private.
    """
    parts = urlsplit(str(url or ""))
    host = parts.hostname or ""
    if parts.scheme not in {"http", "https"} or not host:
        raise UnsafeUrlError("图片链接必须是 http(s) 公网地址。")
    try:
        ipaddress.ip_address(host)
        public = is_public_ip(host)
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, parts.port or (443 if parts.scheme == "https" else 80)
            )
        except OSError as exc:
            raise UnsafeUrlError("图片链接的域名无法解析。") from exc
        addresses = [str(info[4][0]) for info in infos]
        public = bool(addresses) and (
            await _public_addresses(addresses, proxied=proxied) == addresses
        )
    if not public:
        raise UnsafeUrlError("出于安全考虑，不读取指向本机或内网地址的图片链接。")


class PublicResolver(aiohttp.abc.AbstractResolver):
    """Resolve hostnames but only connect to globally routable addresses."""

    def __init__(self):
        self._resolver = aiohttp.DefaultResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        records = await self._resolver.resolve(host, port, family)
        allowed = await _public_addresses([record["host"] for record in records])
        records = [record for record in records if record["host"] in allowed]
        if not records:
            raise UnsafeUrlError("出于安全考虑，不读取指向本机或内网地址的图片链接。")
        return records

    async def close(self):
        await self._resolver.close()


@asynccontextmanager
async def artifact_session(
    session: aiohttp.ClientSession,
    url: str,
    base_url: str = "",
    *,
    strict: bool = False,
    proxied: bool = False,
):
    """Check an artifact URL and yield the session that may request it.

    A strict direct download uses a session that filters the resolved addresses, so
    a name cannot point elsewhere between the check and the connection.
    """
    await check_artifact_url(url, base_url, strict=strict, proxied=proxied)
    api_host = (urlsplit(str(base_url or "")).hostname or "").lower()
    if not strict or proxied or (urlsplit(url).hostname or "").lower() == api_host:
        yield session
        return
    connector = aiohttp.TCPConnector(resolver=PublicResolver())
    async with aiohttp.ClientSession(connector=connector) as public:
        yield public


def norm_id(raw_id: Any) -> str:
    """标准化 ID 为字符串"""
    if raw_id is None:
        return ""
    return str(raw_id).strip()


def match_keyword_in_text(
    text: Any,
    keywords: Any,
    *,
    require_boundaries: bool = True,
) -> tuple[str, int] | None:
    """Match the longest configured keyword.

    When ``require_boundaries`` is enabled, this mirrors the local memelite
    plugin's non-fuzzy matching: a keyword must be at the start/end of the
    message or next to whitespace.  A QQ ``@`` mention is a special boundary,
    because AstrBot may serialize an ``At`` component without inserting spaces
    (for example, ``@小明手办化`` or ``手办化@小明``).  Digits and other
    attached text are not boundaries, so ``手办化123`` cannot trigger a
    preset.  Callers that intentionally keep fuzzy matching can disable this
    check explicitly.
    """

    def _left_boundary(value: str, index: int) -> bool:
        if index <= 0 or value[index - 1].isspace():
            return True
        token_start = index - 1
        while token_start >= 0 and not value[token_start].isspace():
            token_start -= 1
        token = value[token_start + 1 : index]
        return token.startswith("@") and len(token) > 1

    def _right_boundary(value: str, end: int) -> bool:
        if end >= len(value) or value[end].isspace():
            return True
        token_end = end
        while token_end < len(value) and not value[token_end].isspace():
            token_end += 1
        token = value[end:token_end]
        return token.startswith("@") and len(token) > 1

    value = str(text or "")
    candidates_set: set[str] = set()
    for raw_keyword in keywords or []:
        if raw_keyword is None:
            continue
        keyword = str(raw_keyword).strip()
        if keyword:
            candidates_set.add(keyword)
    candidates = sorted(candidates_set, key=lambda item: (-len(item), item))
    for keyword in candidates:
        search_from = 0
        while True:
            index = value.find(keyword, search_from)
            if index < 0:
                break
            end = index + len(keyword)
            if not require_boundaries or (
                _left_boundary(value, index) and _right_boundary(value, end)
            ):
                return keyword, index
            search_from = index + 1
    return None


def normalize_api_root(raw_url: Any) -> str:
    """Extract an API root while removing version and endpoint suffixes.

    Args:
        raw_url: Configured base URL or complete API endpoint URL.

    Returns:
        The normalized API root without query parameters or endpoint suffixes.
    """
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        return ""

    parsed = urlsplit(url)
    if not parsed.scheme or not parsed.netloc:
        # 配置项正常应为绝对 URL；这里仍对异常输入做保守的字符串清理。
        clean = re.split(r"[?#]", url, maxsplit=1)[0].rstrip("/")
        clean = re.sub(
            r"/(?:v\d+(?:(?:alpha|beta)\d*)?)(?:/.*)?$",
            "",
            clean,
            flags=re.IGNORECASE,
        )
        clean = re.sub(
            r"/(?:chat/completions|images/(?:generations|edits)|responses?|models(?:/.*)?)$",
            "",
            clean,
            flags=re.IGNORECASE,
        )
        return clean.rstrip("/")

    segments = [segment for segment in parsed.path.split("/") if segment]
    cut_at = len(segments)

    for index, segment in enumerate(segments):
        lower_segment = segment.lower()
        if _API_VERSION_SEGMENT.fullmatch(segment):
            cut_at = index
            break
        if lower_segment == "models":
            cut_at = index
            break
        if lower_segment in {"response", "responses"}:
            cut_at = index
            break
        if (
            lower_segment == "chat"
            and index + 1 < len(segments)
            and segments[index + 1].lower() == "completions"
        ):
            cut_at = index
            break
        if (
            lower_segment == "images"
            and index + 1 < len(segments)
            and segments[index + 1].lower() in {"generations", "edits"}
        ):
            cut_at = index
            break

    root_path = "/" + "/".join(segments[:cut_at]) if cut_at else ""
    return urlunsplit(
        (parsed.scheme, parsed.netloc, root_path.rstrip("/"), "", "")
    ).rstrip("/")


def extract_image_urls_from_text(text: str) -> list[str]:
    """从用户文本中提取公网图片链接。

    用户文本不可信，不提取服务器本地文件路径，避免读取宿主机文件并发送给上游。
    """
    image_urls = []

    # 网络 URL；结尾断言需单独允许字符串末尾（字符集中的 $ 只是普通字符）。
    # 中文标点不属于 URL，链接后直接跟中文（“…/a.png，改成蓝色”）也要能识别。
    stop = r"\s<>\"'\)，。；：、！？（）【】《》“”‘’"
    end = rf"(?=[{stop}|\u3400-\u9fff]|$)"
    url_patterns = [
        rf"https?://[^{stop}]+\.(?:jpg|jpeg|png|gif|bmp|webp)(?:\?[^{stop}]*)?{end}",
    ]
    for pattern in url_patterns:
        matches = re.findall(pattern, text, re.IGNORECASE)
        for match in matches:
            if match and match not in image_urls:
                image_urls.append(match)

    return image_urls
