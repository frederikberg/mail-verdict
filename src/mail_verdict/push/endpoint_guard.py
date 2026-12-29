"""
Keeping requests to addresses people name on the public internet.

A browser hands this server the URL of its push service, and a rule names the
URL of its webhook. The server sends to them from wherever it runs -- inside a
cluster, next to its database and every other internal service. So the URL is a
client-chosen target, and only public addresses are acceptable: one that is, or
resolves to, a loopback, private, link-local, unique-local, shared
(carrier-grade NAT) or otherwise non-global address is refused.

What is connected to is what was checked: the name is resolved once, and the
connection goes to the addresses of that answer. `PublicOnlyTransport` does so
for httpx (webhooks), `PublicOnlyConnector` for aiohttp (Web Push). A name that
was public when it was typed in and is internal later (DNS rebinding) is
refused as well.

An endpoint of Web Push is checked twice. At registration, `check_push_endpoint` refuses what
is visibly wrong now. At send time, `PublicOnlyConnector` checks the
address it is about to connect to, after resolution and for every
connection the request makes, redirects included -- so a name that
resolved to a public address at registration and to an internal one later is
still refused. Native push is unaffected: its relays are
configuration (push.relay_urls), not client input.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Sequence
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import aiohttp
import httpx

if TYPE_CHECKING:
    from aiohttp.abc import ResolveResult
    from aiohttp.tracing import Trace


class EndpointRefused(ValueError):
    """A push endpoint this server will not send to; the message says why."""


class NoPublicAddress(httpx.ConnectError):
    """A request to a host without a public address, refused before it was made."""


class PrivateAddressRefused(OSError):
    """A connection to a non-public address, refused before it was made."""


# IPv6 addresses a gateway translates to the IPv4 address in their last bits.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public_address(address: str) -> bool:
    """Whether an IP address is one that may be sent to: globally routable
    unicast, an IPv6 address that carries an IPv4 one judged by that."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        else:
            ip = ip.ipv4_mapped or ip.sixtofour or ip
    return ip.is_global and not ip.is_multicast


async def _addresses_of(host: str, port: int) -> list[str]:
    """What a host name or literal address stands for right now.

    Raises:
        OSError: It does not resolve
    """
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def check_push_endpoint(url: str) -> None:
    """
    Refuse a push endpoint that is not an http(s) URL, or whose host is or
    resolves to a non-public address. A name that does not resolve now is
    accepted: nothing is sent to it until it does, and the send checks again.

    Raises:
        EndpointRefused: The endpoint may not be registered.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise EndpointRefused("the endpoint is not an http(s) URL")
    host = parts.hostname
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        addresses = [host]
    except ValueError:
        try:
            addresses = await _addresses_of(host, parts.port or 443)
        except OSError:
            return
    if not all(is_public_address(address) for address in addresses):
        raise EndpointRefused("the endpoint is not on a public address")


class PublicOnlyConnector(aiohttp.TCPConnector):
    """A TCP connector that refuses to connect to any non-public address.

    Every connection aiohttp makes resolves its host here first -- a literal
    address as well as a name, the first request as well as a redirect --
    so checking the resolved addresses is checking what is connected to.
    """

    async def _resolve_host(
        self, host: str, port: int, traces: Sequence[Trace] | None = None,
    ) -> list[ResolveResult]:
        hosts = await super()._resolve_host(host, port, traces=traces)
        if not hosts or not all(is_public_address(entry["host"]) for entry in hosts):
            raise PrivateAddressRefused(f"{host} is not on a public address")
        return hosts


class PublicOnlyTransport(httpx.AsyncBaseTransport):
    """An httpx transport that sends to public addresses only.

    Every request resolves its host here, once, and goes to an address of that
    very answer; the name stays what the receiver and its certificate are held
    to. A redirect the client follows is a request of its own and comes through
    here too. A name that does not resolve is refused in the same words as one
    that is internal, so a refusal says nothing about names only this server
    knows.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None) -> None:
        self._inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Send to one of the host's addresses, if all of them are public.

        Raises:
            httpx.ConnectError: The host has no public address
        """
        host = request.url.raw_host.decode("ascii")
        try:
            addresses = await _addresses_of(
                host, request.url.port or (443 if request.url.scheme == "https" else 80),
            )
        except OSError:
            addresses = []
        if not addresses or not all(is_public_address(address) for address in addresses):
            raise NoPublicAddress("the host has no public address", request=request)
        extensions = {**request.extensions, "sni_hostname": host}
        for address in addresses[:-1]:
            try:
                return await self._send(request, address, extensions)
            except httpx.ConnectError:
                continue
        return await self._send(request, addresses[-1], extensions)

    async def _send(
        self, request: httpx.Request, address: str, extensions: dict[str, object],
    ) -> httpx.Response:
        return await self._inner.handle_async_request(httpx.Request(
            request.method, request.url.copy_with(host=address), headers=request.headers,
            stream=request.stream, extensions=extensions,
        ))

    async def aclose(self) -> None:
        """Close the connections."""
        await self._inner.aclose()
