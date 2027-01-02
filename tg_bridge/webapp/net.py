"""SSRF-safe URL validation, DNS pinning, and streaming byte-capped HTTP fetching."""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Iterable
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpcore
import httpx

_FETCH_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
_MOMENT_SHARE_URL_MAX = 4096
_MOMENT_SHARE_FETCH_TIMEOUT = 8.0
_MOMENT_SHARE_MAX_REDIRECTS = 3
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal", ".lan", ".home")


def _safe_http_url(raw: object) -> str:
    s = str(raw or "").strip()
    if not s or len(s) > _MOMENT_SHARE_URL_MAX:
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return ""
    try:
        parts = urlsplit(s)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    if parts.username is not None or parts.password is not None:
        return ""
    try:
        _ = parts.port
    except ValueError:
        return ""
    return s


def _is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return False
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return False
    return bool(ip_obj.is_global)


def validate_public_url(url: str) -> tuple[str, str, str]:
    """Synchronously validate URL syntax, hostname, and literal IP against SSRF targets.

    Returns `(clean_url, error_message, literal_ip_if_any)`.
    """
    clean = _safe_http_url(url)
    if not clean:
        return "", "请输入有效的 http:// 或 https:// 网址", ""
    parts = urlsplit(clean)
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(_BLOCKED_HOST_SUFFIXES):
        return "", "不支持访问本地或内网地址", ""
    try:
        lit_ip = ipaddress.ip_address(host)
    except ValueError:
        lit_ip = None
    if lit_ip is not None:
        if not _is_public_ip(lit_ip):
            return "", "不支持访问本地或内网地址", ""
        return clean, "", str(lit_ip)
    if "." not in host:
        return "", "请输入完整的公网域名链接", ""
    return clean, "", ""


async def _resolve_public_url(url: str, *, via_proxy: bool = False) -> tuple[str, str, str]:
    clean, err, lit_ip = validate_public_url(url)
    if err:
        return "", err, ""
    if lit_ip:
        return clean, "", lit_ip

    parts = urlsplit(clean)
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        if via_proxy:
            return clean, "", ""
        return "", "无法解析该链接的域名", ""
    if not infos:
        if via_proxy:
            return clean, "", ""
        return "", "无法解析该链接的域名", ""
    pinned_v4 = ""
    pinned_v6 = ""
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            return "", "链接域名解析地址无效", ""
        if not _is_public_ip(ip_obj):
            return "", "不支持访问本地或内网地址", ""
        if isinstance(ip_obj, ipaddress.IPv4Address) and not pinned_v4:
            pinned_v4 = str(ip_obj)
        elif isinstance(ip_obj, ipaddress.IPv6Address) and not pinned_v6:
            pinned_v6 = str(ip_obj)
    return clean, "", (pinned_v4 or pinned_v6)


def _pin_url_to_ip(url: str, pinned_ip: str) -> tuple[str, str, str]:
    parts = urlsplit(url)
    orig_host = (parts.hostname or "").strip()
    if not orig_host or not pinned_ip:
        return url, orig_host, orig_host
    port = parts.port
    default_port = 443 if parts.scheme.lower() == "https" else 80
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    netloc = f"{ip_host}:{port}" if (port is not None and port != default_port) else ip_host
    host_hdr = f"{orig_host}:{port}" if (port is not None and port != default_port) else orig_host
    pinned_url = urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
    return pinned_url, host_hdr, orig_host


class PublicIPPinningBackend(httpcore.AsyncNetworkBackend):
    """Dial-layer SSRF & DNS-rebinding guard that preserves per-hostname TLS SNI & connection pools.

    Validates every resolved A/AAAA record against `_is_public_ip` right inside `connect_tcp`
    and dials the validated literal IP directly so the OS kernel never performs a second
    unvalidated lookup while `httpcore` keeps `(scheme, real_hostname, port)` pool keys intact.
    """

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        if inner is None:
            inner = httpx.AsyncHTTPTransport(trust_env=False)._pool._network_backend
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        clean_host = (host or "").strip().strip("[]").lower().rstrip(".")
        if not clean_host or clean_host == "localhost" or clean_host.endswith(_BLOCKED_HOST_SUFFIXES):
            raise httpcore.ConnectError(f"Blocked non-public host: {clean_host!r}")

        try:
            lit_ip = ipaddress.ip_address(clean_host)
        except ValueError:
            lit_ip = None

        if lit_ip is not None:
            if not _is_public_ip(lit_ip):
                raise httpcore.ConnectError(f"Blocked non-public IP address: {clean_host!r}")
            return await self._inner.connect_tcp(
                str(lit_ip),
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

        if "." not in clean_host:
            raise httpcore.ConnectError(f"Blocked single-label host: {clean_host!r}")

        try:
            infos = await asyncio.get_running_loop().getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise httpcore.ConnectError(f"DNS resolution failed for {clean_host!r}: {exc}") from exc
        if not infos:
            raise httpcore.ConnectError(f"No DNS records returned for {clean_host!r}")

        v4_targets: list[str] = []
        v6_targets: list[str] = []
        for info in infos:
            addr = str(info[4][0]).split("%", 1)[0]
            try:
                ip_obj = ipaddress.ip_address(addr)
            except ValueError as exc:
                raise httpcore.ConnectError(f"Invalid DNS record {addr!r} for {clean_host!r}") from exc
            if not _is_public_ip(ip_obj):
                raise httpcore.ConnectError(
                    f"Blocked non-public DNS resolution {ip_obj} for {clean_host!r}"
                )
            ip_s = str(ip_obj)
            if isinstance(ip_obj, ipaddress.IPv4Address):
                if ip_s not in v4_targets:
                    v4_targets.append(ip_s)
            elif ip_s not in v6_targets:
                v6_targets.append(ip_s)

        candidates = [*v4_targets, *v6_targets]
        if not candidates:
            raise httpcore.ConnectError(f"No usable public IP for {clean_host!r}")

        last_exc: Exception | None = None
        for target_ip in candidates:
            try:
                return await self._inner.connect_tcp(
                    target_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        _ = (path, timeout, socket_options)
        raise httpcore.ConnectError("Unix socket connections are disallowed on public HTTP client")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def build_public_http_client(
    *,
    timeout: float | httpx.Timeout = 15.0,
    follow_redirects: bool = False,
) -> httpx.AsyncClient:
    """Build an `httpx.AsyncClient` with `trust_env=False` and dial-layer `PublicIPPinningBackend`."""
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    transport._pool._network_backend = PublicIPPinningBackend(transport._pool._network_backend)
    transport._public_ip_pinned = True  # type: ignore[attr-defined]
    return httpx.AsyncClient(
        transport=transport,
        timeout=timeout,
        follow_redirects=follow_redirects,
        trust_env=False,
    )


def _is_mock_http_client(client: httpx.AsyncClient | None) -> bool:
    if client is None:
        return False
    if not isinstance(client, httpx.AsyncClient):
        return True
    transport = getattr(client, "_transport", None)
    if isinstance(transport, httpx.MockTransport):
        return True
    mounts = getattr(client, "_mounts", None)
    if isinstance(mounts, dict) and mounts:
        non_null = [t for t in mounts.values() if t is not None]
        if non_null and all(isinstance(t, httpx.MockTransport) for t in non_null):
            return True
    return False


def _has_public_ip_pinning(client: httpx.AsyncClient | None) -> bool:
    if not isinstance(client, httpx.AsyncClient):
        return False
    transport = getattr(client, "_transport", None)
    if getattr(transport, "_public_ip_pinned", False):
        return True
    pool = getattr(transport, "_pool", None)
    return isinstance(getattr(pool, "_network_backend", None), PublicIPPinningBackend)


async def _fetch_public_bytes(
    url: str,
    *,
    proxy: str = "",
    max_bytes: int,
    referer: str = "",
    accept: str = "text/html,application/xhtml+xml,*/*;q=0.8",
) -> tuple[bytes, str, str]:
    via_proxy = bool(proxy)
    cur_url, err, pinned_ip = await _resolve_public_url(url, via_proxy=via_proxy)
    if err:
        raise ValueError(err)

    base_headers = {"User-Agent": _FETCH_UA, "Accept": accept}
    if referer:
        base_headers["Referer"] = referer

    timeout = httpx.Timeout(_MOMENT_SHARE_FETCH_TIMEOUT, connect=5.0)
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        proxy=proxy or None,
        trust_env=False,
    ) as client:
        for _ in range(_MOMENT_SHARE_MAX_REDIRECTS + 1):
            req_url = cur_url
            req_headers = dict(base_headers)
            req_extensions: dict[str, Any] | None = None
            if not via_proxy and pinned_ip:
                req_url, host_hdr, orig_host = _pin_url_to_ip(cur_url, pinned_ip)
                if host_hdr:
                    req_headers["Host"] = host_hdr
                if orig_host and urlsplit(cur_url).scheme.lower() == "https":
                    req_extensions = {"sni_hostname": orig_host}
            async with client.stream("GET", req_url, headers=req_headers, extensions=req_extensions) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("location") or "").strip()
                    if not loc:
                        raise ValueError("网页重定向无效")
                    nxt = urljoin(cur_url, loc)
                    cur_url, err, pinned_ip = await _resolve_public_url(nxt, via_proxy=via_proxy)
                    if err:
                        raise ValueError(err)
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    remain = max_bytes - len(buf)
                    if remain <= 0:
                        break
                    buf.extend(chunk[:remain])
                    if len(buf) >= max_bytes:
                        break
                return bytes(buf), ct, cur_url
    raise RuntimeError("重定向次数过多")


async def stream_public_http(
    url: str,
    *,
    http_client: httpx.AsyncClient | None = None,
    max_bytes: int,
    timeout: float = 6.0,
    headers: dict[str, str] | None = None,
    max_redirects: int = 5,
    abort_on_overflow: bool = True,
) -> tuple[bytes, str, str, str] | None:
    """SSRF-guarded, streaming, byte-capped HTTP GET helper.

    - Validates initial URL and every redirect `Location` target against private/loopback/link-local/
      cloud-metadata hosts before issuing requests.
    - When `http_client` uses `httpx.MockTransport` in unit tests, validates literal IPs and hostnames
      statically without failing offline DNS resolution.
    - For all real HTTP clients (including shared `BridgeCore._get_http_client()`), resolves DNS against
      `_is_public_ip` on every hop and enforces dial-layer `PublicIPPinningBackend` (`trust_env=False`)
      while keeping original hostnames intact for Keep-Alive origin isolation and TLS SNI verification.
    - Streams chunks via `client.stream("GET", ...)` + `resp.aiter_bytes()`, aborting immediately when
      accumulated bytes exceed `max_bytes`.

    Returns `(body_bytes, content_type, charset, final_url)` or `None` on error/rejection/overflow.
    """
    is_mock = _is_mock_http_client(http_client)
    if is_mock:
        cur_url, err, _ = validate_public_url(url)
    else:
        cur_url, err, _ = await _resolve_public_url(url)
    if err:
        return None

    req_base_headers = dict(headers or {})
    if is_mock:
        assert http_client is not None
        client = http_client
        owns_client = False
    elif _has_public_ip_pinning(http_client):
        assert http_client is not None
        client = http_client
        owns_client = False
    else:
        client = build_public_http_client(timeout=timeout, follow_redirects=False)
        owns_client = True

    stream_extra: dict[str, Any] = {}
    if isinstance(client, httpx.AsyncClient):
        stream_extra["timeout"] = timeout

    try:
        for _ in range(max_redirects + 1):
            req_headers = dict(req_base_headers)
            async with client.stream(
                "GET",
                cur_url,
                headers=req_headers,
                follow_redirects=False,
                **stream_extra,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("location") or "").strip()
                    if not loc:
                        return None
                    nxt = urljoin(cur_url, loc)
                    if is_mock:
                        cur_url, err, _ = validate_public_url(nxt)
                    else:
                        cur_url, err, _ = await _resolve_public_url(nxt)
                    if err:
                        return None
                    continue

                if resp.status_code >= 400:
                    return None

                if abort_on_overflow:
                    cl_hdr = (resp.headers.get("content-length") or "").strip()
                    if cl_hdr.isdigit() and int(cl_hdr) > max_bytes:
                        return None

                ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                charset = resp.charset_encoding or "utf-8"
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > max_bytes:
                        if abort_on_overflow:
                            return None
                        remain = max_bytes - len(buf)
                        if remain > 0:
                            buf.extend(chunk[:remain])
                        break
                    buf.extend(chunk)
                final_url = str(resp.url or cur_url)
                return bytes(buf), ct, charset, final_url
        return None
    except Exception:
        return None
    finally:
        if owns_client:
            await client.aclose()
