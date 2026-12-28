"""WGS-84 <-> GCJ-02 coordinate transforms, reverse geocoding, and WeChat-friendly location formatting.

Telegram plain location pins (`MessageMediaGeo` / `MessageMediaGeoLive`) carry only `(lat, lon)`.
Meanwhile, Apple Maps (Telegram iOS/macOS) and Chinese base maps emit `GCJ-02` coordinates inside
Mainland China, whereas GPS / OpenStreetMap Nominatim use `WGS-84` (~500-600m shift).

This module provides:
1. Bidirectional `WGS-84 <-> GCJ-02` transforms inside Mainland China / HK / Macau (excluding Taiwan & abroad).
2. `ReverseGeocoder` with optional Tencent LBS / Amap keys first, zero-key OpenStreetMap Nominatim fallback,
   bounded 256-entry 24h LRU caching, and short 3.5s timeouts so outgoing messages never stall.
3. Clean WeChat text + first-party `apis.map.qq.com` ASCII marker URL that opens Tencent Maps full-screen
   with one-tap navigation inside WeChat's built-in WebView without external-domain warnings.
"""
from __future__ import annotations

import logging
import math
import time
from collections import OrderedDict
from typing import Any

import httpx

log = logging.getLogger(__name__)

_KRASOVSKY_A = 6378245.0
_KRASOVSKY_EE = 0.00669342162296594323

NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
TENCENT_GEOCODER_URL = "https://apis.map.qq.com/ws/geocoder/v1/"
AMAP_REGEO_URL = "https://restapi.amap.com/v3/geocode/regeo"
GEOCODER_USER_AGENT = "wechat-linux-tg/1.0 (+https://github.com/SpeedupMaster/wechat-linux-tg)"

_CHINESE_COUNTRY_CODES = frozenset({"cn", "hk", "mo", "tw"})
_POI_KEYS = (
    "amenity",
    "building",
    "mall",
    "shop",
    "office",
    "tourism",
    "leisure",
    "railway",
    "aeroway",
    "historic",
    "craft",
    "healthcare",
)


def in_gcj02_region(lat: float, lon: float) -> bool:
    """Return True where Mainland China / HK / Macau GCJ-02 datum applies (excludes Taiwan & Korea/Japan)."""
    if not (0.8293 <= lat <= 55.8271 and 72.004 <= lon <= 137.8347):
        return False
    if 21.7 <= lat <= 25.4 and 119.8 <= lon <= 122.3:
        return False
    if lat < 39.8 and lon > 123.5:
        return False
    return True


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def _gcj_delta(lat: float, lon: float) -> tuple[float, float]:
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = math.sin(radlat)
    magic = 1.0 - _KRASOVSKY_EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_KRASOVSKY_A * (1.0 - _KRASOVSKY_EE)) / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (_KRASOVSKY_A / sqrtmagic * math.cos(radlat) * math.pi)
    return dlat, dlon


def wgs84_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
    """Convert WGS-84 `(lat, lon)` to GCJ-02 inside GCJ-02 regions; identity elsewhere."""
    if not in_gcj02_region(lat, lon):
        return lat, lon
    dlat, dlon = _gcj_delta(lat, lon)
    return lat + dlat, lon + dlon


def gcj02_to_wgs84(lat: float, lon: float) -> tuple[float, float]:
    """Invert GCJ-02 `(lat, lon)` back to WGS-84 (< 0.01m precision via 2-step fixed-point iteration)."""
    if not in_gcj02_region(lat, lon):
        return lat, lon
    w_lat, w_lon = lat, lon
    for _ in range(2):
        dlat, dlon = _gcj_delta(w_lat, w_lon)
        w_lat = lat - dlat
        w_lon = lon - dlon
    return w_lat, w_lon


def build_tencent_map_marker_url(lat: float, lon: float, *, coord_system: str = "gcj02") -> str:
    """Build a short ASCII `apis.map.qq.com` marker URL (always normalized to GCJ-02 inside Mainland China)."""
    cs = "wgs84" if str(coord_system or "").strip().lower() == "wgs84" else "gcj02"
    gcj_lat, gcj_lon = wgs84_to_gcj02(lat, lon) if cs == "wgs84" else (lat, lon)
    return f"https://apis.map.qq.com/uri/v1/marker?marker=coord:{gcj_lat:.6f},{gcj_lon:.6f}&referer=wx"


def _clean_line(val: Any) -> str:
    return " ".join(val.split()) if isinstance(val, str) else ""


def format_outgoing_location_text(
    lat: float,
    lon: float,
    *,
    title: str = "",
    address: str = "",
    coord_system: str = "gcj02",
    include_map_link: bool = True,
) -> str:
    """Format an outgoing location into crisp WeChat lines + optional one-tap Tencent Map marker link."""
    clean_title = _clean_line(title)
    clean_addr = _clean_line(address)
    coords_valid = math.isfinite(lat) and math.isfinite(lon) and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0
    coord_str = f"({lat:.6f}, {lon:.6f})" if coords_valid else f"({lat}, {lon})"

    lines: list[str] = []
    if clean_title:
        lines.append(f"📍 {clean_title}")
        if clean_addr and clean_addr != clean_title:
            lines.append(clean_addr)
        elif not include_map_link:
            lines.append(coord_str)
    elif clean_addr:
        lines.append(f"📍 {clean_addr}")
        if not include_map_link:
            lines.append(coord_str)
    else:
        lines.append(f"📍 位置 {coord_str}")

    if include_map_link and coords_valid:
        lines.append(build_tencent_map_marker_url(lat, lon, coord_system=coord_system))
    return "\n".join(lines)


def _first_str(mapping: dict[str, Any], *keys: str) -> str:
    for k in keys:
        if val := _clean_line(mapping.get(k)):
            return val
    return ""


def _join_cn_segments(segments: list[str]) -> str:
    kept: list[str] = []
    for seg in segments:
        if not seg:
            continue
        if kept:
            prev = kept[-1]
            if prev == seg or prev.endswith(seg):
                continue
            if len(prev) >= 2 and len(seg) >= 2:
                if seg in (prev + "市", prev + "省"):
                    kept[-1] = seg
                    continue
                if prev in (seg + "市", seg + "省"):
                    continue
        kept.append(seg)
    return "".join(kept)


def _parse_tencent(data: Any) -> tuple[str, str] | None:
    if not isinstance(data, dict) or data.get("status") != 0:
        return None
    res = data.get("result")
    if not isinstance(res, dict):
        return None
    fmt = res.get("formatted_addresses") if isinstance(res.get("formatted_addresses"), dict) else {}
    ref = res.get("address_reference") if isinstance(res.get("address_reference"), dict) else {}
    pois = [p for p in (res.get("pois") or []) if isinstance(p, dict)]

    def _ref_title(key: str) -> str:
        item = ref.get(key)
        return _clean_line(item.get("title")) if isinstance(item, dict) else ""

    full_addr = _clean_line(res.get("address")) or (_clean_line(pois[0].get("address")) if pois else "")
    name = (
        _clean_line(fmt.get("recommend"))
        or (_clean_line(pois[0].get("title")) if pois else "")
        or _ref_title("landmark_l2")
        or _ref_title("landmark_l1")
        or _ref_title("famous_area")
        or _ref_title("street_number")
        or _ref_title("street")
        or _clean_line(fmt.get("rough"))
        or full_addr
    )
    if not name:
        return None
    return name, (full_addr or name)


def _parse_amap(data: Any) -> tuple[str, str] | None:
    if not isinstance(data, dict) or str(data.get("status") or "") != "1":
        return None
    regeo = data.get("regeocode")
    if not isinstance(regeo, dict):
        return None
    comp = regeo.get("addressComponent") if isinstance(regeo.get("addressComponent"), dict) else {}
    pois = [p for p in (regeo.get("pois") or []) if isinstance(p, dict)]
    aois = [a for a in (regeo.get("aois") or []) if isinstance(a, dict)]
    sn = comp.get("streetNumber") if isinstance(comp.get("streetNumber"), dict) else {}
    bldg = comp.get("building") if isinstance(comp.get("building"), dict) else {}

    street = _clean_line(sn.get("street"))
    num = _clean_line(sn.get("number"))
    if num and num[0].isdigit() and not num.endswith(("号", "弄", "栋", "座")):
        num = f"{num}号"
    street_num = f"{street}{num}" if (street and num) else street

    fmt_addr = _clean_line(regeo.get("formatted_address"))
    built_addr = _join_cn_segments(
        [
            _clean_line(comp.get("province")),
            _clean_line(comp.get("city")),
            _clean_line(comp.get("district")),
            _clean_line(comp.get("township")),
            street_num,
        ]
    )
    full_addr = fmt_addr or built_addr
    name = (
        (_clean_line(pois[0].get("name")) if pois else "")
        or (_clean_line(aois[0].get("name")) if aois else "")
        or _clean_line(bldg.get("name"))
        or street_num
        or _clean_line(comp.get("township"))
        or _clean_line(comp.get("district"))
        or full_addr
    )
    if not name:
        return None
    return name, (full_addr or name)


def _parse_nominatim(data: Any) -> tuple[str, str] | None:
    if not isinstance(data, dict) or data.get("error"):
        return None
    addr = data.get("address") if isinstance(data.get("address"), dict) else {}
    raw_name = _clean_line(data.get("name"))
    display = _clean_line(data.get("display_name"))
    cc = _clean_line(addr.get("country_code")).lower()

    road = _first_str(addr, "road", "pedestrian", "footway", "street", "residential", "path")
    hnum = _clean_line(addr.get("house_number"))
    poi = raw_name or _first_str(addr, *_POI_KEYS)

    if cc in _CHINESE_COUNTRY_CODES:
        hnum_cn = (
            f"{hnum}号"
            if (hnum and hnum[0].isdigit() and not hnum.endswith(("号", "弄", "栋", "座", "室")))
            else hnum
        )
        road_line = f"{road}{hnum_cn}" if (road and hnum_cn) else (road or hnum_cn)
        prov = _first_str(addr, "state", "province", "region")
        city = _first_str(addr, "city", "municipality", "prefecture", "state_district")
        dist = _first_str(addr, "city_district", "district", "borough", "county")
        if city.endswith(("区", "县", "旗")) and not dist:
            dist, city = city, ""
        if not city and display:
            for tok in reversed([p.strip() for p in display.split(",") if p.strip()]):
                if tok.endswith(("市", "自治州", "地区", "盟")) and tok != prov:
                    city = tok
                    break
        sub = _first_str(addr, "suburb", "town", "quarter", "neighbourhood", "village", "hamlet")
        full_addr = _join_cn_segments([prov, city, dist, sub, road_line])
        title = poi or road_line or sub or dist or city or prov or display
        if not title:
            return None
        return title, (full_addr or display or title)

    road_line = f"{hnum} {road}".strip() if (road and hnum) else (road or hnum)
    title = (
        poi
        or road_line
        or _first_str(addr, "neighbourhood", "suburb", "quarter", "village", "town", "city", "state", "country")
        or display
    )
    if not title:
        return None
    sub_addr = display
    if sub_addr.startswith(f"{title}, "):
        sub_addr = sub_addr[len(title) + 2 :].strip()
    return title, (sub_addr or title)


class ReverseGeocoder:
    """Async reverse geocoder with Tencent LBS / Amap priority, OSM Nominatim fallback, and LRU caching."""

    def __init__(
        self,
        *,
        tencent_map_key: str = "",
        amap_key: str = "",
        proxy: str = "",
        timeout: float = 3.5,
        cache_size: int = 256,
        cache_ttl: float = 86400.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.tencent_map_key = (tencent_map_key or "").strip()
        self.amap_key = (amap_key or "").strip()
        self._proxy = (proxy or "").strip()
        self._timeout = httpx.Timeout(timeout, connect=min(2.0, timeout))
        self._cache_size = max(1, int(cache_size))
        self._cache_ttl = float(cache_ttl)
        self._transport = transport
        self._direct_http: httpx.AsyncClient | None = None
        self._proxy_http: httpx.AsyncClient | None = None
        self._cache: OrderedDict[tuple[str, float, float], tuple[str, str, float]] = OrderedDict()

    def _get_direct_client(self) -> httpx.AsyncClient:
        if self._direct_http is None:
            self._direct_http = httpx.AsyncClient(
                timeout=self._timeout,
                follow_redirects=True,
                trust_env=False,
                transport=self._transport,
                headers={"User-Agent": GEOCODER_USER_AGENT},
            )
        return self._direct_http

    def _get_intl_client(self) -> httpx.AsyncClient:
        if self._transport is not None or not self._proxy:
            return self._get_direct_client()
        if self._proxy_http is None:
            try:
                self._proxy_http = httpx.AsyncClient(
                    proxy=self._proxy,
                    timeout=self._timeout,
                    follow_redirects=True,
                    trust_env=False,
                    headers={"User-Agent": GEOCODER_USER_AGENT},
                )
            except Exception as exc:
                log.debug("Falling back to direct HTTP for Nominatim (proxy unusable: %s)", exc)
                return self._get_direct_client()
        return self._proxy_http

    async def close(self) -> None:
        for client in (self._direct_http, self._proxy_http):
            if client is not None:
                await client.aclose()
        self._direct_http = None
        self._proxy_http = None

    async def _query_tencent(self, gcj_lat: float, gcj_lon: float) -> tuple[str, str] | None:
        try:
            resp = await self._get_direct_client().get(
                TENCENT_GEOCODER_URL,
                params={
                    "location": f"{gcj_lat:.6f},{gcj_lon:.6f}",
                    "get_poi": "1",
                    "key": self.tencent_map_key,
                },
            )
            if resp.status_code != 200:
                return None
            return _parse_tencent(resp.json())
        except Exception:
            return None

    async def _query_amap(self, gcj_lat: float, gcj_lon: float) -> tuple[str, str] | None:
        try:
            resp = await self._get_direct_client().get(
                AMAP_REGEO_URL,
                params={
                    "location": f"{gcj_lon:.6f},{gcj_lat:.6f}",
                    "extensions": "all",
                    "radius": "200",
                    "output": "json",
                    "key": self.amap_key,
                },
            )
            if resp.status_code != 200:
                return None
            return _parse_amap(resp.json())
        except Exception:
            return None

    async def _query_nominatim(self, wgs_lat: float, wgs_lon: float) -> tuple[str, str] | None:
        try:
            resp = await self._get_intl_client().get(
                NOMINATIM_URL,
                params={
                    "format": "jsonv2",
                    "lat": f"{wgs_lat:.6f}",
                    "lon": f"{wgs_lon:.6f}",
                    "zoom": "18",
                    "addressdetails": "1",
                },
                headers={
                    "User-Agent": GEOCODER_USER_AGENT,
                    "Accept-Language": "zh-CN,zh;q=0.9",
                },
            )
            if resp.status_code != 200:
                return None
            return _parse_nominatim(resp.json())
        except Exception:
            return None

    async def resolve(
        self,
        lat: float,
        lon: float,
        *,
        coord_system: str = "gcj02",
    ) -> tuple[str, str] | None:
        """Resolve `(name, address)` for `(lat, lon)`, or `None` if all providers fail."""
        if not (math.isfinite(lat) and math.isfinite(lon) and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None

        cs = "wgs84" if str(coord_system or "").strip().lower() == "wgs84" else "gcj02"
        key = (cs, round(lat, 5), round(lon, 5))
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None:
            c_name, c_addr, expires_at = cached
            if expires_at > now:
                self._cache.move_to_end(key)
                return c_name, c_addr
            self._cache.pop(key, None)

        if cs == "gcj02":
            gcj_lat, gcj_lon = lat, lon
            wgs_lat, wgs_lon = gcj02_to_wgs84(gcj_lat, gcj_lon)
        else:
            wgs_lat, wgs_lon = lat, lon
            gcj_lat, gcj_lon = wgs84_to_gcj02(wgs_lat, wgs_lon)

        hit: tuple[str, str] | None = None
        if self.tencent_map_key:
            hit = await self._query_tencent(gcj_lat, gcj_lon)
        if hit is None and self.amap_key:
            hit = await self._query_amap(gcj_lat, gcj_lon)
        if hit is None:
            hit = await self._query_nominatim(wgs_lat, wgs_lon)

        if hit is not None:
            self._cache[key] = (hit[0], hit[1], now + self._cache_ttl)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return hit
