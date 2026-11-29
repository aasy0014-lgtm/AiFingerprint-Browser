"""指纹浏览器工作台 —— 本地 API 服务（Phase 3）。

响应格式与 AdsPower Local API 类似：HTTP 200 + {"code": 0, "msg": "success", "data": ...}，
code 非 0 表示业务失败，便于自动化脚本统一处理。

认证模型：
- API Key 关闭时：本地单用户模式，所有请求以管理员身份执行
- API Key 开启时：X-API-Key 必须命中某个启用的成员密钥；
  admin 可见/操作全部环境与任务，operator 仅能操作自己创建的环境/任务
- 同步端点（/api/sync/*）由 X-Sync-Token 保护，与成员体系独立
所有变更操作写入审计日志（含操作成员）。
"""
import asyncio
import json
import logging
import secrets as _secrets_mod
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import db, matrix, pairing, pw_server, security, sync, transfer
from .kernels import (camoufox_kernel, chromium_kernel, fp_chromium_kernel,
                      webkit_kernel)
from .config import (APP_NAME, BASE_DIR, DATA_DIR, DETECT_LINKS, PHASE,
                     PROFILE_ROOT, PROXY_REFRESH_ALLOWED_HOSTS, ROLE_ADMIN,
                     ROLE_OPERATOR, VERSION)
from .fingerprint_engine import create_fingerprint, summarize
from .launcher import LaunchError, LaunchManager, normalize_start_url
from .mobile_input import is_mobile_profile, tap_locator, touch_scroll
from .models import (
    BatchStartRequest,
    BrowserStartRequest,
    ClickRequest,
    EvaluateRequest,
    ExtractRequest,
    GetHtmlRequest,
    GlobalProxyApply,
    HoverRequest,
    IdsRequest,
    MemberCreate,
    NavigateRequest,
    PlaywrightServerRequest,
    PressRequest,
    ProfileBatchCreate,
    ProfileCreate,
    ProfileExportData,
    ProfileUpdate,
    ProxyConfig,
    ProxyTestRequest,
    ScheduleCreate,
    ScheduleUpdate,
    ScreenshotRequest,
    ScrollRequest,
    SelectRequest,
    SettingsUpdate,
    TaskCreate,
    TaskRunRequest,
    TaskUpdate,
    TypeRequest,
    WaitRequest,
    WaitForRequest,
)
from .proxy_test import RequestDiagnostics, test_proxy
from .readiness import run_readiness
from .risk_presets import PRESET_DOC
from .scheduler import Scheduler
from .task_engine import TaskEngine, validate_steps

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("fpworkbench")
# httpx 的 INFO 日志会把完整请求 URL（包括代理供应商 password 查询参数）写入
# 控制台。管理端只记录自身的脱敏审计信息，因此关闭第三方请求 URL 日志。
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

manager = LaunchManager()
task_engine = TaskEngine(manager)
scheduler = Scheduler(task_engine)
_kernel_health: dict[str, Any] = {"status": "ok", "note": None}
_proxy_refresh_lock = asyncio.Lock()


async def _check_kernel_health():
    """后台拉取 Camoufox GitHub README 检查维护状态；失败不阻塞。"""
    global _kernel_health
    try:
        import httpx
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(
                "https://raw.githubusercontent.com/daijro/camoufox/main/README.md")
            r.raise_for_status()
            body = r.text[:8000]
        # 关键信号：cloverlabs 分支推荐
        if "cloverlabs" in body.lower():
            _kernel_health = {
                "status": "notice",
                "note": "Camoufox 官方推荐 cloverlabs 分支（紧跟 Firefox 更新）。"
                        "切换：pip install cloverlabs-camoufox && camoufox set prerelease"}
        elif "maintenance" in body.lower() and "issue" in body.lower():
            _kernel_health = {"status": "warning",
                              "note": "Camoufox 可能在维护中，检测率可能升高。"
                                      "替代：使用 fp-chromium 内核或 cloverlabs 分支。"}
        else:
            _kernel_health = {"status": "ok", "note": None}
    except Exception:
        pass  # 网络不通不告警（离线环境正常）


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    db.ensure_default_member()
    # F-15：回收上次异常退出遗留的浏览器实例（父进程已消失的那些）。
    # 必须在 scheduler.start() 之前——否则调度器可能先撞上被占住的
    # profile 目录，把「无法启动」记成一次环境故障。
    try:
        killed = await asyncio.to_thread(
            fp_chromium_kernel.reclaim_orphans, PROFILE_ROOT)
        if killed:
            log.warning("已回收 %d 个孤儿浏览器实例：%s", len(killed), killed)
    except Exception:
        log.debug("孤儿实例回收失败（不影响启动）", exc_info=True)
    scheduler.start()
    asyncio.create_task(_check_kernel_health())
    log.info("%s v%s (Phase %s) 已启动", APP_NAME, VERSION, PHASE)
    yield
    await scheduler.shutdown()
    await task_engine.shutdown()
    await manager.stop_all()
    await pw_server.stop_all()


app = FastAPI(title=f"{APP_NAME} Local API", version=VERSION, lifespan=lifespan)

# CORS：默认仅放行本机页面与浏览器插件（chrome-extension://）来源；
# 远程使用请在安全边界内自行收紧/放宽
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^(https?://(localhost|127\.0\.0\.1)(:\d+)?|chrome-extension://[a-z0-9]+)$",
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# 认证开启时不对外暴露接口文档（防止接口枚举）
_DOCS_PATHS = ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json")


class ApiError(Exception):
    def __init__(self, code: int, msg: str):
        self.code = code
        self.msg = msg


def ok(data: Any = None) -> dict:
    return {"code": 0, "msg": "success", "data": data}


def audit(action: str, target: str = "", detail: str = "", result: str = "ok",
          member: Optional[dict] = None) -> None:
    if member and member.get("id") != "admin":
        detail = f"[{member.get('name')}] {detail}".strip()
    try:
        db.audit_log(action, target, detail, result)
    except Exception:
        log.exception("审计日志写入失败")


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    settings = security.load_settings()

    # 同步服务器端点：独立 token 保护
    if path.startswith("/api/sync/"):
        if not settings.get("sync_server_enabled"):
            return JSONResponse({"code": 40300, "msg": "同步服务器未开启", "data": None}, status_code=403)
        if not _secrets_mod.compare_digest(request.headers.get("x-sync-token") or "",
                                           settings.get("sync_token") or ""):
            db.audit_log("sync.denied", path, "同步令牌校验失败", "denied")
            return JSONResponse({"code": 40300, "msg": "同步令牌无效", "data": None}, status_code=403)
        request.state.member = {"id": "admin", "name": "同步节点", "role": ROLE_ADMIN}
        return await call_next(request)

    # 认证开启时隐藏 Swagger/OpenAPI（避免接口枚举；本机调试可关闭认证或带 Key 访问）
    if path in _DOCS_PATHS and settings.get("api_key_enabled"):
        member = db.get_member_by_key(request.headers.get("x-api-key") or "")
        if not member:
            return JSONResponse({"code": 40100, "msg": "文档未公开（需 X-API-Key）", "data": None},
                                status_code=401)

    if path.startswith("/api/") and path not in ("/api/v1/auth/verify", "/api/v1/pair/exchange"):
        if settings.get("api_key_enabled"):
            member = db.get_member_by_key(request.headers.get("x-api-key") or "")
            if not member:
                db.audit_log("auth.denied", path, "API Key 校验失败", "denied")
                return JSONResponse(
                    {"code": 40100, "msg": "API Key 无效或缺失（X-API-Key 头）", "data": None},
                    status_code=401,
                )
            request.state.member = member
        else:
            # 本地单用户模式：以管理员身份执行
            request.state.member = {"id": "admin", "name": "管理员", "role": ROLE_ADMIN}
    return await call_next(request)


@app.middleware("http")
async def static_cache_middleware(request: Request, call_next):
    """面板静态资源禁用强缓存。

    静态文件自带 ETag/Last-Modified；no-cache 让浏览器每次携带校验
    （未变更返回 304，不额外传输），文件更新后立即生效，避免升级后
    仍加载旧版 app.js / index.html（如新增的移动端机型品牌选择器）。
    """
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    # 业务码为标准 HTTP 状态码区间时，同步设置 HTTP 状态（REST 客户端友好）
    status = exc.code if 400 <= exc.code < 600 else 200
    return JSONResponse({"code": exc.code, "msg": exc.msg, "data": None}, status_code=status)


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    log.exception("未处理异常: %s", exc)
    return JSONResponse({"code": -1, "msg": f"{type(exc).__name__}: {exc}", "data": None})


# ---------------------------------------------------------------- 权限工具

def member_of(request: Request) -> dict:
    return getattr(request.state, "member", {"id": "admin", "name": "管理员", "role": ROLE_ADMIN})


def is_admin(member: dict) -> bool:
    return member.get("role") == ROLE_ADMIN


def require_admin(request: Request) -> dict:
    member = member_of(request)
    if not is_admin(member):
        raise ApiError(403, "该操作需要管理员权限")
    return member


def scoped_profiles(request: Request) -> list[dict]:
    member = member_of(request)
    if is_admin(member):
        return db.list_profiles()
    return db.list_profiles(owner=member["id"])


def require_profile_access(request: Request, profile: dict) -> dict:
    member = member_of(request)
    if not is_admin(member) and profile.get("owner") != member["id"]:
        raise ApiError(403, "无权访问该环境（仅创建者或管理员）")
    return profile


def _serialize_profile(p: dict, full: bool = False) -> dict:
    out = {
        "id": p["id"],
        "name": p["name"],
        "group_name": p["group_name"],
        "notes": p["notes"],
        "kernel": p["kernel"],
        "target_os": p["target_os"],
        "proxy": {**p["proxy"], "password": "******"} if p["proxy"] else None,
        "launch": p["launch"],
        "fingerprint_summary": summarize(p["fingerprint"]),
        "running": manager.is_running(p["id"]),
        "emulation": manager.emulation_state(p["id"]),
        "owner": p.get("owner", "admin"),
        "start_count": p.get("start_count", 0),
        "last_started_at": p.get("last_started_at"),
        "created_at": p["created_at"],
        "updated_at": p["updated_at"],
    }
    if full:
        out["fingerprint"] = p["fingerprint"]
        if p["proxy"]:
            out["proxy_full"] = p["proxy"]
    if p["kernel"] == "fp-chromium":
        # 桌面端：UA/指纹由 --fingerprint 种子在内核层实时生成（Chrome 系），
        # 存储的 BrowserForge 指纹仅提供种子与目标 OS，不展示为 UA 值；
        # 移动端：UA/平台/屏幕由存储指纹显式注入（--user-agent + CDP 仿真），
        # 摘要如实展示存储指纹中的 UA 与厂商信息
        if p["target_os"] not in ("android", "ios"):
            out["fingerprint_summary"]["user_agent"] = None
            out["fingerprint_summary"]["kernel_driven"] = True
    return out


def _check_kernel_available(kernel: str) -> None:
    if kernel == "camoufox" and not camoufox_kernel.is_available()[0]:
        raise ApiError(400, "Camoufox 浏览器未安装，请先运行: python -m camoufox fetch")
    if kernel == "fp-chromium" and not fp_chromium_kernel.is_available()[0]:
        raise ApiError(400, fp_chromium_kernel.is_available()[1])
    if kernel == "chromium" and not chromium_kernel.is_available()[0]:
        raise ApiError(400, chromium_kernel.is_available()[1])
    if kernel == "webkit" and not webkit_kernel.is_available()[0]:
        raise ApiError(400, webkit_kernel.is_available()[1])


def _check_mobile_target(kernel: str, target_os: str) -> None:
    """移动端目标 OS 只在能真正仿真该平台的核上放行。

    - Android：仅 fp-chromium（CDP 设备仿真）。WebKit 内核伪装 Android
      Chrome 会在 `window.chrome`、UA-CH、Blink 独有接口上立刻穿帮。
    - iOS：fp-chromium 或 webkit。webkit 内核是真 WebKit 引擎，Safari 的
      JS 面/媒体/字体/CSS 天然同源；fp-chromium 保留给需要 CDP 传感器流
      或输入代理的场景。

    camoufox/chromium 内核无法伪装移动端：放行只会创建出启动必然失败
    （内核参数不支持）或呈现桌面指纹穿帮的环境，这里在入口处直接拒绝。
    """
    if target_os == "android" and kernel != "fp-chromium":
        raise ApiError(400, "Android 目标 OS 仅支持 fp-chromium 内核")
    if target_os == "ios" and kernel not in ("fp-chromium", "webkit"):
        raise ApiError(400, "iOS 目标 OS 仅支持 fp-chromium 或 webkit 内核")


def _check_mobile_manufacturer(target_os: str, manufacturer: Optional[str]) -> None:
    """移动端品牌必须存在于机型库（仅 android/ios 且显式指定时校验）。"""
    if not manufacturer or target_os not in ("android", "ios"):
        return
    from .mobile_fingerprints import list_brands
    brands = list_brands(target_os).get(target_os) or []
    if manufacturer not in brands:
        raise ApiError(400, f"机型库中不存在品牌 {manufacturer}（{target_os} 可选: {', '.join(brands)}）")


def _check_mobile_device_model(target_os: str, device_model: Optional[str],
                               manufacturer: Optional[str] = None) -> None:
    """校验移动端具体机型，并确保与显式品牌一致。"""
    if not device_model or target_os not in ("android", "ios"):
        return
    from .mobile_fingerprints import find_device
    device = find_device(target_os, device_model, manufacturer)
    if device is None:
        suffix = f"（品牌 {manufacturer}）" if manufacturer else ""
        raise ApiError(400, f"机型库中不存在具体机型 {device_model}{suffix}（{target_os}）")


def _check_mobile_browser(target_os: str, browser: Optional[str]) -> None:
    """移动端浏览器口径校验：Android 仅 chrome；iOS 为 safari / chrome_ios。"""
    if not browser or target_os not in ("android", "ios"):
        return
    from .mobile_fingerprints import _normalize_browser
    try:
        _normalize_browser(target_os, browser)
    except ValueError as e:
        raise ApiError(400, str(e)) from e


def _check_mobile_os_version(target_os: str, os_version: Optional[str],
                             device_model: Optional[str],
                             manufacturer: Optional[str] = None) -> None:
    """移动端系统版本钉住校验。

    版本必须落在「该具体机型」的版本池内，否则会造出这个机型从没发布过的
    系统组合（UA 与 UA-CH 都会跟着错）。池是按机型定义的，因此钉版本必须
    同时钉机型——未指定 device_model 时无从校验，直接拒绝而不是等到生成时 500。
    """
    if not os_version or target_os not in ("android", "ios"):
        return
    if not device_model:
        raise ApiError(400, "钉住系统版本时需同时指定具体机型（版本池按机型定义）")
    from .mobile_fingerprints import device_version_pool, find_device, _version_key
    device = find_device(target_os, device_model, manufacturer)
    if device is None:
        raise ApiError(400, f"机型库中不存在具体机型 {device_model}（{target_os}）")
    pool = device_version_pool(device)
    wanted = _version_key(os_version)
    if not any(_version_key(k) == wanted for k in pool):
        raise ApiError(
            400,
            f"机型 {device['market_name']} 不支持系统版本 {os_version}"
            f"（可选: {', '.join(sorted(pool, key=_version_key))}）")


def _check_mobile_desktop_mode(target_os: str, desktop_mode: Optional[bool],
                               device_model: Optional[str],
                               browser: Optional[str] = None,
                               manufacturer: Optional[str] = None) -> None:
    """iPadOS 桌面模式（F-235）的开关校验。

    桌面模式是设备形态，不是 UA 开关：它要求「iPad 屏幕 + MacIntel 身份」
    这一整组读数。所以只能用在 iOS 平板上，且只在 Safari 口径下有真机形态
    （iPadOS 上的 Chrome 仍是 WKWebView 壳 + 移动 UA）。
    """
    if desktop_mode is None or target_os != "ios" or not desktop_mode:
        return
    if not device_model:
        raise ApiError(400, "启用桌面模式时需同时指定具体 iPad 机型")
    from .mobile_fingerprints import find_device
    device = find_device(target_os, device_model, manufacturer)
    if device is None:
        raise ApiError(400, f"机型库中不存在具体机型 {device_model}（{target_os}）")
    if device.get("type") != "tablet":
        raise ApiError(
            400,
            f"桌面模式只适用于 iPad：{device['market_name']} 是手机形态"
            "（iPhone 没有 iPadOS 桌面模式）")
    if browser and str(browser) != "safari":
        raise ApiError(
            400, "桌面模式只用于 Safari 口径：iPadOS 上的 Chrome 不发 Macintosh UA")


# ---------------------------------------------------------------- 系统 / 认证 / 成员
@app.get("/api/v1/status")
async def status() -> dict:
    cf_ok, cf_path = camoufox_kernel.is_available()
    ch_ok, ch_path = chromium_kernel.is_available()
    fp_ok, fp_path = fp_chromium_kernel.is_available()
    wk_ok, wk_path = webkit_kernel.is_available()
    settings = security.load_settings()
    return ok({
        "app": APP_NAME,
        "version": VERSION,
        "phase": PHASE,
        "kernels": {
            "camoufox": {"available": cf_ok, "path": cf_path if cf_ok else None,
                         "error": None if cf_ok else cf_path},
            "chromium": {"available": ch_ok, "path": ch_path if ch_ok else None},
            "fp-chromium": {"available": fp_ok, "path": fp_path if fp_ok else None,
                            "error": None if fp_ok else fp_path},
            "webkit": {"available": wk_ok, "path": wk_path if wk_ok else None,
                       "error": None if wk_ok else wk_path},
        },
        "security": {"api_key_enabled": settings["api_key_enabled"],
                     "encryption": security.encryption_status()},
        "sync": {"server_enabled": settings.get("sync_server_enabled", False),
                 "auto_sync": settings.get("auto_sync", False)},
        "kernel_health": _kernel_health,
        "running_count": len(manager.active()),
    })


@app.post("/api/v1/auth/verify")
async def auth_verify(request: Request) -> dict:
    body = await request.json()
    key = body.get("api_key") or ""
    settings = security.load_settings()
    if settings.get("api_key_enabled"):
        member = db.get_member_by_key(key)
        return ok({"valid": bool(member),
                   "member": {"name": member["name"], "role": member["role"]} if member else None}) \
            if member else JSONResponse({"code": 40100, "msg": "API Key 无效", "data": None}, status_code=401)
    return ok({"valid": True, "member": {"name": "管理员", "role": ROLE_ADMIN}})


@app.post("/api/v1/pair/create")
async def pair_create(request: Request) -> dict:
    """生成插件配对码（5 分钟有效，一次性）。认证开启时返回当前成员的密钥配对。"""
    member = member_of(request)
    api_key = request.headers.get("x-api-key") or security.load_settings()["api_key"]
    code, ttl = pairing.create_pairing(api_key)
    audit("pair.create", "插件配对", f"有效期 {ttl}s", member=member)
    return ok({"pairing_code": code, "expires_in": ttl})


@app.post("/api/v1/pair/exchange")
async def pair_exchange(request: Request) -> dict:
    """配对码换取 API Key（无需认证；配对码本身即凭证，一次性 + 限尝试次数）。"""
    body = await request.json()
    api_key = pairing.exchange(body.get("pairing_code") or "")
    if not api_key:
        db.audit_log("pair.exchange", "插件配对", "配对码无效", "denied")
        return JSONResponse(
            {"code": 40101, "msg": "配对码无效或已过期（在工作台重新生成）", "data": None},
            status_code=401,
        )
    db.audit_log("pair.exchange", "插件配对", "配对成功")
    return ok({"api_key": api_key})


@app.get("/api/v1/me")
async def whoami(request: Request) -> dict:
    m = member_of(request)
    return ok({"id": m["id"], "name": m["name"], "role": m["role"],
               "auth_enabled": security.load_settings()["api_key_enabled"]})


@app.get("/api/v1/members")
async def list_members(request: Request) -> dict:
    require_admin(request)
    return ok(db.list_members())


@app.post("/api/v1/members")
async def create_member(request: Request, body: MemberCreate) -> dict:
    import secrets as _secrets

    member = require_admin(request)
    try:
        created = db.create_member(name=body.name, role=body.role,
                                   api_key=_secrets.token_hex(16))
    except Exception:
        raise ApiError(409, f"成员名已存在：{body.name}")
    audit("member.create", body.name, f"角色={body.role}", member=member)
    return ok({"id": created["id"], "name": created["name"], "role": created["role"],
               "api_key": created["api_key"]})  # 密钥仅创建时返回一次


@app.post("/api/v1/members/{member_id}/toggle")
async def toggle_member(request: Request, member_id: str) -> dict:
    admin = require_admin(request)
    target = next((m for m in db.list_members() if m["id"] == member_id), None)
    if not target:
        raise ApiError(404, "成员不存在")
    enabled = not target["enabled"]
    if not enabled and target["role"] == ROLE_ADMIN:
        # 与删除保持同一不变量：不可停用最后一个启用的管理员，
        # 否则管理接口（设置/成员/调度等）将彻底无人可访问，只能改库解救
        admins = sum(1 for m in db.list_members()
                     if m["role"] == ROLE_ADMIN and m["enabled"])
        if admins <= 1:
            raise ApiError(409, "最后一个启用的管理员不可停用")
    if not db.set_member_enabled(member_id, enabled):
        raise ApiError(409, "操作失败")
    audit("member.toggle", target["name"], f"启用={enabled}", member=admin)
    return ok({"id": member_id, "enabled": enabled})


@app.delete("/api/v1/members/{member_id}")
async def delete_member(request: Request, member_id: str) -> dict:
    admin = require_admin(request)
    if not db.delete_member(member_id):
        raise ApiError(409, "删除失败（最后一个启用的管理员不可删除）")
    audit("member.delete", member_id, member=admin)
    return ok()


def _normalize_default_start_url(value: str) -> str:
    """校验并归一化系统默认启动首页。"""
    raw = str(value or "").strip() or "about:blank"
    normalized = normalize_start_url(raw)
    if normalized == "about:blank":
        return normalized
    try:
        parts = urlsplit(normalized)
    except ValueError as exc:
        raise ApiError(400, "启动首页 URL 格式无效") from exc
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ApiError(400, "启动首页仅支持 http(s) URL 或 about:blank")
    return normalized


def _normalize_proxy_refresh_url(value: str) -> str:
    """校验代理供应商刷新地址，只允许已知 HTTPS/HTTP 主机。

    刷新地址通常携带 session/password 查询参数。这里仅在服务端保存密文，
    且不允许 URL 中再嵌入 userinfo；响应和审计日志只使用主机与状态码。
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower().rstrip(".")
        # 访问 .port 会在端口不是数字或超出范围时抛 ValueError。
        port = parts.port
    except ValueError as exc:
        raise ApiError(400, "代理刷新地址格式无效") from exc
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise ApiError(400, "代理刷新地址仅支持 http(s) URL")
    if parts.username or parts.password:
        raise ApiError(400, "代理刷新地址不得包含账号密码，请放在查询参数中")
    if host not in PROXY_REFRESH_ALLOWED_HOSTS:
        allowed = ", ".join(sorted(PROXY_REFRESH_ALLOWED_HOSTS)) or "无"
        raise ApiError(400, f"代理刷新地址主机不在允许列表（{allowed}）")
    if port is not None and not (1 <= port <= 65535):
        raise ApiError(400, "代理刷新地址端口无效")
    return raw


@app.get("/api/v1/settings")
async def get_settings(request: Request) -> dict:
    settings = security.load_settings()
    gp = security.global_proxy_masked()
    refresh_host = security.proxy_refresh_host()
    return ok({
        "api_key_enabled": settings["api_key_enabled"],
        "api_key_masked": settings["api_key"][:4] + "****" + settings["api_key"][-4:],
        "sync_server_enabled": settings.get("sync_server_enabled", False),
        "sync_token_masked": (settings.get("sync_token") or "")[:4] + "****",
        "sync_remote_url": settings.get("sync_remote_url", ""),
        "sync_remote_configured": bool(settings.get("sync_remote_token")),
        "auto_sync": settings.get("auto_sync", False),
        "default_start_url": security.get_default_start_url(),
        "global_proxy": gp,
        "global_proxy_configured": bool(settings.get("global_proxy")),
        # 绝不向浏览器回传包含 session/password 的完整刷新 URL
        "proxy_refresh_configured": bool(security.get_proxy_refresh_url()),
        "proxy_refresh_host": refresh_host,
    })


@app.post("/api/v1/settings")
async def update_settings(request: Request, body: SettingsUpdate) -> dict:
    member = member_of(request)
    sync_cfg = {}
    if body.sync_server_enabled is not None:
        sync_cfg["sync_server_enabled"] = body.sync_server_enabled
    if body.sync_remote_url is not None:
        sync_cfg["sync_remote_url"] = body.sync_remote_url
    if body.sync_remote_token is not None:
        sync_cfg["sync_remote_token"] = body.sync_remote_token
    if body.regenerate_sync_token:
        sync_cfg["regenerate_sync_token"] = True
    if body.auto_sync is not None:
        sync_cfg["auto_sync"] = body.auto_sync
    default_start_url = None
    if body.default_start_url is not None:
        default_start_url = _normalize_default_start_url(body.default_start_url)
    proxy_refresh_url = None
    if body.proxy_refresh_url is not None:
        proxy_refresh_url = _normalize_proxy_refresh_url(body.proxy_refresh_url)

    # 全局敏感项统一要求管理员：认证开关、同步服务器（开启即暴露 /api/sync/*，
    # 且重新生成令牌会让其它节点的配置全部失效）、远端同步目标、全局代理
    # （新建环境默认继承 + 启动兜底，改它等于替所有环境改出口，与
    # /settings/global-proxy/apply 同属系统级变更）
    if (body.api_key_enabled is not None or body.regenerate_key
            or body.sync_server_enabled is not None or body.regenerate_sync_token
            or body.sync_remote_url is not None or body.sync_remote_token is not None
            or body.auto_sync is not None
            or body.default_start_url is not None
            or body.global_proxy is not None or body.clear_global_proxy
            or body.proxy_refresh_url is not None):
        require_admin(request)

    settings = security.update_settings(
        api_key_enabled=body.api_key_enabled, regenerate=body.regenerate_key,
        sync=sync_cfg or None,
        default_start_url=default_start_url,
        global_proxy=body.global_proxy.model_dump() if body.global_proxy else None,
        clear_global_proxy=body.clear_global_proxy,
        proxy_refresh_url=proxy_refresh_url,
    )
    gp_note = "清除" if body.clear_global_proxy else (
        "更新" if body.global_proxy else "无")
    audit("settings.update", "系统设置",
          f"api_key_enabled={settings['api_key_enabled']} sync={sync_cfg or '无'} "
          f"default_start_url={default_start_url or '无'} global_proxy={gp_note} "
          f"proxy_refresh={'清除' if proxy_refresh_url == '' else ('更新' if body.proxy_refresh_url is not None else '无')}",
          member=member)
    out = {
        "api_key_enabled": settings["api_key_enabled"],
        "api_key": settings["api_key"] if body.regenerate_key else None,
        "sync_token": settings["sync_token"] if body.regenerate_sync_token else None,
        "sync_server_enabled": settings.get("sync_server_enabled"),
        "default_start_url": security.get_default_start_url(),
        "global_proxy": security.global_proxy_masked(),
        "global_proxy_configured": bool(settings.get("global_proxy")),
        "proxy_refresh_configured": bool(security.get_proxy_refresh_url()),
        "proxy_refresh_host": security.proxy_refresh_host(),
    }
    return ok(out)


@app.post("/api/v1/settings/global-proxy/apply")
async def apply_global_proxy(request: Request, body: GlobalProxyApply) -> dict:
    """把全局代理套用到已有环境：overwrite=True 覆盖全部，否则只补无代理的环境。"""
    member = require_admin(request)
    proxy = security.get_global_proxy()
    if not proxy:
        raise ApiError(400, "尚未配置全局代理")
    changed = 0
    for p in db.list_profiles():
        if manager.is_running(p["id"]):
            continue
        if p.get("proxy") and not body.overwrite:
            continue
        db.update_profile(p["id"], {"proxy_json": json.dumps(proxy, ensure_ascii=False)})
        changed += 1
    audit("settings.global_proxy_apply", "全局代理",
          f"overwrite={body.overwrite} 影响 {changed} 个环境", member=member)
    return ok({"changed": changed})


@app.get("/api/v1/detect-links")
async def detect_links() -> dict:
    return ok(DETECT_LINKS)


@app.get("/api/v1/risk-presets")
async def risk_presets() -> dict:
    """风控环境预设说明（UI 展示用）。"""
    return ok(PRESET_DOC)


@app.get("/api/v1/mobile-devices")
async def mobile_devices(request: Request) -> dict:
    """移动端真实机型库信息（品牌选择器与机型清单展示用）。"""
    member_of(request)
    from .mobile_fingerprints import library_info, library_devices
    info = library_info()
    info["devices"] = library_devices()
    return ok(info)


@app.post("/api/v1/profiles/{profile_id}/readiness")
async def profile_readiness(request: Request, profile_id: str) -> dict:
    """环境就绪度检测：实测 IP/时区/语言/WebRTC/webdriver/Canvas 等一致性（约 10~40 秒）。"""
    member = member_of(request)
    p = db.get_profile(profile_id)
    if not p:
        raise ApiError(404, "环境不存在")
    require_profile_access(request, p)
    try:
        report = await run_readiness(manager, p)
    except Exception as e:
        log.exception("就绪度检测失败")
        raise ApiError(500, f"检测失败: {e}")
    audit("profile.readiness", p["name"],
          f"得分 {report['score']}（{report['verdict_label']}）", member=member)
    return ok(report)


# ---------------------------------------------------------------- 环境 CRUD（含成员隔离）

@app.get("/api/v1/profiles")
async def list_profiles(request: Request, group: Optional[str] = None) -> dict:
    member = member_of(request)
    profiles = scoped_profiles(request)
    if group:
        profiles = [p for p in profiles if p["group_name"] == group]
    return ok([_serialize_profile(p) for p in profiles])


@app.post("/api/v1/profiles")
async def create_profile(request: Request, body: ProfileCreate) -> dict:
    member = member_of(request)
    _check_kernel_available(body.kernel)
    _check_mobile_target(body.kernel, body.target_os)
    _check_mobile_manufacturer(body.target_os, body.manufacturer)
    _check_mobile_device_model(body.target_os, body.device_model, body.manufacturer)
    _check_mobile_browser(body.target_os, body.browser)
    _check_mobile_os_version(body.target_os, body.os_version, body.device_model,
                             body.manufacturer)
    _check_mobile_desktop_mode(body.target_os, body.desktop_mode, body.device_model,
                               body.browser, body.manufacturer)
    fingerprint = create_fingerprint(body.target_os, body.fingerprint_mode,
                                     body.manufacturer, browser=body.browser,
                                     device_model=body.device_model,
                                     os_version=body.os_version,
                                     desktop_mode=body.desktop_mode)
    p = db.create_profile(
        name=body.name,
        group_name=body.group_name,
        notes=body.notes,
        kernel=body.kernel,
        target_os=body.target_os,
        proxy=body.proxy.model_dump() if body.proxy else security.get_global_proxy(),
        fingerprint=fingerprint,
        launch=body.launch.model_dump(),
        owner=member["id"],
    )
    audit("profile.create", body.name, f"内核={body.kernel} 模式={body.fingerprint_mode}", member=member)
    return ok(_serialize_profile(p, full=True))


@app.post("/api/v1/profiles/batch")
async def create_profiles_batch(request: Request, body: ProfileBatchCreate) -> dict:
    member = member_of(request)
    _check_kernel_available(body.template.kernel)
    _check_mobile_target(body.template.kernel, body.template.target_os)
    _check_mobile_manufacturer(body.template.target_os, body.template.manufacturer)
    _check_mobile_device_model(body.template.target_os, body.template.device_model,
                               body.template.manufacturer)
    _check_mobile_browser(body.template.target_os, body.template.browser)
    _check_mobile_os_version(body.template.target_os, body.template.os_version,
                             body.template.device_model, body.template.manufacturer)
    _check_mobile_desktop_mode(
        body.template.target_os, body.template.desktop_mode,
        body.template.device_model, body.template.browser, body.template.manufacturer)
    created = []
    for i in range(body.count):
        proxy = None
        if body.proxy_pool:
            proxy = body.proxy_pool[min(i, len(body.proxy_pool) - 1)].model_dump()
        elif body.template.proxy:
            proxy = body.template.proxy.model_dump()
        else:
            proxy = security.get_global_proxy()  # 未指定代理池/模板代理时继承全局代理
        fingerprint = create_fingerprint(
            body.template.target_os, body.template.fingerprint_mode,
            body.template.manufacturer, browser=body.template.browser,
            device_model=body.template.device_model,
            os_version=body.template.os_version,
            desktop_mode=body.template.desktop_mode,
        )
        p = db.create_profile(
            name=f"{body.template.name}-{i + 1}",
            group_name=body.template.group_name,
            notes=body.template.notes,
            kernel=body.template.kernel,
            target_os=body.template.target_os,
            proxy=proxy,
            fingerprint=fingerprint,
            launch=body.template.launch.model_dump(),
            owner=member["id"],
        )
        created.append(_serialize_profile(p))
    audit("profile.batch_create", body.template.name, f"批量创建 {len(created)} 个环境", member=member)
    return ok({"count": len(created), "profiles": created})


@app.get("/api/v1/profiles/{profile_id}")
async def get_profile(request: Request, profile_id: str) -> dict:
    p = db.get_profile(profile_id)
    if not p:
        raise ApiError(404, "环境不存在")
    require_profile_access(request, p)
    return ok(_serialize_profile(p, full=True))


@app.put("/api/v1/profiles/{profile_id}")
async def update_profile(request: Request, profile_id: str, body: ProfileUpdate) -> dict:
    member = member_of(request)
    p = db.get_profile(profile_id)
    if not p:
        raise ApiError(404, "环境不存在")
    require_profile_access(request, p)
    if manager.is_running(profile_id):
        raise ApiError(409, "环境正在运行，请先停止再修改")
    # 与创建路径保持一致：改成本机不可用的内核（如 macOS 上的 fp-chromium）应拒绝
    if body.kernel is not None and body.kernel != p["kernel"]:
        _check_kernel_available(body.kernel)
    # 移动端配对校验按「改后的生效值」判断（可能只改 kernel 或只改 target_os）
    _check_mobile_target(body.kernel or p["kernel"], body.target_os or p["target_os"])
    _check_mobile_manufacturer(body.target_os or p["target_os"], body.manufacturer)
    effective_os = body.target_os or p["target_os"]
    stored_brand = p["fingerprint"].get("manufacturer")
    model_brand = body.manufacturer if body.manufacturer is not None else (
        stored_brand if effective_os == p["target_os"] else None
    )
    _check_mobile_device_model(
        effective_os,
        body.device_model,
        model_brand,
    )
    _check_mobile_browser(body.target_os or p["target_os"], body.browser)
    # 系统版本钉住按「改后的生效值」校验：只改别的字段时，沿用已存储的机型与版本，
    # 免得一次无关的编辑把真机版本悄悄退回机型默认值。
    stored_mobile_extra = (p["fingerprint"].get("fingerprint") or {}).get("mobileExtra") or {}
    stored_os_version = stored_mobile_extra.get("osVersion")
    os_unchanged = effective_os == p["target_os"]
    effective_device_model = (
        body.device_model if body.device_model is not None
        else (p["fingerprint"].get("device_model") if os_unchanged else None)
    )
    effective_os_version = (
        body.os_version if body.os_version is not None
        else (stored_os_version if os_unchanged and body.device_model is None else None)
    )
    _check_mobile_os_version(effective_os, effective_os_version,
                             effective_device_model, model_brand)

    stored_desktop_mode = bool(stored_mobile_extra.get("desktopMode"))
    effective_desktop_mode = (
        body.desktop_mode if body.desktop_mode is not None
        else (stored_desktop_mode if os_unchanged else None)
    )
    # 浏览器口径同样按「改后的生效值」：只翻 desktop_mode 时 body.browser 是
    # None，若照传 None 就跳过了「桌面模式只能配 Safari」这条，把已存的
    # chrome_ios 档案改成桌面模式会被放行。
    _stored_browser = stored_mobile_extra.get("browser")
    effective_browser = (
        body.browser if body.browser is not None
        else (_stored_browser if os_unchanged else None)
    )
    _check_mobile_desktop_mode(effective_os, effective_desktop_mode,
                               effective_device_model, effective_browser, model_brand)

    updates: dict[str, Any] = {}
    if body.name is not None:
        updates["name"] = body.name
    if body.group_name is not None:
        updates["group_name"] = body.group_name
    if body.notes is not None:
        updates["notes"] = body.notes
    if body.kernel is not None:
        updates["kernel"] = body.kernel
    if body.target_os is not None:
        updates["target_os"] = body.target_os
    if body.proxy is not None:
        updates["proxy_json"] = body.proxy.model_dump_json()
    if body.clear_proxy:
        updates["proxy_json"] = None
    if body.launch is not None:
        updates["launch_json"] = body.launch.model_dump_json()

    regen = body.regen_fingerprint
    if body.target_os and body.target_os != p["target_os"]:
        regen = True  # 换 OS 必须重生成指纹，否则穿帮
    if body.fingerprint_mode and body.fingerprint_mode != p["fingerprint"].get("mode"):
        regen = True
    if (body.manufacturer is not None and effective_os in ("android", "ios")
            and body.manufacturer != stored_brand):
        regen = True  # 移动端换品牌必须重生成指纹
    stored_device_model = p["fingerprint"].get("device_model")
    if (body.device_model is not None and effective_os in ("android", "ios")
            and body.device_model != stored_device_model):
        regen = True  # 移动端换具体机型必须重生成指纹
    stored_browser = ((p["fingerprint"].get("fingerprint") or {}).get("mobileExtra") or {}).get("browser")
    from .mobile_fingerprints import _version_key
    if (body.browser is not None and effective_os in ("android", "ios")
            and body.browser != stored_browser):
        regen = True  # 移动端换浏览器口径必须重生成指纹（UA/检测面随之变化）
    if (body.os_version is not None and effective_os in ("android", "ios")
            and _version_key(body.os_version) != _version_key(stored_os_version or "")):
        regen = True  # 移动端换系统版本必须重生成指纹（UA 与版本门控基线随之变化）
    if (body.desktop_mode is not None and effective_os in ("android", "ios")
            and bool(body.desktop_mode) != stored_desktop_mode):
        regen = True  # 切换桌面模式必须重生成指纹（UA/platform/视口高整组变化）
    if regen:
        import json as _json

        mode = body.fingerprint_mode or p["fingerprint"].get("mode", "generate")
        os_ = effective_os
        brand_changed = body.manufacturer is not None
        target_os_changed = body.target_os is not None and body.target_os != p["target_os"]
        if body.manufacturer is not None:
            brand = body.manufacturer
        elif os_ in ("android", "ios"):
            # 沿用环境当前的机型品牌（换 OS 后品牌不适用时引擎会回退随机）
            brand = stored_brand or None
        else:
            brand = None
        # 未显式改口径时沿用已存储的浏览器口径，避免重生成静默回退到 Safari；
        # 换 OS 后旧口径可能不适用（如 iOS 的 chrome_ios 用于 Android），此时丢弃
        browser = body.browser
        if browser is None:
            if os_ == "ios" and stored_browser in ("safari", "chrome_ios"):
                browser = stored_browser
            elif os_ == "android" and stored_browser == "chrome":
                browser = stored_browser
        if body.device_model is not None:
            selected_device_model = body.device_model
        elif not brand_changed and not target_os_changed and os_ in ("android", "ios"):
            # 仅重生成/改浏览器口径时保留已固定的具体机型。
            selected_device_model = stored_device_model
        else:
            selected_device_model = None
        # 系统版本同理：显式改了就用新的；否则在同机型、同 OS 时沿用已钉住的版本，
        # 避免一次无关的重生成把真机版本退回机型默认值。
        if body.os_version is not None:
            selected_os_version = body.os_version
        elif (not target_os_changed and os_ in ("android", "ios")
              and selected_device_model == stored_device_model):
            selected_os_version = stored_os_version
        else:
            selected_os_version = None
        # 桌面模式同理：显式给了就用；否则在同机型同 OS 时沿用已存选择
        if body.desktop_mode is not None:
            selected_desktop_mode = body.desktop_mode
        elif (not target_os_changed and os_ in ("android", "ios")
              and selected_device_model == stored_device_model):
            selected_desktop_mode = stored_desktop_mode
        else:
            selected_desktop_mode = None
        updates["fingerprint_json"] = _json.dumps(
            create_fingerprint(
                os_, mode, brand, browser=browser, device_model=selected_device_model,
                os_version=selected_os_version, desktop_mode=selected_desktop_mode,
            ), ensure_ascii=False
        )

    updated = db.update_profile(profile_id, updates)
    if not updated:
        raise ApiError(404, "环境不存在")
    audit("profile.update", updated["name"], f"字段: {', '.join(updates) or '无'}", member=member)
    return ok(_serialize_profile(updated, full=True))


@app.delete("/api/v1/profiles/{profile_id}")
async def delete_profile(request: Request, profile_id: str) -> dict:
    member = member_of(request)
    if manager.is_running(profile_id):
        raise ApiError(409, "环境正在运行，请先停止再删除")
    p = db.get_profile(profile_id)
    if not p:
        raise ApiError(404, "环境不存在")
    require_profile_access(request, p)
    await pw_server.stop_server(profile_id)
    db.delete_profile(profile_id)
    import shutil

    user_data_dir = PROFILE_ROOT / profile_id
    if user_data_dir.exists():
        shutil.rmtree(user_data_dir, ignore_errors=True)
    audit("profile.delete", p["name"], member=member)
    return ok()


@app.post("/api/v1/profiles/batch-delete")
async def delete_profiles_batch(request: Request, body: IdsRequest) -> dict:
    member = member_of(request)
    import shutil

    results = []
    for pid in body.profile_ids:
        p = db.get_profile(pid)
        if not p:
            results.append({"profile_id": pid, "ok": False, "error": "不存在"})
            continue
        try:
            require_profile_access(request, p)
        except ApiError as e:
            results.append({"profile_id": pid, "ok": False, "error": e.msg})
            continue
        if manager.is_running(pid):
            results.append({"profile_id": pid, "ok": False, "error": "运行中，先停止"})
            continue
        await pw_server.stop_server(pid)
        db.delete_profile(pid)
        shutil.rmtree(PROFILE_ROOT / pid, ignore_errors=True)
        results.append({"profile_id": pid, "ok": True, "name": p["name"]})
    deleted = sum(1 for r in results if r["ok"])
    audit("profile.batch_delete", f"{deleted}/{len(results)}", "批量删除环境", member=member)
    return ok({"deleted": deleted, "results": results})


# ---------------------------------------------------------------- 指纹矩阵风控（管理员）

@app.get("/api/v1/matrix/report")
async def matrix_report(request: Request) -> dict:
    require_admin(request)
    return ok(matrix.build_report())


@app.post("/api/v1/matrix/regenerate")
async def matrix_regenerate(request: Request, body: IdsRequest) -> dict:
    member = require_admin(request)
    results = matrix.regenerate_risky(body.profile_ids)
    ok_count = sum(1 for r in results if r["ok"])
    # 降档（放开钉住的机型/版本）与失败都要落审计：前者换了档案的设备身份、
    # 后者说明它在库里原样没动。此前只记「N 个环境」，事后无从知道哪台被换过。
    relaxed = [r for r in results if r["ok"] and r.get("identity")]
    failed = [r for r in results if not r["ok"]]
    detail = "重生成风险指纹"
    if relaxed:
        names = "、".join(str(r["name"] or r["profile_id"]) for r in relaxed[:5])
        more = f" 等 {len(relaxed)} 台" if len(relaxed) > 5 else ""
        detail += f"；降档（放开机型/版本）：{names}{more}"
    if failed:
        names = "、".join(
            f"{r['name'] or r['profile_id']}（{r.get('error') or '未知原因'}）"
            for r in failed[:5])
        detail += f"；失败 {len(failed)} 台：{names}"
    audit("matrix.regenerate", f"{ok_count} 个环境", detail,
          "warn" if (relaxed or failed) else "ok", member=member)
    return ok(results)


# ---------------------------------------------------------------- 导入 / 导出 / 备份

@app.get("/api/v1/profiles/{profile_id}/export")
async def export_profile(request: Request, profile_id: str, include_data: bool = False) -> dict:
    member = member_of(request)
    p = db.get_profile(profile_id)
    if not p:
        raise ApiError(404, "环境不存在")
    require_profile_access(request, p)
    data = transfer.export_profile(p, include_data=include_data)
    audit("profile.export", p["name"], f"包含数据目录={include_data}", member=member)
    return ok(data)


@app.post("/api/v1/profiles/import")
async def import_profile(request: Request, body: ProfileExportData) -> dict:
    member = member_of(request)
    try:
        imported = transfer.import_profile(body.model_dump(), owner=member["id"])
    except ValueError as e:
        raise ApiError(400, str(e))
    except Exception as e:
        raise ApiError(400, f"导入失败: {e}")
    audit("profile.import", imported["name"], "导入环境", member=member)
    return ok(_serialize_profile(imported, full=True))


@app.get("/api/v1/system/backup")
async def system_backup(request: Request) -> dict:
    member = require_admin(request)
    backup = transfer.backup_all()
    audit("system.backup", "整机备份", f"{backup['count']} 个环境", member=member)
    return ok(backup)


@app.post("/api/v1/system/restore")
async def system_restore(request: Request) -> dict:
    member = require_admin(request)
    body = await request.json()
    try:
        count = transfer.restore_all(body, wipe=True)
    except ValueError as e:
        raise ApiError(400, str(e))
    audit("system.restore", "整机恢复", f"恢复 {count} 个环境（已清空原数据）", member=member)
    return ok({"restored": count})


# ---------------------------------------------------------------- 同步

@app.post("/api/sync/upload")
async def sync_upload(request: Request) -> dict:
    body = await request.json()
    stats = sync.server_handle_upload(body)
    db.audit_log("sync.upload", body.get("node", "?"),
                 f"created={stats['created']} updated={stats['updated']} "
                 f"skipped={stats['skipped']} deleted={stats['deleted']}")
    return ok(stats)


@app.get("/api/sync/download")
async def sync_download(request: Request) -> dict:
    data = sync.server_handle_download()
    db.audit_log("sync.download", "节点拉取", f"{data['count']} 个环境")
    return ok(data)


@app.post("/api/v1/sync/push")
async def sync_push(request: Request) -> dict:
    member = require_admin(request)
    try:
        stats = await sync.push_to_remote()
    except ValueError as e:
        raise ApiError(400, str(e))
    except Exception as e:
        raise ApiError(502, f"推送失败: {e}")
    audit("sync.push", "同步推送", str(stats), member=member)
    return ok(stats)


@app.post("/api/v1/sync/pull")
async def sync_pull(request: Request) -> dict:
    member = require_admin(request)
    try:
        stats = await sync.pull_from_remote()
    except ValueError as e:
        raise ApiError(400, str(e))
    except Exception as e:
        raise ApiError(502, f"拉取失败: {e}")
    audit("sync.pull", "同步拉取", str(stats), member=member)
    return ok(stats)


# ---------------------------------------------------------------- 浏览器启动/停止

async def _start_one(request: Request, pid: str, headless: Optional[bool] = None,
                     start_url: Optional[str] = None) -> dict:
    p = db.get_profile(pid)
    if not p:
        return {"profile_id": pid, "ok": False, "error": "环境不存在"}
    try:
        require_profile_access(request, p)
    except ApiError as e:
        # 带上原始状态码：单环境启动接口据此返回 403，而非误报 500
        return {"profile_id": pid, "ok": False, "error": e.msg, "code": e.code}
    try:
        info = await manager.start(p, headless=headless, start_url=start_url)
        return {"profile_id": pid, "ok": True, "name": p["name"], **info}
    except Exception as e:
        return {"profile_id": pid, "ok": False, "name": p["name"], "error": str(e)[:200]}


@app.post("/api/v1/browser/start")
async def browser_start(request: Request, body: BrowserStartRequest) -> dict:
    member = member_of(request)
    result = await _start_one(request, body.profile_id, body.headless, body.start_url)
    if not result["ok"]:
        if result["error"] == "环境不存在":
            raise ApiError(404, result["error"])
        if result.get("code") == 403:
            raise ApiError(403, result["error"])
        # 「已在运行」「正在启动中」都是并发/重复点击的必然结果，不是故障：
        # 落到 500 会让前端把用户自己的第二次点击报成启动失败。
        if "已在运行" in result["error"] or "正在启动中" in result["error"]:
            raise ApiError(409, result["error"])
        raise ApiError(500, result["error"])
    audit("browser.start", result.get("name", body.profile_id), member=member)
    return ok(result)


@app.post("/api/v1/browser/start-batch")
async def browser_start_batch(request: Request, body: BatchStartRequest) -> dict:
    member = member_of(request)
    # 并行启动（launcher 内部信号量限流，避免批量串行久等）
    sem = asyncio.Semaphore(4)

    async def _one(pid: str) -> dict:
        async with sem:
            return await _start_one(request, pid, body.headless, body.start_url)

    results = await asyncio.gather(*[_one(pid) for pid in body.profile_ids])
    results = list(results)
    started = sum(1 for r in results if r["ok"])
    audit("browser.start_batch", f"{started}/{len(results)}", "批量启动环境", member=member)
    return ok({"started": started, "results": results})


@app.post("/api/v1/browser/stop")
async def browser_stop(request: Request, body: BrowserStartRequest) -> dict:
    member = member_of(request)
    if not manager.is_running(body.profile_id):
        raise ApiError(404, "该环境未在运行")
    p = db.get_profile(body.profile_id)
    if p:
        require_profile_access(request, p)
    await manager.stop(body.profile_id)
    audit("browser.stop", p["name"] if p else body.profile_id, member=member)
    return ok()


@app.post("/api/v1/browser/stop-batch")
async def browser_stop_batch(request: Request, body: IdsRequest) -> dict:
    member = member_of(request)
    results = []
    for pid in body.profile_ids:
        p = db.get_profile(pid)
        if not manager.is_running(pid):
            results.append({"profile_id": pid, "ok": False, "error": "未在运行"})
            continue
        # 环境行可能已被同步删除但实例仍在运行：与单环境 /browser/stop 一致，
        # 仅在能取到环境记录时校验归属，避免 None 触发 500
        if p:
            try:
                require_profile_access(request, p)
            except ApiError as e:
                results.append({"profile_id": pid, "ok": False, "error": e.msg})
                continue
        await manager.stop(pid)
        results.append({"profile_id": pid, "ok": True})
    stopped = sum(1 for r in results if r["ok"])
    audit("browser.stop_batch", f"{stopped}/{len(results)}", "批量停止环境", member=member)
    return ok({"stopped": stopped, "results": results})


@app.get("/api/v1/browser/active")
async def browser_active(request: Request) -> dict:
    member = member_of(request)
    active = manager.active()
    if is_admin(member):
        return ok(active)
    mine = {p["id"] for p in db.list_profiles(owner=member["id"])}
    return ok([a for a in active if a["profile_id"] in mine])


# ---------------------------------------------------------------- Playwright 对接

@app.get("/api/v1/browser/{profile_id}/endpoint")
async def browser_endpoint(request: Request, profile_id: str) -> dict:
    """统一自动化端点：fp-chromium/chromium → CDP ws；camoufox → Playwright Server ws。

    webkit 两者都没有：Playwright 的 launchServer 只接受启动期选项，UA 是
    context 选项、init script 更是根本没有入口，因此即便起一个 Server，
    外部每 `newContext()` 拿到的都是**裸的桌面 WebKit**（MacIntel UA、无触控、
    无 834×1210 视口），比不接还糟——那是可被判假的泄漏面。所以这里明确拒绝，
    把调用方引到两条真能保持一致的路：本服务的通用页面接口，或 fp-chromium 内核。
    """
    p = db.get_profile(profile_id)
    if not p:
        raise ApiError(404, "环境不存在")
    require_profile_access(request, p)
    if p["kernel"] in ("fp-chromium", "chromium"):
        inst = manager.get_instance(profile_id)
        if not inst:
            raise ApiError(404, "环境未运行；启动后可获得 CDP 端点")
        return ok({
            "profile_id": profile_id,
            "protocol": "cdp",
            "ws_endpoint": inst.info.get("ws_endpoint"),
            "debug_port": inst.info.get("debug_port"),
            "connect_hint": "playwright.chromium.connect_over_cdp(ws_endpoint)",
        })
    if p["kernel"] == "webkit":
        raise ApiError(409, "webkit 内核无外部自动化端点（既无 CDP，也不提供 Playwright "
                            "Server：Server 只收启动期选项，无法带出 UA/视口/触控等 context 级"
                            "仿真，连上去是裸 WebKit）。请改用本服务的页面接口"
                            "（/browser/{id}/navigate|evaluate|click|…），"
                            "或需要 CDP 直连时改用 fp-chromium 内核")
    info = pw_server.get_info(profile_id)
    if not info:
        raise ApiError(404, "Playwright Server 未运行；POST /browser/{id}/playwright-server 启动")
    return ok(info)


@app.post("/api/v1/browser/{profile_id}/playwright-server")
async def start_playwright_server(request: Request, profile_id: str,
                                  body: PlaywrightServerRequest | None = None) -> dict:
    member = member_of(request)
    p = db.get_profile(profile_id)
    if not p:
        raise ApiError(404, "环境不存在")
    require_profile_access(request, p)
    if p["kernel"] == "webkit":
        raise ApiError(409, "webkit 内核不提供 Playwright Server（Server 只收启动期选项，"
                            "带不出 UA/视口/触控等 context 级仿真，连上是裸 WebKit）。"
                            "请改用本服务的页面接口")
    if p["kernel"] != "camoufox":
        raise ApiError(409, "该内核无需 Playwright Server：启动环境后用 /browser/{id}/endpoint "
                            "获取 CDP 端点，以 connect_over_cdp 直连")
    if not camoufox_kernel.is_available()[0]:
        raise ApiError(400, "Camoufox 浏览器未安装")
    try:
        info = await pw_server.start_server(p, port=body.port if body else None)
    except Exception as e:
        log.exception("Playwright Server 启动失败")
        raise ApiError(500, f"启动失败: {e}")
    audit("pw_server.start", p["name"], info["ws_endpoint"], member=member)
    return ok(info)


@app.delete("/api/v1/browser/{profile_id}/playwright-server")
async def stop_playwright_server(request: Request, profile_id: str) -> dict:
    member = member_of(request)
    p = db.get_profile(profile_id)
    if not p:
        raise ApiError(404, "环境不存在")
    require_profile_access(request, p)
    if not await pw_server.stop_server(profile_id):
        raise ApiError(404, "该环境没有运行中的 Playwright Server")
    audit("pw_server.stop", p["name"], member=member)
    return ok()


@app.get("/api/v1/playwright-servers")
async def list_playwright_servers(request: Request) -> dict:
    require_admin(request)
    return ok(pw_server.list_servers())


# ---------------------------------------------------------------- 页面控制（所有内核通用）

@asynccontextmanager
async def _require_context(request: Request, profile_id: str):
    """获取可操作的页面：camoufox 直接用 inst.page；fp-chromium/chromium 通过 CDP 临时连接。

    用法：
        async with _require_context(request, pid) as page:
            await page.goto(...)
    对非 camoufox 内核，退出时自动断开临时 CDP 连接。
    """
    if not manager.is_running(profile_id):
        raise ApiError(404, "该环境未在运行")
    p = db.get_profile(profile_id)
    if p:
        require_profile_access(request, p)
    inst = manager.get_instance(profile_id)
    if not inst:
        raise ApiError(409, "浏览器实例不可用")

    # camoufox：直接持有 page 引用
    if inst.page is not None:
        yield inst.page
        return

    # fp-chromium / chromium：通过 CDP ws_endpoint 临时连接
    ws = inst.info.get("ws_endpoint")
    if not ws:
        raise ApiError(409, "该内核缺少 CDP 端点，无法进行页面控制")

    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    try:
        conn_browser = await pw.chromium.connect_over_cdp(ws)
        context = conn_browser.contexts[0] if conn_browser.contexts else await conn_browser.new_context()
        pages = context.pages
        if not pages:
            page = await context.new_page()
        else:
            page = pages[0]
        yield page
    finally:
        try:
            await pw.stop()
        except Exception:
            pass


def _require_page(request: Request, profile_id: str):
    """向后兼容：仅持有常驻 page 引用的内核（camoufox / webkit）可用。"""
    if not manager.is_running(profile_id):
        raise ApiError(404, "该环境未在运行")
    p = db.get_profile(profile_id)
    if p:
        require_profile_access(request, p)
    inst = manager.get_instance(profile_id)
    if not inst or inst.page is None:
        raise ApiError(409, "该内核不支持直接页面控制（仅 camoufox / webkit）；请使用新增的通用页面交互接口")
    return inst


@app.post("/api/v1/browser/{profile_id}/navigate")
async def browser_navigate(request: Request, profile_id: str, body: NavigateRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        # 账号注册的设备检查链接是一次性 token；RPA/API 直接导航到已保存的
        # ``samedevice`` 或 ``devicephoneverification`` 地址时，同样会把用户
        # 带回过期检查页。与启动路径共用同一归一化函数，避免只修复启动而
        # 通过管理端“导航”再次复现。
        target_url = normalize_start_url(body.url)
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=60_000)
        except Exception as e:
            raise ApiError(500, f"导航失败: {e}")
        return ok({"url": page.url})


@app.post("/api/v1/browser/{profile_id}/screenshot")
async def browser_screenshot(request: Request, profile_id: str,
                             body: ScreenshotRequest | None = None) -> dict:
    import base64

    async with _require_context(request, profile_id) as page:
        shot = await page.screenshot(full_page=bool(body.full_page if body else False))
    return ok({"format": "png", "base64": base64.b64encode(shot).decode()})


@app.post("/api/v1/browser/{profile_id}/evaluate")
async def browser_evaluate(request: Request, profile_id: str, body: EvaluateRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        try:
            value = await page.evaluate(body.expression)
        except Exception as e:
            raise ApiError(500, f"执行失败: {e}")
    return ok({"result": value})


@app.post("/api/v1/browser/{profile_id}/click")
async def browser_click(request: Request, profile_id: str, body: ClickRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        locator = page.locator(body.selector).first
        if is_mobile_profile(db.get_profile(profile_id)):
            # 移动端：触摸点击（真机语义）。鼠标序列（pointerdown:mouse /
            # mousedown）在手机上不存在，是行为型风控的直接证据。
            await tap_locator(page, locator, timeout=body.timeout)
        else:
            await locator.click(timeout=body.timeout)
    return ok({"detail": f"已点击 {body.selector}"})


@app.post("/api/v1/browser/{profile_id}/type")
async def browser_type(request: Request, profile_id: str, body: TypeRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        loc = page.locator(body.selector).first
        await loc.fill("", timeout=body.timeout)
        await loc.fill(body.text, timeout=body.timeout)
        if body.press_enter:
            await loc.press("Enter")
    return ok({"detail": f"已输入 {len(body.text)} 字符"})


@app.post("/api/v1/browser/{profile_id}/press")
async def browser_press(request: Request, profile_id: str, body: PressRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        await page.keyboard.press(body.key)
    return ok({"detail": f"已按键 {body.key}"})


@app.post("/api/v1/browser/{profile_id}/wait")
async def browser_wait(request: Request, profile_id: str, body: WaitRequest) -> dict:
    # 与其它页面控制接口保持一致：即使只是等待也要校验环境归属，
    # 否则 operator 可对任意 profile_id 发起调用（越权探测 + 无谓占用）
    p = db.get_profile(profile_id)
    if not p:
        raise ApiError(404, "环境不存在")
    require_profile_access(request, p)
    await asyncio.sleep(body.ms / 1000)
    return ok({"detail": f"等待 {body.ms}ms"})


@app.post("/api/v1/browser/{profile_id}/wait_for")
async def browser_wait_for(request: Request, profile_id: str, body: WaitForRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        await page.locator(body.selector).first.wait_for(timeout=body.timeout)
    return ok({"detail": f"元素已出现 {body.selector}"})


@app.post("/api/v1/browser/{profile_id}/scroll")
async def browser_scroll(request: Request, profile_id: str, body: ScrollRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        if is_mobile_profile(db.get_profile(profile_id)):
            # 移动端：触摸拖拽滚动（真机语义）；wheel 事件在手机上不存在
            await touch_scroll(page, body.amount)
        else:
            await page.mouse.wheel(0, body.amount)
    return ok({"detail": f"滚动 {body.amount}px"})


@app.post("/api/v1/browser/{profile_id}/hover")
async def browser_hover(request: Request, profile_id: str, body: HoverRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        await page.locator(body.selector).first.hover(timeout=body.timeout)
    return ok({"detail": f"已悬停 {body.selector}"})


@app.post("/api/v1/browser/{profile_id}/select")
async def browser_select(request: Request, profile_id: str, body: SelectRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        loc = page.locator(body.selector).first
        try:
            await loc.select_option(body.value, timeout=body.timeout)
        except Exception:
            await loc.select_option(label=body.value, timeout=body.timeout)
    return ok({"detail": f"已选择 {body.value}"})


@app.post("/api/v1/browser/{profile_id}/extract")
async def browser_extract(request: Request, profile_id: str, body: ExtractRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        if body.attr:
            values = await page.eval_on_selector_all(
                body.selector, f"els => els.map(e => e.getAttribute({body.attr!r}))"
            )
        else:
            values = await page.eval_on_selector_all(
                body.selector, "els => els.map(e => (e.textContent || '').trim())",
            )
    return ok({"values": values[:50], "count": len(values)})


@app.post("/api/v1/browser/{profile_id}/page_info")
async def browser_page_info(request: Request, profile_id: str) -> dict:
    async with _require_context(request, profile_id) as page:
        title = await page.title()
        url = page.url
        cookies = await page.context.cookies()
    # Cookie values are bearer credentials.  Returning them from a local
    # management endpoint made page_info an accidental credential exfiltration
    # surface (especially when a profile has visited more than one domain).
    # Keep the metadata useful for diagnostics while preserving the existing
    # response keys and never exposing the value itself.
    cookie_meta = []
    for cookie in cookies[:100]:
        value = str(cookie.get("value") or "")
        cookie_meta.append({
            "name": cookie.get("name", ""),
            "value": "<redacted>",
            "value_length": len(value),
            "domain": cookie.get("domain", ""),
            "path": cookie.get("path", "/"),
            "expires": cookie.get("expires"),
            "secure": bool(cookie.get("secure")),
            "httpOnly": bool(cookie.get("httpOnly")),
            "sameSite": cookie.get("sameSite"),
        })
    return ok({"title": title, "url": url, "cookie_count": len(cookies),
               "cookies": cookie_meta})


@app.post("/api/v1/browser/{profile_id}/get_html")
async def browser_get_html(request: Request, profile_id: str, body: GetHtmlRequest) -> dict:
    async with _require_context(request, profile_id) as page:
        html = await page.content()
    truncated = len(html) > body.max_length
    return ok({"html": html[:body.max_length], "total_length": len(html), "truncated": truncated})


# ---------------------------------------------------------------- RPA 任务（owner 隔离）

def _require_task_access(request: Request, task: dict) -> dict:
    member = member_of(request)
    if not is_admin(member) and task.get("owner", "admin") != member["id"]:
        raise ApiError(403, "无权访问该任务（仅创建者或管理员）")
    return task


@app.get("/api/v1/tasks")
async def list_tasks(request: Request) -> dict:
    member = member_of(request)
    tasks = db.list_tasks(owner=None if is_admin(member) else member["id"])
    return ok([{**t, "steps_count": len(t["steps"])} for t in tasks])


@app.post("/api/v1/tasks")
async def create_task(request: Request, body: TaskCreate) -> dict:
    member = member_of(request)
    steps = [s.model_dump(exclude_none=True) for s in body.steps]
    errors = validate_steps(steps)
    if errors:
        raise ApiError(400, "；".join(errors))
    t = db.create_task(name=body.name, notes=body.notes, steps=steps,
                       webhook_url=body.webhook_url, owner=member["id"])
    audit("task.create", body.name, f"{len(steps)} 个步骤", member=member)
    return ok(t)


@app.get("/api/v1/tasks/{task_id}")
async def get_task(request: Request, task_id: str) -> dict:
    t = db.get_task(task_id)
    if not t:
        raise ApiError(404, "任务不存在")
    _require_task_access(request, t)
    return ok(t)


@app.put("/api/v1/tasks/{task_id}")
async def update_task(request: Request, task_id: str, body: TaskUpdate) -> dict:
    member = member_of(request)
    t = db.get_task(task_id)
    if not t:
        raise ApiError(404, "任务不存在")
    _require_task_access(request, t)
    updates: dict[str, Any] = {}
    if body.name is not None:
        updates["name"] = body.name
    if body.notes is not None:
        updates["notes"] = body.notes
    if body.webhook_url is not None:
        updates["webhook_url"] = body.webhook_url
    if body.steps is not None:
        steps = [s.model_dump(exclude_none=True) for s in body.steps]
        errors = validate_steps(steps)
        if errors:
            raise ApiError(400, "；".join(errors))
        updates["steps"] = steps
    t = db.update_task(task_id, updates)
    if not t:
        raise ApiError(404, "任务不存在")
    audit("task.update", t["name"], f"字段: {', '.join(updates) or '无'}", member=member)
    return ok(t)


@app.delete("/api/v1/tasks/{task_id}")
async def delete_task(request: Request, task_id: str) -> dict:
    member = member_of(request)
    t = db.get_task(task_id)
    if not t:
        raise ApiError(404, "任务不存在")
    _require_task_access(request, t)
    if not db.delete_task(task_id):
        raise ApiError(404, "任务不存在")
    audit("task.delete", t["name"], member=member)
    return ok()


@app.post("/api/v1/tasks/{task_id}/run")
async def run_task(request: Request, task_id: str, body: TaskRunRequest) -> dict:
    member = member_of(request)
    t = db.get_task(task_id)
    if not t:
        raise ApiError(404, "任务不存在")
    _require_task_access(request, t)
    profiles = []
    for pid in body.profile_ids:
        p = db.get_profile(pid)
        if not p:
            raise ApiError(404, f"环境不存在: {pid}")
        require_profile_access(request, p)
        profiles.append(p)
    run_ids = await task_engine.run(t, profiles, headless=body.headless,
                                    auto_close=body.auto_close,
                                    humanize=body.humanize)
    audit("task.run", t["name"],
          f"{len(profiles)} 个环境, runs={run_ids}" + ("（人机化节奏）" if body.humanize else ""),
          member=member)
    return ok({"run_ids": run_ids, "count": len(run_ids)})


@app.get("/api/v1/task-runs")
async def list_task_runs(request: Request, task_id: Optional[str] = None,
                         profile_id: Optional[str] = None,
                         limit: int = 50) -> dict:
    member = member_of(request)
    # 归属过滤必须在 SQL 层完成（见 db.list_runs）：先 LIMIT 再由 Python 过滤会让
    # operator 自己的运行记录被他人记录挤出返回窗口，且分页条数不稳定
    runs = db.list_runs(task_id=task_id, profile_id=profile_id,
                        limit=max(1, min(limit, 200)),
                        owner=None if is_admin(member) else member["id"])
    return ok(runs)


@app.get("/api/v1/task-runs/{run_id}")
async def get_task_run(request: Request, run_id: str) -> dict:
    member = member_of(request)
    r = db.get_run(run_id)
    if not r:
        raise ApiError(404, "运行记录不存在")
    if not is_admin(member):
        t = db.get_task(r["task_id"])
        p = db.get_profile(r["profile_id"])
        owned = (t or {}).get("owner") == member["id"] or (p or {}).get("owner") == member["id"]
        if not owned:
            raise ApiError(403, "无权访问该运行记录")
    return ok(r)


@app.post("/api/v1/task-runs/{run_id}/cancel")
async def cancel_task_run(request: Request, run_id: str) -> dict:
    member = member_of(request)
    r = db.get_run(run_id)
    if not r:
        raise ApiError(404, "运行记录不存在")
    if not is_admin(member):
        # 与 get_task_run 一致：operator 只能取消自己任务/环境的运行
        t = db.get_task(r["task_id"])
        p = db.get_profile(r["profile_id"])
        owned = (t or {}).get("owner") == member["id"] or (p or {}).get("owner") == member["id"]
        if not owned:
            raise ApiError(403, "无权操作该运行记录")
    if not task_engine.cancel(run_id):
        raise ApiError(409, "该运行已结束，无法取消")
    return ok()


# ---------------------------------------------------------------- 任务模板

TASK_TEMPLATES = {
    "warmup": {
        "name": "环境预热（养环境）",
        "notes": "访问高流量中性站点积累浏览历史与信誉，建议新建环境后以有头模式运行数次",
        "steps": [
            {"action": "navigate", "url": "https://www.baidu.com", "timeout": 60000},
            {"action": "wait", "ms": 4000},
            {"action": "scroll", "amount": 600},
            {"action": "wait", "ms": 3000},
            {"action": "navigate", "url": "https://www.bing.com", "timeout": 60000},
            {"action": "wait", "ms": 4000},
            {"action": "scroll", "amount": -300},
            {"action": "navigate", "url": "https://example.com", "timeout": 60000},
            {"action": "wait", "ms": 2000},
        ],
    },
}


@app.get("/api/v1/task-templates")
async def list_task_templates() -> dict:
    return ok({k: {"name": v["name"], "notes": v["notes"],
                   "steps_count": len(v["steps"])} for k, v in TASK_TEMPLATES.items()})


@app.post("/api/v1/task-templates/{template_id}/create")
async def create_task_from_template(request: Request, template_id: str) -> dict:
    member = member_of(request)
    tpl = TASK_TEMPLATES.get(template_id)
    if not tpl:
        raise ApiError(404, "模板不存在")
    t = db.create_task(name=tpl["name"], notes=tpl["notes"], steps=tpl["steps"],
                       owner=member["id"])
    audit("task.create", tpl["name"], f"模板 {template_id}，{len(tpl['steps'])} 个步骤", member=member)
    return ok(t)


# ---------------------------------------------------------------- 定时调度（管理员）

def _validate_daily_time(value: Optional[str]) -> None:
    """HH:MM 范围校验：models 的正则允许 25:70 这类越界值，须在入库前拦下，
    否则调度器计算到期时刻时会抛 ValueError（已由 _tick 兜底，但数据本身应拒绝）。"""
    if not value:
        return
    parts = value.split(":")
    try:
        hh, mm = int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        raise ApiError(400, f"无效时间格式: {value}（需 HH:MM）")
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ApiError(400, f"无效时间: {value}（小时 00-23、分钟 00-59）")


def _validate_timezone(value: Optional[str]) -> None:
    if not value:
        return
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ApiError(400, f"无效时区: {value}（需 IANA 名，如 Asia/Shanghai）")


def _validate_profile_ids(profile_ids: list[str]) -> None:
    for pid in profile_ids:
        if not db.get_profile(pid):
            raise ApiError(404, f"环境不存在: {pid}")


def _validate_schedule_shape(kind: str, daily_time: Optional[str],
                             interval_minutes: Optional[int]) -> None:
    if kind == "daily" and not daily_time:
        raise ApiError(400, "每日调度必须提供 daily_time（HH:MM）")
    if kind == "interval" and not interval_minutes:
        raise ApiError(400, "间隔调度必须提供 interval_minutes")


@app.get("/api/v1/schedules")
async def list_schedules(request: Request) -> dict:
    require_admin(request)
    from .scheduler import Scheduler as S

    return ok([{**s, "next_run_at": S.next_run_at(s), "describe": S.describe(s)}
               for s in db.list_schedules()])


@app.post("/api/v1/schedules")
async def create_schedule(request: Request, body: ScheduleCreate) -> dict:
    member = require_admin(request)
    if not db.get_task(body.task_id):
        raise ApiError(404, "任务不存在")
    _validate_schedule_shape(body.kind, body.daily_time, body.interval_minutes)
    _validate_daily_time(body.daily_time)
    _validate_timezone(body.timezone)
    _validate_profile_ids(body.profile_ids)
    s = db.create_schedule(
        name=body.name, task_id=body.task_id, kind=body.kind,
        interval_minutes=body.interval_minutes, daily_time=body.daily_time,
        profile_ids=body.profile_ids, headless=body.headless, auto_close=body.auto_close,
        timezone=body.timezone, weekdays=body.weekdays,
    )
    audit("schedule.create", body.name, f"kind={body.kind}", member=member)
    return ok(s)


@app.put("/api/v1/schedules/{schedule_id}")
async def update_schedule(request: Request, schedule_id: str, body: ScheduleUpdate) -> dict:
    member = require_admin(request)
    existing = db.get_schedule(schedule_id)
    if not existing:
        raise ApiError(404, "调度不存在")
    updates = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    if not updates:
        return ok(existing)
    # 按合并后的结果校验：避免把计划改成"永不触发"的静默脏数据
    # （如 kind 改 interval 却不给 interval_minutes、指向已删除的环境）
    merged = {**existing, **updates}
    _validate_schedule_shape(merged["kind"], merged.get("daily_time"),
                             merged.get("interval_minutes"))
    if "daily_time" in updates:
        _validate_daily_time(merged.get("daily_time"))
    if "timezone" in updates:
        _validate_timezone(merged.get("timezone"))
    if "profile_ids" in updates:
        _validate_profile_ids(merged["profile_ids"])
    s = db.update_schedule(schedule_id, updates)
    if not s:
        raise ApiError(404, "调度不存在")
    audit("schedule.update", s["name"], f"字段: {', '.join(updates)}", member=member)
    return ok(s)


@app.delete("/api/v1/schedules/{schedule_id}")
async def delete_schedule(request: Request, schedule_id: str) -> dict:
    member = require_admin(request)
    if not db.delete_schedule(schedule_id):
        raise ApiError(404, "调度不存在")
    audit("schedule.delete", schedule_id, member=member)
    return ok()


@app.post("/api/v1/schedules/{schedule_id}/run-now")
async def run_schedule_now(request: Request, schedule_id: str) -> dict:
    member = require_admin(request)
    if not db.get_schedule(schedule_id):
        raise ApiError(404, "调度不存在")
    count = await scheduler.run_now(schedule_id, reason="manual")
    if count == 0:
        raise ApiError(409, "没有可运行的环境（任务或环境可能已被删除）")
    audit("schedule.run_now", schedule_id, f"{count} 个运行", member=member)
    return ok({"submitted": count})


# ---------------------------------------------------------------- 审计日志 / 代理

@app.get("/api/v1/audit-logs")
async def audit_logs(request: Request, action: Optional[str] = None, limit: int = 100,
                     offset: int = 0) -> dict:
    require_admin(request)
    # 负数 limit 会让 SQLite 的 LIMIT 失效并返回全量日志，负 offset 亦无意义，统一收敛
    return ok(db.list_audit_logs(action=action, limit=min(max(limit, 1), 500),
                                 offset=max(offset, 0)))


@app.post("/api/v1/proxy/test")
async def proxy_test(request: Request, body: ProxyTestRequest) -> dict:
    """Test a proxy only for an authenticated administrator.

    The probe makes outbound requests through a caller-supplied proxy.  Leaving
    this route unauthorised would let an operator (or any caller when API-key
    mode is enabled but role checks are skipped) turn the workbench into an
    unbounded network relay/SSRF primitive.  Proxy credentials are still
    handled by ``ProxyConfig`` and are never included in the response.
    """
    require_admin(request)
    return ok(await test_proxy(body.proxy, body.timeout))


@app.post("/api/v1/proxy/refresh")
async def proxy_refresh(request: Request) -> dict:
    """调用已配置的代理供应商刷新接口。

    刷新 URL 只在服务端以 Fernet 密文保存。供应商 HTTP 结果和出口探测
    分开返回，查询参数、响应正文和异常原文不回传。
    """
    member = require_admin(request)
    url = security.get_proxy_refresh_url()
    if not url:
        raise ApiError(409, "尚未配置代理刷新地址，请在系统设置中保存")

    # 设置保存时已经做过校验；请求前再次检查，防止旧配置或手工修改 settings
    # 绕过 SSRF 约束。
    normalized = _normalize_proxy_refresh_url(url)
    host = (urlsplit(normalized).hostname or "").lower().rstrip(".")
    async with _proxy_refresh_lock:
        import httpx

        status_code = None
        response_bytes = None
        response_warning = None
        diagnostics = RequestDiagnostics()
        try:
            async with httpx.AsyncClient(
                trust_env=False,
                timeout=15,
                follow_redirects=False,
            ) as client:
                async with client.stream(
                    "GET", normalized, extensions={"trace": diagnostics.trace},
                ) as response:
                    status_code = response.status_code
                    # 供应商的响应正文可能回显凭据，只记录长度。
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                    response_bytes = size
        except Exception as exc:
            error_detail = diagnostics.error_detail(exc)
            if status_code is None:
                audit("proxy.refresh", host, f"请求失败：{error_detail}", "error", member)
                return ok({
                    "ok": False,
                    "status_code": None,
                    "host": host,
                    "probe_ok": None,
                    "https_ok": None,
                    "error": f"刷新请求失败：{error_detail}",
                })
            response_warning = f"供应商响应读取异常：{error_detail}"

        succeeded = 200 <= status_code < 300 and response_warning is None
        result: dict[str, Any] = {
            "ok": succeeded,
            "status_code": status_code,
            "host": host,
            "response_bytes": response_bytes,
            "response_summary": f"供应商刷新接口返回 HTTP {status_code}",
            "probe_ok": None,
            "https_ok": None,
        }
        if response_warning:
            result["response_warning"] = response_warning
        if not succeeded:
            result["error"] = response_warning or f"刷新接口返回 HTTP {status_code}"

        if succeeded:
            try:
                global_proxy = security.get_global_proxy()
                if global_proxy:
                    probe = await test_proxy(ProxyConfig.model_validate(global_proxy), timeout=8)
                    for key in (
                        "exit_ip", "country", "city", "timezone", "ip_type",
                        "geo_sources", "geo_errors", "https_ok", "transport_warning",
                        "transport_detail", "transport_errors",
                    ):
                        result[key] = probe.get(key)
                    result["probe_ok"] = probe["ok"]
                    if not probe["ok"]:
                        result["probe_error"] = probe["error"]
                    if probe.get("ip_type") == "机房/数据中心（风控高风险）":
                        result["proxy_warning"] = "本次探测将出口归类为机房/数据中心"
                else:
                    result["transport_detail"] = "未配置全局代理，本次未探测出口"
            except Exception as exc:
                result["probe_ok"] = False
                result["transport_warning"] = "https_not_tested"
                result["transport_detail"] = "本次未完成 HTTPS 探测"
                result["probe_error"] = f"出口探测异常（{type(exc).__name__}）"

        if result.get("exit_ip"):
            exit_status = f"出口 {result['exit_ip']}"
        elif result["probe_ok"] is None:
            exit_status = "出口未探测"
        else:
            exit_status = "未取得出口数据"
        detail = f"HTTP {status_code}，{exit_status}"
        audit("proxy.refresh", host, detail, "ok" if succeeded else "error", member)
        return ok(result)


# ---------------------------------------------------------------- 静态资源（最后挂载，避免吞掉 API 路由）

(DATA_DIR / "runs").mkdir(parents=True, exist_ok=True)
app.mount("/runs", StaticFiles(directory=DATA_DIR / "runs"), name="runs")
app.mount("/intro", StaticFiles(directory=BASE_DIR / "site", html=True), name="intro")
app.mount("/", StaticFiles(directory=BASE_DIR / "app" / "static", html=True), name="static")
