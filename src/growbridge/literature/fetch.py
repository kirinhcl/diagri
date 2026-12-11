"""Fetch web sources the model picked, from public addresses only.

This is the SSRF boundary of the literature agent: every hop (first request and
each redirect) is resolved here, all answers must be public, and the request goes
to the checked IP literal with the original name kept in ``Host`` and SNI, so a
second DNS answer cannot swap in a LAN address.
"""

import asyncio
import ipaddress
import re
import socket
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from growbridge.archive.clock import Clock
from growbridge.literature.text import ALLOWED_TYPES

USER_AGENT = "growbridge-literature/1"
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
DEFAULT_PORTS = {"http": 80, "https": 443}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_V4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_V4_COMPATIBLE = ipaddress.ip_network("::/96")
_GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")
# Special-purpose IPv6 ranges, listed so the verdict does not depend on the
# interpreter's own tables (Python 3.11 and 3.13 disagree on several).
_V6_SPECIAL = tuple(
    ipaddress.ip_network(n) for n in ("2001::/23", "2001:db8::/32", "3fff::/20", "5f00::/16")
)
_GZIP_WBITS = 16 + zlib.MAX_WBITS
# A refusal reaches the model as an error result, unwrapped and before the web gate closes. A
# server can write words within any syntax (a host name, a media type), so a refusal names a
# content type only from a fixed list, and a host only when the model itself asked for it.
UNRECOGNISED = "unrecognised"
REDIRECT = "redirect"  # what a refusal names in place of a host a redirect chose
ECHOED_TYPES = ALLOWED_TYPES | frozenset(
    {
        "application/octet-stream",
        "application/zip",
        "application/json",
        "application/xml",
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "video/mp4",
        "audio/mpeg",
    }
)
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_NAME = re.compile(rf"(?:{_LABEL}\.)*{_LABEL}\.?")
_IP_CHARACTERS = re.compile(r"[0-9a-f:.]+")
MAX_HOST = 253

Resolver = Callable[[str, int], Awaitable[list[str]]]


class FetchRefused(Exception):
    def __init__(self, reason: str, **params: object):
        super().__init__(reason)
        self.reason = reason
        self.params: dict[str, object] = dict(params)


def echoable_content_type(value: object) -> str:
    """``value`` if it is one of ``ECHOED_TYPES``, else ``UNRECOGNISED``."""
    return value if isinstance(value, str) and value in ECHOED_TYPES else UNRECOGNISED


def safe_host(value: object) -> str:
    """``value`` if it is a lowercase LDH host name or a plain IP address (no zone), else
    ``UNRECOGNISED``."""
    if not isinstance(value, str) or not 0 < len(value) <= MAX_HOST:
        return UNRECOGNISED
    if _HOST_NAME.fullmatch(value):
        return value
    if _IP_CHARACTERS.fullmatch(value) and _is_ip_literal(value):
        return value
    return UNRECOGNISED


def requested_host(url: str) -> str | None:
    """The host of ``url`` as the fetcher sees it (punycode, no brackets); None if unparsable."""
    try:
        return _ascii_host(httpx.URL(url))
    except (httpx.InvalidURL, UnicodeError):
        return None


def echoable_host(value: object, requested: str | None) -> str:
    """The host a refusal may name: ``value`` when it is the ``requested`` host (and plain host
    syntax), ``REDIRECT`` as given, and ``UNRECOGNISED`` for anything else."""
    if value == REDIRECT:
        return REDIRECT
    if requested is not None and value == requested:
        return safe_host(value)
    return UNRECOGNISED


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, ValueError):
        return []
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip in _NAT64 or ip in _V4_TRANSLATED or ip in _V4_COMPATIBLE:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return _is_public_v6(ip)
    return ip.is_global and not ip.is_multicast


def _is_public_v6(ip: ipaddress.IPv6Address) -> bool:
    if ip.teredo is not None or ip in _NAT64_LOCAL:
        return False
    embedded = _embedded_ipv4(ip)
    if embedded is not None:
        return is_public(str(embedded))
    if ip not in _GLOBAL_UNICAST or any(ip in net for net in _V6_SPECIAL):
        return False
    return ip.is_global and not ip.is_multicast


@dataclass(frozen=True)
class FetchedPage:
    url: str
    final_url: str
    status: int
    content_type: str
    charset: str | None
    body: bytes
    fetched_at: float


@dataclass(frozen=True)
class _Reply:
    status: int
    location: str | None
    content_type: str
    charset: str | None
    body: bytes = b""


def _split_content_type(value: str) -> tuple[str, str | None]:
    media, _, params = value.partition(";")
    charset = None
    for part in params.split(";"):
        key, _, val = part.partition("=")
        if key.strip().lower() == "charset" and val.strip():
            charset = val.strip().strip('"')
    return media.strip().lower(), charset


def _ascii_host(url: httpx.URL) -> str:
    """Punycode host without IPv6 brackets; what DNS, Host and SNI must all use."""
    return url.raw_host.decode("ascii")


def _host_header(url: httpx.URL) -> str:
    name = _ascii_host(url)
    host = f"[{name}]" if ":" in name else name
    return f"{host}:{url.port}" if url.port is not None else host


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _make_decoder(content_encoding: str | None) -> "zlib._Decompress | None":
    encoding = (content_encoding or "identity").strip().lower()
    if encoding == "identity":
        return None
    if encoding in ("gzip", "x-gzip"):
        return zlib.decompressobj(_GZIP_WBITS)
    if encoding == "deflate":
        return zlib.decompressobj(zlib.MAX_WBITS)
    raise FetchRefused("fetch_failed")


def _decode(decoder: "zlib._Decompress | None", raw: bytes, budget: int) -> bytes:
    """Decode one network chunk, producing at most ``budget + 1`` bytes.

    Input after the end of the compressed stream (a second member, trailing junk)
    is refused: it would otherwise be dropped silently, or retained unchecked.
    """
    if decoder is None:
        return raw
    out: list[bytes] = []
    size = 0
    data = raw
    while data and size <= budget:
        if decoder.eof:
            raise FetchRefused("fetch_failed")
        piece = decoder.decompress(data, budget - size + 1)
        if decoder.eof and decoder.unused_data:
            raise FetchRefused("fetch_failed")
        if not piece:
            break
        out.append(piece)
        size += len(piece)
        data = decoder.unconsumed_tail
    return b"".join(out)


class SafeFetcher:
    def __init__(
        self,
        *,
        clock: Clock,
        resolve: Resolver = system_resolver,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 30.0,
        max_bytes: int = 20_000_000,
        max_redirects: int = 5,
    ):
        self._clock = clock
        self._resolve = resolve
        self._transport = transport
        self._timeout = timeout_seconds
        self._max_bytes = max_bytes
        self._max_redirects = max_redirects

    async def fetch(self, url: str) -> FetchedPage:
        """Fetch ``url``; ``timeout_seconds`` bounds the whole call, every hop included."""
        try:
            async with asyncio.timeout(self._timeout):
                return await self._follow(url, httpx.URL(url))
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise FetchRefused("fetch_timeout") from exc
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError, zlib.error) as exc:
            raise FetchRefused("fetch_failed") from exc

    async def _follow(self, start: str, current: httpx.URL) -> FetchedPage:
        requested = _ascii_host(current)
        for hop in range(self._max_redirects + 1):
            address = await self._checked_address(current, requested)
            reply = await self._request(current, address)
            if reply.status not in REDIRECT_STATUSES:
                return self._page(start, current, reply)
            if hop == self._max_redirects:
                break
            if not reply.location:
                raise FetchRefused("fetch_failed")
            current = current.join(reply.location)
        raise FetchRefused("too_many_redirects")

    async def _checked_address(self, url: httpx.URL, requested: str) -> str:
        if url.scheme not in DEFAULT_PORTS or url.userinfo:
            raise FetchRefused("scheme_not_allowed")
        host = _ascii_host(url)
        if not host:
            raise FetchRefused("fetch_failed")
        named = safe_host(host) if host == requested else REDIRECT
        if _is_ip_literal(host):
            addresses = [host]
        else:
            addresses = await self._resolve(host, url.port or DEFAULT_PORTS[url.scheme])
        if not addresses:
            raise FetchRefused("host_not_resolved", host=named)
        if not all(is_public(a) for a in addresses):
            raise FetchRefused("address_not_public", host=named)
        return addresses[0]

    async def _request(self, url: httpx.URL, address: str) -> _Reply:
        target = url.copy_with(host=address)
        headers = {
            "Host": _host_header(url),
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "identity",
        }
        extensions = {"sni_hostname": _ascii_host(url)} if url.scheme == "https" else {}
        # A fresh client (and so a fresh connection pool) per hop: pooled connections
        # are keyed by IP and port, so reuse could carry one host's TLS session to another.
        async with httpx.AsyncClient(
            transport=self._transport,
            timeout=self._timeout,
            follow_redirects=False,
            trust_env=False,  # no HTTP(S)_PROXY: the pinned-IP rule must hold end to end
        ) as client:
            async with client.stream("GET", target, headers=headers, extensions=extensions) as resp:
                return await self._read_reply(resp)

    async def _read_reply(self, resp: httpx.Response) -> _Reply:
        content_type, charset = _split_content_type(resp.headers.get("content-type", ""))
        status = resp.status_code
        if status in REDIRECT_STATUSES:
            return _Reply(status, resp.headers.get("location"), content_type, charset)
        self._check_acceptable(status, content_type)
        body = await self._read_body(resp)
        return _Reply(status, None, content_type, charset, body)

    @staticmethod
    def _check_acceptable(status: int, content_type: str) -> None:
        if status != 200:
            raise FetchRefused("http_status", status=status)
        if content_type not in ALLOWED_TYPES:
            raise FetchRefused(
                "content_type_not_allowed", content_type=echoable_content_type(content_type)
            )

    async def _read_body(self, resp: httpx.Response) -> bytes:
        decoder = _make_decoder(resp.headers.get("content-encoding"))
        chunks: list[bytes] = []
        size = 0
        raw_size = 0
        async for raw in resp.aiter_raw():
            raw_size += len(raw)
            piece = _decode(decoder, raw, self._max_bytes - size)
            size += len(piece)
            if size > self._max_bytes or raw_size > self._max_bytes:
                raise FetchRefused("source_too_large", max_bytes=self._max_bytes)
            chunks.append(piece)
        if decoder is not None and not decoder.eof:
            raise FetchRefused("fetch_failed")  # truncated compressed stream
        return b"".join(chunks)

    def _page(self, start: str, final: httpx.URL, reply: _Reply) -> FetchedPage:
        return FetchedPage(
            url=start,
            final_url=str(final),
            status=reply.status,
            content_type=reply.content_type,
            charset=reply.charset,
            body=reply.body,
            fetched_at=self._clock.now(),
        )
