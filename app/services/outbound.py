import asyncio
import ipaddress
import os
import re
import socket
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import httpx2 as httpx

MAX_RESPONSE_BYTES = 1024 * 1024


def validate_url(url: str) -> str:
    if (
        not re.fullmatch(r"https?://[A-Za-z0-9.\[\]:-]+(?:/[A-Za-z0-9_./~-]*)?", url)
        or len(url) > 512
    ):
        raise ValueError("invalid URL")
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host or parsed.netloc.endswith(":") or parsed.port == 0 or ".." in parsed.path:
        raise ValueError("invalid endpoint")
    if host in {"localhost", "127.0.0.1", "::1"}:
        if (
            os.getenv("SYNO_ALLOW_LOCAL_LLM") != "1"
            or parsed.port != 11434
            or parsed.path.rstrip("/") != "/v1"
        ):
            raise ValueError("local endpoint disabled")
    else:
        if parsed.scheme != "https" or host.rstrip(".").endswith(
            (".localhost", ".local", ".internal")
        ):
            raise ValueError("HTTPS public endpoint required")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            labels = host.split(".")
            if (
                len(labels) < 2
                or not labels[-1].isalpha()
                or any(
                    not label or label.startswith("-") or label.endswith("-") for label in labels
                )
            ):
                raise ValueError("invalid DNS name") from None
        else:
            check_public(str(ip))
    try:
        canonical = httpx.URL(url)
    except httpx.InvalidURL:
        raise ValueError("invalid URL") from None
    if canonical.host != host:
        raise ValueError("ambiguous URL")
    return url.rstrip("/")


def check_public(address: str) -> None:
    ip = ipaddress.ip_address(address)
    if (
        not ip.is_global
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_link_local
        or (
            isinstance(ip, ipaddress.IPv6Address)
            and (ip.ipv4_mapped or ip.sixtofour or ip.is_site_local)
        )
    ):
        raise ValueError("non-public address")


async def resolve(url: str) -> str:
    parsed = urlsplit(validate_url(url))
    host = parsed.hostname
    assert host
    if host in {"localhost", "127.0.0.1", "::1"}:
        return "::1" if host == "::1" else "127.0.0.1"
    async with asyncio.timeout(5):
        records = await asyncio.get_running_loop().getaddrinfo(
            host, parsed.port or 443, type=socket.SOCK_STREAM
        )
    addresses = [str(record[4][0]) for record in records]
    if not addresses:
        raise ValueError("no DNS records")
    for address in addresses:
        check_public(address)
    return addresses[0]


class LimitedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream) -> None:
        self.stream = stream
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        remaining = MAX_RESPONSE_BYTES
        async for chunk in self.stream:
            remaining -= len(chunk)
            if remaining < 0:
                await self.aclose()
                raise ValueError("response too large")
            yield chunk

    async def aclose(self) -> None:
        if not self.closed:
            await self.stream.aclose()
            self.closed = True


class PinnedTransport(httpx.AsyncHTTPTransport):
    """One validated origin per pool. Keep Host and TLS identity, dial the checked IP."""

    def __init__(self, url: str, address: str) -> None:
        super().__init__(trust_env=False)
        self.origin = httpx.URL(url)
        self.address = address

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (url.scheme, url.host, url.port) != (
            self.origin.scheme,
            self.origin.host,
            self.origin.port,
        ):
            raise ValueError("unexpected origin")
        for key in list(request.headers):
            if key.startswith("openai-"):
                del request.headers[key]
        # Keep the transport limit effective after HTTPX content decoding.
        request.headers["Accept-Encoding"] = "identity"
        request.extensions["sni_hostname"] = url.host
        request.url = url.copy_with(host=self.address)
        response = await super().handle_async_request(request)
        if 300 <= response.status_code < 400:
            await response.aclose()
            raise ValueError("redirect blocked")
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            raise ValueError("encoded response blocked")
        if response.is_stream_consumed and len(response.content) > MAX_RESPONSE_BYTES:
            await response.aclose()
            raise ValueError("response too large")
        assert isinstance(response.stream, httpx.AsyncByteStream)
        response.stream = LimitedStream(response.stream)
        return response
