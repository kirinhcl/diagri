"""Fetch web sources the model picked, from public addresses only.

This is the SSRF boundary of the literature agent: every hop (first request and
each redirect) is resolved here, all answers must be public, and the request goes
to the checked IP literal with the original name kept in ``Host`` and SNI, so a
second DNS answer cannot swap in a LAN address.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from growbridge.archive.clock import Clock
from growbridge.literature.text import ALLOWED_TYPES

USER_AGENT = "growbridge-literature/1"
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
DEFAULT_PORTS = {"http": 80, "https": 443}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_V4_COMPATIBLE = ipaddress.ip_network("::/96")

Resolver = Callable[[str, int], Awaitable[list[str]]]


class FetchRefused(Exception):
    def __init__(self, reason: str, **params: object):
        super().__init__(reason)
        self.reason = reason
        self.params: dict[str, object] = dict(params)


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip in _NAT64 or ip in _V4_COMPATIBLE:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.teredo is not None:
            return False
        embedded = _embedded_ipv4(ip)
        if embedded is not None:
            return is_public(str(embedded))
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


def _host_header(url: httpx.URL) -> str:
    host = f"[{url.host}]" if ":" in url.host else url.host
    return f"{host}:{url.port}" if url.port is not None else host


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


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
        try:
            current = httpx.URL(url)
            async with httpx.AsyncClient(
                transport=self._transport, timeout=self._timeout, follow_redirects=False
            ) as client:
                return await self._follow(client, url, current)
        except httpx.TimeoutException as exc:
            raise FetchRefused("fetch_timeout") from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise FetchRefused("fetch_failed") from exc

    async def _follow(
        self, client: httpx.AsyncClient, start: str, current: httpx.URL
    ) -> FetchedPage:
        for hop in range(self._max_redirects + 1):
            address = await self._checked_address(current)
            reply = await self._request(client, current, address)
            if reply.status not in REDIRECT_STATUSES:
                return self._page(start, current, reply)
            if hop == self._max_redirects:
                break
            if not reply.location:
                raise FetchRefused("fetch_failed")
            current = current.join(reply.location)
        raise FetchRefused("too_many_redirects")

    async def _checked_address(self, url: httpx.URL) -> str:
        if url.scheme not in DEFAULT_PORTS:
            raise FetchRefused("scheme_not_allowed")
        host = url.host
        if not host:
            raise FetchRefused("fetch_failed")
        if _is_ip_literal(host):
            addresses = [host]
        else:
            addresses = await self._resolve(host, url.port or DEFAULT_PORTS[url.scheme])
        if not addresses:
            raise FetchRefused("host_not_resolved", host=host)
        if not all(is_public(a) for a in addresses):
            raise FetchRefused("address_not_public", host=host)
        return addresses[0]

    async def _request(self, client: httpx.AsyncClient, url: httpx.URL, address: str) -> _Reply:
        target = url.copy_with(host=address)
        headers = {"Host": _host_header(url), "User-Agent": USER_AGENT}
        extensions = {"sni_hostname": url.host} if url.scheme == "https" else {}
        async with client.stream("GET", target, headers=headers, extensions=extensions) as resp:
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
            raise FetchRefused("content_type_not_allowed", content_type=content_type)

    async def _read_body(self, resp: httpx.Response) -> bytes:
        chunks: list[bytes] = []
        size = 0
        async for chunk in resp.aiter_bytes():
            size += len(chunk)
            if size > self._max_bytes:
                raise FetchRefused("source_too_large", max_bytes=self._max_bytes)
            chunks.append(chunk)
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
