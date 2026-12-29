"""SSRF-safe URL validation, DNS pinning, and streaming byte-capped HTTP fetching."""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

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
    - When `http_client` is externally supplied (e.g. `httpx.MockTransport` in tests), validates literal
      IPs and hostnames statically without failing offline DNS resolution.
    - When `http_client` is `None`, additionally resolves DNS and pins the target IP.
    - Streams chunks via `client.stream("GET", ...)` + `resp.aiter_bytes()`, aborting immediately when
      accumulated bytes exceed `max_bytes`.

    Returns `(body_bytes, content_type, charset, final_url)` or `None` on error/rejection/overflow.
    """
    use_external = http_client is not None
    if use_external:
        cur_url, err, pinned_ip = validate_public_url(url)
    else:
        cur_url, err, pinned_ip = await _resolve_public_url(url)
    if err:
        return None

    req_base_headers = dict(headers or {})
    client = http_client or httpx.AsyncClient(follow_redirects=False, timeout=timeout)
    try:
        for _ in range(max_redirects + 1):
            req_url = cur_url
            req_headers = dict(req_base_headers)
            req_extensions: dict[str, Any] | None = None
            if not use_external and pinned_ip:
                req_url, host_hdr, orig_host = _pin_url_to_ip(cur_url, pinned_ip)
                if host_hdr:
                    req_headers["Host"] = host_hdr
                if orig_host and urlsplit(cur_url).scheme.lower() == "https":
                    req_extensions = {"sni_hostname": orig_host}

            async with client.stream(
                "GET",
                req_url,
                headers=req_headers,
                extensions=req_extensions,
                follow_redirects=False,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("location") or "").strip()
                    if not loc:
                        return None
                    nxt = urljoin(cur_url, loc)
                    if use_external:
                        cur_url, err, pinned_ip = validate_public_url(nxt)
                    else:
                        cur_url, err, pinned_ip = await _resolve_public_url(nxt)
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
                final_url = cur_url if (not use_external and pinned_ip) else str(resp.url or cur_url)
                return bytes(buf), ct, charset, final_url
        return None
    except Exception:
        return None
    finally:
        if not use_external:
            await client.aclose()
