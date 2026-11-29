#!/usr/bin/env python3
"""移动端真实机型指纹库测试（数据层，不启动浏览器）

逐项校验：
  1. 机型库加载与品牌清单（/api/v1/mobile-devices 的数据源）
  2. UA 格式（Android Chrome / iOS Safari，含平板差异）
  3. 屏幕一致性（物理 / DPR / CSS / 首屏视口高）与 colorDepth=24
  4. GPU 字符串格式（Android=ANGLE 格式；iOS=Apple GPU）
  5. Android：UA-CH 与 UA 相互印证、deviceMemory 上报桶、Battery API
  6. iOS：无 UA-CH / 无 Battery、Safari 属性差异清单（运行期抹除）
  7. 机型档案印证（硬件并发 / 屏幕 / 触控 == 机型库记录）
  8. preset 确定性（系统/浏览器版本取主流组合）与 generate 随机性
  9. 体检 check_health 无告警；summarize / matrix 兼容

用法：
    .venv/bin/python scripts/mobile_test.py
"""
import base64
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.fingerprint_engine import check_health, create_fingerprint, summarize
from app.mobile_cdp_injector import (
    _BLANK_AVIF_8X8_B64,
    _android_webgpu,
    _locale_languages,
    _normalize_locale,
    _parse_ios_version,
    _ua_ios_version,
    accept_language_header,
    build_mobile_patch,
    build_worker_patch,
    derive_spec,
)
from app.mobile_fingerprints import (
    _android_display_gamut,
    _ios_av1_capable,
    _ios_handlers,
    _kernel_browser,
    create_mobile_fingerprint,
    library_info,
    list_brands,
)
from app.kernels.fp_chromium_kernel import chrome_version

_PASS = 0
_FAIL = 0
_FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  ✅ {name}")
    else:
        _FAIL += 1
        _FAILURES.append(name)
        print(f"  ❌ {name}" + (f" —— {detail}" if detail else ""))


def section(title: str) -> None:
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)


def _set_ios_version(fp: dict, ver: str) -> None:
    """把 profile 的 osVersion 与 UA 一起改成 ver（F-140 后 UA 是权威来源）。

    F-235：桌面模式的 UA 是 Macintosh 串，既没有 `CPU OS` 段也没有 `Mobile/`，
    系统版本只体现在 `Version/<主次>`；那种形态走另一条替换。
    """
    fp.setdefault("mobileExtra", {})["osVersion"] = ver
    nav = fp.get("navigator") or {}
    ua = str(nav.get("userAgent") or "")
    if fp["mobileExtra"].get("desktopMode"):
        m = re.search(r"Version/\d+\.\d+", ua)
        if not m:
            return
        nav["userAgent"] = (ua[:m.start()]
                            + f"Version/{'.'.join(ver.split('.')[:2])}"
                            + ua[m.end():])
        fp["navigator"] = nav
        return
    m = re.search(r"CPU (?:iPhone )?OS [\d_]+ like Mac OS X|CPU OS [\d_]+ ", ua)
    if not m:
        return
    token = ver.replace(".", "_")
    if "CPU iPhone OS" in m.group(0):
        repl = f"CPU iPhone OS {token} like Mac OS X"
    else:
        repl = f"CPU OS {token} "
    nav["userAgent"] = ua[:m.start()] + repl + ua[m.end():]
    fp["navigator"] = nav


# ------------------------------------------------------------------ 机型库
def load_device_index() -> dict:
    lib = json.loads((Path(__file__).parent.parent / "app" / "data" / "mobile_devices.json")
                     .read_text(encoding="utf-8"))
    return {d["market_name"]: d for d in lib["devices"]}


_RE_ANDROID_UA = re.compile(
    r"^Mozilla/5\.0 \(Linux; Android 10; K\) "
    r"AppleWebKit/537\.36 \(KHTML, like Gecko\) Chrome/(?P<major>\d+)\.0\.0\.0 "
    r"(?P<mobile>Mobile )?Safari/537\.36$"
)
_RE_IOS_UA = re.compile(
    r"^Mozilla/5\.0 \((?P<dev>iPhone|iPad); CPU (?P<prefix>iPhone )?OS (?P<os>[\d_]+) like Mac OS X\) "
    r"AppleWebKit/605\.1\.15 \(KHTML, like Gecko\) Version/(?P<ver>\d+\.\d+) Mobile/15E148 Safari/604\.1$"
)
# F-235：iPadOS 桌面模式（「请求桌面网站」）的 UA 是 Macintosh 串，**无** Mobile/
# 段、无 CPU OS 段——系统版本只能从 `Version/<主次>` 反推（生成侧由 osVersion
# 前两段派生）。真机 iPad Pro 11 / iPadOS 27.2 Safari 实测即此形态。
_RE_IOS_DESKTOP_UA = re.compile(
    r"^Mozilla/5\.0 \(Macintosh; Intel Mac OS X 10_15_7\) "
    r"AppleWebKit/605\.1\.15 \(KHTML, like Gecko\) Version/(?P<ver>\d+\.\d+) Safari/605\.1\.15$"
)
_RE_IOS_CHROME_UA = re.compile(
    r"^Mozilla/5\.0 \((?P<dev>iPhone|iPad); CPU (?P<prefix>iPhone )?OS (?P<os>[\d_]+) like Mac OS X\) "
    r"AppleWebKit/605\.1\.15 \(KHTML, like Gecko\) CriOS/(?P<major>\d+)\.0\.0\.0 "
    r"Mobile/15E148 Safari/604\.1$"
)


def verify_fp_consistency(fp: dict, target_os: str, devices: dict) -> None:
    """对一套生成结果做全量一致性断言（每条都会计入测试结果）。"""
    data = fp["fingerprint"]
    nav = data["navigator"]
    screen = data["screen"]
    extra = data["mobileExtra"]
    ua = nav["userAgent"]
    tag = f"{fp['manufacturer']} {fp['device_model']}"

    # --- UA 格式 ---
    if target_os == "android":
        m = _RE_ANDROID_UA.match(ua)
        check(f"[{tag}] Android UA 格式", m is not None, ua[:100])
        if m:
            # UA 缩减：机型与系统版本不在 UA 串里，真值只走高熵提示
            check(f"[{tag}] UA-CH 机型 == 档案机型",
                  (extra.get("uaCh") or {}).get("model") == extra["model"],
                  str((extra.get("uaCh") or {}).get("model")))
            check(f"[{tag}] UA-CH 系统版本 == 档案",
                  (extra.get("uaCh") or {}).get("platformVersion")
                  == f"{extra['osVersion']}.0.0")
            check(f"[{tag}] UA Appendix 与设备类型匹配",
                  (m.group("mobile") is not None) == (extra["deviceType"] == "phone"))
    else:
        is_crios = extra.get("browser") == "chrome_ios"
        is_desktop = bool(extra.get("desktopMode"))
        check(f"[{tag}] 桌面模式只与 Safari 口径共存",
              (not is_desktop) or (not is_crios))
        # F-235：桌面模式身份是「Macintosh UA + MacIntel + 触控 >1」三项一体，
        # UA 形态先在这里核，三者的运行期读数由门禁
        # （mobile_launch_verify.py）在真实浏览器里核。
        if is_desktop:
            md = _RE_IOS_DESKTOP_UA.match(ua)
            check(f"[{tag}] 桌面模式 UA 为 Macintosh 串（无 Mobile/ 段）",
                  md is not None, ua[:110])
            if md:
                check(f"[{tag}] 桌面模式 Version 取系统版本前两段",
                      md.group("ver") == ".".join(extra["osVersion"].split(".")[:2]))
            check(f"[{tag}] 桌面模式 platform == MacIntel", nav["platform"] == "MacIntel",
                  nav["platform"])
            check(f"[{tag}] 桌面模式仍是平板机型",
                  extra["deviceType"] == "tablet"
                  and int(nav["maxTouchPoints"]) > 1)
            m = None
        else:
            m = (_RE_IOS_CHROME_UA if is_crios else _RE_IOS_UA).match(ua)
        check(f"[{tag}] iOS {'Chrome（CriOS）' if is_crios else 'Safari'} UA 格式",
              is_desktop or m is not None, ua[:110])
        if m:
            check(f"[{tag}] UA 设备类型匹配",
                  (m.group("dev") == "iPad") == (extra["deviceType"] == "tablet"))
            check(f"[{tag}] UA 系统版本 == 档案",
                  m.group("os") == extra["osVersion"].replace(".", "_"))
            if is_crios:
                check(f"[{tag}] CriOS 主版本 == 档案浏览器版本",
                      m.group("major") == extra["browserVersion"].split(".")[0])
            else:
                check(f"[{tag}] Version 取主次版本",
                      m.group("ver") == ".".join(extra["osVersion"].split(".")[:2]))
            check(f"[{tag}] iPhone 前缀正确（平板无 iPhone 前缀）",
                  (m.group("prefix") is not None) == (extra["deviceType"] == "phone"))

    # --- 屏幕一致性 ---
    dpr = screen["devicePixelRatio"]
    check(f"[{tag}] CSS 宽 == 物理宽/DPR", abs(screen["cssWidth"] - round(screen["width"] / dpr)) <= 1)
    check(f"[{tag}] CSS 高 == 物理高/DPR", abs(screen["cssHeight"] - round(screen["height"] / dpr)) <= 1)
    check(f"[{tag}] 首屏视口 < 屏幕高（浏览器 UI 占位）",
          0.5 * screen["cssHeight"] <= screen["cssViewportHeight"] < screen["cssHeight"])
    check(f"[{tag}] colorDepth/pixelDepth == 24",
          screen["colorDepth"] == 24 and screen["pixelDepth"] == 24)

    # --- 机型档案印证 ---
    rec = devices.get(data["deviceModel"])
    check(f"[{tag}] 机型在库中", rec is not None)
    if rec:
        # iOS 的 hardwareConcurrency 不是 SoC 标称核数：WebKit 硬钳成 4/8
        # （NavigatorBase.cpp `numberOfProcessorCores() < 8 ? 4 : 8`），见
        # mobile_fingerprints._webkit_hardware_concurrency。Android 无此钳位，
        # Blink 直接返回真实逻辑核数，仍按档案对拍。
        _hw_expected = (8 if rec["cpu_cores"] >= 8 else 4) if target_os == "ios" else rec["cpu_cores"]
        check(f"[{tag}] 硬件并发 == 档案口径", nav["hardwareConcurrency"] == _hw_expected,
              f"{nav['hardwareConcurrency']} vs {_hw_expected}（档案 cpu_cores={rec['cpu_cores']}）")
        check(f"[{tag}] 物理屏幕/DPR == 档案",
              (screen["width"], screen["height"], dpr) ==
              (rec["screen"]["w"], rec["screen"]["h"], rec["screen"]["dpr"]))
        # F-235：档案里的 viewport_h 是**移动身份**的读数（iPad 为屏幕高减
        # 100 的固定工具栏）。桌面模式是 Safari 桌面标签栏的形态，首屏视口高
        # 按屏幕高的比例另算，两者不是同一个值；其余三项仍必须逐字相等。
        check(f"[{tag}] CSS/视口 == 档案",
              (screen["cssWidth"], screen["cssHeight"]) ==
              (rec["screen"]["css_w"], rec["screen"]["css_h"])
              and (extra.get("desktopMode")
                   or screen["cssViewportHeight"] == rec["screen"]["viewport_h"]))
        check(f"[{tag}] GPU == 档案", data["videoCard"]["renderer"] == rec["gpu"]["renderer"])
        check(f"[{tag}] 触控点 == 档案", nav["maxTouchPoints"] == rec["max_touch_points"])
        check(f"[{tag}] 系统版本 ∈ 档案版本池",
              extra["osVersion"] in (rec.get("os_versions") or rec.get("ios_versions") or {}))

    # --- 平台语义 ---
    if target_os == "android":
        # navigator.platform 在 UA 缩减后被 Blink 硬编码为 "Linux armv81"
        # （navigator_base.cc GetReducedNavigatorPlatform()），不按 ABI 取值。
        check(f"[{tag}] platform == Linux armv81", nav["platform"] == "Linux armv81")
        check(f"[{tag}] vendor == Google Inc.", nav["vendor"] == "Google Inc.")
        check(f"[{tag}] GPU 为 ANGLE 格式", data["videoCard"]["renderer"].startswith("ANGLE ("))
        check(f"[{tag}] deviceMemory 为上报表", nav["deviceMemory"] in (1, 2, 4, 8),
              str(nav["deviceMemory"]))
        ua_ch = extra.get("uaCh")
        check(f"[{tag}] UA-CH 存在", isinstance(ua_ch, dict))
        if ua_ch:
            check(f"[{tag}] UA-CH model == UA 机型", ua_ch["model"] == extra["model"])
            check(f"[{tag}] UA-CH platformVersion == 系统版本",
                  ua_ch["platformVersion"] == f"{extra['osVersion']}.0.0")
            check(f"[{tag}] UA-CH mobile 与设备类型匹配",
                  ua_ch["mobile"] == (extra["deviceType"] == "phone"))
            check(f"[{tag}] UA-CH 主版本 == UA 主版本",
                  all(b["version"] == ua_ch["fullVersion"].split(".")[0]
                      for b in ua_ch["brands"] if b["brand"] in ("Chromium", "Google Chrome")))
        battery = data.get("battery")
        check(f"[{tag}] Battery API 数据存在且合法",
              isinstance(battery, dict) and 0 <= battery["level"] <= 1)
        check(f"[{tag}] hasUaCh/hasBattery 标记", extra["hasUaCh"] and extra["hasBattery"])
        check(f"[{tag}] 抹除 Android 不存在的 WebHID 与协议处理器（hid / rph）",
              extra["removeNavigatorProps"] == [
                  "hid", "windowControlsOverlay",
                  "registerProtocolHandler", "unregisterProtocolHandler",
                  "setAppBadge"])
        check(f"[{tag}] plugins 置空标记（Android 无内置 PDF 插件）",
              extra["emptyPlugins"] is True)
        check(f"[{tag}] NetworkInformation.type 标记（仅 Android 实现）",
              extra.get("connectionType") == "wifi")
        check(f"[{tag}] downlinkMax == 1300（LTE 档，非 Infinity）",
              extra.get("downlinkMax") == 1300.0)
        check(f"[{tag}] 显示色域档位合法",
              extra.get("displayGamut") in ("p3", "srgb"),
              str(extra.get("displayGamut")))
        check(f"[{tag}] 显示色域与机型档案/兜底一致",
              extra.get("displayGamut") == _android_display_gamut(rec or {
                  "model": extra.get("model"),
                  "market_name": extra.get("marketName"),
              }),
              f"{extra.get('displayGamut')} vs {_android_display_gamut(rec or {})}")
        check(f"[{tag}] WebGL 规格剔除桌面专属扩展",
              "WEBGL_compressed_texture_s3tc" in (extra.get("webglProfile") or {}).get("dropExtensions", [])
              and "EXT_texture_compression_bptc" in extra["webglProfile"]["dropExtensions"])
        check(f"[{tag}] WebGL 规格保留计时扩展（Android 驱动导出）",
              "EXT_disjoint_timer_query" not in extra["webglProfile"]["dropExtensions"])
        check(f"[{tag}] WebGL 上限为移动档",
              extra["webglProfile"]["limits"]["MAX_TEXTURE_SIZE"] == 16384
              and extra["webglProfile"]["limits"]["MAX_SAMPLES"] == 4)
        # F-165：Adreno 走 ANGLE GLES 后端，经 min(1024, native) 与
        # ANGLE_LIMIT_CAP 后落在宿主之下，可如实声明（Mali/Xclipse 不动）。
        check(f"[{tag}] WebGL 上限按 GPU 家族覆盖（Adreno 256 vectors / 14 blocks）",
              (extra["webglProfile"]["limits"]["MAX_VERTEX_UNIFORM_VECTORS"] == 256
               and extra["webglProfile"]["limits"]["MAX_VERTEX_UNIFORM_BLOCKS"] == 14
               and extra["webglProfile"]["limits"]["MAX_COMBINED_UNIFORM_BLOCKS"] == 28)
              if "Adreno" in data["videoCard"]["renderer"]
              else "MAX_VERTEX_UNIFORM_COMPONENTS" not in extra["webglProfile"]["limits"])
        check(f"[{tag}] 编解码表只校准 HEVC（ogg/webm 内核原生已可播）",
              set(extra.get("codecCapability") or {})
              == {'video/mp4; codecs="hvc1"', 'video/mp4; codecs="hvc1.1.6.l93.b0"'})
    else:
        # F-235：桌面模式下 platform 是 MacIntel（真机 iPad 请求桌面网站时
        # 即此）；移动身份下必须是 iPhone/iPad。UA 形态已在上面按 desktopMode
        # 分口径核过，这里只核 platform 与身份是否配套。
        check(f"[{tag}] platform 与身份配套（桌面模式 MacIntel / 移动 iPhone·iPad）",
              nav["platform"] == ("MacIntel" if extra.get("desktopMode")
                                  else ("iPad" if extra["deviceType"] == "tablet"
                                        else "iPhone")),
              nav["platform"])
        check(f"[{tag}] vendor == Apple Computer, Inc.", nav["vendor"] == "Apple Computer, Inc.")
        check(f"[{tag}] GPU == Apple GPU", data["videoCard"]["renderer"] == "Apple GPU")
        check(f"[{tag}] GPU 厂商 == Apple Inc.", data["videoCard"]["vendor"] == "Apple Inc.")
        check(f"[{tag}] 无 UA-CH", extra.get("uaCh") is None)
        check(f"[{tag}] 无 Battery 数据", data.get("battery") is None)
        check(f"[{tag}] deviceMemory 不暴露", nav.get("deviceMemory") is None)
        check(f"[{tag}] Safari 属性差异清单完整",
              {"connection", "userAgentData",
               "getBattery", "deviceMemory", "serial", "usb", "hid", "bluetooth",
               "keyboard", "requestMIDIAccess", "presentation",
               "getInstalledRelatedApps", "vibrate"} <= set(extra["removeNavigatorProps"]))
        check(f"[{tag}] pdfViewerEnabled 不误删（Safari 16.4+ 真实能力位）",
              "pdfViewerEnabled" not in extra["removeNavigatorProps"])
        # iOS 的 emptyPlugins 仍是 True，但它只表示「不做置空门面」这一分支——
        # 运行期对 iOS 走「保留 WHATWG 强制的 5 个 PDF 插件」路径（Android 才真置空）。
        check(f"[{tag}] 不做置空门面标记（iOS 保留规范插件表）",
              extra["emptyPlugins"] is True)
        check(f"[{tag}] 无 downlinkMax（Safari 无 NetworkInformation）",
              extra.get("downlinkMax") is None)
        check(f"[{tag}] WebGL 规格额外剔除计时扩展（Apple 物理封禁）",
              "EXT_disjoint_timer_query" in (extra.get("webglProfile") or {}).get("dropExtensions", [])
              and "EXT_disjoint_timer_query_webgl2" in extra["webglProfile"]["dropExtensions"])
        codecs = extra.get("codecCapability") or {}
        # Ogg/WebM 由 iOS 运行期算法按版本门控，不再在稀疏档案覆盖层里写死
        # 空串：WebM 自 iOS 17.4 起落地，Ogg 自 iOS 18.4 起落地。若把旧的
        # 空串覆盖层留在这里，会压过新版本的运行期门控，造成假阴性。
        ios_spec = derive_spec(fp["fingerprint"], "ios")
        # F-235：桌面模式的 UA 没有 `CPU OS` 段，`_ua_ios_version` 返回 None，
        # 版本只能取档案（运行期 derive_spec 同样读档案来放行这条 UA）。
        ios_ver = _ua_ios_version(ua) or _parse_ios_version(extra.get("osVersion")) or ()
        webm_expected = ios_ver >= (17, 4)
        ogg_expected = ios_ver >= (18, 4)
        dynamic_families = {
            "audio/ogg", "application/ogg", "video/ogg",
            "audio/webm", "video/webm",
        }
        check(f"[{tag}] 编解码表：ogg/webm 由 iOS 版本门控（不写死覆盖层）",
              not any(str(k).split(";", 1)[0].strip() in dynamic_families
                      for k in codecs))
        check(f"[{tag}] WebM 能力按 iOS 17.4 门控",
              ios_spec.get("webm") is webm_expected
              and (ios_spec.get("mseTypes") or {}).get("ios") is True)
        check(f"[{tag}] Ogg 能力按 iOS 18.4 门控",
              ios_spec.get("ogg") is ogg_expected
              and (ios_spec.get("mseTypes") or {}).get("ogg") is ogg_expected)
        check(f"[{tag}] 编解码表：HEVC 仅 hvc1 可播，hev1 为空串",
              codecs.get('video/mp4; codecs="hvc1"') == "probably"
              and codecs.get('video/mp4; codecs="hev1"') == "")
        # F-123：档案自带表的 av01 与机型能力位同口径（A17 Pro 起可解）
        check(f"[{tag}] 编解码表：av01 按机型能力位",
              codecs.get('video/mp4; codecs="av01.0.05m.08"') == (
                  "probably" if _ios_av1_capable(
                      str(extra.get("model") or ""),
                      str(extra.get("marketName") or "")) else ""))
        check(f"[{tag}] MSE av1 开关与机型能力位一致",
              (ios_spec.get("mseTypes") or {}).get("av1") is _ios_av1_capable(
                  str(extra.get("model") or ""),
                  str(extra.get("marketName") or "")))

    # --- 通用 ---
    check(f"[{tag}] navigator.mobile 未伪造", "mobile" not in nav)
    check(f"[{tag}] 字体非空", bool(data["fonts"]))
    check(f"[{tag}] 种子齐全", set(fp["seeds"]) == {"canvas", "audio", "font_spacing"})
    check(f"[{tag}] 体检无告警", fp["health"]["score"] == 100 and not fp["health"]["warnings"],
          str(fp["health"]))


def test_library() -> dict:
    section("1. 机型库加载")
    info = library_info()
    print(f"  版本: {info['version']}  更新: {info['updated']}  机型数: {info['count']}")
    check("机型数量充足（≥30）", info["count"] >= 30)
    brands = list_brands()
    print(f"  品牌: {brands}")
    check("Android 品牌齐全（含 Samsung/Google/Xiaomi/OnePlus/Honor/Huawei）",
          {"Samsung", "Google", "Xiaomi", "OnePlus", "Honor", "Huawei"} <= set(brands["android"]))
    check("iOS 品牌仅 Apple", brands["ios"] == ["Apple"])
    devices = load_device_index()
    check("F-100：Pixel 8 / 8 Pro Tensor G3 九核",
          devices.get("Pixel 8", {}).get("cpu_cores") == 9
          and devices.get("Pixel 8 Pro", {}).get("cpu_cores") == 9)
    return devices


def test_android(devices: dict) -> None:
    section("2. Android 指纹（preset / generate / 品牌筛选）")
    for mode in ("preset", "generate"):
        fp = create_mobile_fingerprint("android", mode, "Samsung")
        print(f"\n[{mode}] {fp['manufacturer']} {fp['device_model']} | "
              f"Android {fp['fingerprint']['mobileExtra']['osVersion']} | "
              f"Chrome {fp['fingerprint']['mobileExtra']['browserVersion']}")
        verify_fp_consistency(fp, "android", devices)

    print("\n[generate] 品牌 = Xiaomi")
    fp = create_mobile_fingerprint("android", "generate", "Xiaomi")
    check("品牌筛选生效", fp["manufacturer"] == "Xiaomi", fp["manufacturer"])

    print("[generate] 品牌 = 不存在的 Foo（应回退随机）")
    fp = create_mobile_fingerprint("android", "generate", "Foo")
    check("未知品牌回退到全库", fp["manufacturer"] in list_brands()["android"], fp["manufacturer"])

    print("[preset] 具体机型 = Pixel 8 Pro")
    fp = create_mobile_fingerprint("android", "preset", "Google", device_model="Pixel 8 Pro")
    check("具体机型筛选生效", fp["manufacturer"] == "Google" and fp["device_model"] == "Pixel 8 Pro",
          f"{fp['manufacturer']} {fp['device_model']}")
    ipad_prefixed = create_mobile_fingerprint(
        "ios", "preset", "Apple",
        device_model='Apple iPad Pro 11" (M4)')
    check("摘要中的品牌前缀机型名可直接用于 VERIFY_DEVICE",
          ipad_prefixed["manufacturer"] == "Apple"
          and ipad_prefixed["device_model"] == 'iPad Pro 11" (M4)',
          f"{ipad_prefixed['manufacturer']} {ipad_prefixed['device_model']}")
    for brand, model in (
        ("Xiaomi", "Xiaomi 14T"),
        ("Xiaomi", "Xiaomi 15 Ultra"),
        ("Huawei", "Huawei Pura 70 Pro"),
        ("Huawei", "Huawei Mate 70 Pro+"),
    ):
        picked = create_mobile_fingerprint("android", "preset", brand, device_model=model)
        check(f"新增 Android 机型可精确选择：{model}",
              picked["manufacturer"] == brand and picked["device_model"] == model,
              f"{picked['manufacturer']} {picked['device_model']}")
    try:
        create_mobile_fingerprint("android", "preset", "Samsung", device_model="Pixel 8 Pro")
    except ValueError:
        check("品牌与具体机型不匹配时拒绝", True)
    else:
        check("品牌与具体机型不匹配时拒绝", False, "未抛错")


def test_ios(devices: dict) -> None:
    section("3. iOS 指纹（preset / generate × Safari / Chrome）")
    # F-235：iPad 的默认形态是桌面身份（Macintosh UA + MacIntel），所以平板
    # 只要随机抽到 iPad 就自动走这条；手机恒为移动身份。两条路径的断言都在
    # verify_fp_consistency 里按 desktopMode 分口径，这里只需覆盖两端。
    for mode in ("preset", "generate"):
        for dm in (None, False, True):
            try:
                fp = create_mobile_fingerprint("ios", mode, "Apple",
                                               device_model='iPad Pro 11" (M4)',
                                               desktop_mode=dm)
            except ValueError as e:
                check(f'[{mode}] iPad Pro 11" (M4) / desktop_mode={dm} 可生成', False, str(e))
                continue
            ne = fp["fingerprint"]["mobileExtra"]
            check(f'[{mode}] iPad Pro 11" (M4) / desktop_mode={dm} → 实际 desktopMode='
                  f"{ne.get('desktopMode')}",
                  ne.get("desktopMode") is (dm if dm is not None else True))
            verify_fp_consistency(fp, "ios", devices)
        # F-235：缺省的桌面模式跟着浏览器口径走——iPadOS 上的 Chrome（CriOS）
        # 没有桌面形态，所以 iPad + Chrome 的缺省必须是移动身份。这条断言就是
        # 防止「平板缺省 = 桌面」被写死进生成器而漏掉 Chrome 这条分支。
        fp_ipad = create_mobile_fingerprint("ios", mode, "Apple", browser="chrome_ios",
                                            device_model='iPad Pro 11" (M4)')
        check(f"[{mode}] iPad + chrome_ios 缺省不是桌面模式",
              bool(fp_ipad["fingerprint"]["mobileExtra"].get("desktopMode")) is False
              and fp_ipad["fingerprint"]["navigator"]["platform"] == "iPad")
        fp = create_mobile_fingerprint("ios", mode, "Apple")
        print(f"\n[{mode}] {fp['manufacturer']} {fp['device_model']} | "
              f"iOS {fp['fingerprint']['mobileExtra']['osVersion']} | "
              f"桌面模式 {bool(fp['fingerprint']['mobileExtra'].get('desktopMode'))}")
        verify_fp_consistency(fp, "ios", devices)
    for mode in ("preset", "generate"):
        fp = create_mobile_fingerprint("ios", mode, "Apple", browser="chrome_ios")
        extra = fp["fingerprint"]["mobileExtra"]
        print(f"\n[{mode}/chrome_ios] {fp['manufacturer']} {fp['device_model']} | "
              f"CriOS {extra['browserVersion']}")
        verify_fp_consistency(fp, "ios", devices)
        check("iOS Chrome：browser 口径落库", extra["browser"] == "chrome_ios")
        check("iOS Chrome：CriOS 版本跟随内核/版本池",
              bool(extra["browserVersion"]) and "CriOS/" in fp["fingerprint"]["navigator"]["userAgent"])
        spec = derive_spec(fp["fingerprint"], "ios")
        check("iOS Chrome：注入层识别 iosChrome", bool(spec.get("iosChrome")))
        check("iOS Chrome：仍无 UA-CH / Battery",
              spec["uaCh"] is None and spec["battery"] is None)

    # ---- F-235：桌面模式的形态边界 ----
    # 手机不能借 desktop_mode 变成桌面身份（iPadOS 的桌面模式是 iPad 专属
    # 行为，iPhone Safari 没有「请求桌面网站」到 Macintosh UA 的通路）。
    try:
        create_mobile_fingerprint("ios", "generate", "Apple", desktop_mode=True,
                                  device_model="iPhone 17 Pro Max")
        check("F-235：iPhone 拒绝桌面模式", False, "未抛错")
    except ValueError:
        check("F-235：iPhone 拒绝桌面模式", True)
    # iPadOS 上的 Chrome（CriOS）是 WKWebView 壳，不发桌面身份。
    try:
        create_mobile_fingerprint("ios", "generate", "Apple", browser="chrome_ios",
                                  device_model='iPad Pro 11" (M4)', desktop_mode=True)
        check("F-235：iPad + chrome_ios 拒绝桌面模式", False, "未抛错")
    except ValueError:
        check("F-235：iPad + chrome_ios 拒绝桌面模式", True)
    # 体检必须能只凭档案本身认出「桌面模式版 Safari 版本不符」——检查项的
    # 判据不能来自档案自己的声明（见 check_health 的 docstring）。传整个
    # 创建结果（含 seeds），否则「噪声种子缺失」会干扰断言的可读性。
    _dm_fp = create_mobile_fingerprint("ios", "preset", "Apple",
                                       device_model='iPad Pro 11" (M4)', desktop_mode=True)
    _dm_bad = json.loads(json.dumps(_dm_fp))
    check("F-235：桌面模式档案本身体检无告警",
          _dm_bad["health"]["score"] == 100 and not _dm_bad["health"]["warnings"],
          str(_dm_bad["health"]))
    _dm_bad["fingerprint"]["navigator"]["userAgent"] = re.sub(
        r"Version/\d+\.\d+", "Version/9.9",
        _dm_bad["fingerprint"]["navigator"]["userAgent"])
    _dm_warn = check_health(_dm_bad, "ios",
                            desktop_mode=_dm_bad["fingerprint"]["mobileExtra"]
                            .get("desktopMode"))["warnings"]
    check("F-235：体检认出桌面模式 UA 的 Safari 版本不符",
          any("桌面模式" in w for w in _dm_warn), str(_dm_warn))

    # Android 口径互斥
    try:
        create_mobile_fingerprint("android", "generate", browser="chrome_ios")
        check("Android 拒绝 chrome_ios 口径", False, "未抛错")
    except ValueError:
        check("Android 拒绝 chrome_ios 口径", True)
    # 未知口径拒绝
    try:
        create_mobile_fingerprint("ios", "generate", browser="crios")
        check("iOS 拒绝未知浏览器口径", False, "未抛错")
    except ValueError:
        check("iOS 拒绝未知浏览器口径", True)


def test_preset_determinism() -> None:
    section("4. preset 确定性（版本取主流组合）")
    versions = set()
    os_versions = set()
    for _ in range(12):
        fp = create_mobile_fingerprint("android", "preset")
        extra = fp["fingerprint"]["mobileExtra"]
        versions.add(extra["browserVersion"])
        os_versions.add(extra["osVersion"])
    print(f"  Chrome 构建: {versions}")
    print(f"  Android 版本: {os_versions}")
    kernel_ver = (_kernel_browser() or {}).get("full")
    expected = {kernel_ver} if kernel_ver else {"156.0.8078.35"}
    check(f"preset 的 Chrome 构建固定（{'跟随内核真实版本 ' + kernel_ver if kernel_ver else '无内核回退库内主流 156.0.8078.35'}）",
          versions == expected, str(versions))

    # 每个机型的 preset 系统版本应为其档案中权重最高的版本
    lib = json.loads((Path(__file__).parent.parent / "app" / "data" / "mobile_devices.json")
                     .read_text(encoding="utf-8"))
    by_name = {d["market_name"]: d for d in lib["devices"]}
    ok = True
    for _ in range(20):
        fp = create_mobile_fingerprint("android", "preset")
        rec = by_name[fp["device_model"]]
        best = max(rec["os_versions"].items(), key=lambda kv: (kv[1], tuple(map(int, kv[0].split(".")))))[0]
        if fp["fingerprint"]["mobileExtra"]["osVersion"] != best:
            ok = False
    check("preset 系统版本 == 该机型权重最高版本", ok)


def test_generate_randomness(devices: dict) -> None:
    section("5. generate 随机性与批量一致性（40 套）")
    seen_ua: set[str] = set()
    seen_android_ua: set[str] = set()
    seen_ch: set[str] = set()
    seen_chrome: set[str] = set()
    bad = 0
    for i in range(20):
        for os_ in ("android", "ios"):
            fp = create_mobile_fingerprint(os_, "generate")
            ua = fp["fingerprint"]["navigator"]["userAgent"]
            seen_ua.add(ua)
            if os_ == "android":
                seen_android_ua.add(ua)
                # UA 缩减后 Android 串只剩 Chrome major 可变（机型/版本冻结）
                ch = fp["fingerprint"]["mobileExtra"].get("uaCh") or {}
                seen_ch.add((ch.get("model"), ch.get("platformVersion")))
            seen_chrome.add(fp["fingerprint"]["mobileExtra"]["browserVersion"])
            if fp["health"]["warnings"]:
                bad += 1
    check("40 套均无体检告警", bad == 0, f"{bad} 套告警")
    # 真机 Chrome Android 110+ 全量 UA 缩减：所有 Android 机型共用
    # `Android 10; K` 串；手机与平板只在标准的 `Mobile` 标记上有两种形态，
    # 机型/系统版本差异只落在 UA-CH 高熵提示。iOS 不在缩减范围，UA 仍多元。
    android_shapes_ok = len(seen_android_ua) <= 2 and all(
        _RE_ANDROID_UA.match(u) is not None for u in seen_android_ua)
    check("Android UA 已收敛为手机/平板两种缩减形态", android_shapes_ok,
          f"{len(seen_android_ua)} 种: {sorted(seen_android_ua)[:2]}")
    check("UA-CH 高熵面保持多元（≥12 种 机型/版本组合）",
          len(seen_ch) >= 12, f"{len(seen_ch)} 种")
    check("iOS UA 仍随系统版本多元（≥4 种）", len(seen_ua) >= 4, f"{len(seen_ua)} 种")
    print(f"  实测组合: {len(seen_ua)} 种 UA，Android UA-CH {len(seen_ch)} 种，"
          f"浏览器构建 {sorted(seen_chrome)}")


def test_engines_compat() -> None:
    section("6. 引擎兼容（summarize / matrix / 注入层规格 / 旧结构兼容）")
    from app.matrix import _features

    fp = create_fingerprint("android", "preset", "Google")
    s = summarize(fp)
    check("summarize 移动端 preset 标签", s["mode"] == "真实机型预设 (移动端)", s["mode"])
    check("summarize 含机型信息", bool(s["device_model"]) and s["manufacturer"] == "Google")
    check("summarize 含浏览器口径", s.get("browser_kind") == "chrome")
    fp["id"] = "test-1"
    fp["name"] = "test-1"
    feat = _features({"id": "test-1", "name": "test-1", "target_os": "android", "fingerprint": fp})
    check("matrix 特征提取 GPU 非未知", feat["gpu"] not in (None, "未知"), str(feat["gpu"]))

    # 新版结构 -> 注入层规格
    spec = derive_spec(fp["fingerprint"], "android")
    check("注入层读取 UA-CH", spec["uaCh"] is not None)
    check("注入层读取 Battery", spec["battery"] is not None)
    check("注入层读取视口高（< CSS 高）", spec["viewportHeight"] < spec["cssHeight"])
    check("注入层 deviceMemory 为上报表", spec["deviceMemory"] in (1, 2, 4, 8))
    check("Android 无 CSS 版本门控（F-89 仅 iOS）", spec.get("cssGate") == [])

    # ---- F-201：登录 locale 三件套（Intl / Navigator / Worker）同源 ----
    # geoip 会把海外出口映射成 en-US/ja-JP 等；旧实现只改 Intl 与 TTS，
    # navigator.languages 仍固定 zh-CN，Google 登录页可直接读出该矛盾。
    _locale_cases = (
        ("en-US", "en-US", ["en-US", "en"]),
        ("zh-CN", "zh-CN", ["zh-CN", "zh"]),
        ("ja-JP", "ja-JP", ["ja-JP", "ja"]),
        ("en_US", "en-US", ["en-US", "en"]),
    )
    _locale_ok = True
    for _raw, _want, _langs in _locale_cases:
        _ls = derive_spec(fp["fingerprint"], "android", _raw)
        _locale_ok &= (_ls.get("locale") == _want
                       and _ls.get("language") == _want
                       and _ls.get("languages") == _langs)
    check("F-201：locale 规范化并同步 language/languages", _locale_ok)
    _stored = derive_spec(fp["fingerprint"], "android")
    check("F-201：未指定 locale 时保持存档语言序列",
          _stored.get("language") == fp["fingerprint"]["navigator"]["language"]
          and _stored.get("languages") == fp["fingerprint"]["navigator"]["languages"])
    _en_spec = derive_spec(fp["fingerprint"], "android", "en-US")
    _page_patch = build_mobile_patch(_en_spec)
    _worker_patch = build_worker_patch(_en_spec)
    check("F-201：页面/Worker 补丁均携带同一语言序列",
          '"language": "en-US"' in _page_patch
          and '"languages": ["en-US", "en"]' in _page_patch
          and '"language": "en-US"' in _worker_patch
          and '"languages": ["en-US", "en"]' in _worker_patch)
    check("F-201：非法 locale 不覆盖存档值",
          _normalize_locale("not a locale") == ""
          and _normalize_locale("en-US,en;q=0.9") == ""
          and _locale_languages("not a locale") == [])

    # F-238：iPad Safari 真机语言面。页面/Worker 只暴露首选项，HTTP
    # 仍保留 WebKit 的语族 fallback（简体中文为 zh-Hans）。
    _ios_probe = create_mobile_fingerprint(
        "ios", "preset", "Apple", device_model='iPad Pro 11" (M4)')
    _ios_fp = _ios_probe["fingerprint"]
    _ios_spec = derive_spec(_ios_fp, "ios", "zh-CN")
    check("F-238：iOS navigator.languages 仅首选项",
          _ios_spec.get("language") == "zh-CN"
          and _ios_spec.get("languages") == ["zh-CN"])
    _ios_stored_spec = derive_spec(_ios_fp, "ios")
    check("F-238：iOS 未指定 locale 也收敛存档语言池",
          _ios_stored_spec.get("languages") == [
              _ios_fp["navigator"]["languages"][0]])
    check("F-238：iOS Accept-Language 使用 zh-Hans fallback",
          accept_language_header("zh-CN", ios=True) == "zh-CN,zh-Hans;q=0.9")
    check("F-238：iOS 页面/Worker 语言序列一致",
          '"languages": ["zh-CN"]' in build_mobile_patch(_ios_spec)
          and '"languages": ["zh-CN"]' in build_worker_patch(_ios_spec))
    check("F-238：iPad Pro 11 配额按真机校准",
          _ios_spec.get("storageQuotaBytes") == 41200000000)
    check("F-238：iPad Pro 11 cover 安全区按真机校准",
          _ios_spec.get("safeArea") == {
              "top": 0, "bottom": 25, "left": 0, "right": 0})
    check("F-238：页面/Worker quota 使用同一 profile 值",
          '"storageQuotaBytes": 41200000000' in build_mobile_patch(_ios_spec)
          and '"storageQuotaBytes": 41200000000' in build_worker_patch(_ios_spec))

    # ---- F-99：Android 显示色域按机型/可选字段下发 ----
    _engine_major = (chrome_version() or "156.0.0.0").split(".", 1)[0]
    _gamut_base = {
        "navigator": {
            "userAgent": "Mozilla/5.0 (Linux; Android 17; Pixel 8) "
                          f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{_engine_major}.0.0.0 Mobile Safari/537.36",
            "platform": "Linux aarch64", "maxTouchPoints": 5,
        },
        "screen": {"width": 1080, "height": 2400, "devicePixelRatio": 2.625},
        "mobileExtra": {"model": "Pixel 8", "marketName": "Pixel 8"},
    }
    # UA 缩减：旧档案的缩减前串由 derive_spec 收敛成 `Linux; Android 10; K`
    check("UA 缩减：存量旧串收敛为缩减形态",
          derive_spec(_gamut_base, "android")["ua"].startswith(
              "Mozilla/5.0 (Linux; Android 10; K) "))
    check("UA 缩减：platform 收敛为 Linux armv81",
          derive_spec(_gamut_base, "android")["platform"] == "Linux armv81")
    check("F-99：Pixel 8 旧档案无色域字段时兜底 P3",
          derive_spec(_gamut_base, "android").get("displayGamut") == "p3")
    _gamut_srgb = {**_gamut_base,
                   "mobileExtra": {**_gamut_base["mobileExtra"],
                                    "displayGamut": "srgb"}}
    check("F-99：显式 sRGB 覆盖优先于机型兜底",
          derive_spec(_gamut_srgb, "android").get("displayGamut") == "srgb")
    _gamut_ios = derive_spec(_gamut_base, "ios")
    check("F-99：iOS 色域固定 P3（不受 Android 字段影响）",
          _gamut_ios.get("displayGamut") == "p3")

    # F-94：AVIF 的窄能力探针只对 iOS 17+ 开启，且内嵌 payload 必须是
    # 真正的 AVIF 容器；非空画布仍由运行期包装器回退 PNG，避免 MIME 伪造。
    # F-235：iPad 默认是桌面身份，其 UA 不带 `CPU OS` 段，版本只能经
    # `Version/`——所以这里钉住 iPhone（移动身份）来测版本门控，避免把
    # 桌面模式的 UA 形态混进门控用例。
    _avif17 = create_fingerprint("ios", "generate",
                                 device_model="iPhone 17 Pro Max")["fingerprint"]
    _set_ios_version(_avif17, "17.5")
    _avif16 = create_fingerprint("ios", "generate",
                                 device_model="iPhone 17 Pro Max")["fingerprint"]
    _set_ios_version(_avif16, "16.4")
    _avif17_spec = derive_spec(_avif17, "ios")
    _avif16_spec = derive_spec(_avif16, "ios")
    _avif_android = derive_spec(_gamut_base, "android")
    _avif_bytes = base64.b64decode(_BLANK_AVIF_8X8_B64)
    check("F-94：iOS 17+ 开启透明 8×8 AVIF 窄探针",
          _avif17_spec.get("canvasAvif") is True)
    check("F-94：iOS 16/Android 不误报 AVIF 编码能力",
          _avif16_spec.get("canvasAvif") is False
          and _avif_android.get("canvasAvif") is False)
    check("F-94：内嵌空画布 payload 为合法 AVIF 容器",
          len(_avif_bytes) >= 16 and _avif_bytes[4:12] == b"ftypavif")

    # ---- F-140：UA 与 mobileExtra.osVersion 脱钩时以 UA 为准 ----
    # 固定造一个 18.6 的 UA，再把 osVersion 谎报成 27.0：门控必须按 UA
    # 走（26+ 的 WebGPU 族、27 的 getDisplayMedia 都不该放行）。
    _drift = create_fingerprint("ios", "generate",
                                device_model="iPhone 17 Pro Max")["fingerprint"]
    _set_ios_version(_drift, "18.6")
    _drift["mobileExtra"]["osVersion"] = "27.0"
    _drift_spec = derive_spec(_drift, "ios")
    check("F-140：osVersion 谎报 27.0 而 UA 是 18.6 → 门控按 UA（WebGPU 仍删）",
          "GPU" in _drift_spec["removeGlobals"]
          and "WebTransport" in _drift_spec["removeGlobals"])

    # F-235：桌面模式的 UA 是 Macintosh 串，**没有 `CPU OS` 段**——若
    # `_ua_ios_version` 不认这条形态，上面这条 F-140 回推对 iPad 整段失效，
    # 门控会退回档案自报的 osVersion，同一份谎报就能放行 27 才有的面。
    # 所以平板也要跑一遍同样的脱钩，不能只测手机。
    _drift_ipad = create_fingerprint("ios", "generate",
                                     device_model='iPad Pro 11" (M4)')["fingerprint"]
    _set_ios_version(_drift_ipad, "18.6")
    _drift_ipad["mobileExtra"]["osVersion"] = "27.0"
    _drift_ipad_spec = derive_spec(_drift_ipad, "ios")
    check("F-235：桌面模式 UA 的 Version/x.y 同样参与 F-140 门控",
          bool(_drift_ipad["mobileExtra"].get("desktopMode"))
          and "GPU" in _drift_ipad_spec["removeGlobals"]
          and "WebTransport" in _drift_ipad_spec["removeGlobals"],
          f"desktopMode={_drift_ipad['mobileExtra'].get('desktopMode')} "
          f"GPU_removed={'GPU' in _drift_ipad_spec['removeGlobals']}")

    # ---- F-89：CSS.supports 白名单按 profile 版本门控 ----
    def _ios_spec_at(ver: str) -> dict:
        # F-235：钉 iPhone（移动身份），UA 带 `CPU iPhone OS <ver>` 段，
        # `_set_ios_version` 与 F-140 的「UA 为准」回推才是同一个口径。
        base = create_fingerprint("ios", "generate",
                                  device_model="iPhone 17 Pro Max")
        # F-140：UA 是门控的权威来源，只改 osVersion 会被 UA 覆盖回去，
        # 所以这里连 UA 一起改成同版本（模拟「一致的 profile」）。
        _set_ios_version(base["fingerprint"], ver)
        return derive_spec(base["fingerprint"], "ios")

    check("iOS 15.7 profile 门控 3 项 CSS 属性（-webkit-hyphens 自 4.2 起存在，不门控）",
          sorted(_ios_spec_at("15.7")["cssGate"])
          == sorted(["-webkit-backdrop-filter", "margin-trim", "text-autospace"]))
    check("iOS 16.4 profile 只剩 18.x 档的 text-autospace 与 backdrop-filter",
          sorted(_ios_spec_at("16.4")["cssGate"])
          == sorted(["-webkit-backdrop-filter", "text-autospace"]))
    check("iOS 18.4 profile 无 CSS 门控项", _ios_spec_at("18.4")["cssGate"] == [])

    # F-85 / §63：Safari 26 才引入的 CSS descriptor globals。旧 iOS
    # profiles 必须像真机一样删掉它们；26.x 以后则不能误删。
    _css_future = {"CSSFontFaceDescriptors", "CSSPageDescriptors",
                   "CSSStyleProperties"}
    _ios186 = set(_ios_spec_at("18.6")["removeGlobals"])
    _ios265 = set(_ios_spec_at("26.5")["removeGlobals"])
    check("F-85：CSS descriptor globals 按 iOS 26 门控",
          _css_future <= _ios186 and not (_css_future & _ios265))

    # F-199：媒体容器的两个落地版本不同，固定测试四个边界，避免只用
    # 当前主流 26/27 档 profile 而漏掉低版本门控回归。
    _media_gate_cases = (
        ("17.3", False, False),
        ("17.4", True, False),
        ("18.3", True, False),
        ("18.4", True, True),
    )
    _media_gate_ok = True
    _media_gate_got = {}
    for _ver, _webm, _ogg in _media_gate_cases:
        _ms = _ios_spec_at(_ver)
        _got = (_ms.get("webm"), _ms.get("ogg"),
                (_ms.get("mseTypes") or {}).get("ogg"))
        _media_gate_got[_ver] = _got
        _media_gate_ok &= _got == (_webm, _ogg, _ogg)
    check("F-199：WebM/Ogg 按 iOS 17.4/18.4 分别门控",
          _media_gate_ok, str(_media_gate_got))

    # ---- WebGPU 适配器口径（内核 152.0.7977.82 二进制内嵌的 Dawn gpu_info 字面量
    #      实证，10 个架构 token 逐个 grep 命中；148 时代同一结论亦成立：
    #      Qualcomm 代际 adreno-Nxx / ARM valhall·gen-5 / Samsung rdna-N /
    #      ImgTec d-series；非库内 GPU 不伪造）----
    for renderer, want in (
        ("ANGLE (Qualcomm, Adreno (TM) 750, OpenGL ES 3.2)", ("qualcomm", "adreno-7xx")),
        ("ANGLE (Qualcomm, Adreno (TM) 830, OpenGL ES 3.2)", ("qualcomm", "adreno-8xx")),
        ("ANGLE (ARM, Mali-G715-Immortalis MC10, OpenGL ES 3.2)", ("arm", "gen-5")),
        ("ANGLE (ARM, Mali-G78 MP14, OpenGL ES 3.2)", ("arm", "valhall")),
        ("ANGLE (Samsung, Xclipse 530, OpenGL ES 3.2)", ("samsung", "rdna-2")),
        ("ANGLE (HUAWEI, Maleoon 910, OpenGL ES 3.2)", ("huawei", "maleoon")),
        ("ANGLE (Imagination Technologies, PowerVR DXT-48-1536, OpenGL ES 3.2)",
         ("img-tec", "d-series")),
    ):
        w = _android_webgpu(renderer) or {}
        check(f"WebGPU 口径 {want[0]}/{want[1]}",
              (w.get("vendor"), w.get("architecture")) == want, renderer)
    check("WebGPU 口径：库外 GPU 不伪造", _android_webgpu("ANGLE (NVIDIA, RTX 4090, ...)") is None)
    lib_all = json.loads((Path(__file__).parent.parent / "app" / "data" / "mobile_devices.json")
                         .read_text(encoding="utf-8"))["devices"]
    uncovered = [d["market_name"] for d in lib_all if d.get("platform") == "android"
                 and _android_webgpu((d.get("gpu") or {}).get("renderer", "")) is None]
    check("WebGPU 口径：库内 Android 机型全覆盖", not uncovered, str(uncovered[:4]))

    # 旧版结构（无 mobileExtra / css 字段）兼容
    legacy = {
        "navigator": {"userAgent": "Mozilla/5.0 (Linux; Android 13; SM-S918B) AppleWebKit/537.36 "
                                  "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
                      "platform": "Linux aarch64", "maxTouchPoints": 5, "deviceMemory": 12,
                      "vendor": "Google Inc.", "hardwareConcurrency": 8},
        "screen": {"width": 1440, "height": 3120, "devicePixelRatio": 3, "colorDepth": 30},
        "videoCard": {"vendor": "Qualcomm", "renderer": "Adreno (TM) 740"},
        "battery": {"level": 0.5, "charging": False, "chargingTime": 0, "dischargingTime": 1000},
    }
    spec = derive_spec(legacy, "android")
    # 无 mobileExtra 的旧结构同样要收敛（UA 串与 platform 两处）
    check("旧结构：UA 收敛为缩减形态",
          spec["ua"].startswith("Mozilla/5.0 (Linux; Android 10; K) "), spec["ua"][:70])
    check("旧结构：platform 收敛为 Linux armv81", spec["platform"] == "Linux armv81")
    check("旧结构：CSS 由物理/DPR 推算", spec["cssWidth"] == 480 and spec["cssHeight"] == 1040)
    check("旧结构：deviceMemory 规范化为 8", spec["deviceMemory"] == 8)
    check("旧结构：视口高回退为 CSS 高", spec["viewportHeight"] == 1040)
    check("旧结构 Android：默认抹除 WebHID 与协议处理器",
          spec["removeProps"] == ["hid", "windowControlsOverlay",
                                  "registerProtocolHandler",
                                  "unregisterProtocolHandler", "setAppBadge"])
    check("旧结构 Android：plugins 置空（平台事实，不依赖存量标记）",
          spec["emptyPlugins"] is True)
    check("旧结构 Android：NetworkInformation.type 兜底", spec["connectionType"] == "wifi")
    spec_ios = derive_spec(legacy, "ios")
    check("旧结构 iOS：默认抹除 Safari 缺失属性",
          {"connection", "userAgentData", "getBattery",
           "deviceMemory", "serial", "usb", "hid", "bluetooth", "keyboard",
           "requestMIDIAccess", "presentation", "getInstalledRelatedApps", "vibrate",
           "doNotTrack", "scheduling", "storageBuckets", "windowControlsOverlay"}
          <= set(spec_ios["removeProps"]))
    check("旧结构 iOS：反向保留（真机存在的成员不得进删除清单）",
          not {"devicePosture", "pdfViewerEnabled"} & set(spec_ios["removeProps"]))
    # F-90：setAppBadge/clearAppBadge 由 AppBadgeEnabled 门控，iOS 默认关，
    # 普通浏览上下文缺席——与 Notification/Push 同属删除面。
    check("旧结构 iOS：setAppBadge/clearAppBadge 在删除清单内",
          {"setAppBadge", "clearAppBadge"} <= set(spec_ios["removeProps"]))
    legacy_pdf = dict(legacy)
    legacy_pdf["mobileExtra"] = {"removeNavigatorProps": ["connection", "pdfViewerEnabled"]}
    check("旧结构 iOS：存量档案里的 pdfViewerEnabled 运行期归一化剔除",
          derive_spec(legacy_pdf, "ios")["removeProps"] == ["connection"])
    check("旧结构 iOS：无 NetworkInformation.type（Safari 无该 API）",
          spec_ios["connectionType"] is None)

    # ---- F-103 ~ F-115：嵌套原型成员差集（§40~§43）----
    dm_ios = spec_ios["dropMembers"]
    dm_and = spec["dropMembers"]

    def _dropped(table: dict, ctor: str, names) -> bool:
        return set(names) <= set(table.get(ctor) or [])

    check("F-106：WebGL1/WebGL2 两个宿主都删 4 名（Blink 各生成一份）",
          _dropped(dm_ios, "WebGLRenderingContext",
                   ["makeXRCompatible", "unpackColorSpace",
                    "drawingBufferStorage", "drawingBufferFormat"])
          and _dropped(dm_ios, "WebGL2RenderingContext",
                       ["makeXRCompatible", "unpackColorSpace",
                        "drawingBufferStorage", "drawingBufferFormat"]))
    check("F-103：Capture Handle 双端删除；旧结构 iOS 仍删 getDisplayMedia",
          _dropped(dm_ios, "MediaDevices",
                   ["getDisplayMedia", "setCaptureHandleConfig"])
          and _dropped(dm_ios, "MediaStreamTrack",
                       ["getCaptureHandle", "oncapturehandlechange"])
          and _dropped(dm_and, "MediaDevices",
                       ["getDisplayMedia", "setCaptureHandleConfig"])
          and _dropped(dm_and, "MediaStreamTrack", ["getCaptureHandle"]))
    _ios27 = dict(legacy)
    _ios27["mobileExtra"] = {"osVersion": "27.0.1"}
    check("F-103：iOS 27 按版本只摘 getDisplayMedia，Capture Handle 仍删",
          (derive_spec(_ios27, "ios")["dropMembers"].get("MediaDevices")
           or []) == ["setCaptureHandleConfig"])
    check("F-104/F-226：iOS Canvas 2D 专有属性删除",
          _dropped(dm_ios, "CanvasRenderingContext2D",
                   ["fontKerning", "fontStretch", "fontVariantCaps",
                    "isContextLost", "lang", "textRendering", "filter"])
          and "CanvasRenderingContext2D" not in dm_and)
    check("iOS ScreenOrientation：lock/unlock 缺席（WebKit 只读方向面）",
          _dropped(dm_ios, "ScreenOrientation", ["lock", "unlock"])
          and "ScreenOrientation" not in dm_and)
    check("F-105/F-111~F-113：零散与 HTML 元素原型差集",
          _dropped(dm_ios, "MediaMetadata", ["chapterInfo"])
          and _dropped(dm_ios, "MediaRecorder", ["audioBitrateMode"])
          and _dropped(dm_ios, "MediaKeys", ["getStatusForPolicy"])
          and _dropped(dm_ios, "Request",
                       ["isHistoryNavigation", "targetAddressSpace"])
          and _dropped(dm_ios, "HTMLIFrameElement",
                       ["credentialless", "csp", "sharedStorageWritable"])
          and _dropped(dm_ios, "HTMLAreaElement",
                       ["attributionSrc", "interestForElement"])
          and _dropped(dm_ios, "HTMLImageElement", ["sharedStorageWritable"])
          and _dropped(dm_ios, "HTMLElement",
                       ["editContext", "virtualKeyboardPolicy"]))
    check("F-105：Element.startViewTransition 删除，Document 级不受影响",
          _dropped(dm_ios, "Element", ["startViewTransition"])
          and "startViewTransition" not in (dm_ios.get("Document") or []))
    check("F-108/F-226：HTMLMediaElement 专有属性删除",
          _dropped(dm_ios, "HTMLMediaElement",
                   ["captureStream", "controlsList", "loading"])
          and {"webkitAudioDecodedByteCount", "webkitVideoDecodedByteCount"} <=
              set(dm_ios.get("HTMLMediaElement") or []))
    check("F-109：iOS 删 3 名；Android 只删 phrases/processLocally",
          _dropped(dm_ios, "webkitSpeechRecognition",
                   ["grammars", "phrases", "processLocally"])
          and _dropped(dm_and, "webkitSpeechRecognition",
                       ["phrases", "processLocally"])
          and "grammars" not in (dm_and.get("webkitSpeechRecognition") or []))
    check("F-114/F-115：HTMLElement 六名事件处理器 + Element 四名",
          _dropped(dm_ios, "HTMLElement",
                   ["onbeforexrselect", "oncontextlost", "oncontextrestored",
                    "onpointerrawupdate", "onscrollsnapchange",
                    "onscrollsnapchanging"])
          and _dropped(dm_ios, "Element",
                       ["onbeforecopy", "onbeforecut", "onbeforepaste",
                        "onsearch"])
          and "onsearch" not in (dm_ios.get("HTMLElement") or []))
    check("Android 不继承 iOS 原型删除表（只留 F-103/F-109/F-121 三族）",
          set(dm_and) == {"MediaDevices", "MediaStreamTrack",
                          "webkitSpeechRecognition", "HTMLMediaElement"})

    # ---- F-107：MediaSession.setScreenshareActive 的 add-spec ----
    add_ios = spec_ios.get("addMembers") or {}
    check("F-107：iOS 补 MediaSession.setScreenshareActive",
          any(p.get("ctor") == "MediaSession"
              and p.get("name") == "setScreenshareActive"
              and p.get("kind") == "fn" for p in (add_ios.get("protos") or [])))
    check("F-107：Android 不补（chrome_android=false）",
          not (spec.get("addMembers") or {}))

    # ---- F-115 / F-117：事件处理器落点 ----
    h_ios = {(h.get("ctor"), h.get("name")) for h in (add_ios.get("handlers") or [])}
    check("F-115：onbefore* 补到 HTMLElement（不补 Element 父类）",
          all(("HTMLElement", n) in h_ios and ("Element", n) not in h_ios
              for n in ("onbeforecopy", "onbeforecut", "onbeforepaste")))
    check("F-117：onfocusin/onfocusout 补到 Element",
          all(("Element", n) in h_ios for n in ("onfocusin", "onfocusout")))
    check("F-115：onsearch 不补（Blink 专有事件）",
          not any(n == "onsearch" for _, n in h_ios))
    check("F-118：Element 补 5 名 WebKit 专有处理器（不可枚举）",
          all(("Element", n) in h_ios for n in (
              "onbeforeload", "onwebkitneedkey",
              "onwebkitpresentationmodechanged",
              "onwebkitcurrentplaybacktargetiswirelesschanged",
              "onwebkitplaybacktargetavailabilitychanged"))
          and all(r.get("enum") is False
                  for r in (add_ios.get("handlers") or [])
                  if r.get("ctor") == "Element"))
    ios_handlers_182 = _ios_handlers((18, 2))
    check("F-119：body/frameset 补 onpageswap/onpagereveal（可枚举）",
          all((c, n) in {(r.get("ctor"), r.get("name"))
                         for r in ios_handlers_182}
              for c in ("HTMLBodyElement", "HTMLFrameSetElement")
              for n in ("onpageswap", "onpagereveal"))
          and all(r.get("enum") is not False
                  for r in ios_handlers_182
                  if r.get("ctor") in ("HTMLBodyElement",
                                       "HTMLFrameSetElement")
                  and r.get("name") in ("onpageswap", "onpagereveal")))
    check("F-119：18.2 以下不补（版本门控）",
          not any(h.get("name") in ("onpageswap", "onpagereveal")
                  for h in _ios_handlers((18, 0)))
          and any(h.get("name") == "onpageswap"
                  for h in _ios_handlers((18, 2))))
    check("F-118/F-119：Android 不补",
          not any(r.get("ctor") in ("Element", "HTMLBodyElement",
                                    "HTMLFrameSetElement")
                  for r in ((spec.get("addMembers") or {}).get("handlers") or [])))

    # ---- F-121 / F-122：HTMLMediaElement 的 sinkId 族 ----
    def _ios_drops(ver: str) -> dict:
        base = create_fingerprint("ios", "generate",
                                  device_model="iPhone 17 Pro Max")
        _set_ios_version(base["fingerprint"], ver)
        return derive_spec(base["fingerprint"], "ios").get("dropMembers") or {}

    check("F-121：Android 删 setSinkId/sinkId（BCD chrome_android=false）",
          set(((derive_spec(legacy, "android").get("dropMembers") or {})
               .get("HTMLMediaElement")) or []) == {"setSinkId", "sinkId"})
    check("F-122：iOS <18.4 删 setSinkId/sinkId，18.4+ 保留",
          "setSinkId" in ((_ios_drops("17.5.1").get("HTMLMediaElement")) or [])
          and "setSinkId" not in ((_ios_drops("18.4").get("HTMLMediaElement")) or [])
          and "setSinkId" not in ((_ios_drops("26.6").get("HTMLMediaElement")) or []))
    check("F-122：低版本删除不覆盖 F-108 的三名",
          {"captureStream", "controlsList", "loading"} <=
          set(_ios_drops("17.7").get("HTMLMediaElement") or []))

    # ---- F-98：CSSStyleDeclaration 的 inline 存储 / 枚举 / computed 回读 ----
    src = Path(__file__).parent.parent / "app" / "mobile_cdp_injector.py"
    inj = src.read_text(encoding="utf-8")
    check("F-98：length / item / 数字索引三者并进存储键",
          all(k in inj for k in (
              "var __origCSLength = Object.getOwnPropertyDescriptor(",
              "__csProto.item = __maskNative(__matchLen(function (i) {",
              "var __f98IdxAttach = function (decl) {")))
    check("F-98：索引访问器按声明实例换原型（全局原型不挂数字索引）",
          "var __f98IdxAttach = function (decl) {" in inj
          and "Object.setPrototypeOf(decl, __f98IdxProto)" in inj
          and "Object.defineProperty(__csProto, String(" not in inj)
    check("F-98：-webkit-hyphens 规范名归一为 hyphens",
          "key === '-webkit-hyphens' ? 'hyphens' : key" in inj)
    check("F-98：computed 声明经 __csOwner 回落 inline 存储并归一 sticky",
          "__csOwner.set(cs, el)" in inj
          and "if (computed && key === 'position'" in inj
          and "return 'sticky';" in inj)
    check("F-98：ApplePayButtonStyle 驼峰访问器（真机大写首字母）",
          "'ApplePayButtonStyle': '-apple-pay-button-style'" in inj)

    # ---- F-99 / F-100：computed 序列化口径与表单控件 UA 默认值 ----
    check("F-99：布局长度按 1/64px 量化，物理右侧外边距例外",
          "Math.round(f * 64) / 64" in inj
          and "case 'margin-right': return 'right';" in inj
          and "var __f99PhysSide = function (key, rtl, vert, wm) {" in inj)
    check("F-99：非布局长度走 float32 + %.6f 去尾零",
          "Math.fround(v).toFixed(6)" in inj
          and "s.replace(/0+$/, '').replace(/\\.$/, '')" in inj)
    check("F-99：未参与布局的元素（none/inline/contents）不量化",
          "disp !== 'none' && disp !== 'inline'" in inj
          and "disp !== 'contents'" in inj)
    check("F-99：-webkit-locale 去引号",
          "val.slice(1, -1)" in inj and "['-webkit-locale']" in inj)
    check("F-99：简写折叠与 inline 声明不受影响",
          "var __f99Collapse = function (v) {" in inj
          and "__f99Norm(cs, k, raw, el)" in inj)
    check("F-100：表单控件 computed line-height 归一为 normal",
          "&& val === '13px'" in inj
          and "Reflect.get(t, 'fontSize', t) === '11px'" in inj)
    check("F-100：表单控件 computed cursor 归一（文本类 auto / 按钮类 default）",
          "(val === 'text' || val === 'default')" in inj
          and "__f100NoCursorAuto[ty] ? 'default' : 'auto'" in inj)

    # ---- F-130 / F-134 / F-142：ManagedMediaSource 静态 isTypeSupported ----
    mms_spec = ((spec_ios.get("addMembers") or {}).get("interfaces") or {}) \
        .get("ManagedMediaSource") or {}
    check("F-130：主世界 ManagedMediaSource 带 statics（与 Worker 表对齐）",
          mms_spec.get("statics") == ["!isTypeSupported"])
    check("F-142：页面与 Worker 共用同一张 MSE 真值表（无独立白名单残留）",
          inj.count("__mseSupports(") >= 4
          and "function __mseSupports(raw, opt) {" in inj
          and "var __wkTypes = {" not in inj)
    check("F-142：MediaSource 与 ManagedMediaSource 两处静态各自包装",
          "defineFn(MediaSource, 'isTypeSupported'" in inj
          and "defineFn(ManagedMediaSource, 'isTypeSupported'" in inj)
    check("F-142：真值表开关随平台/机型下发（ios + av1）",
          (spec_ios.get("mseTypes") or {}).get("ios") is True
          and "mseTypes" in inj)
    check("F-142：WebM 的 VP9 受 !ios 门控、legacy 拼写不豁免",
          "if (name === 'vp8' || name === 'vp9')" in inj
          and "return (name === 'vp8') ? true : !ios;" in inj
          and "if (vp.legacy) { return true; }" not in inj)
    check("F-130：无参抛 Not enough arguments（WebKit 文案）",
          "throw new TypeError('Not enough arguments');" in inj)

    # ---- F-135：mediaCapabilities 口径 ----
    # 只换 MediaCapabilities.prototype 两个方法，构造器/实例/SameObject 保持原生。
    check("F-135：只包 decodingInfo/encodingInfo 两个原型方法",
          "defineFn(__mcProto, 'decodingInfo'" in inj
          and "defineFn(__mcProto, 'encodingInfo'" in inj
          and inj.count("__mcProto = window.MediaCapabilities") == 1)
    check("F-135：品牌校验文案与异步 rejection 走 WebKit 口径",
          "'Can only call MediaCapabilities.' + name" in inj
          and "if (self !== inst) {" in inj)
    check("F-135：AV1 由机型能力位门控（opt.av1）",
          bool(re.findall(r"var __mcOpt\s*=\s*\{([^}]*)\};", inj))
          and all(
              re.search(r"\bav1\s*:\s*!!D\.av1\b", body)
              and re.search(r"\bogg\s*:\s*!!D\.ogg\b", body)
              for body in re.findall(
                  r"var __mcOpt\s*=\s*\{([^}]*)\};", inj)))
    # AVFoundation 的扩展类型闸门问的是系统 isPlayableExtendedMIMEType，AV1
    # 那档答案随机型硬解走——漏了这条分支，能解 AV1 的机型上 file 路径仍判死。
    check("F-135：AVFoundation 闸门对 av01 走机型能力位",
          "if (__mcStarts(codec, 'av01')) { return !!(opt && opt.av1); }" in inj)
    # 闸门的两套表按「带引号 / 未加引号且后面还有分段」选，与参数名无关。
    check("F-135：扩展类型闸门按尾随分段选宽/严两套表",
          "(i === segs.length - 1) ? __mcAvfQuoted : __mcAvfUnquoted" in inj)
    check("F-135：mp4 家族小写 flac 在查表前改写成 fLaC",
          "body.split('flac').join('fLaC')" in inj)
    check("F-135：页面与 Worker 共用同一份 _MC_SRC",
          inj.count("__MC_SRC__") >= 4)


def test_api_model() -> None:
    """P1-7：移动端内核配对在模型层就拦住（MCP / 脚本绕过 HTTP 也生效）。"""
    import pydantic

    from app.models import ProfileCreate

    def err(**kw) -> str:
        try:
            ProfileCreate(name="t", **kw)
            return ""
        except pydantic.ValidationError as e:
            return e.errors()[0]["msg"]

    section("10. API 模型：移动端配对校验（P1-7）")
    check("Android + camoufox 在构造期被拒",
          "仅支持 fp-chromium" in err(target_os="android", kernel="camoufox"))
    check("iOS + chromium 在构造期被拒",
          "仅支持 fp-chromium" in err(target_os="ios", kernel="chromium"))
    check("Android + safari 在构造期被拒",
          "仅支持 chrome" in err(target_os="android", kernel="fp-chromium",
                               browser="safari"))
    check("合法移动端组合通过（Android chrome / iOS chrome_ios）",
          not err(target_os="android", kernel="fp-chromium", browser="chrome")
          and not err(target_os="ios", kernel="fp-chromium", browser="chrome_ios"))
    check("桌面端不受影响（camoufox + windows）",
          not err(kernel="camoufox", target_os="windows"))


def test_mobile_identity_preserved() -> None:
    """F-235 补漏：重生成/导入只换皮肤，不换设备身份。

    矩阵重生成此前只沿用浏览器口径，机型/系统版本/桌面模式三项全丢——
    一台钉住「iPad Pro 11 + 27.2.1 + 桌面模式」的档案会被换成 iPhone。
    桌面模式是 iPad 独有的真机形态，丢了就是整组 UA/platform/视口读数失真。
    """
    import tempfile
    from pathlib import Path

    from app import config, db
    from app.matrix import _feature_key, regenerate_risky
    from app.transfer import import_profile

    section("11. 设备身份在重生成 / 导入 / 去重中保持不变（F-235 补漏）")

    # db.py 在**导入时**就把 DB_PATH 绑成本地名，改 config.DATA_DIR 不管用，
    # 所以必须同时替换 db 模块里的 DB_PATH 与 config 的目录常量。漏一处就会
    # 往真实 data/fpworkbench.db 里灌测试档案。
    saved = (db._conn, db.DB_PATH, config.DATA_DIR, config.PROFILE_ROOT)
    tmp = tempfile.TemporaryDirectory()
    try:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        db.DB_PATH = Path(tmp.name) / "data" / "fpworkbench.db"
        config.DATA_DIR = Path(tmp.name) / "data"
        config.PROFILE_ROOT = Path(tmp.name) / "profiles"
        db.init_db()

        def mk(fp, name, os_="ios"):
            return db.create_profile(name=name, group_name="g", notes="",
                                     kernel="fp-chromium", target_os=os_, proxy=None,
                                     fingerprint=fp, launch={})

        def ident(pid):
            fp = db.get_profile(pid)["fingerprint"]
            ex = (fp.get("fingerprint") or {}).get("mobileExtra") or {}
            nav = (fp.get("fingerprint") or {}).get("navigator") or {}
            return {"model": fp.get("device_model"), "type": ex.get("deviceType"),
                    "version": ex.get("osVersion"), "desktop": ex.get("desktopMode"),
                    "browser": ex.get("browser"), "platform": nav.get("platform")}

        ipad = mk(create_fingerprint("ios", "generate", device_model='iPad Pro 11" (M4)',
                                     os_version="27.2.1", desktop_mode=True), "iPad")
        iphone = mk(create_fingerprint("ios", "generate", device_model="iPhone 16",
                                       browser="chrome_ios"), "iPhone")
        before = {p["id"]: ident(p["id"]) for p in (ipad, iphone)}

        results = regenerate_risky([ipad["id"], iphone["id"]])
        check("重生成全部成功", all(r["ok"] for r in results))
        for pid, b in before.items():
            a = ident(pid)
            check(f"重生成保留设备形态与桌面模式（{b['model']}）",
                  a["type"] == b["type"] and a["desktop"] == b["desktop"]
                  and a["browser"] == b["browser"] and a["platform"] == b["platform"])

        # 孤立档案：矩阵里没有别人跟它共享键，pinned 档就该命中——不许为了让
        # 键「变」而换机型。候选指纹的键必然等于自己的旧键（机型+版本决定
        # 屏幕/GPU/UA），旧键不先撤就是每次都判撞车。
        solo_model, solo_ver = "iPad mini 7", "27.0.1"
        solo = mk(create_fingerprint("ios", "generate", device_model=solo_model,
                                     os_version=solo_ver, desktop_mode=True), "solo")
        solo_before = ident(solo["id"])
        solo_res = regenerate_risky([solo["id"]])
        solo_after = ident(solo["id"])
        check("孤立档案重生成保留钉住的机型与版本",
              all(solo_after[k] == solo_before[k] for k in ("model", "type", "version")))
        check("孤立档案重生成不报降档",
              bool(solo_res) and solo_res[0]["ok"] and "identity" not in solo_res[0])

        # 反向：两台同键必须真被拆开，且只有一台降档——撤旧键不能让去重失去
        # 意义。判据是「第一台还看得见第二台」：同批撤离只撤掉本批自己的
        # 占用，第一台跑完就把新键登记回去，第二台于是必须降档。
        # 这两组都跑在 crowd 之前：crowd 会把 8 台 iPad 拆到各个屏幕上，
        # 之后的档案哪怕键完全孤立也可能撞上「这个屏幕已经 ≥3 台」的拥挤阈值，
        # 那样测到的就不是「撤旧键」而是 `crowd < 3` 的稀疏化，断言会飘。
        pair = [mk(create_fingerprint("ios", "generate",
                                      device_model='iPad Air 13" (M3)',
                                      os_version="27.0.1", desktop_mode=True),
                   f"pair{i}")["id"] for i in range(2)]
        pair_res = regenerate_risky(pair)
        pair_keys = {_feature_key(db.get_profile(i)["fingerprint"], "ios") for i in pair}
        check("同键两台重生成后键不再相同", len(pair_keys) == 2)
        check("同键两台仍是平板且只有一台报降档",
              all(ident(i)["type"] == "tablet" for i in pair)
              and sum(1 for r in pair_res if r.get("identity")) == 1)
        check("同键两台的第一台留在 pinned 档",
              not pair_res[0].get("identity") and pair_res[1].get("identity"))

        # 拥挤矩阵：8 台同样钉住的 iPad 必须真被拆开，且一台都不许变成 iPhone
        ids = [mk(create_fingerprint("ios", "generate",
                                     device_model='iPad Pro 11" (M4)',
                                     os_version="27.2.1", desktop_mode=True),
                  f"crowd{i}")["id"] for i in range(8)]
        regenerate_risky(ids)
        after = [ident(i) for i in ids]
        keys = {_feature_key(db.get_profile(i)["fingerprint"], "ios") for i in ids}
        check("拥挤矩阵去重后不再共用同一可见签名", len(keys) == len(ids))
        check("去重过程没有把任何 iPad 换成手机",
              all(a["type"] == "tablet" and a["desktop"] is True for a in after))
        # 去重不能靠把整批都塞进同一个屏幕：`crowd < 3` 的稀疏化必须生效，
        # 否则 8 台换完机型仍然聚在同一 (屏幕,GPU) 上，矩阵照样能聚类。
        per_screen = __import__("collections").Counter((k[1], k[2]) for k in keys)
        check("拥挤矩阵去重后同屏最多 3 台", max(per_screen.values()) <= 3)

        # 导入：导出包丢 seeds 时按原身份重建，不能退化成默认机型
        src = create_fingerprint("ios", "generate", device_model='iPad Pro 11" (M4)',
                                 os_version="27.2.1", desktop_mode=True)
        broken = {k: v for k, v in src.items() if k != "seeds"}
        got = import_profile({"profile": {"name": "imp", "kernel": "fp-chromium",
                                          "target_os": "ios", "fingerprint": broken}})
        gex = got["fingerprint"]["fingerprint"]["mobileExtra"]
        check("导入重建保留机型/版本/桌面模式",
              got["fingerprint"]["device_model"] == 'iPad Pro 11" (M4)'
              and gex.get("osVersion") == "27.2.1" and gex.get("desktopMode") is True)

        # 坏包：说了桌面模式却没带图形态。桌面模式只对平板成立，若随机抽到
        # iPhone 会 ValueError 让整个导入炸掉——必须按「桌面模式 ⇒ 平板」兜底。
        bad = {"mode": "generate",
               "fingerprint": {"mobileExtra": {"desktopMode": True, "browser": "safari"}}}
        try:
            ok_bad = all(
                import_profile({"profile": {"name": f"bad{i}", "kernel": "fp-chromium",
                                            "target_os": "ios", "fingerprint": bad}
                                })["fingerprint"]["fingerprint"]["mobileExtra"]
                .get("deviceType") == "tablet"
                for i in range(10))
        except ValueError:
            ok_bad = False
        check("导入缺形态的桌面模式包不报错，并按平板重建", ok_bad)

        # 面板回显：编辑弹窗靠摘要里的形态与桌面模式让「桌面模式」开关显隐、
        # 还原已存选择。摘要不回显这两项时，UI 就只能新建时选、之后改不动。
        from app.fingerprint_engine import summarize
        s_ipad = summarize(create_fingerprint("ios", "generate",
                                              device_model='iPad Pro 11" (M4)',
                                              os_version="27.2.1", desktop_mode=True))
        s_off = summarize(create_fingerprint("ios", "generate",
                                             device_model='iPad Pro 11" (M4)',
                                             os_version="27.2.1", desktop_mode=False))
        s_phone = summarize(create_fingerprint("ios", "generate",
                                               device_model="iPhone 16"))
        check("摘要回显设备形态与桌面模式（iPad）",
              s_ipad.get("device_type") == "tablet" and s_ipad.get("desktop_mode") is True)
        # 关掉桌面模式的 iPad 必须回显 False 而不是缺失——否则面板无法把它还原成关闭
        check("摘要回显关闭的桌面模式（iPad）",
              s_off.get("device_type") == "tablet" and s_off.get("desktop_mode") is False)
        check("摘要回显手机形态", s_phone.get("device_type") == "phone")

        # 探针脚本（worker_global_probe / mobile_bigtech_probe）用
        # `lambda target_os, manufacturer:` 替换 _pick_device。不带 device_model
        # 的普通生成必须仍然只传两个位置参数，否则那些脚本会 TypeError。
        import app.mobile_fingerprints as mf_mod
        _orig_pick = mf_mod._pick_device
        _dev_fixed = _orig_pick("ios", None, "iPhone 16")
        mf_mod._pick_device = lambda target_os, manufacturer: dict(_dev_fixed)
        try:
            mf_mod.create_mobile_fingerprint("android", "generate", browser="chrome")
            probe_ok = True
        except TypeError:
            probe_ok = False
        finally:
            mf_mod._pick_device = _orig_pick
        check("两参数 _pick_device 替换（探针脚本写法）仍然可用", probe_ok)
    finally:
        if db._conn is not None:
            db._conn.close()
        db._conn, db.DB_PATH, config.DATA_DIR, config.PROFILE_ROOT = saved
        tmp.cleanup()


def test_webkit_patch_surface() -> None:
    """F-240：WebKit 内核的补丁面不许留下「一行判据」式的破绽。

    旧实现给每个补丁函数挂**自有** `toString`，三处破绽任一都能一行判定：
    `Function.prototype.toString.call(fn)` 绕过自有 toString 读出真实源码；
    `Object.getOwnPropertyNames(fn)` 多出 `toString`；源码是 V8 单行形态而
    JSC 原生是多行。这里锁住修好后的形态，防止回退。
    """
    from app.kernels import webkit_kernel as wk

    spec = {
        "ua": "Mozilla/5.0 (iPad; CPU OS 18_0 like Mac OS X) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.5 "
              "Mobile/15E148 Safari/604.1",
        "platform": "iPad", "maxTouchPoints": 5,
        "cssWidth": 834, "cssHeight": 1210, "viewportHeight": 1078, "dpr": 2.0,
        "safeArea": {"top": 0, "bottom": 25, "left": 0, "right": 0},
        "safeAreaNoCover": {"top": 0, "bottom": 25, "left": 0, "right": 0},
        "storageQuotaBytes": 41200000000, "deviceType": "tablet",
        "naturalLandscape": True, "ios": True,
        "removeGlobals": ["Notification"],
        "removeWorkerGlobals": ["PushManager"],
        "workerAdd": {"globalDrops": ["PushManager"]},
    }
    host = wk._build_host_patch(spec)
    boot = wk._worker_boot_source(spec)

    check("F-240：宿主补丁接管 Function.prototype.toString",
          "Object.defineProperty(Function.prototype, 'toString'" in host)
    check("F-240：不再给补丁函数挂自有 toString",
          "Object.defineProperty(wrapped, 'toString'" not in host
          and "Object.defineProperty(wrapped, 'toString'" not in boot
          and "Object.defineProperty(patched, 'toString'" not in host)
    check("F-240：源码模板是 JSC 多行形态（不是 V8 单行）",
          "'() {\\n    [native code]\\n}'" in host
          and "'() {\\n    [native code]\\n}'" in boot
          and "'() { [native code] }'" not in host
          and "'() { [native code] }'" not in boot)
    check("F-240：载体是方法简写（无 prototype、不可构造）",
          "({ m() { return fn.apply(this, arguments); } }).m" in host
          and "({ m() { return fn.apply(this, arguments); } }).m" in boot)
    check("F-240：跨 realm 回退走顶层 Function#toString（不挂额外全局）",
          "tw.Function.prototype.toString" in host
          and "__wkTopFts" not in host)
    check("F-240：Worker 构造器用 Proxy 保形状（不换普通 function）",
          "new Proxy(OrigWorker, {" in host
          and "function Worker(url, opts)" not in host)
    check("F-240：Worker.prototype.constructor 回指代理",
          "Object.defineProperty(OrigWorker.prototype, 'constructor'" in host)
    check("F-240：安装哨兵不新增可枚举全局",
          "__fpwbWKInstalled" not in host)
    check("F-240：safe-area 两种读法同源（camelCase 与 CSS 名）",
          "getPropertyValue" in host and "padOf" in host
          and ".replace(/-/g, '')" in host)
    check("F-240：罗盘读数存 WeakMap（不落实例自有属性）",
          "const compass = new WeakMap()" in host
          and "this.__webkitCompassHeading" not in host)
    check("F-240：getComputedStyle / CSS.supports 的 length 按真机",
          "__nativeSrc(wrapped, 'getComputedStyle',\n"
          "                                          { length: 1 })" in host
          and "__nativeSrc(function supports() {" in host
          and "}, 'supports', { length: 1 })" in host)
    check("F-240：Worker 引导源码里同样接管 toString（本 realm 自足）",
          "Object.defineProperty(Function.prototype, 'toString'" in boot
          and "window.top" not in boot)


def test_matrix_regen_audit() -> None:
    """矩阵重生成必须把「降档」与「失败」写进审计详情。

    §118 修了矩阵页的提示，但审计日志仍只记「N 个环境」。降档是**设备身份
    层面的变更**（机型/版本被放开），事后必须能从审计里查出是哪台、被放开了
    什么；失败则说明那台档案在库里原样没动，混进成功数里同样是误导。
    """
    import asyncio
    import tempfile
    from unittest import mock

    from app import config, db
    from app import main as app_main

    section("12. 矩阵重生成写审计：降档点名、失败带原因（§118 待办）")

    saved = (db._conn, db.DB_PATH, config.DATA_DIR, config.PROFILE_ROOT)
    tmp = tempfile.TemporaryDirectory()
    try:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        db.DB_PATH = Path(tmp.name) / "data" / "fpworkbench.db"
        config.DATA_DIR = Path(tmp.name) / "data"
        config.PROFILE_ROOT = Path(tmp.name) / "profiles"
        db.init_db()

        def ident(pid):
            fp = db.get_profile(pid)["fingerprint"]
            ex = (fp.get("fingerprint") or {}).get("mobileExtra") or {}
            return {"model": fp.get("device_model"), "version": ex.get("osVersion"),
                    "type": ex.get("deviceType"), "desktop": ex.get("desktopMode")}

        def mk(fp, name, os_="ios"):
            return db.create_profile(name=name, group_name="g", notes="",
                                     kernel="fp-chromium", target_os=os_, proxy=None,
                                     fingerprint=fp, launch={})

        a = mk(create_fingerprint("ios", "generate",
                                  device_model='iPad Air 13" (M3)',
                                  os_version="27.0.1", desktop_mode=True), "pair_a")
        b = mk(create_fingerprint("ios", "generate",
                                  device_model='iPad Air 13" (M3)',
                                  os_version="27.0.1", desktop_mode=True), "pair_b")
        before = {p["id"]: ident(p["id"]) for p in (a, b)}

        results = app_main.matrix.regenerate_risky([a["id"], b["id"]])
        ok_count = sum(1 for r in results if r["ok"])
        # 直接调端点要构造 Request；审计内容只取决于 results，用同一段逻辑
        # 走 db.audit_log 更能盯住格式，但端点里的详情拼装才是被测对象——
        # 所以用 Starlette 的 Request + mock 掉鉴权。
        from starlette.requests import Request

        def fake_request():
            scope = {"type": "http", "method": "POST", "path": "/api/v1/matrix/regenerate",
                     "headers": []}
            req = Request(scope)
            req.state.member = {"id": "admin", "name": "管理员", "role": "admin"}
            return req

        # 端点会再跑一次重生成；这里改成把刚才的结果直接喂进去，避免随机性
        with mock.patch.object(app_main.matrix, "regenerate_risky",
                               return_value=results):
            asyncio.run(app_main.matrix_regenerate(
                fake_request(),
                app_main.IdsRequest(profile_ids=[a["id"], b["id"]])))

        logs = db.list_audit_logs(action="matrix.regenerate", limit=5)
        check("重生成写了一条审计", len(logs) == 1, detail=str(logs))
        log = logs[0] if logs else {}
        check("审计目标带成功数", str(ok_count) in (log.get("target") or ""),
              detail=str(log))
        detail = log.get("detail") or ""
        check("审计详情点名了降档的档案", "pair_b" in detail or "pair_a" in detail,
              detail=detail)
        check("审计详情说明降档是放开机型/版本",
              "机型" in detail and "版本" in detail, detail=detail)
        check("有降档时审计结果不是 ok", log.get("result") == "warn",
              detail=str(log.get("result")))

        # 全部成功且无降档 ⇒ ok，且详情里不该出现降档字样。
        # 这一段测的是**审计文案**，不是矩阵去重——所以 clean 结果要钉死成
        # 「无降档」，不能现跑一次：pair_b 重生成后可能随机落到 iPad mini 7，
        # 与 solo 的钉住机型精确撞键，于是 solo 依法降档换机型（产品行为
        # 正确），审计里出现「降档」字样，把这两条断言误判成失败。
        # 实测 120 次约 3 次（1/40），是抽签不是缺陷。
        solo = mk(create_fingerprint("ios", "generate", device_model="iPad mini 7",
                                     os_version="27.0.1", desktop_mode=True), "solo")
        clean = [{"profile_id": solo["id"], "ok": True, "name": "solo"}]
        with mock.patch.object(app_main.matrix, "regenerate_risky", return_value=clean):
            asyncio.run(app_main.matrix_regenerate(
                fake_request(),
                app_main.IdsRequest(profile_ids=[solo["id"]])))
        logs = db.list_audit_logs(action="matrix.regenerate", limit=5)
        clean_log = logs[0]
        check("无降档时审计结果 ok", clean_log.get("result") == "ok",
              detail=str(clean_log))
        check("无降档时详情不提降档",
              "降档" not in (clean_log.get("detail") or ""), detail=str(clean_log))

        # 失败要进详情，并且降档 + 失败同时出现时都点名
        with mock.patch.object(app_main.matrix, "regenerate_risky", return_value=[
                {"profile_id": a["id"], "ok": True, "name": "pair_a",
                 "identity": "identity_kept_model_released"},
                {"profile_id": b["id"], "ok": False, "name": "pair_b",
                 "error": "钉住机型在库中不可用"}]):
            asyncio.run(app_main.matrix_regenerate(
                fake_request(),
                app_main.IdsRequest(profile_ids=[a["id"], b["id"]])))
        logs = db.list_audit_logs(action="matrix.regenerate", limit=5)
        mixed = logs[0].get("detail") or ""
        check("失败档带错误原因进审计", "pair_b" in mixed and "钉住机型" in mixed,
              detail=mixed)
        check("降档与失败同时出现时两者都在详情里",
              "pair_a" in mixed and "pair_b" in mixed, detail=mixed)

        # 身份没被换：这一组只做一次，用来确认审计改造没动 product 行为
        after_b = ident(b["id"])
        check("审计改造没有改变重生成的身份约束",
              after_b["type"] == before[b["id"]]["type"]
              and after_b["desktop"] == before[b["id"]]["desktop"])
    finally:
        if db._conn is not None:
            db._conn.close()
        db._conn, db.DB_PATH, config.DATA_DIR, config.PROFILE_ROOT = saved
        tmp.cleanup()


def test_probe_sensor_guards() -> None:
    """探针在「传感器构造器缺席」的内核上不许整份读数崩掉。

    `scripts/mobile_probe_js.py` 的 `readEngine` 早先直接写
    `DeviceOrientationEvent.prototype`。真机 iOS 未授权、或内核按机型裁剪
    这两个全局时，裸标识符会抛 ReferenceError，把**整份** readEngine 读数
    一起炸掉——现场表现是「探针崩了」，不是「这项缺席」，对拍会误判成
    环境差异。用 Node 起一个最小 DOM 桩，在删掉两个构造器的前提下跑
    readEngine：必须拿到完整结构，缺的那几项落在 ABSENT/false。
    """
    import shutil
    import subprocess
    import tempfile

    section("13. 探针的传感器构造器守卫（缺席时不许整份读数崩溃）")

    node = shutil.which("node")
    if not node:  # 没装 Node 就跳过，不判假
        print("  ⏭️  未安装 node，跳过")
        return

    # 用 ''' 而不是 """ 包：JS 里要匹配 `PROBE_FN_JS = r"""`，三引号会提前
    # 结束 Python 字符串。r''' 保持 `\n` 字面量，正是 JS 源码需要的。
    harness = r'''
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const m = src.match(/PROBE_FN_JS = r"""(.*?)"""/s);
if (!m) { console.log(JSON.stringify({error: 'no PROBE_FN_JS'})); process.exit(0); }
const probe = new Function(m[1] + '\nreturn fpwbProbe;')();
const style = new Proxy({ removeProperty: () => {} },
  { get: (t, k) => (k in t ? t[k] : undefined), set: () => true });
globalThis.window = globalThis;
globalThis.document = {
  body: { style }, documentElement: {},
  createElement: () => ({ webkitEnterFullscreen: undefined }),
  createEvent: (k) => ({ type: k }),
};
globalThis.CSS = { supports: () => false };
globalThis.Element = function () {}; Element.prototype = {};
globalThis.Document = function () {}; Document.prototype = {};
if (process.argv[3] === 'delete') {
  delete globalThis.DeviceOrientationEvent;
  delete globalThis.DeviceMotionEvent;
}
Promise.resolve(probe({ part: 'engine' }))
  .then((r) => console.log(JSON.stringify({sensors: r.parts.engine.sensors})))
  .catch((e) => console.log(JSON.stringify({error: e.name + ': ' + e.message})));
'''

    probe_path = Path(__file__).parent / "mobile_probe_js.py"
    with tempfile.TemporaryDirectory() as td:
        script = Path(td) / "probe_check.cjs"
        script.write_text(harness, encoding="utf-8")

        def run(extra: str) -> dict:
            out = subprocess.run([node, str(script), str(probe_path), extra],
                                 capture_output=True, text=True, timeout=60)
            return json.loads(out.stdout.strip() or "{}")

        present = run("keep")
        absent = run("delete")

    check("构造器在场时 readEngine 能跑完",
          "sensors" in present, detail=str(present)[:200])
    check("构造器缺席时 readEngine 不崩（拿到完整结构）",
          "sensors" in absent, detail=str(absent)[:200])
    sen = absent.get("sensors") or {}
    # 缺席时这几项必须是假值而不是异常打断；三态写成 'ABSENT' 供对拍区分
    # 「没有这个成员」与「成员存在但类型不同」。
    check("缺席时 compassHeadingIn 为 false", sen.get("compassHeadingIn") is False,
          detail=str(sen))
    check("缺席时 absoluteInProto 为 false", sen.get("absoluteInProto") is False,
          detail=str(sen))
    check("缺席时 initDOE/initDME 记 ABSENT",
          sen.get("initDOE") == "ABSENT" and sen.get("initDME") == "ABSENT",
          detail=str(sen))
    check("缺席时 chain 读到 no-init 而不是抛异常",
          sen.get("doeChain") == "no-init" and sen.get("dmeChain") == "no-init",
          detail=str(sen))
    # 在场时（Node 也没有这两个构造器）应给出同一套值，不能一边崩一边不崩
    check("在场/缺席两轮结构一致",
          set((present.get("sensors") or {})) == set(sen), detail=str(present)[:200])


def test_probe_part_isolation() -> None:
    """探针的采集编排必须按段隔离错误（§113 的修法）。

    `collect()` 早先是裸顺序调用，任一段抛出就整份读数失败。真机 iOS 的
    HTTP 页面上 JSC 连 `typeof DeviceOrientationEvent` 都抛 ReferenceError，
    现场表现是「采集失败：Can't find variable: DeviceOrientationEvent」，
    一个字节都拿不到；对拍时又会让那几百条路径全成假差异。

    这里用一个最小 DOM 桩在 Node 里跑两轮：
      - `poison`：把两个传感器构造器定义成「取值即抛」的 getter，模拟 JSC；
      - `delete`：只是不存在（V8 口径）。
    要求：engine/sensor 两段各自失败只落在 `part_errors`，其余段照常返回；
    `part_errors` 永远存在（空对象），消费方不必判 undefined。
    """
    import shutil
    import subprocess
    import tempfile

    section("14. 探针的按段错误隔离（一段炸不许整份读数全丢）")

    node = shutil.which("node")
    if not node:  # 没装 Node 就跳过，不判假
        print("  ⏭️  未安装 node，跳过")
        return

    # r''' 保持 `\n` 字面量；""" 会提前结束 Python 字符串（里面要匹配
    # `PROBE_FN_JS = r"""`）。
    harness = r'''
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const m = src.match(/PROBE_FN_JS = r"""(.*?)"""/s);
if (!m) { console.log(JSON.stringify({error: 'no PROBE_FN_JS'})); process.exit(0); }
const probe = new Function(m[1] + '\nreturn fpwbProbe;')();
const def = (k, v) => Object.defineProperty(globalThis, k,
  { configurable: true, writable: true, value: v });
const style = new Proxy({ removeProperty: () => {} },
  { get: (t, k) => (k in t ? t[k] : undefined), set: () => true });
def('window', globalThis);
def('document', {
  body: { style }, documentElement: {},
  createElement: () => ({ webkitEnterFullscreen: undefined }),
  createEvent: (k) => ({ type: k }),
});
def('CSS', { supports: () => false });
def('Element', function () {}); Element.prototype = {};
def('Document', function () {}); Document.prototype = {};
def('location', { href: 'http://10.0.0.2:8443/' });
def('isSecureContext', false);
def('devicePixelRatio', 2);
def('navigator', { userAgent: 'ua', platform: 'p', vendor: 'v', languages: ['zh-CN'],
                   hardwareConcurrency: 4, maxTouchPoints: 5 });
def('matchMedia', () => ({ matches: false }));
def('screen', { width: 834, height: 1210, availWidth: 834, availHeight: 1210,
                availLeft: 0, availTop: 0, colorDepth: 32, pixelDepth: 32,
                isExtended: false,
                orientation: { type: 'portrait-primary', angle: 90 } });
def('innerWidth', 834); def('innerHeight', 1078);
def('outerWidth', 834); def('outerHeight', 1210);
def('screenX', 0); def('screenY', 0); def('screenLeft', 0); def('screenTop', 0);
def('visualViewport', { width: 834, height: 1078, scale: 1, offsetTop: 0, offsetLeft: 0 });
def('performance', { memory: undefined });
def('addEventListener', () => {});
def('removeEventListener', () => {});
def('Notification', { permission: 'default', maxActions: 0 });
def('Worker', undefined);
if (process.argv[3] === 'poison') {
  // 模拟 JSC 非安全上下文：裸标识符连 typeof 都抛
  for (const n of ['DeviceOrientationEvent', 'DeviceMotionEvent']) {
    Object.defineProperty(globalThis, n, { configurable: true,
      get() { throw new ReferenceError("Can't find variable: " + n); } });
  }
} else {
  def('DeviceOrientationEvent', undefined);
  def('DeviceMotionEvent', undefined);
}
Promise.resolve(probe({ sensorMs: 10 }))
  .then((r) => console.log(JSON.stringify({
    parts: Object.keys(r.parts || {}),
    part_errors: r.part_errors,
    engine_present: 'engine' in (r.parts || {}),
    sensor_present: 'sensor' in (r.parts || {}),
  })))
  .catch((e) => console.log(JSON.stringify({fatal: e.name + ': ' + e.message})));
'''

    probe_path = Path(__file__).parent / "mobile_probe_js.py"
    with tempfile.TemporaryDirectory() as td:
        script = Path(td) / "parts_check.cjs"
        script.write_text(harness, encoding="utf-8")

        def run(mode: str) -> dict:
            out = subprocess.run([node, str(script), str(probe_path), mode],
                                 capture_output=True, text=True, timeout=60)
            return json.loads(out.stdout.strip() or "{}")

        poisoned = run("poison")
        absent = run("delete")

    check("构造器取值即抛时 collect() 不整份失败", "fatal" not in poisoned,
          detail=str(poisoned)[:240])
    check("失败段只落在 part_errors，其余段照常返回",
          set(poisoned.get("parts") or []) >= {"platform", "crios"},
          detail=str(poisoned)[:240])
    perrs = poisoned.get("part_errors") or {}
    check("engine 段的错误记进 part_errors",
          "DeviceMotionEvent" in str(perrs.get("engine") or ""), detail=str(perrs))
    check("sensor 段的错误记进 part_errors",
          "DeviceMotionEvent" in str(perrs.get("sensor") or ""), detail=str(perrs))
    check("失败的段不出现在 parts 里（不报半截读数）",
          "engine" not in (poisoned.get("parts") or [])
          and "sensor" not in (poisoned.get("parts") or []),
          detail=str(poisoned)[:240])
    # 普通缺席（V8 口径）不该被记成错误：哨兵读数仍要采到，供对拍区分
    # 「构造器缺席」与「采集崩了」。
    absent_errors = absent.get("part_errors") or {}
    check("构造器只是缺席（不抛）时不算采集错误",
          "engine" not in absent_errors and "sensor" not in absent_errors,
          detail=str(absent_errors))
    check("缺席时引擎/传感器段仍返回完整结构",
          absent.get("engine_present") is True and absent.get("sensor_present") is True,
          detail=str(absent)[:240])
    check("part_errors 永远存在（空对象，消费方不必判 undefined）",
          isinstance(absent.get("part_errors"), dict), detail=str(absent)[:240])


def test_probe_compare_part_errors() -> None:
    """对拍脚本必须把「整段没采到」挡在差异表之外，并单独喊出来。

    `scripts/mobile_probe_compare.py` 的差异表按路径平铺。某侧某段整段失败时
    （真机 HTTP 页面上没有传感器构造器就是这种情况），那段在上百条路径上都会
    变成「另一侧独有」——看起来像几十个真实缺口，实际一条都不是。§113 的
    修法把失败记进 `part_errors`，这里验证对拍端确实按它剔除并告警。
    """
    import importlib.util

    section("15. 对拍脚本：整段失败不许变成几百条假差异")

    path = Path(__file__).parent / "mobile_probe_compare.py"
    spec = importlib.util.spec_from_file_location("_probe_compare", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    sim = {"parts": {
        "main": {"userAgent": "UA", "screen": {"w": 834}},
        # 挑不在归一化表里的引擎面读数：fullscreen/video 一族本来就被
        # 归一化掉了，用它们测「剔除」会分不清是哪条规则起了作用。
        "engine": {"css": {"touchCallout": True, "overflowScrolling": True},
                   "sensors": {"doeCtor": "ok"}},
        "sensor": {"counts": {"motion": 0}},
    }}
    # 真机 engine 段整段炸了：parts 里没有它，part_errors 记了原因
    real = {"parts": {"main": {"userAgent": "UA", "screen": {"w": 834}},
                      "sensor": {"counts": {"motion": 0}}},
            "part_errors": {"engine": "ReferenceError: Can't find variable: DeviceMotionEvent"}}

    rows = mod.compare(sim, real)
    rejected = [r for r in rows if r["path"].startswith("parts.engine")]
    check("整段失败的那段不进差异表",
          not rejected, detail=str([r["path"] for r in rejected]))
    # 剔除只针对失败段：同一次对比里，健康段的真实差异必须仍在表里。
    # 挑两项不在归一化/已知表里的读数（`webdriver`、`css.touchCallout`），
    # 否则测的就不是「剔除范围」，而是「归一化是否生效」。
    sim2 = {"parts": dict(sim["parts"], main={"userAgent": "UA", "screen": {"w": 834},
                                              "webdriver": False}),
            "engine_extra": None}
    real2 = {"parts": dict(real["parts"], main={"userAgent": "UA", "screen": {"w": 834},
                                                "webdriver": True}),
             "part_errors": real["part_errors"]}
    rows2 = mod.compare(sim2, real2)
    check("健康段的真实差异仍被检出（剔除不是清空整张表）",
          any(r["path"] == "parts.main.webdriver" for r in rows2),
          detail=str([r["path"] for r in rows2]))
    check("同侧健康段之间的真实差异仍被检出",
          any(r["path"] == "parts.engine.css.touchCallout"
              for r in mod.compare(
                  {"parts": {"engine": {"css": {"touchCallout": True}}}},
                  {"parts": {"engine": {"css": {"touchCallout": False}}}})),
          detail="引擎面差异被吞掉了")

    warn = mod._part_errors_warning(sim, real)
    check("告警点名了是哪一侧哪一段",
          bool(warn) and "真机" in warn and "engine" in warn
          and "DeviceMotionEvent" in warn, detail=str(warn))
    check("两侧都没有段失败时不告警",
          mod._part_errors_warning(sim, {"parts": sim["parts"]}) is None)
    check("没有 part_errors 字段（旧产物）不炸",
          mod._part_errors({}) == {} and mod.compare(
              {"parts": {"main": {"a": 1}}}, {"parts": {"main": {"a": 1}}}) == [])


def main() -> None:
    print("移动端真实机型指纹库 —— 数据层测试")
    devices = test_library()
    test_android(devices)
    test_ios(devices)
    test_preset_determinism()
    test_generate_randomness(devices)
    test_engines_compat()
    test_api_model()
    test_mobile_identity_preserved()
    test_webkit_patch_surface()
    test_matrix_regen_audit()
    test_probe_sensor_guards()
    test_probe_part_isolation()
    test_probe_compare_part_errors()

    section(f"结果：{_PASS} 通过 / {_FAIL} 失败")
    if _FAIL:
        for name in _FAILURES:
            print(f"  ❌ {name}")
        sys.exit(1)
    print("✅ 全部通过")
    print("\n真机级运行期验证（需启动浏览器）:")
    print("  .venv/bin/python scripts/mobile_launch_verify.py android")
    print("  .venv/bin/python scripts/mobile_launch_verify.py ios")


if __name__ == "__main__":
    main()
