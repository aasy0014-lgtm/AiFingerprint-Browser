"""代理连通性测试：多端点回退探测出口 IP 与归属地，并识别 IP 质量。

端点顺序：ip-api.com（含 proxy/hosting/mobile 质量字段）→ ipwho.is → ipinfo.io。
出口 IP 的时区/国家信息同时用于提示用户该代理与指纹配置是否匹配。
"""
import asyncio
import ssl
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from .models import ProxyConfig
from .proxy_dns import is_ip_address, resolve_real_ip


# GeoIP services do not always use the canonical IANA spelling.  In
# particular, ip-api has returned ``America/Indianapolis`` while Chromium's
# timezone override and ipwho/ipinfo use ``America/Indiana/Indianapolis``.
# Treating those aliases as different makes a healthy proxy look like a
# browser/IP timezone contradiction (and can hide the real signal: an exit IP
# changing during the signup flow).
_TIMEZONE_ALIASES = {
    "America/Indianapolis": "America/Indiana/Indianapolis",
    "US/East-Indiana": "America/Indiana/Indianapolis",
    "America/Fort_Wayne": "America/Indiana/Indianapolis",
    "America/Knox_IN": "America/Indiana/Knox",
    "US/Indiana-Starke": "America/Indiana/Knox",
    "America/Shiprock": "America/Denver",
    "Navajo": "America/Denver",
    "US/Arizona": "America/Phoenix",
    "US/Mountain": "America/Denver",
    "US/Central": "America/Chicago",
    "US/Eastern": "America/New_York",
    "US/Pacific": "America/Los_Angeles",
    "US/Alaska": "America/Anchorage",
    "US/Hawaii": "Pacific/Honolulu",
}


def canonical_timezone(value: Any) -> str:
    """Return a stable IANA timezone spelling for GeoIP/browser comparisons."""
    if isinstance(value, dict):
        value = value.get("id") or value.get("name") or ""
    text = str(value or "").strip()
    return _TIMEZONE_ALIASES.get(text, text)

# (url, 字段归一化函数)；归一化失败/数据无效返回 None 触发下一端点
_PROVIDERS: list[tuple[str, Any]] = [
    (
        "http://ip-api.com/json/?fields=status,message,query,country,countryCode,"
        "city,timezone,isp,proxy,hosting,mobile",
        lambda d: {
            "exit_ip": d.get("query"), "country": d.get("country"),
            "country_code": d.get("countryCode"), "city": d.get("city"),
            "timezone": d.get("timezone"), "isp": d.get("isp"),
            "ip_proxy": d.get("proxy"), "ip_hosting": d.get("hosting"),
            "ip_mobile": d.get("mobile"),
        } if d.get("status") == "success" and d.get("query") else None,
    ),
    (
        "https://ipwho.is/?fields=ip,success,country,country_code,city,timezone,connection",
        lambda d: {
            "exit_ip": d.get("ip"), "country": d.get("country"),
            "country_code": d.get("country_code"), "city": d.get("city"),
            "timezone": (d.get("timezone") or {}).get("id")
            if isinstance(d.get("timezone"), dict) else d.get("timezone"),
            "isp": (d.get("connection") or {}).get("isp"),
            "ip_proxy": None, "ip_hosting": None, "ip_mobile": None,
        } if d.get("success") and d.get("ip") else None,
    ),
    (
        "https://ipinfo.io/json",
        lambda d: {
            "exit_ip": d.get("ip"), "country": d.get("country"),
            "country_code": d.get("country"), "city": d.get("city"),
            "timezone": d.get("timezone"), "isp": d.get("org"),
            "ip_proxy": None, "ip_hosting": None, "ip_mobile": None,
        } if d.get("ip") else None,
    ),
]


def _ip_type_label(ip_proxy: Optional[bool], ip_hosting: Optional[bool],
                   ip_mobile: Optional[bool]) -> Optional[str]:
    """ip-api 质量字段 → 可读标签（机房 IP 是风控重扣分项）。"""
    if ip_proxy is None and ip_hosting is None and ip_mobile is None:
        return None
    if ip_mobile:
        return "移动网络"
    if ip_hosting or ip_proxy:
        return "机房/数据中心（风控高风险）"
    return "住宅/原生"


def _consensus_geo_record(records: list[dict[str, Any]]) -> dict[str, Any]:
    """合并多个 GeoIP 返回值，按字段多数票选择稳定结果。

    ``ip-api`` 的免费库与 ``ipwho``/``ipinfo`` 对云厂商地址偶尔会给出不同
    城市/时区；把第一个响应当真会让浏览器时区自动对齐到错误区域。布尔质量
    字段采用“任一来源确认即保留”，避免漏掉 hosting/proxy 风险。
    """
    result: dict[str, Any] = {}
    for key in ("exit_ip", "country", "country_code", "city", "timezone", "isp"):
        if key == "timezone":
            values = [canonical_timezone(row.get(key)) for row in records
                      if row.get(key)]
        else:
            values = [str(row.get(key)).strip() for row in records if row.get(key)]
        if values:
            result[key] = Counter(values).most_common(1)[0][0]
    for key in ("ip_proxy", "ip_hosting", "ip_mobile"):
        values = [row.get(key) for row in records if row.get(key) is not None]
        result[key] = any(values) if values else None
    return result


def _connection_error_detail(error: BaseException) -> str | None:
    seen: set[int] = set()
    while id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ConnectionRefusedError):
            return "TCP 连接被拒绝（ConnectionRefusedError）"
        if isinstance(error, ssl.SSLCertVerificationError):
            return "TLS 证书校验失败（SSLCertVerificationError）"
        # AnyIO 可以返回内置或兼容版异常组，两者都公开 exceptions。
        children = getattr(error, "exceptions", ())
        if isinstance(children, tuple) and children and all(
            isinstance(child, BaseException) for child in children
        ):
            # 多个地址尝试的失败原因一致时，才使用具体提示。
            details = {_connection_error_detail(child) for child in children}
            return details.pop() if len(details) == 1 else None
        if error.__cause__ is None:
            break
        error = error.__cause__
    return None


class RequestDiagnostics:
    """通过 HTTPX 的 trace 扩展保留单次请求的脱敏诊断。"""

    def __init__(self) -> None:
        self._reading_connect_headers = False
        self._connect_status: int | None = None
        self._connection_error: str | None = None

    async def trace(self, event: str, info: dict[str, Any]) -> None:
        # HTTPX 抛出 ProxyError 时，CONNECT 响应不会以 Response 交给调用方。
        if event == "http11.receive_response_headers.started":
            self._reading_connect_headers = getattr(info.get("request"), "method", None) == b"CONNECT"
            if self._reading_connect_headers:
                self._connect_status = None
        elif event == "http11.receive_response_headers.complete" and self._reading_connect_headers:
            self._reading_connect_headers = False
            result = info.get("return_value")
            if isinstance(result, tuple) and len(result) >= 2:
                status = result[1]
                if type(status) is int and 100 <= status <= 599:
                    self._connect_status = status
        elif event.endswith((".connect_tcp.failed", ".start_tls.failed")):
            # 在连接池封装异常之前识别底层类型。只保存固定文案。
            error = info.get("exception")
            if isinstance(error, BaseException):
                self._connection_error = _connection_error_detail(error)

    def error_detail(self, error: Exception) -> str:
        status = self._connect_status
        if isinstance(error, httpx.ProxyError) and status is not None and not 200 <= status < 300:
            if status == 407:
                return "代理要求认证（CONNECT HTTP 407）"
            return f"代理隧道建立失败（CONNECT HTTP {status}）"
        if isinstance(error, httpx.ConnectError):
            detail = self._connection_error or _connection_error_detail(error)
            if detail:
                return detail
        return type(error).__name__


@dataclass(frozen=True)
class _GeoProbe:
    endpoint: httpx.URL
    status_code: int | None
    record: dict[str, Any] | None = None
    error: str | None = None


async def _probe_geo_endpoints(proxy: Optional[ProxyConfig], timeout: float) -> list[_GeoProbe]:
    """记录各端点是否响应、GeoIP 数据及脱敏错误摘要。"""
    # 本机 fake-IP（TUN）会把代理域名解析成 198.18.x.x，这里同样用 DoH 取真实 IP
    if proxy and not is_ip_address(proxy.host):
        real_ip = await resolve_real_ip(proxy.host)
        if real_ip and real_ip != proxy.host:
            proxy = proxy.model_copy(update={"host": real_ip})
    async with httpx.AsyncClient(
        proxy=proxy.to_url() if proxy else None, timeout=timeout,
        # 直连模式必须忽略系统/环境代理：macOS 系统代理开着时 httpx 默认
        # trust_env=True 会走系统代理，"直连"测出的出口 IP 其实是代理节点的
        trust_env=bool(proxy),
    ) as client:
        async def fetch_one(url: str, extract: Any) -> _GeoProbe:
            endpoint = httpx.URL(url)
            status_code = None
            diagnostics = RequestDiagnostics()
            try:
                async with client.stream(
                    "GET", endpoint, extensions={"trace": diagnostics.trace},
                ) as response:
                    # 响应头已到达。正文超时、限流或 JSON 无效均应保留这个事实。
                    status_code = response.status_code
                    if not response.is_success:
                        error = f"HTTP {status_code}"
                        if (status_code == 407 and endpoint.scheme == "http" and proxy
                                and proxy.scheme in ("http", "https")):
                            error = "代理要求认证（HTTP 407）"
                        return _GeoProbe(endpoint, status_code, error=error)
                    await response.aread()
                    payload = response.json()
                    record = extract(payload) if isinstance(payload, dict) else None
            except httpx.RequestError as exc:
                return _GeoProbe(endpoint, status_code, error=diagnostics.error_detail(exc))
            except (AttributeError, TypeError, ValueError):
                if status_code is None:
                    raise
                record = None
            exit_ip = record.get("exit_ip") if record else None
            if isinstance(exit_ip, str) and is_ip_address(exit_ip.strip()):
                return _GeoProbe(endpoint, status_code, record=record)
            return _GeoProbe(endpoint, status_code, error="出口数据无效")

        return await asyncio.gather(
            *(fetch_one(url, extract) for url, extract in _PROVIDERS),
        )


async def test_proxy(proxy: Optional[ProxyConfig], timeout: float = 15) -> dict:
    """只有收到 HTTPS 响应且取得有效出口数据时，综合探测才算成功。"""
    mode = "proxy" if proxy else "direct"
    t0 = time.perf_counter()
    setup_error = None
    try:
        probes = await _probe_geo_endpoints(proxy, timeout)
    except (httpx.InvalidURL, ImportError, OSError, ValueError) as exc:
        probes = []
        setup_error = f"探测未启动（{type(exc).__name__}）"

    records = [probe.record for probe in probes if probe.record is not None]
    https_probes = [probe for probe in probes if probe.endpoint.scheme == "https"]
    https_ok = any(probe.status_code is not None for probe in https_probes) if https_probes else None
    geo_errors = [
        f"{probe.endpoint.host}: {probe.error}" for probe in probes if probe.error
    ]
    transport_errors = [
        f"{probe.endpoint.host}: {probe.error}" for probe in https_probes
        if probe.status_code is None and probe.error
    ]
    transport_warning = None
    if https_ok is None:
        transport_warning = "https_not_tested"
        transport_detail = setup_error or "本次未运行 HTTPS 探测"
    elif https_ok is False:
        transport_warning = "https_connect_failed"
        transport_detail = "HTTPS 探测端点均未返回响应"
    elif transport_errors:
        transport_warning = "https_provider_partial_failure"
        transport_detail = "部分 HTTPS 探测端点未返回响应"
    else:
        transport_detail = "HTTPS 探测端点均已响应"

    data = _consensus_geo_record(records) if records else {}
    data.update({
        "ok": bool(records) and https_ok is True,
        "mode": mode,
        "latency_ms": int((time.perf_counter() - t0) * 1000),
        "ip_type": _ip_type_label(data.pop("ip_proxy", None),
                                  data.pop("ip_hosting", None),
                                  data.pop("ip_mobile", None)),
        "geo_sources": len(records),
        "geo_errors": geo_errors,
        "https_ok": https_ok,
        "transport_warning": transport_warning,
        "transport_detail": transport_detail,
        "transport_errors": transport_errors,
    })
    if not data["ok"]:
        error = (
            f"{transport_detail}，未取得可用的出口数据"
            if https_ok is True else transport_detail
        )
        data["error"] = f"{error}（{'，'.join(geo_errors)}）" if geo_errors else error
    return data


# 出口属地 → 浏览器 locale：geoip 只对齐时区会造成「属地欧美、语言中文」这类
# 跨域特征（检测站点直接判为代理环境）。这里按属地主流语言给出确定性 locale
# （取多数人口语言，不用随机抽样：同一环境每次启动的语言必须一致）。
_COUNTRY_LOCALE: dict[str, str] = {
    # 东亚 / 东南亚
    "CN": "zh-CN", "TW": "zh-TW", "HK": "zh-HK", "MO": "zh-MO", "JP": "ja-JP",
    "KR": "ko-KR", "MN": "mn-MN", "TH": "th-TH", "VN": "vi-VN", "ID": "id-ID",
    "MY": "ms-MY", "SG": "en-SG", "PH": "en-PH", "KH": "km-KH", "MM": "my-MM",
    # 南亚 / 中亚 / 西亚
    "IN": "en-IN", "PK": "en-PK", "BD": "bn-BD", "LK": "si-LK", "NP": "ne-NP",
    "KZ": "ru-KZ", "UZ": "uz-UZ", "AZ": "az-AZ", "GE": "ka-GE", "AM": "hy-AM",
    "TR": "tr-TR", "IL": "he-IL", "IR": "fa-IR",
    # 阿拉伯语区
    "SA": "ar-SA", "AE": "ar-AE", "QA": "ar-QA", "KW": "ar-KW", "BH": "ar-BH",
    "OM": "ar-OM", "EG": "ar-EG", "IQ": "ar-IQ", "JO": "ar-JO", "LB": "ar-LB",
    "MA": "ar-MA", "DZ": "ar-DZ", "TN": "ar-TN", "LY": "ar-LY",
    # 西欧 / 北欧
    "US": "en-US", "CA": "en-CA", "GB": "en-GB", "IE": "en-IE", "AU": "en-AU",
    "NZ": "en-NZ", "DE": "de-DE", "AT": "de-AT", "CH": "de-CH", "FR": "fr-FR",
    "BE": "nl-BE", "NL": "nl-NL", "DK": "da-DK", "SE": "sv-SE", "NO": "nb-NO",
    "FI": "fi-FI", "IS": "is-IS", "ES": "es-ES", "PT": "pt-PT", "IT": "it-IT",
    "GR": "el-GR", "MT": "mt-MT",
    # 中东欧 / 独联体
    "PL": "pl-PL", "CZ": "cs-CZ", "SK": "sk-SK", "HU": "hu-HU", "RO": "ro-RO",
    "BG": "bg-BG", "HR": "hr-HR", "SI": "sl-SI", "RS": "sr-RS", "BA": "bs-BA",
    "MK": "mk-MK", "AL": "sq-AL", "LT": "lt-LT", "LV": "lv-LV", "EE": "et-EE",
    "UA": "uk-UA", "RU": "ru-RU", "BY": "ru-BY", "MD": "ro-MD",
    # 拉美
    "MX": "es-MX", "AR": "es-AR", "CL": "es-CL", "CO": "es-CO", "PE": "es-PE",
    "VE": "es-VE", "EC": "es-EC", "UY": "es-UY", "PY": "es-PY", "BO": "es-BO",
    "CR": "es-CR", "PA": "es-PA", "DO": "es-DO", "GT": "es-GT", "HN": "es-HN",
    "SV": "es-SV", "NI": "es-NI", "PR": "es-PR", "CU": "es-CU", "BR": "pt-BR",
    # 非洲
    "ZA": "en-ZA", "NG": "en-NG", "KE": "en-KE", "GH": "en-GH", "UG": "en-UG",
    "TZ": "sw-TZ", "ET": "am-ET",
}


def locale_for_country(country_code: Optional[str]) -> Optional[str]:
    """出口国家码 → locale；无把握的国家返回 None（保持现状，不做错误猜测）。"""
    if not country_code:
        return None
    return _COUNTRY_LOCALE.get(str(country_code).strip().upper())


# 出口属地缓存：geoip 对齐在一次短时间内的重复启动中复用结果，但代理供应商
# 可能在同一用户名/session 下轮换出口；30 分钟缓存会把旧时区/语言带进新的
# 登录会话。5 分钟足够减少重复探测，同时让轮换出口及时重新对齐。
_GEO_CACHE: dict[tuple, tuple[float, dict[str, Optional[str]]]] = {}
_GEO_CACHE_TTL = 5 * 60


async def resolve_exit_geo(proxy: Optional[ProxyConfig],
                           timeout: float = 8) -> dict[str, Optional[str]]:
    """按直连或代理出口探测属地（时区 + 国家码），结果带 TTL 缓存。

    与 test_proxy 走同一组端点；探测失败返回空字段（调用方保持系统设置，
    不阻断环境启动）。直连模式也需要探测，否则默认移动环境会把宿主时区带到
    与公网出口不一致的组合。
    """
    empty: dict[str, Optional[str]] = {"timezone": None, "country_code": None}
    key = ("direct",) if proxy is None else (
        proxy.scheme, proxy.host, proxy.port, proxy.username or ""
    )
    now = time.time()
    cached = _GEO_CACHE.get(key)
    if cached and now - cached[0] < _GEO_CACHE_TTL:
        return dict(cached[1])
    probes = await _probe_geo_endpoints(proxy, timeout)
    records = [probe.record for probe in probes if probe.record is not None]
    geo = dict(empty)
    if records:
        data = _consensus_geo_record(records)
        geo["timezone"] = data.get("timezone")
        geo["country_code"] = data.get("country_code")
    _GEO_CACHE[key] = (now, geo)
    return dict(geo)


async def resolve_exit_timezone(proxy: Optional[ProxyConfig],
                                timeout: float = 8) -> Optional[str]:
    """按直连或代理出口探测时区（geoip 时区对齐用），结果带 TTL 缓存。

    探测失败返回 None（调用方保持系统时区，不阻断环境启动）。
    """
    return (await resolve_exit_geo(proxy, timeout)).get("timezone")

