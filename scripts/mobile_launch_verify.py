#!/usr/bin/env python3
"""移动端环境真实启动验证（fp-chromium 内核 + CDP 移动仿真）

与 scripts/mobile_test.py（纯数据结构）和 scripts/test_mobile_end_to_end.py
（流程演示）不同，本脚本会**真实启动浏览器**并连接 CDP 读取页面内的实际值，
逐项核对移动端真实化仿真是否生效：

  1. UA / platform / maxTouchPoints / hardwareConcurrency 与存储指纹一致
  2. navigator.mobile 不存在（不伪造非标准属性）
  3. DPR / screen 为 CSS 逻辑像素；innerHeight == 首屏视口高度（浏览器 UI 占位）
  4. screen.colorDepth == 24（宿主 macOS 报告 30，属穿帮点）
  5. WebGL 非遮蔽厂商/渲染器 == 指纹中的真机 GPU 字符串
  6. Android：navigator.userAgentData（UA-CH）完整可用 + Sec-CH-UA* 请求头；
     architecture/bitness 恒为空字符串（Chromium 源码的 Android 手机端行为）
  7. Android：navigator.deviceMemory（上报桶）+ Battery API（数值一致）
  8. iOS Safari：navigator.userAgentData / connection 不存在，
     plugins 为 WHATWG 规定的 5 个 PDF 插件（MimeType 为 application/pdf、
     text/pdf，与 pdfViewerEnabled: true 自洽），navigator.standalone 存在且为 false，
     无 __gCrWeb / webkit.messageHandlers
  8b. iOS Chrome（CriOS）：UA 含 CriOS、__gCrWeb（windowId + 成员族）、
     webkit.messageHandlers、被改写的 history/print/scrollTo（toString 痕迹）
     均在文档起点生效；standalone 不存在；两口径均无 window.chrome
  9. navigator 上无 own-property 泄漏（JS 补丁改的是原型）
 10. WebGL readPixels 纯净：复刻 BrowserScan webglNoise「纯红三角形 R==A」
     探针，任何噪声像素（内核 canvas 伪装已关闭）即为失败
 11. speechSynthesis.getVoices() 为空列表（宿主 macOS 有上百个语音，
     是「Different operating systems」服务端判定的直接输入）
 12. WebGL getParameter(UNMASKED_RENDERER) 调用吞吐与原生同量级
     （复刻 BrowserScan E() 计时器，Z<=100；纯 JS 缓存返回会被判
     "WebGL exception"）
  13. 跨域 iframe（OOPIF）：platform/screen/DPR/GPU/触控/UA-CH 与主文档
      一致，且首个文档在脚本执行前即带补丁（文档起点取值校验）
  14. Dedicated Worker（页面内 + 跨域 iframe 内）：WorkerNavigator 的
      platform / deviceMemory / userAgentData 与主文档一致

用独立临时数据目录运行，不污染正式数据。

用法：
    .venv/bin/python scripts/mobile_launch_verify.py [android|ios] [generate|preset] [safari|chrome_ios]

环境变量（钉住随机抽签抽不到的分支）：
    VERIFY_DEVICE=机型名       钉住机型（如 'iPad mini 7'）
    VERIFY_OS_VERSION=版本     钉住系统版本（须在该机型版本池内，如 17.5.1）
    VERIFY_DESKTOP_MODE=0|1   钉住 iPadOS 桌面模式形态（缺省由生成器决定）
"""
import asyncio
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 必须在导入 app.config 之前重定位数据目录
os.environ["FPWB_HOME"] = tempfile.mkdtemp(prefix="fpwb_mobile_verify_")

from app import db
from app.config import ensure_dirs
from app.fingerprint_engine import create_fingerprint
from app.kernels.fp_chromium_kernel import is_available
from app.launcher import LaunchManager
from app.mobile_cdp_injector import (
    _parse_ios_version,
    derive_spec,
    sec_ch_headers,
)
from app.mobile_fingerprints import (
    _add_members, _ios_av1_capable, _IOS_PROTO_ORDER, _IOS_PROTO_ORDER_IPAD,
    _IOS_SW_GLOBAL_DROPS, _IOS_WORKER_GLOBAL_DROPS, _IOS_WORKER_NAV_PROTO,
    _worker_proto_order,
    find_device,
)


def _worker_probe_names() -> str:
    """F-227：Worker 原型序探针要回的构造器名单（JSON 字面量）。

    名单来自顺序表本身，所以「表里加一个构造器、探针忘了带」这类漏配不会
    发生；`self[name]` 取不到时探针回 null，与版本门控删掉全局的期望一致。
    """
    return json.dumps(sorted(_worker_proto_order()), ensure_ascii=False)


def _sw_probe_globals() -> str:
    """F-228：SW 探针要核对存在性/缺席的全局名（JSON 字面量）。

    只带 SW 独占差集表里的名字。表里的名字在专用 Worker 里多数是真机本来
    就有的接口，所以「在 SW 缺席」是这一条通道才成立的期望。
    """
    return json.dumps(sorted(_IOS_SW_GLOBAL_DROPS), ensure_ascii=False)


def _worker_global_drops() -> str:
    """F-239：专用 Worker 全局的删除表（`workerAdd.globalDrops`，32 名）。

    名单从表本身生成，不在 HTML 里手抄——上一轮的泄漏正是「表里 32 名、
    探针只测了 6 名」的盲区。与 `_IOS_REMOVE_WORKER_GLOBALS`（另 6 名，
    由 `platW` 单独覆盖）互不重叠。
    """
    return json.dumps(list(_IOS_WORKER_GLOBAL_DROPS), ensure_ascii=False)


# F-225：原型成员序批量探针。只回传顺序表里那些构造器的自有成员名——全量
# 无排序扫描约 390 KB，没必要。构造器取不到（版本门控删掉了全局）或
# prototype 为空时回 null，与「表里还有、版本上应缺席」的期望对齐。
PROTO_ORDER_PROBE_JS = """(names) => {
  const out = {};
  for (const n of names) {
    let v = null;
    try { v = window[n]; } catch (e) { out[n] = null; continue; }
    let p = null;
    try { p = v && v.prototype; } catch (e) { out[n] = null; continue; }
    if (!p) { out[n] = null; continue; }
    let pn = null;
    try { pn = Object.getOwnPropertyNames(p); } catch (e) {}
    out[n] = pn;
  }
  return out;
}"""

STATE_JS = """async () => {
    const nav = navigator;
    const nativeStr = (fn) => { try { return /\\[native code\\]/.test(Function.prototype.toString.call(fn)); } catch (e) { return false; } };
    const descOf = (proto, name) => { try { return Object.getOwnPropertyDescriptor(proto, name); } catch (e) { return null; } };
    const out = {
        url: location.href,
        userAgent: nav.userAgent,
        platform: nav.platform,
        maxTouchPoints: nav.maxTouchPoints,
        mobileProp: nav.mobile,
        hasMobileProp: 'mobile' in nav,
        vendor: nav.vendor,
        deviceMemory: nav.deviceMemory,
        hardwareConcurrency: nav.hardwareConcurrency,
        language: nav.language,
        languages: nav.languages,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        intlLocale: Intl.DateTimeFormat().resolvedOptions().locale,
        // ---- 伪造接收者防护 ----
        // 原生 DOM getter 由 C++ 实现，会校验接收者内部槽：在 Object.create(实例)
        // 上调用必须抛 TypeError: Illegal invocation。JS 模拟 getter 若忽略 this
        // 直接返回闭包值就被一眼看穿（检测报告「人工 JS 模拟对象」）。
        brandGuard: (function () {
            var bad = Object.create(navigator);
            var res = {};
            var names = ['userAgent', 'appVersion', 'platform', 'vendor',
                         'maxTouchPoints', 'deviceMemory', 'plugins', 'mimeTypes',
                         'pdfViewerEnabled'];
            for (var i = 0; i < names.length; i++) {
                var d = descOf(Navigator.prototype, names[i]);
                if (!d || typeof d.get !== 'function') { continue; }
                try { res[names[i]] = 'LEAK:' + String(d.get.call(bad)).slice(0, 20); }
                catch (e) { res[names[i]] = e.name + ':' + e.message; }
            }
            ['width', 'height', 'colorDepth'].forEach(function (p) {
                var d = descOf(Screen.prototype, p);
                if (!d || typeof d.get !== 'function') { return; }
                try { res['screen.' + p] = 'LEAK:' + String(d.get.call(Object.create(screen))).slice(0, 20); }
                catch (e) { res['screen.' + p] = e.name + ':' + e.message; }
            });
            ['devicePixelRatio', 'outerWidth', 'outerHeight'].forEach(function (p) {
                var d = Object.getOwnPropertyDescriptor(window, p);
                if (!d || typeof d.get !== 'function') { return; }
                try { res['window.' + p] = 'LEAK:' + String(d.get.call(Object.create(window))).slice(0, 20); }
                catch (e) { res['window.' + p] = e.name + ':' + e.message; }
            });
            // 方法同样校验接收者：原生 m.call({}) 亦抛 Illegal invocation。
            // 例外见 brandLenient（Blink 有少数方法不校验接收者，加校验反而出错）。
            [['Navigator.prototype', typeof Navigator !== 'undefined' ? Navigator.prototype : null, 'getBattery'],
             ['Document.prototype', typeof Document !== 'undefined' ? Document.prototype : null, 'createEvent'],
             ['SpeechSynthesis.prototype',
              typeof SpeechSynthesis !== 'undefined' ? SpeechSynthesis.prototype : null, 'getVoices']
            ].forEach(function (t) {
                var fn = t[1] && t[1][t[2]];
                if (typeof fn !== 'function') { return; }
                try { res['fn.' + t[2]] = 'LEAK'; fn.call(Object.create({}), 'x'); }
                catch (e) { res['fn.' + t[2]] = e.name + ':' + e.message; }
            });
            return res;
        })(),
        // 原生不校验接收者的方法：必须保持同样的「宽松」行为
        brandLenient: (function () {
            var P = typeof MediaDevices !== 'undefined' ? MediaDevices.prototype : null;
            var fn = P && P.enumerateDevices;
            if (typeof fn !== 'function') { return { enumerateDevices: 'absent' }; }
            try { fn.call(Object.create({})); return { enumerateDevices: 'lenient' }; }
            catch (e) { return { enumerateDevices: e.name + ':' + e.message }; }
        })(),
        uaData: 'ABSENT',
        uaDataHigh: null,
        battery: null,
        // F-163：状态面探针。`document.fonts.check()` 对任意族名都可能返回
        // true（Blink 既有行为），因此这里走真正有区分度的
        // `FontFace(local()).load()`，同时记录 status 与是否能取得常见字形。
        fontLocal: await (async () => {
            const names = ['Helvetica Neue', 'Luminari', 'PingFang HK Light',
                           'Menlo', 'Roboto', 'Noto Sans'];
            const out = [];
            const canvas = document.createElement('canvas');
            const ctx = canvas.getContext('2d');
            const measure = (family) => {
                if (!ctx) return null;
                ctx.font = '40px ' + family + ', monospace';
                return Math.round(ctx.measureText('iiiiiiiiii').width * 100) / 100;
            };
            const baseline = measure('monospace');
            for (let i = 0; i < names.length; i++) {
                const name = names[i];
                try {
                    const family = '__fp_probe_' + i + '__';
                    const face = new FontFace(family,
                                              'local("' + name + '")');
                    const before = face.status;
                    let loaded = false;
                    let error = null;
                    try { await face.load(); loaded = true; }
                    catch (e) { error = e && e.name ? e.name : String(e); }
                    try { document.fonts.add(face); } catch (e) {}
                    // The placeholder face is limited to U+10FFFF and has no
                    // Latin glyphs, so blocked host fonts must fall back to
                    // the same generic baseline rather than change the width.
                    const width = measure('"' + family + '"');
                    out.push({name, before, after: face.status, loaded, error,
                              width, baseline, widthMatches: width === baseline});
                    try { document.fonts.delete(face); } catch (e) {}
                } catch (e) {
                    out.push({name, before: 'construct-error', after: 'error',
                              loaded: false, error: e && e.name ? e.name : String(e),
                              width: null, baseline, widthMatches: false});
                }
            }
            return out;
        })(),
        hasGetBattery: typeof nav.getBattery === 'function',
        hasConnection: 'connection' in nav,
        hasPdfViewer: 'pdfViewerEnabled' in nav,
        hasStandalone: 'standalone' in nav,
        standalone: nav.standalone,
        // ---- iOS Chrome（CriOS）检测面（报告 §4.4 / 补丁方案 §2.3）----
        hasGCrWeb: typeof window.__gCrWeb !== 'undefined',
        gCrWebWindowId: (window.__gCrWeb && window.__gCrWeb.windowId) || null,
        gCrWebKeys: window.__gCrWeb ? Object.keys(window.__gCrWeb) : [],
        hasWK: !!(window.webkit && window.webkit.messageHandlers),
        wkHandlers: window.webkit && window.webkit.messageHandlers
            ? Object.keys(window.webkit.messageHandlers) : [],
        // 只具名 getter 语义：通道名可读不可枚举（supportedPropertyNames 为空）
        wkHandlerOwn: window.webkit && window.webkit.messageHandlers
            ? Object.getOwnPropertyNames(window.webkit.messageHandlers) : [],
        wkHandlerIn: !!(window.webkit && window.webkit.messageHandlers
            && ('crwebinvoke' in window.webkit.messageHandlers)),
        wkHandlerUnknown: (function () {
            var mh = window.webkit && window.webkit.messageHandlers;
            if (!mh) { return null; }
            try { return typeof mh.__no_such_handler__; } catch (e) { return 'throw:' + e.name; }
        })(),
        wkHandlerDesc: (function () {
            var mh = window.webkit && window.webkit.messageHandlers;
            if (!mh) { return null; }
            var d = Object.getOwnPropertyDescriptor(mh, 'crwebinvoke');
            return d ? [d.writable, d.enumerable, d.configurable] : null;
        })(),
        wkBuffersTag: (window.webkit && window.webkit.buffers)
            ? Object.prototype.toString.call(window.webkit.buffers) : null,
        wkBuffersCtorName: (function () {
            var b = window.webkit && window.webkit.buffers;
            if (!b) { return null; }
            var p = Object.getPrototypeOf(b);
            return (p && p.constructor) ? p.constructor.name : null;
        })(),
        wkBuffersGlobal: typeof window.WebKitBufferNamespace,
        historyPatched: /invokeOnHost/.test(String(window.history.pushState)),
        printPatched: /invokeOnHost/.test(String(window.print)),
        scrollPatched: /setWebViewScrollViewIsDragging/.test(String(window.scrollTo)),
        // 内核 152 起 window.chrome 是 own + configurable:true，文档起点整条
        // `delete` 即 `'chrome' in window === false`（真机 Safari 形态）。删干净
        // 后 creepjs 的 hasBadChromeRuntime 守卫在第一支短路，不会像「值改成
        // undefined」那样对 undefined 取 `in` 抛 TypeError 击穿 getHeadlessFeatures。
        hasChromeObj: 'chrome' in window,
        chromeHasRuntime: (function () {
            try { return typeof window.chrome === 'object' && window.chrome !== null
                && 'runtime' in window.chrome; } catch (e) { return 'ERR'; }
        })(),
        isCriOS: /CriOS\\/[\\d.]+/.test(nav.userAgent),
        paymentRequest: String(window.PaymentRequest || ''),
        pluginsLen: nav.plugins.length,
        mimeTypesLen: nav.mimeTypes.length,
        // ---- 插件面细节（WHATWG PDF viewing support 的强制定值）----
        // 名录、顺序、以及「哪些键在实例上、哪些在原型上」都要原样取回：
        // 用普通数组冒充 PluginArray 时自有键会多出 name/filename 之类。
        pluginNames: Array.from(nav.plugins, function (p) { return p.name; }),
        mimeTypeList: Array.from(nav.mimeTypes, function (m) { return m.type; }),
        pluginOwnKeys: Object.getOwnPropertyNames(nav.plugins),
        plugin0OwnKeys: nav.plugins.length
            ? Object.getOwnPropertyNames(nav.plugins[0]) : null,
        pluginArrayTag: Object.prototype.toString.call(nav.plugins),
        plugin0Tag: nav.plugins.length
            ? Object.prototype.toString.call(nav.plugins[0]) : null,
        mimeEnabledIsPlugin: nav.mimeTypes.length > 0 && nav.plugins.length > 0
            ? nav.mimeTypes[0].enabledPlugin === nav.plugins[0] : null,
        dpr: window.devicePixelRatio,
        screenW: screen.width, screenH: screen.height,
        colorDepth: screen.colorDepth, pixelDepth: screen.pixelDepth,
        innerW: innerWidth, innerH: innerHeight,
        outerW: outerWidth, outerH: outerHeight,
        touchEvents: 'ontouchstart' in window,
        // ---- 平台属性面：桌面 Chromium 独有 API 的保留/抹除校验 ----
        hasSerial: 'serial' in nav,
        hasUsb: 'usb' in nav,
        hasHid: 'hid' in nav,
        hasBluetooth: 'bluetooth' in nav,
        hasKeyboard: 'keyboard' in nav,
        hasMidiAccess: typeof nav.requestMIDIAccess === 'function',
        hasPresentation: 'presentation' in nav,
        hasRelatedApps: typeof nav.getInstalledRelatedApps === 'function',
        // F-87：无手柄时真机 WebKit 返回 []（length 0），Blink 固定 4 槽位。
        gamepads: (function () {
            try {
                var g = nav.getGamepads();
                return [Array.isArray(g), g.length,
                        Array.prototype.map.call(g, function (x) {
                            return x === null ? 'null' : typeof x; })[0] || null,
                        nav.getGamepads.length];
            } catch (e) { return 'err'; }
        })(),
        hasVibrate: typeof nav.vibrate === 'function',
        // F-92：iOS 无 Gamepad 震动扩展（WebKit 开关默认 false）
        gamepadVibActuator: (typeof Gamepad === 'undefined')
            ? false : ('vibrationActuator' in Gamepad.prototype),
        hasOpenFilePicker: typeof window.showOpenFilePicker === 'function',
        hasPerfMemory: typeof performance.memory !== 'undefined',
        // ---- F-04 / F-05 / F-08 / F-09 / F-10：桌面 Chromium 残留面 ----
        hasDoNotTrack: 'doNotTrack' in nav,
        hasScheduling: 'scheduling' in nav,
        hasStorageBuckets: 'storageBuckets' in nav,
        hasWco: 'windowControlsOverlay' in nav,
        // 反向保留：iOS 真机存在的成员不得误删
        // F-90：setAppBadge/clearAppBadge 由 AppBadgeEnabled 门控，iOS 默认关，
        // 普通浏览上下文缺席（Android 侧 setAppBadge 亦缺席，见 F-78）。
        hasSetAppBadge: typeof nav.setAppBadge === 'function',
        hasClearAppBadge: typeof nav.clearAppBadge === 'function',
        hasDevicePosture: 'devicePosture' in nav,
        gExternal: typeof window.External,
        gInputDeviceCaps: typeof window.InputDeviceCapabilities,
        gStyleMedia: typeof window.styleMedia,
        gCrashReport: typeof window.crashReport,
        gViewport: typeof window.viewport,
        gCredentialless: typeof window.credentialless,
        gUAData: typeof window.NavigatorUAData,
        gNetworkInfo: typeof window.NetworkInformation,
        gBackgroundFetch: typeof window.BackgroundFetchManager,
        gSyncManager: typeof window.SyncManager,
        gBeforeInstall: typeof window.BeforeInstallPromptEvent,
        gWco: typeof window.WindowControlsOverlay,
        gIdleCb: typeof window.requestIdleCallback,
        gEditContext: typeof window.EditContext,
        gSanitizer: typeof window.Sanitizer,
        gLaunchQueue: typeof window.LaunchQueue,
        gSuppressedError: typeof window.SuppressedError,
        gDisposableStack: typeof window.DisposableStack,
        gWebSocketError: typeof window.WebSocketError,
        gWebkitMediaStream: typeof window.webkitMediaStream,
        gWebkitRTCPeer: typeof window.webkitRTCPeerConnection,
        gWebkitSpeechGrammar: typeof window.webkitSpeechGrammar,
        // 反向保留：iOS 真机支持的接口对象
        gBarcodeDetector: typeof window.BarcodeDetector,
        gPaymentRequest: typeof window.PaymentRequest,
        gSpeechRecognition: typeof window.SpeechRecognition,
        gTrackProcessor: typeof window.MediaStreamTrackProcessor,
        gDigitalCredential: typeof window.DigitalCredential,
        gDevicePostureCtor: typeof window.DevicePosture,
        // WebAuthn 平台认证器：内核无生物识别硬件时 uvpaa 恒 false，真机
        // Android（有屏幕锁）恒 true。Google 注册页读它判「能否同设备验证」，
        // false 会直接要求跨设备验证。由 CDP 虚拟平台认证器补齐（注入层
        // WebAuthn.addVirtualAuthenticator）。同步采样点只能读同步值，两个
        // Promise 结果在外部 probe 里 await 后回填。
        uvpaaFn: typeof (window.PublicKeyCredential
            && window.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable),
        uvpaaOwn: (window.PublicKeyCredential
            && window.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable)
            ? Object.getOwnPropertyNames(
                window.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable).sort()
            : null,
        uvpaaSrc: (window.PublicKeyCredential
            && window.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable)
            ? String(window.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable)
            : null,
        condMediationFn: typeof (window.PublicKeyCredential
            && window.PublicKeyCredential.isConditionalMediationAvailable),
        // F-82：WebGPU 整族按 iOS 版本门控（BCD safari_ios=26）。抽样三类：
        // navigator 成员、接口对象、常量命名空间；再给一个整族在册计数。
        hasNavigatorGpu: 'gpu' in nav,
        gGPU: typeof window.GPU,
        gGPUAdapter: typeof window.GPUAdapter,
        gGPUCanvasContext: typeof window.GPUCanvasContext,
        gGPUBufferUsage: typeof window.GPUBufferUsage,
        gpuFamilyCount: (function () {
            var ns = ["GPU", "GPUAdapter", "GPUAdapterInfo", "GPUBindGroup",
                "GPUBindGroupLayout", "GPUBuffer", "GPUBufferUsage",
                "GPUCanvasContext", "GPUColorWrite", "GPUCommandBuffer",
                "GPUCommandEncoder", "GPUCompilationInfo", "GPUCompilationMessage",
                "GPUComputePassEncoder", "GPUComputePipeline", "GPUDevice",
                "GPUDeviceLostInfo", "GPUExternalTexture", "GPUInternalError",
                "GPUMapMode", "GPUOutOfMemoryError", "GPUPipelineError",
                "GPUPipelineLayout", "GPUQuerySet", "GPUQueue", "GPURenderBundle",
                "GPURenderBundleEncoder", "GPURenderPassEncoder", "GPURenderPipeline",
                "GPUSampler", "GPUShaderModule", "GPUShaderStage",
                "GPUSupportedFeatures", "GPUSupportedLimits", "GPUTexture",
                "GPUTextureUsage", "GPUTextureView", "GPUUncapturedErrorEvent",
                "GPUValidationError", "WGSLLanguageFeatures"];
            var n = 0;
            for (var i = 0; i < ns.length; i++) { if (typeof window[ns[i]] !== 'undefined') { n++; } }
            return n;
        })(),
        // F-85 余量族（WebTransport / Trusted Types / Navigation / WebCodecs
        // 音频侧 / CSS Position-Try / Streams BYOB / CSS descriptor globals /
        // 单丁）——全部 BCD 26.x。
        gated26: (function () {
            var ns = ["WebTransport", "WebTransportBidirectionalStream",
                "WebTransportDatagramDuplexStream", "WebTransportError",
                "TrustedHTML", "TrustedScript", "TrustedScriptURL",
                "TrustedTypePolicy", "TrustedTypePolicyFactory", "trustedTypes",
                "Navigation", "NavigateEvent", "NavigationActivation",
                "NavigationCurrentEntryChangeEvent", "NavigationDestination",
                "NavigationHistoryEntry", "NavigationTransition", "navigation",
                "AudioData", "AudioDecoder", "AudioEncoder", "EncodedAudioChunk",
                "CSSPositionTryDescriptors", "CSSPositionTryRule",
                "ReadableByteStreamController", "ReadableStreamBYOBReader",
                "ReadableStreamBYOBRequest", "CaretPosition", "CommandEvent",
                "EventCounts", "FileSystemWritableFileStream",
                "LargestContentfulPaint", "Origin", "PerformanceEventTiming",
                "ScrollTimeline", "URLPattern", "ViewTimeline",
                "CSSFontFaceDescriptors", "CSSPageDescriptors",
                "CSSStyleProperties",
                "WebTransportDatagramsWritable", "WebTransportReceiveStream",
                "WebTransportSendStream", "WebTransportSendGroup"];
            var out = {};
            for (var i = 0; i < ns.length; i++) {
                out[ns[i]] = typeof window[ns[i]];
            }
            return out;
        })(),
        // ---- F-40 / F-49 / F-51 / F-52 / F-55 / F-56：对象子属性与返回值面 ----
        mdGdm: typeof (navigator.mediaDevices || {}).getDisplayMedia,
        paintWorklet: typeof (window.CSS && CSS.paintWorklet),
        selectShowPicker: typeof HTMLSelectElement.prototype.showPicker,
        inputShowPicker: typeof HTMLInputElement.prototype.showPicker,
        canvasWebp: (function () {
            try {
                var c = document.createElement('canvas');
                c.width = 8; c.height = 8;
                return c.toDataURL('image/webp').slice(0, 16);
            } catch (e) { return 'err'; }
        })(),
        canvasAvif: (function () {
            try {
                var c = document.createElement('canvas');
                c.width = 8; c.height = 8;
                return c.toDataURL('image/avif').slice(0, 16);
            } catch (e) { return 'err'; }
        })(),
        mrWebm: MediaRecorder.isTypeSupported('video/webm'),
        mrVp8: MediaRecorder.isTypeSupported('video/webm;codecs=vp8'),
        mrVp9Opus: MediaRecorder.isTypeSupported('video/webm;codecs=vp9,opus'),
        mrWebmH264: MediaRecorder.isTypeSupported('video/webm;codecs=h264'),
        mrMp4: MediaRecorder.isTypeSupported('video/mp4'),
        ctx2dAttrs: (function () {
            try {
                var c = document.createElement('canvas');
                return Object.keys(c.getContext('2d').getContextAttributes()).sort();
            } catch (e) { return null; }
        })(),
        // ---- F-58 / F-59 / F-60 / F-61：事件 legacy 面与命令面 ----
        uiEventProto: Object.getOwnPropertyNames(UIEvent.prototype).sort(),
        uiPageX: (function () {
            try { return 'pageX' in new UIEvent('x'); } catch (e) { return null; }
        })(),
        animHasAnimation: (function () {
            try { return 'animation' in new AnimationEvent('x'); } catch (e) { return null; }
        })(),
        transHasAnimation: (function () {
            try { return 'animation' in new TransitionEvent('x'); } catch (e) { return null; }
        })(),
        execCopyNoSel: (function () {
            try { return document.execCommand('copy'); } catch (e) { return null; }
        })(),
        acStateNoGesture: (function () {
            try {
                var C = window.AudioContext || window.webkitAudioContext;
                return C ? new C().state : null;
            } catch (e) { return 'err'; }
        })(),
        qcsPaste: document.queryCommandSupported('paste'),
        // ---- F-43：zh/ja 排版口径（星期空格 / 时区名空格 / dayPeriod）----
        intlZh: (function () {
            try {
                var tz = 'America/Los_Angeles';
                // 固定 UTC 时刻：断言不随宿主时区漂移
                var d = new Date(Date.UTC(2026, 9, 20, 6, 5, 9)); // 23:05 LA
                var mk = function (loc, o) {
                    return new Intl.DateTimeFormat(loc,
                        Object.assign({ timeZone: tz }, o));
                };
                var full = mk('zh-CN', { dateStyle: 'full', timeStyle: 'full' });
                var dateFull = mk('zh-CN', { dateStyle: 'full' });
                var timeFull = mk('zh-CN', { timeStyle: 'full' });
                var h12 = mk('zh-CN', { dateStyle: 'full', timeStyle: 'full',
                                        hour12: true });
                var out = {
                    full: full.format(d),
                    dateFull: dateFull.format(d),
                    timeFull: timeFull.format(d),
                    h12: h12.format(d),
                    tls: d.toLocaleString('zh-CN',
                        { timeZone: tz, dateStyle: 'full', timeStyle: 'full' }),
                    join: full.format(d) === full.formatToParts(d)
                        .map(function (p) { return p.value; }).join(''),
                    tldErr: (function () {
                        try {
                            d.toLocaleDateString('zh-CN',
                                { timeZone: tz, timeStyle: 'full' });
                            return false;
                        } catch (e) { return e instanceof TypeError; }
                    })(),
                    fmtGetter: typeof Object.getOwnPropertyDescriptor(
                        Intl.DateTimeFormat.prototype, 'format').get,
                    fmtIsFn: typeof full.format,
                    fmtLen: full.format.length,
                };
                // 各 locale 的星期空格口径（真机 WebKit）
                out.locales = {};
                ['zh-CN', 'zh-Hans-CN', 'zh-SG', 'zh-HK', 'zh-MO', 'zh-TW',
                 'zh-Hant', 'zh-Hant-HK', 'ja-JP'].forEach(function (loc) {
                    out.locales[loc] = {
                        dateFull: mk(loc, { dateStyle: 'full' }).format(d),
                        exp: mk(loc, { year: 'numeric', month: 'long',
                                       day: 'numeric', weekday: 'long' })
                            .format(d),
                        dy: mk(loc, { day: 'numeric', weekday: 'long' })
                            .format(d),
                        narrow: mk(loc, { year: 'numeric', month: 'long',
                                          day: 'numeric', weekday: 'narrow' })
                            .format(d),
                        // 时区名位置：显式 timeZoneName 时真机把名字提到
                        // 时刻之前（港澳台繁），dateStyle 路径只有台繁提
                        tzExp: mk(loc, { hour: 'numeric', minute: '2-digit',
                                         timeZoneName: 'short' }).format(d),
                        tzStyle: mk(loc, { dateStyle: 'full',
                                           timeStyle: 'full' }).format(d),
                    };
                });
                // 日文：带分钟时星期前置，12 小时制里 12 时写作「0 时」
                out.ja = {
                    reorder: mk('ja-JP', { weekday: 'long', hour: 'numeric',
                                           minute: '2-digit' }).format(d),
                    zero: mk('ja-JP', { hour: 'numeric', hour12: true })
                        .format(new Date(Date.UTC(2026, 9, 20, 19, 5, 9))),
                };
                // 简-SG（新马）默认 12 小时制，且时区名后无空格
                out.sg = {
                    full: mk('zh-SG', { dateStyle: 'full', timeStyle: 'full' })
                        .format(d),
                    week: mk('zh-SG', { weekday: 'long', hour: 'numeric',
                                        minute: '2-digit' }).format(d),
                };
                // 逐时 dayPeriod（本地小时 → 真机分区值）
                out.dpHours = {};
                var f24 = new Intl.DateTimeFormat('en-US', {
                    timeZone: tz, hour: '2-digit', hourCycle: 'h23' });
                ['zh-CN', 'zh-TW', 'zh-HK'].forEach(function (loc) {
                    var f = mk(loc, { hour: 'numeric', minute: '2-digit',
                                      hour12: true });
                    var rows = [];
                    for (var u = 0; u < 48; u++) {
                        var dd = new Date(Date.UTC(2026, 9, 19, 0, u * 30, 9));
                        var lh = parseInt(f24.format(dd), 10);
                        if (rows[lh]) { continue; }
                        rows[lh] = f.format(dd).replace(/[0-9:]/g, '');
                    }
                    out.dpHours[loc] = rows;
                });
                // formatRange 两端各自取 dayPeriod（不含时区名：区间模板
                // 的分隔符与时区名位置是另一套 CLDR 数据，不属于本项）
                var a = new Date(Date.UTC(2026, 9, 20, 6, 5, 9));
                var b = new Date(Date.UTC(2026, 9, 20, 18, 5, 9));
                var rf = mk('zh-CN', { hour: 'numeric', minute: '2-digit',
                                       hour12: true });
                out.range = rf.formatRange(a, b);
                out.rangeJoin = out.range === rf.formatRangeToParts(a, b)
                    .map(function (p) { return p.value; }).join('');
                // 非 zh/ja 不受影响（CLDR 数据差异不属于本项）
                out.en = mk('en-US', { dateStyle: 'full', timeStyle: 'full' })
                    .format(d);
                return out;
            } catch (e) { return 'ERR:' + e; }
        })(),
        // ---- F-48：visualViewport 与 innerHeight 的关系 ----
        innerH: window.innerHeight,
        vvH: (window.visualViewport ? window.visualViewport.height : null),
        // ---- F-46 / F-47：控件 UA 样式表计算值 ----
        uaFormStyles: (function () {
            try {
                var host = document.createElement('div');
                host.style.cssText = 'position:fixed;left:-9999px;top:0';
                document.body.appendChild(host);
                var out = {};
                ['textarea', 'input', 'select', 'button'].forEach(function (t) {
                    var el = document.createElement(t);
                    if (t === 'input') { el.type = 'text'; }
                    host.appendChild(el);
                    var cs = getComputedStyle(el);
                    out[t] = {
                        fontFamily: cs.fontFamily,
                        fontSize: cs.fontSize,
                        overflow: cs.overflow,
                        userSelect: cs.getPropertyValue('-webkit-user-select')
                            || cs.userSelect,
                        height: cs.height,
                    };
                });
                out.bodyUserSelect = getComputedStyle(document.body)
                    .getPropertyValue('-webkit-user-select')
                    || getComputedStyle(document.body).userSelect;
                return out;
            } catch (e) { return null; }
        })(),
        evSearch: 'onsearch' in window,
        evContextLost: 'oncontextlost' in window,
        evContextRestored: 'oncontextrestored' in window,
        evBeforeInstall: 'onbeforeinstallprompt' in window,
        evAppInstalled: 'onappinstalled' in window,
        docWebkitHidden: 'webkitHidden' in document,
        docWebkitVisibility: 'webkitVisibilityState' in document,
        screenIsExtended: 'isExtended' in screen,
        pdfViewerValue: nav.pdfViewerEnabled,
        connTypeIn: !!(nav.connection && ('type' in nav.connection)),
        connType: (nav.connection && ('type' in nav.connection)) ? nav.connection.type : null,
        // ---- NetworkInformation 值域（P2-6）：downlinkMax 与 ontypechange ----
        connDownlinkMax: (nav.connection && ('downlinkMax' in nav.connection))
            ? nav.connection.downlinkMax : '<absent>',
        connDownlinkMaxType: (nav.connection && ('downlinkMax' in nav.connection))
            ? typeof nav.connection.downlinkMax : '<absent>',
        connOnTypeIn: !!(nav.connection && ('ontypechange' in nav.connection)),
        connOnTypeDefault: (nav.connection && ('ontypechange' in nav.connection))
            ? nav.connection.ontypechange : '<absent>',
        connOnTypeDesc: (function () {
            if (!nav.connection || !('ontypechange' in nav.connection)) { return null; }
            var d = Object.getOwnPropertyDescriptor(NetworkInformation.prototype, 'ontypechange');
            return d ? {get: !!d.get, set: !!d.set, enum: d.enumerable, cfg: d.configurable} : null;
        })(),
        connOnTypeRoundTrip: (function () {
            if (!nav.connection || !('ontypechange' in nav.connection)) { return null; }
            var fn = function () {};
            try {
                nav.connection.ontypechange = fn;
                var ok = nav.connection.ontypechange === fn;
                nav.connection.ontypechange = null;
                return ok && nav.connection.ontypechange === null;
            } catch (e) { return false; }
        })(),
        // ---- 媒体编解码能力表（P1-3）：ogg/webm 按 iOS 版本门控，HEVC 走 hvc1 ----
        canPlay: (function () {
            var a = document.createElement('audio');
            var v = document.createElement('video');
            var probe = function (t) {
                // 用 indexOf 代替正则：本字符串非 raw，反斜杠转义会触发
                // SyntaxWarning（JS 侧语义相同）
                try { return (t.indexOf('audio/') === 0 ? a : v).canPlayType(t); }
                catch (e) { return 'ERR'; }
            };
            return {
                ogg: probe('audio/ogg'),
                oggVorbis: probe('audio/ogg; codecs="vorbis"'),
                oggOpus: probe('audio/ogg; codecs="opus"'),
                webm: probe('video/webm'),
                webmVp8: probe('video/webm; codecs="vp8"'),
                webmVp9: probe('video/webm; codecs="vp09.00.10.08"'),
                videoOgg: probe('video/ogg'),
                hvc1: probe('video/mp4; codecs="hvc1"'),
                hvc1Full: probe('video/mp4; codecs="hvc1.1.6.L93.B0"'),
                hev1: probe('video/mp4; codecs="hev1"'),
                mp4Avc: probe('video/mp4; codecs="avc1.42E01E"'),
                upperCase: probe('AUDIO/OGG; CODECS="Vorbis"'),
                native: nativeStr(HTMLMediaElement.prototype.canPlayType),
                length: HTMLMediaElement.prototype.canPlayType.length,
                illegal: (function () {
                    try { HTMLMediaElement.prototype.canPlayType.call({}, 'audio/mp4'); return 'no-throw'; }
                    catch (e) { return e.name; }
                })(),
            };
        })(),
        // ---- F-130 / F-134：ManagedMediaSource 静态 isTypeSupported ----
        mms: (function () {
            var C = window.ManagedMediaSource;
            if (typeof C !== 'function') { return {absent: true}; }
            var d = Object.getOwnPropertyDescriptor(C, 'isTypeSupported');
            var out = {
                absent: false,
                type: typeof C.isTypeSupported,
                own: !!d,
                desc: d ? [d.enumerable, d.configurable, d.writable, typeof d.value] : null,
                length: (typeof C.isTypeSupported === 'function') ? C.isTypeSupported.length : null,
                native: (typeof C.isTypeSupported === 'function') ? nativeStr(C.isTypeSupported) : null,
                inheritsMS: Object.getPrototypeOf(C) === window.MediaSource,
            };
            if (typeof C.isTypeSupported !== 'function') { return out; }
            var probe = function (t) {
                try { return C.isTypeSupported(t); } catch (e) { return 'ERR:' + e.name; }
            };
            out.cases = {
                mp4: probe('video/mp4'),
                mp4Codecs: probe('video/mp4; codecs="avc1.42E01E"'),
                audioMp4: probe('audio/mp4'),
                mp2t: probe('video/mp2t'),
                webm: probe('video/webm'),
                webmVp9: probe('video/webm; codecs="vp9"'),
                audioWebm: probe('audio/webm'),
                // Ogg 走 AVFoundation 动态项（大小写敏感）：iOS 18.4 起才进表
                ogg: probe('audio/ogg'),
                mkv: probe('video/x-matroska'),
                upper: probe('VIDEO/MP4'),
                spaces: probe('  video/mp4  '),
                // F-142 验收串（清单 §46）：MediaSource 与 ManagedMediaSource
                // 同表，逐条固定 ledger 里点名的取值。
                webmVp8: probe('video/webm;codecs=vp8'),
                webmVp9NoQ: probe('video/webm;codecs=vp9'),
                webmVp9Full: probe('video/webm;codecs="vp09.00.10.08"'),
                webmOpus: probe('audio/webm;codecs="opus"'),
                mp4Dovi: probe('video/mp4;codecs="dvh1.05.06"'),
                mp4Opus: probe('audio/mp4;codecs="opus"'),
                mp4Flac: probe('audio/mp4;codecs="flac"'),
                mp4Av1: probe('video/mp4;codecs="av01.0.05M.08"'),
            };
            try { C.isTypeSupported(); out.noArg = 'no-throw'; }
            catch (e) { out.noArg = e.name + ':' + e.message; }
            out.undef = probe(undefined);
            out.nul = probe(null);
            // 与 MediaSource 同源：同一串两面必须一致
            out.msMp4 = MediaSource.isTypeSupported('video/mp4');
            out.msWebm = MediaSource.isTypeSupported('video/webm');
            // F-142：MediaSource 是**另一个**自有静态（真机实测两者
            // 各自 length 1、函数不校验 this），必须单独包装、单独验收。
            out.msCases = {
                webmVp9: (function () {
                    try { return MediaSource.isTypeSupported('video/webm;codecs=vp9'); }
                    catch (e) { return 'ERR:' + e.name; }
                })(),
                webmVp8: MediaSource.isTypeSupported('video/webm;codecs=vp8'),
                webmOpus: MediaSource.isTypeSupported('audio/webm;codecs="opus"'),
                ogg: MediaSource.isTypeSupported('audio/ogg'),
                // F-123：MSE 的 av01 与 canPlayType 面同步跟随机型能力位
                mp4Av1: MediaSource.isTypeSupported('video/mp4;codecs="av01.0.05M.08"'),
                noArg: (function () {
                    try { MediaSource.isTypeSupported(); return 'no-throw'; }
                    catch (e) { return e.name + ':' + e.message; }
                })(),
            };
            out.msLen = MediaSource.isTypeSupported.length;
            out.msNative = nativeStr(MediaSource.isTypeSupported);
            return out;
        })(),
        // ---- WebGL 参数上限与扩展集（P2-1）：桌面专属扩展必须缺席 ----
        webglSurface: (function () {
            var o = {extCount: null, exts: null, limits: {}, getExtS3tc: null,
                     getExtCaseInsensitive: null, unknownEnum: '<n/a>',
                     getParamLength: null, badReceiver: null};
            try {
                var g = document.createElement('canvas').getContext('webgl');
                if (!g) { return o; }
                var exts = g.getSupportedExtensions() || [];
                o.extCount = exts.length;
                o.exts = exts;
                o.getExtS3tc = g.getExtension('WEBGL_compressed_texture_s3tc');
                o.getExtCaseInsensitive = g.getExtension('webgl_compressed_texture_S3TC');
                o.getExtS3tcBool = !!o.getExtS3tc;
                o.getExtCaseInsensitiveBool = !!o.getExtCaseInsensitive;
                o.getExtAstc = !!g.getExtension('WEBGL_compressed_texture_astc');
                o.getExtPvrtc = !!g.getExtension('WEBKIT_WEBGL_compressed_texture_pvrtc');
                try {
                    var pv = g.getExtension('WEBKIT_WEBGL_compressed_texture_pvrtc');
                    o.pvrtcConst = pv ? pv.COMPRESSED_RGBA_PVRTC_4BPPV1_IMG : null;
                } catch (e) { o.pvrtcConst = 'ERR'; }
                o.hasTimerQuery = exts.some(function (x) { return /disjoint_timer_query/i.test(x); });
                o.glVersion = g.getParameter(g.VERSION);
                o.glSL = g.getParameter(g.SHADING_LANGUAGE_VERSION);
                o.ctxAttrs = Object.keys(g.getContextAttributes()).sort();
                var P = function (n) {
                    try { var v = g.getParameter(g[n]); return (v && v.length !== undefined) ? Array.from(v) : v; }
                    catch (e) { return 'ERR'; }
                };
                ['MAX_TEXTURE_SIZE', 'MAX_RENDERBUFFER_SIZE', 'MAX_VIEWPORT_DIMS',
                 'MAX_VERTEX_ATTRIBS', 'ALIASED_POINT_SIZE_RANGE'].forEach(function (n) {
                    o.limits[n] = P(n);
                });
                o.unknownEnum = g.getParameter(0x1234);
                o.getParamLength = WebGLRenderingContext.prototype.getParameter.length;
                o.getExtListLength = WebGLRenderingContext.prototype.getSupportedExtensions.length;
                o.badReceiver = (function () {
                    try { WebGLRenderingContext.prototype.getParameter.call({}, 3379); return 'no-throw'; }
                    catch (e) { return e.name; }
                })();
                var g2 = document.createElement('canvas').getContext('webgl2');
                if (g2) {
                    var e2 = g2.getSupportedExtensions() || [];
                    o.gl2ExtCount = e2.length;
                    o.gl2HasS3tc = e2.some(function (x) { return /s3tc/i.test(x); });
                    o.gl2HasTimer = e2.some(function (x) { return /disjoint_timer_query/i.test(x); });
                    o.gl2Version = g2.getParameter(g2.VERSION);
                    o.gl2SL = g2.getParameter(g2.SHADING_LANGUAGE_VERSION);
                }
            } catch (e) { o.error = String(e); }
            return o;
        })(),
        // ---- iOS WebKit 专有手势事件家族（Chromium 全平台无）----
        hasGestureEvent: typeof window.GestureEvent === 'function',
        hasGestureHandler: 'ongesturestart' in window,
        gestureProtoOk: (() => {
            try {
                return typeof window.GestureEvent === 'function'
                    && Object.getPrototypeOf(window.GestureEvent.prototype) === UIEvent.prototype;
            } catch (e) { return false; }
        })(),
        // ---- 引擎面「一行判假」信号（iOS 批次：MDN BCD / WebKit 源码口径）----
        engine: {
            // 元素级全屏（iPhone 应整块缺席：标准版 + webkit 前缀版 + 事件处理属性）
            fsElementOwn: Object.getOwnPropertyNames(Element.prototype)
                .filter((n) => /fullscreen/i.test(n)),
            fsDocumentOwn: Object.getOwnPropertyNames(Document.prototype)
                .filter((n) => /fullscreen/i.test(n)),
            fsShadowOwn: (typeof ShadowRoot === 'undefined') ? null
                : Object.getOwnPropertyNames(ShadowRoot.prototype)
                    .filter((n) => /fullscreen/i.test(n)),
            fsRequestType: typeof document.documentElement.requestFullscreen,
            fsEnabledType: typeof document.fullscreenEnabled,
            fsExitType: typeof document.exitFullscreen,
            fsElementInDoc: 'fullscreenElement' in document,
            fsHandlerInDoc: 'onfullscreenchange' in document,
            // <video> 的 webkit 全屏家族（iOS 全设备有：真机唯一元素级全屏通道）
            videoEnterType: typeof document.createElement('video').webkitEnterFullscreen,
            videoEnterCapType: typeof document.createElement('video').webkitEnterFullScreen,
            videoExitType: typeof document.createElement('video').webkitExitFullscreen,
            videoSupportsType: (() => {
                const v = document.createElement('video');
                return ('webkitSupportsFullscreen' in v)
                    ? typeof v.webkitSupportsFullscreen : 'ABSENT';
            })(),
            videoSupportsNoSrc: (() => {
                const v = document.createElement('video');
                return ('webkitSupportsFullscreen' in v) ? v.webkitSupportsFullscreen : null;
            })(),
            videoSupportsWithSrc: (() => {
                const v = document.createElement('video');
                if (!('webkitSupportsFullscreen' in v)) return null;
                v.src = 'data:video/mp4;base64,AAAA';
                return v.webkitSupportsFullscreen;
            })(),
            videoDisplayingAfterEnter: (() => {
                const v = document.createElement('video');
                if (typeof v.webkitEnterFullscreen !== 'function') return null;
                v.webkitEnterFullscreen();
                return v.webkitDisplayingFullscreen;
            })(),
            videoDisplayingAfterExit: (() => {
                const v = document.createElement('video');
                if (typeof v.webkitEnterFullscreen !== 'function') return null;
                v.webkitEnterFullscreen();
                v.webkitExitFullscreen();
                return v.webkitDisplayingFullscreen;
            })(),
            // WebKit 专属 CSS 面：-webkit-touch-callout / -webkit-overflow-scrolling
            cssTouchCalloutTwoArg: CSS.supports('-webkit-touch-callout', 'none'),
            cssTouchCalloutBadValue: CSS.supports('-webkit-touch-callout', 'bogus'),
            cssTouchCalloutOneArg: CSS.supports('-webkit-touch-callout: none'),
            cssTouchCalloutParen: CSS.supports('(-webkit-touch-callout: none)'),
            cssTouchCalloutCompound: CSS.supports('(-webkit-touch-callout: none) and (display: grid)'),
            cssTouchCalloutNegInvalid: CSS.supports('not (-webkit-touch-callout: bogus)'),
            cssOscTwoArg: CSS.supports('-webkit-overflow-scrolling', 'touch'),
            cssOscOneArg: CSS.supports('-webkit-overflow-scrolling: touch'),
            cssNativeTrue: CSS.supports('display', 'grid'),
            cssNativeFalse: CSS.supports('display', 'bogusvalue'),
            // ---- F-07 / F-24：双向差集（deny 桌面独有 / allow WebKit 独有）----
            cssDenyInterpolate: CSS.supports('interpolate-size', 'allow-keywords'),
            cssDenyOverflowClip: CSS.supports('overflow-clip-margin', '4px'),
            cssDenyCornerShape: CSS.supports('corner-shape', 'superellipse(1.2)'),
            cssDenyReadingFlow: CSS.supports('reading-flow', 'grid-rows'),
            cssDenyHostContext: CSS.supports('selector(:host-context(a))'),
            cssAllowMarginTrim: CSS.supports('margin-trim', 'block'),
            cssAllowTextAutospace: CSS.supports('text-autospace', 'ideograph-alpha'),
            cssAllowBackdrop: CSS.supports('-webkit-backdrop-filter', 'blur(4px)'),
            cssAllowSticky: CSS.supports('position', '-webkit-sticky'),
            cssAllowHyphens: CSS.supports('-webkit-hyphens', 'auto'),
            cssAllowApplePay: CSS.supports('-apple-pay-button-style', 'black'),
            cssAllowMarginTrimCond: CSS.supports('(margin-trim: block)'),
            cssDenyInterpolateCond: CSS.supports('(interpolate-size: allow-keywords)'),
            // F-88：WebKit 专有属性必须校验值合法性（真机 notavalue 一律 false）
            cssBadMarginTrim: CSS.supports('margin-trim', 'notavalue'),
            cssBadTextAutospace: CSS.supports('text-autospace', 'notavalue'),
            cssBadBackdrop: CSS.supports('-webkit-backdrop-filter', 'notavalue'),
            cssBadHyphens: CSS.supports('-webkit-hyphens', 'notavalue'),
            cssBadApplePay: CSS.supports('-apple-pay-button-style', 'notavalue'),
            cssBadMarginTrimCond: CSS.supports('(margin-trim: notavalue)'),
            cssBadBackdropCond: CSS.supports('(-webkit-backdrop-filter: notavalue)'),
            // 合法值域的边界：inline 在 margin-trim 值域内（CSS 规范
            // <margin-trim-kw> 含 inline）、blur 必须带单位
            cssMarginTrimInline: CSS.supports('margin-trim', 'inline'),
            cssBackdropUnitless: CSS.supports('-webkit-backdrop-filter', 'blur(4)'),
            cssBackdropMulti: CSS.supports('-webkit-backdrop-filter',
                                           'blur(4px) brightness(50%)'),
            cssMarginTrimCombo: CSS.supports('margin-trim',
                                             'block-end block-start'),
            cssTextAutospaceCombo: CSS.supports('text-autospace',
                                                'ideograph-alpha ideograph-numeric'),
            // F-101：复合条件里的非前缀 allow 项也要走改写（此前只有
            // -webkit- 前缀键进 __wkPropNames，margin-trim 会落回原生 Blink）
            cssComboMarginTrim: CSS.supports(
                '(color: red) and (margin-trim: block)'),
            cssComboMarginTrimBad: CSS.supports(
                '(color: red) and (margin-trim: notavalue)'),
            cssComboTextAutospace: CSS.supports(
                '(text-autospace: ideograph-alpha) or (color: red)'),
            cssComboHyphens: CSS.supports(
                '(color: red) and (-webkit-hyphens: auto)'),
            // ---- F-171：CSS 面三处引擎标识（全部按 WebKit 目标分支源码取证）----
            // font-variant-emoji 在真机挂 cssFontVariantEmojiEnabled，
            // UnifiedWebPreferences.yaml 里 Cocoa 默认 false（Blink 已默认实现）；
            // hanging-punctuation 无 settings flag（真机有、Blink 无）；
            // CSS.x 是 Blink 独有的 `x` 分辨率单位工厂（WebKit 的
            // DOMCSSNamespace+CSSNumericFactory.idl 里没有）。
            cssDenyFontVariantEmoji: CSS.supports('font-variant-emoji', 'emoji'),
            cssDenyFontVariantEmojiCond: CSS.supports('(font-variant-emoji: emoji)'),
            cssDenyFontVariantEmojiCombo: CSS.supports(
                '(font-variant-emoji: emoji) and (color: red)'),
            cssAllowHanging: CSS.supports('hanging-punctuation', 'first'),
            cssAllowHangingCond: CSS.supports('(hanging-punctuation: last first)'),
            cssAllowHangingCombo: CSS.supports(
                '(color: red) and (hanging-punctuation: force-end)'),
            cssHangingTriple: CSS.supports('hanging-punctuation',
                                           'first force-end last'),
            cssHangingReordered: CSS.supports('hanging-punctuation',
                                              'last first force-end'),
            cssBadHangingExclusive: CSS.supports('hanging-punctuation',
                                                 'force-end allow-end'),
            cssBadHangingDup: CSS.supports('hanging-punctuation', 'first first'),
            cssBadHangingNone: CSS.supports('hanging-punctuation', 'none first'),
            cssBadHangingValue: CSS.supports('hanging-punctuation', 'bogus'),
            cssHangingCamel: 'hangingPunctuation' in document.createElement('div').style,
            cssHangingKebabIn: 'hanging-punctuation' in document.createElement('div').style,
            cssXAbsent: 'x' in CSS,
            // 私有存储/CSSOM 三条写入路径的 hanging-punctuation 覆盖
            cssHangingCssom: (() => {
                const st = document.createElement('div').style;
                st.setProperty('hanging-punctuation', 'LAST  First');
                const ser = st.getPropertyValue('hanging-punctuation');
                const text = st.cssText;
                const len = st.length;
                const camel = st.hangingPunctuation;
                st.setProperty('hanging-punctuation', 'first', 'important');
                const prio = st.getPropertyPriority('hanging-punctuation');
                st.removeProperty('hanging-punctuation');
                const el2 = document.createElement('div');
                el2.style.cssText = 'hanging-punctuation: first last; color: red';
                const viaText = el2.style.getPropertyValue('hanging-punctuation');
                const textLen = el2.style.length;
                const el3 = document.createElement('div');
                el3.setAttribute('style', 'hanging-punctuation: last first');
                return {
                    ser: ser, text: text, len: len, prio: prio,
                    camel: camel,
                    viaText: viaText, textLen: textLen,
                    viaAttr: el3.style.getPropertyValue('hanging-punctuation'),
                };
            })(),
            // F-98：WebKit 专有属性在 inline 声明里的读写 / 枚举 / computed
            // 回读。真机口径（Playwright WebKit 27.2 移动上下文实测）：
            // -webkit-hyphens 的规范名是 hyphens；-apple-pay-button-style 有
            // 驼峰访问器（其余专有属性在 27.2 上已无驼峰名）；
            // position: -webkit-sticky 的 inline 保留原文、computed 归一为
            // sticky。
            cssF98: (() => {
                const el = document.createElement('div');
                el.style.setProperty('color', 'red');
                el.style.setProperty('-webkit-backdrop-filter', 'blur(4px)');
                el.style.setProperty('margin-trim', 'block');
                el.style.setProperty('-webkit-hyphens', 'auto');
                el.style.setProperty('-apple-pay-button-style', 'black');
                el.style.setProperty('margin-trim', 'notavalue');
                document.body.appendChild(el);
                const st = el.style;
                const cs = getComputedStyle(el);
                const items = [];
                for (let i = 0; i < st.length; i++) { items.push(st[i]); }
                const stick = document.createElement('div');
                stick.style.setProperty('position', '-webkit-sticky');
                document.body.appendChild(stick);
                const out = {
                    len: st.length,
                    items: items,
                    itemAt: st.item(1),
                    inlineMT: st.getPropertyValue('margin-trim'),
                    inlinePay: st.ApplePayButtonStyle,
                    inlineHyphens: st.getPropertyValue('-webkit-hyphens'),
                    compMT: cs.getPropertyValue('margin-trim'),
                    compPay: cs.ApplePayButtonStyle,
                    compHyphens: cs.getPropertyValue('-webkit-hyphens'),
                    stickyInline: stick.style.getPropertyValue('position'),
                    stickyComp: getComputedStyle(stick)
                        .getPropertyValue('position'),
                    removed: st.removeProperty('-webkit-backdrop-filter'),
                    lenAfter: st.length,
                    emptyIn: (0 in document.createElement('div').style),
                };
                el.remove();
                stick.remove();
                return out;
            })(),
            // F-184：私有存储项在 cssText 里按**源码声明序**插回原位
            // （WebKit StyleProperties::asTextInternal 按 propertyAt 顺序遍历、
            // 就地折叠简写），而不是一律排到末尾；style 属性文本在 CSSOM
            // 写入之前原样保留、之后重生成（含尾分号）。
            cssF184: (() => {
                const names = (st) => {
                    const a = [];
                    for (let i = 0; i < st.length; i++) { a.push(st[i]); }
                    return a;
                };
                const mk = (t) => {
                    const e = document.createElement('div');
                    e.style.cssText = t;
                    return e.style;
                };
                const out = {};
                // 源码序：私有项夹在简写中间
                out.split = mk('margin-top: 1px; margin-trim: block; '
                    + 'margin-right: 2px; margin-bottom: 3px; '
                    + 'margin-left: 4px').cssText;
                // 私有项在最前，后面是会被折叠回简写的四个长名
                out.privLong4 = mk('margin-trim: block; margin-top: 1px; '
                    + 'margin-right: 2px; margin-bottom: 3px; '
                    + 'margin-left: 4px').cssText;
                // 锚点：删掉私有项前面的内核声明后仍留在原位
                let st = document.createElement('div').style;
                st.setProperty('color', 'red');
                st.setProperty('margin-trim', 'block');
                st.removeProperty('color');
                st.setProperty('background', 'blue');
                out.anchorRemoved = st.cssText;
                // 重设保位 / 删后重加换位
                st = document.createElement('div').style;
                st.setProperty('margin-trim', 'block');
                st.setProperty('color', 'red');
                st.setProperty('margin-trim', 'inline');
                out.resetPriv = st.cssText;
                st = document.createElement('div').style;
                st.setProperty('margin-trim', 'block');
                st.setProperty('color', 'red');
                st.removeProperty('margin-trim');
                st.setProperty('margin-trim', 'inline');
                out.rmReadd = st.cssText;
                // 属性文本：原文期 verbatim（异常空格、无尾分号），
                // 重生成期给完整 cssText（含尾分号）
                let e = document.createElement('div');
                e.setAttribute('style', '  color:red ;; margin-trim:block  ');
                out.rawSpacing = [e.getAttribute('style'),
                                  e.style.cssText];
                e = document.createElement('div');
                e.setAttribute('style', 'color: red; margin-trim: block');
                e.style.setProperty('color', 'blue');
                out.rawThenCsom = [e.getAttribute('style'),
                                   e.style.cssText];
                e = document.createElement('div');
                e.style.setProperty('margin-trim', 'block');
                out.privOnly = [e.getAttribute('style'), e.style.cssText];
                e = document.createElement('div');
                e.setAttribute('style', '  color : red  ');
                out.parsedRaw = e.getAttribute('style');
                e = document.createElement('div');
                e.setAttribute('style', 'margin: 1px; margin-trim: block');
                out.attrShText = [e.getAttribute('style'),
                                  e.style.cssText];
                // 索引序是另一套模型：私有项排在末尾（内核索引槽不可删改）
                out.splitNames = names(mk('margin-top: 1px; '
                    + 'margin-trim: block; margin-right: 2px; '
                    + 'margin-bottom: 3px; margin-left: 4px'));
                return out;
            })(),
            // F-99 / F-100：computed 值的序列化口径与 UA 默认值。真机口径
            // （Playwright WebKit 27.2 移动上下文实测，含 rtl / vertical-rl /
            // display:none 分支）：布局长度走 1/64px LayoutUnit（物理右侧外边距
            // 例外，走 float32）；其余长度是 float32 按 %.6f 打印后去尾零；
            // outline/border 宽度整数截断；-webkit-locale 是未加引号的 ident；
            // 表单控件的 computed line-height 是 normal、cursor 文本类 auto /
            // 按钮类 default。
            cssF99: (() => {
                const mk = (css, tag) => {
                    const e = document.createElement(tag || 'div');
                    if (css) e.setAttribute('style', css);
                    document.body.appendChild(e);
                    return e;
                };
                const d = mk('width:21.44px;height:33.3px;margin:21.44px;'
                    + 'padding:21.44px;line-height:1.7;font-size:16px;'
                    + 'border:1.5px solid;outline:2.5px solid;'
                    + 'outline-offset:1.5px');
                const c = getComputedStyle(d);
                const rtl = mk('direction:rtl;margin-inline-start:21.44px;'
                    + 'margin-inline-end:21.44px;margin-block-start:21.44px');
                const cr = getComputedStyle(rtl);
                const vert = mk('writing-mode:vertical-rl;margin:21.44px');
                const cv = getComputedStyle(vert);
                const hidden = mk('display:none;width:33.3px;margin:21.44px');
                const ch = getComputedStyle(hidden);
                const ell = mk('border-radius:10px/20px');
                const inlineEl = mk('width:33.3px;line-height:1.7;'
                    + 'margin-right:21.44px');
                const out = {
                    width: c.width,
                    height: c.height,
                    margin: c.margin,
                    marginRight: c.marginRight,
                    padding: c.padding,
                    lineHeight: c.lineHeight,
                    fontSize: c.fontSize,
                    borderWidth: c.borderTopWidth,
                    outlineWidth: c.outlineWidth,
                    outlineOffset: c.outlineOffset,
                    rtlInlineStart: cr.marginInlineStart,
                    rtlInlineEnd: cr.marginInlineEnd,
                    rtlBlockStart: cr.marginBlockStart,
                    vertBlockStart: cv.marginBlockStart,
                    vertBlockEnd: cv.marginBlockEnd,
                    hiddenWidth: ch.width,
                    hiddenMargin: ch.margin,
                    radiusSlash: getComputedStyle(ell).borderRadius,
                    inlineWidth: inlineEl.style.width,
                    inlineLineHeight: inlineEl.style.lineHeight,
                    compWidth: getComputedStyle(inlineEl).width,
                    compLineHeight: getComputedStyle(inlineEl).lineHeight,
                    locale: c.getPropertyValue('-webkit-locale'),
                    localeCamel: c.webkitLocale,
                    marginVP: c.getPropertyValue('margin-top'),
                    marginCamel: c.marginTop,
                };
                for (const t of ['checkbox', 'radio', 'range', 'color',
                                 'file', 'date']) {
                    const i = document.createElement('input');
                    i.type = t;
                    document.body.appendChild(i);
                    out['cur_' + t] = getComputedStyle(i).cursor;
                    out['lh_' + t] = getComputedStyle(i).lineHeight;
                }
                const bt = mk('', 'button');
                out.btnLH = getComputedStyle(bt).lineHeight;
                out.btnCursor = getComputedStyle(bt).cursor;
                const ta = mk('', 'textarea');
                out.taLH = getComputedStyle(ta).lineHeight;
                out.taCursor = getComputedStyle(ta).cursor;
                const sel = mk('', 'select');
                out.selLH = getComputedStyle(sel).lineHeight;
                out.selCursor = getComputedStyle(sel).cursor;
                return out;
            })(),
            tcInStyle: 'webkitTouchCallout' in document.body.style,
            oscInStyle: 'webkitOverflowScrolling' in document.body.style,
            tcDefault: document.body.style.webkitTouchCallout,
            tcRoundtrip: (() => {
                const s = document.body.style;
                const before = s.webkitTouchCallout;
                s.webkitTouchCallout = 'none';
                const mid = s.webkitTouchCallout;
                s.removeProperty('-webkit-touch-callout');
                const after = s.webkitTouchCallout;
                s.setProperty('-webkit-overflow-scrolling', 'touch');
                const osc = s.getPropertyValue('-webkit-overflow-scrolling');
                s.removeProperty('-webkit-overflow-scrolling');
                return [before, mid, after, osc];
            })(),
            tcSetterInvalidIgnored: (() => {
                const s = document.body.style;
                s.webkitTouchCallout = 'none';
                s.webkitTouchCallout = 'bogus';
                const v = s.webkitTouchCallout;
                s.removeProperty('-webkit-touch-callout');
                return v;
            })(),
            // F-223：CSSStyleProperties / CSSFontFaceDescriptors /
            // CSSPageDescriptors 三族的形状面。存在性在 gated26 里，这里验
            // 实例重指、描述符字符串层与 CSSValue 形状，以及「别处写一次
            // WebKit 专有属性后描述符声明不掉原型」（F-98 索引层冲突回归）。
            cspDesc: (() => {
                const R = (f) => { try { return f(); }
                                  catch (e) { return 'ERR:' + (e && e.name); } };
                const has = (n) => { try { return typeof window[n] === 'function'; }
                                     catch (e) { return false; } };
                const o = { P: has('CSSStyleProperties'),
                            F: has('CSSFontFaceDescriptors'),
                            G: has('CSSPageDescriptors') };
                if (!(o.P && o.F && o.G)) return o;
                const st = document.createElement('style');
                (document.head || document.documentElement).appendChild(st);
                const sh = st.sheet;
                if (!sh) return o;
                o.ins = R(() => {
                    sh.insertRule('@font-face{font-family:"Arial Black";'
                        + 'src:url(a.woff);unicode-range:U+0-FF}', 0);
                    sh.insertRule('@page{size:a4;margin:1cm}', 1);
                    sh.insertRule('.z{color:rgb(0,128,0)}', 2);
                    return sh.cssRules.length;
                });
                const ff = sh.cssRules[0], pg = sh.cssRules[1], ru = sh.cssRules[2];
                o.ruleNames = R(() => [ff.constructor.name, pg.constructor.name,
                                       ru.constructor.name]);
                o.proto = R(() => [
                    Object.getPrototypeOf(ru.style) === CSSStyleProperties.prototype,
                    Object.getPrototypeOf(ff.style) === CSSFontFaceDescriptors.prototype,
                    Object.getPrototypeOf(pg.style) === CSSPageDescriptors.prototype]);
                o.names = R(() => [ru.style.constructor.name,
                                   ff.style.constructor.name,
                                   pg.style.constructor.name]);
                o.ff = R(() => [ff.style.getPropertyValue('font-family'),
                                ff.style.fontFamily,
                                ff.style.getPropertyValue('src'),
                                ff.style.getPropertyValue('unicode-range'),
                                ff.style.unicodeRange, ff.style.length,
                                ff.style.cssText]);
                o.pg = R(() => [pg.style.getPropertyValue('size'), pg.style.size,
                                pg.style.margin, pg.style.cssText]);
                const vs = (v) => { try {
                    if (!v) return null;
                    if (v.cssValueType === 2) {
                        const i0 = v.length > 0 ? v.item(0) : null;
                        return [2, v.length, i0 ? i0.cssValueType : null];
                    }
                    return [v.cssValueType, v.primitiveType];
                } catch (e) { return 'ERR:' + (e && e.name); } };
                o.vals = R(() => [
                    vs(ff.style.getPropertyCSSValue('src')),
                    vs(ff.style.getPropertyCSSValue('font-family')),
                    vs(ff.style.getPropertyCSSValue('unicode-range')),
                    vs(pg.style.getPropertyCSSValue('size')),
                    vs(pg.style.getPropertyCSSValue('margin'))]);
                // 同一文档里对另一元素的 style 写一次 WebKit 专有属性
                // （F-98 的索引中间原型路径），描述符声明必须原样存活。
                o.after = R(() => {
                    const d = document.createElement('div');
                    document.body.appendChild(d);
                    d.style.setProperty('hanging-punctuation', 'last');
                    d.style.removeProperty('hanging-punctuation');
                    d.remove();
                    ff.style.setProperty('font-weight', '700');
                    return [Object.getPrototypeOf(ff.style)
                                === CSSFontFaceDescriptors.prototype,
                            Object.getPrototypeOf(pg.style)
                                === CSSPageDescriptors.prototype,
                            ff.style.getPropertyValue('font-weight'),
                            ff.style.getPropertyValue('font-family'),
                            ff.style.length,
                            pg.style.margin];
                });
                st.remove();
                return o;
            })(),
            // 传感器构造器（WebKit 不可构造）与 iOS 专有罗盘属性。
            // 两个构造器都带 [SecureContext]：非安全上下文（start_url 外网不通时
            // 页面停在 chrome-error://chromewebdata/）上真机 WebKit 同样缺席
            // （/tmp/f608/wk_secure.py 实测），故先取到本地别名再判空——否则单个
            // 全局缺失会以 ReferenceError 中断整个探针，连带吞掉其余全部检查。
            dmeCtorThrows: (() => {
                if (typeof DeviceMotionEvent !== 'function') return 'ABSENT';
                try { new DeviceMotionEvent('devicemotion'); return 'ok'; }
                catch (e) { return e.name; }
            })(),
            doeCtorThrows: (() => {
                if (typeof DeviceOrientationEvent !== 'function') return 'ABSENT';
                try { new DeviceOrientationEvent('deviceorientation'); return 'ok'; }
                catch (e) { return e.name; }
            })(),
            dmeProtoCtorSelf: (typeof DeviceMotionEvent === 'function')
                ? DeviceMotionEvent.prototype.constructor === DeviceMotionEvent : 'ABSENT',
            dmeNativeStr: (typeof DeviceMotionEvent === 'function')
                ? /\\[native code\\]/.test(String(DeviceMotionEvent)) : 'ABSENT',
            compassHeadingIn: (typeof DeviceOrientationEvent === 'function')
                ? 'webkitCompassHeading' in DeviceOrientationEvent.prototype : 'ABSENT',
            compassAccuracyIn: (typeof DeviceOrientationEvent === 'function')
                ? 'webkitCompassAccuracy' in DeviceOrientationEvent.prototype : 'ABSENT',
            compassHeadingValue: (() => {
                if (typeof DeviceOrientationEvent !== 'function') return 'ABSENT';
                const d = descOf(DeviceOrientationEvent.prototype, 'webkitCompassHeading');
                if (!d || !d.get) return 'ABSENT';
                try { return d.get.call(new Event('fp')); } catch (e) { return 'throw'; }
            })(),
            absoluteInProto: (typeof DeviceOrientationEvent === 'function')
                ? 'absolute' in DeviceOrientationEvent.prototype : 'ABSENT',
            initDOELen: (typeof DeviceOrientationEvent === 'function'
                         && typeof DeviceOrientationEvent.prototype.initDeviceOrientationEvent === 'function')
                ? DeviceOrientationEvent.prototype.initDeviceOrientationEvent.length : null,
            initDMELen: (typeof DeviceMotionEvent === 'function'
                         && typeof DeviceMotionEvent.prototype.initDeviceMotionEvent === 'function')
                ? DeviceMotionEvent.prototype.initDeviceMotionEvent.length : null,
            // 真机闭环：createEvent → init → 回读（WebKit 支持这两条链，Chromium 不支持）
            createEventDOE: (() => {
                try {
                    const e = document.createEvent('DeviceOrientationEvent');
                    return 'ok:' + typeof e.initDeviceOrientationEvent + ':' + e.type;
                } catch (err) { return 'throw:' + err.name; }
            })(),
            createEventDME: (() => {
                try {
                    const e = document.createEvent('DeviceMotionEvent');
                    return 'ok:' + typeof e.initDeviceMotionEvent + ':' + e.type;
                } catch (err) { return 'throw:' + err.name; }
            })(),
            legacyDOEChain: (() => {
                try {
                    const e = document.createEvent('DeviceOrientationEvent');
                    if (typeof e.initDeviceOrientationEvent !== 'function') return null;
                    e.initDeviceOrientationEvent('deviceorientation', false, false, 10, 20, 30, 45, 5);
                    return [e.type, e.alpha, e.beta, e.gamma,
                            e.webkitCompassHeading, e.webkitCompassAccuracy];
                } catch (err) { return 'throw:' + err.name; }
            })(),
            legacyDMEChain: (() => {
                try {
                    const e = document.createEvent('DeviceMotionEvent');
                    if (typeof e.initDeviceMotionEvent !== 'function') return null;
                    e.initDeviceMotionEvent('devicemotion', false, false,
                        {x: 1, y: 2, z: 3}, {x: 4, y: 5, z: 6},
                        {alpha: 7, beta: 8, gamma: 9}, 16);
                    return [e.type, e.acceleration.x, e.accelerationIncludingGravity.y,
                            e.rotationRate.gamma, e.interval];
                } catch (err) { return 'throw:' + err.name; }
            })(),
            // ---- Safari 全局面（item 13：WebKitPoint / convertPoint 换算 /
            //      webkitCancelRequestAnimationFrame / WebKitNamespace 家族）----
            wkp: (() => {
                const P = window.WebKitPoint;
                if (typeof P !== 'function') return null;
                const p = new P(1.5, 2.5);
                const p0 = new P();
                const one = new P(0.1);
                const mut = new P(1, 2);
                mut.x = 0.1;
                const pd = descOf(P, 'prototype');
                const xd = descOf(P.prototype, 'x');
                const wd = descOf(window, 'WebKitPoint');
                const q = new P(NaN, Infinity);
                return {
                    len: P.length, name: P.name, native: nativeStr(P),
                    ownNames: Object.getOwnPropertyNames(P),
                    protoNames: Object.getOwnPropertyNames(P.prototype),
                    protoWritable: pd ? pd.writable : null,
                    protoCtorSelf: P.prototype.constructor === P,
                    winDesc: wd ? [wd.writable, wd.enumerable, wd.configurable,
                                   ('value' in wd) ? 'data' : 'accessor'] : null,
                    xDesc: xd ? [xd.enumerable, xd.configurable,
                                 typeof xd.get, typeof xd.set] : null,
                    vals: [p.x, p.y], defaults: [p0.x, p0.y], one: [one.x, one.y],
                    fround: one.x === Math.fround(0.1),
                    setFround: mut.x === Math.fround(0.1),
                    nanInf: [Number.isNaN(q.x), q.y === Infinity],
                    src: String(P).slice(0, 24),
                    tag: Object.prototype.toString.call(p),
                    instProto: Object.getPrototypeOf(p) === P.prototype,
                    instOwn: Object.getOwnPropertyNames(p),
                    callNoNew: (() => { try { P(1, 2); return 'ok'; }
                        catch (e) { return e.name; } })(),
                    badRecv: (() => { try { P.prototype.x; return 'ok'; }
                        catch (e) { return e.name; } })(),
                };
            })(),
            conv: (() => {
                const f1 = window.webkitConvertPointFromNodeToPage;
                const f2 = window.webkitConvertPointFromPageToNode;
                const craf = window.webkitCancelRequestAnimationFrame;
                if (typeof f1 !== 'function' || typeof f2 !== 'function') {
                    return { present: false, t1: typeof f1, t2: typeof f2,
                             crafType: typeof craf };
                }
                const holder = document.createElement('div');
                holder.style.cssText = 'position:absolute;left:37px;top:23px;'
                    + 'width:120px;height:40px;background:#eef';
                document.body.appendChild(holder);
                const inner = document.createElement('div');
                inner.style.cssText = 'position:relative;left:5px;top:7px;'
                    + 'width:20px;height:10px;background:#fdd';
                holder.appendChild(inner);
                const hidden = document.createElement('div');
                hidden.style.cssText = 'display:none';
                holder.appendChild(hidden);
                const spacer = document.createElement('div');
                spacer.style.cssText = 'height:2000px;width:1px';
                document.body.appendChild(spacer);
                const sx = window.pageXOffset || 0;
                const sy = window.pageYOffset || 0;
                const hr = holder.getBoundingClientRect();
                const ir = inner.getBoundingClientRect();
                const p0 = f1(holder, new WebKitPoint(0, 0));
                const p5 = f1(holder, new WebKitPoint(5, 40));
                const back = f2(holder, p5);
                const innerPt = f1(inner, new WebKitPoint(0, 0));
                const hiddenPt = f1(hidden, new WebKitPoint(0, 0));
                const detPt = f1(document.createElement('div'), new WebKitPoint(3, 4));
                const docPt = f1(document, new WebKitPoint(0, 0));
                window.scrollTo(0, 60);
                const sp = f1(holder, new WebKitPoint(0, 0));
                window.scrollTo(0, 0);
                const out = {
                    present: true, len1: f1.length, len2: f2.length, name1: f1.name,
                    native1: nativeStr(f1),
                    desc1: (() => { const d = descOf(window,
                        'webkitConvertPointFromNodeToPage');
                        return d ? [d.writable, d.enumerable, d.configurable] : null; })(),
                    zeroOk: Math.abs(p0.x - (hr.left + sx)) < 1e-6
                        && Math.abs(p0.y - (hr.top + sy)) < 1e-6,
                    fiveOk: Math.abs(p5.x - (p0.x + 5)) < 1e-2
                        && Math.abs(p5.y - (p0.y + 40)) < 1e-2,
                    roundtripOk: Math.abs(back.x - 5) < 1e-2
                        && Math.abs(back.y - 40) < 1e-2,
                    innerOk: Math.abs(innerPt.x - (ir.left + sx)) < 1e-6
                        && Math.abs(innerPt.y - (ir.top + sy)) < 1e-6,
                    hiddenOk: Math.abs(hiddenPt.x - p0.x) < 1e-6
                        && Math.abs(hiddenPt.y - p0.y) < 1e-6,
                    detachedOk: Math.abs(detPt.x - 3) < 1e-6
                        && Math.abs(detPt.y - 4) < 1e-6,
                    docOk: docPt !== null && Math.abs(docPt.x) <= 1
                        && Math.abs(docPt.y) <= 1,
                    scrolledStable: Math.abs(p0.y - sp.y) < 1e-2,
                    nullArgs: [f1(null, new WebKitPoint(0, 0)) === null,
                               f1(null, null) === null,
                               f1(undefined, undefined) === null],
                    undefNode: f1(undefined, new WebKitPoint(1, 1)) === null,
                    retType: (window.WebKitPoint && p0 instanceof window.WebKitPoint)
                        ? 'WebKitPoint' : 'other',
                    errNode: (() => { try { f1(5, new WebKitPoint(0, 0)); return 'ok'; }
                        catch (e) { return e.name; } })(),
                    errPoint: (() => { try { f1(holder, {}); return 'ok'; }
                        catch (e) { return e.name; } })(),
                    errOneArg: (() => { try { f1(new WebKitPoint(0, 0)); return 'ok'; }
                        catch (e) { return e.name; } })(),
                    craf: typeof craf === 'function'
                        ? [craf.length, craf.name, nativeStr(craf)] : null,
                };
                holder.parentNode.removeChild(holder);
                spacer.parentNode.removeChild(spacer);
                return out;
            })(),
            ns: (() => {
                const shape = (C) => {
                    if (typeof C !== 'function') return null;
                    const pd = descOf(C, 'prototype');
                    return {
                        len: C.length, name: C.name, native: nativeStr(C),
                        ownNames: Object.getOwnPropertyNames(C),
                        protoNames: Object.getOwnPropertyNames(C.prototype),
                        protoWritable: pd ? pd.writable : null,
                        protoCtorSelf: C.prototype.constructor === C,
                        callThrows: (() => { try { C(); return 'ok'; }
                            catch (e) { return e.name + ':' + e.message; } })(),
                        newThrows: (() => { try { new C(); return 'ok'; }
                            catch (e) { return e.name + ':' + e.message; } })(),
                    };
                };
                const wk = window.webkit;
                const h = (wk && wk.messageHandlers)
                    ? wk.messageHandlers.crwebinvoke : null;
                const wd = descOf(window, 'webkit');
                return {
                    WN: shape(window.WebKitNamespace),
                    UH: shape(window.UserMessageHandlersNamespace),
                    UM: shape(window.UserMessageHandler),
                    wkType: typeof wk,
                    wkDesc: wd ? [wd.writable, wd.enumerable, wd.configurable] : null,
                    wkProtoOk: (wk && window.WebKitNamespace)
                        ? Object.getPrototypeOf(wk) === window.WebKitNamespace.prototype
                        : null,
                    wkOwn: wk ? Object.getOwnPropertyNames(wk) : null,
                    mhProtoOk: (wk && wk.messageHandlers
                                && window.UserMessageHandlersNamespace)
                        ? Object.getPrototypeOf(wk.messageHandlers)
                            === window.UserMessageHandlersNamespace.prototype : null,
                    mhKeys: (wk && wk.messageHandlers)
                        ? Object.keys(wk.messageHandlers) : null,
                    crweb: h ? {
                        protoOk: window.UserMessageHandler
                            ? Object.getPrototypeOf(h)
                                === window.UserMessageHandler.prototype : null,
                        pmLen: h.postMessage ? h.postMessage.length : null,
                        pmNative: h.postMessage ? nativeStr(h.postMessage) : null,
                        pmRet: (() => { const p = h.postMessage(1);
                            return (p && typeof p.then === 'function')
                                ? 'promise' : typeof p; })(),
                    } : null,
                    buffersType: wk ? typeof wk.buffers : null,
                    buffersKeys: (wk && wk.buffers) ? Object.keys(wk.buffers) : null,
                    evalScriptProto: window.WebKitNamespace
                        ? ('evaluateScript' in window.WebKitNamespace.prototype) : null,
                    jsHandleProto: window.WebKitNamespace
                        ? ('createJSHandle' in window.WebKitNamespace.prototype) : null,
                    pmLegacyProto: window.UserMessageHandler
                        ? ('postLegacySynchronousMessage'
                           in window.UserMessageHandler.prototype) : null,
                    jsHandleGlobal: typeof window.WebKitJSHandle,
                    nodeSnapshotGlobal: typeof window.WebKitNodeSnapshot,
                };
            })(),
            // ---- 平台 API 差集（桌面内核会暴露、所属平台真机没有的 API）----
            // 读数 = [typeof, 名字是否仍 in 对象]；断言在下方按平台裁定。
            plat: (() => {
                const t = (obj, n) => { try { return typeof obj[n]; } catch (e) { return 'ERR'; } };
                const has = (obj, n) => { try { return n in obj; } catch (e) { return 'ERR'; } };
                const read = (obj, names) => {
                    const o = {};
                    for (const n of names) { o[n] = [t(obj, n), has(obj, n)]; }
                    return o;
                };
                return {
                    // iOS 差集清单（同时用于 Android 的「必须保留」断言）
                    win: read(window, ['Sensor', 'SensorErrorEvent', 'Accelerometer',
                        'Gyroscope', 'LinearAccelerationSensor', 'GravitySensor',
                        'AbsoluteOrientationSensor', 'RelativeOrientationSensor',
                        'EyeDropper', 'IdleDetector', 'WebSocketStream', 'ImageDecoder',
                        'FileSystemObserver', 'queryLocalFonts',
                        'documentPictureInPicture', 'launchQueue', 'Scheduler',
                        'scheduler', 'OTPCredential', 'Ink', 'MediaStreamTrackGenerator',
                        'sharedStorage', 'SharedStorage', 'fence', 'Fence',
                        'HTMLFencedFrameElement', 'showSaveFilePicker',
                        'showDirectoryPicker',
                        // F-92：入口删了但类名仍在的漏项（BCD safari_ios=false
                        // + Playwright WebKit 27.2 缺席 + 内核暴露）
                        'PresentationAvailability', 'StorageBucket',
                        // F-92：Gamepad 震动面。WebKit 的 GamepadVibrationActuatorEnabled
                        // 默认值在 iOS 恒 false（仅 PLATFORM(MAC) 有
                        // HAVE_WIDE_GAMECONTROLLER_SUPPORT），类名与
                        // Gamepad.prototype.vibrationActuator 应双双缺席。
                        'GamepadHapticActuator',
                        // F-50：Window Management 族。IDL 带 [SecureContext]
                        // （Blink window_screen_details.idl / screen_details.idl），
                        // 只有安全上下文才暴露——本探针固定跑在路由拦截的
                        // https://probe.test/ 上，故两侧都应读到真实值。
                        // 真机口径由 WPT 决定，不由 BCD 的 chrome_android
                        // "mirror" 决定（见台账 §109）：
                        //   chrome_android 159 的 /screen-details/getScreenDetails
                        //   "getScreenDetails() is present" PASS；
                        //   /screen-details/isExtended + /permission 在 stable
                        //   153 上也全 PASS。故 Android 必须 function、
                        //   iOS 必须 undefined，两个方向都要锁。
                        'getScreenDetails', 'ScreenDetails', 'ScreenDetailed',
                        'CookieStoreManager']),
                    doc: read(document, ['browsingTopics']),
                    nav: read(navigator, ['xr', 'virtualKeyboard', 'ink',
                        'runAdAuction', 'joinAdInterestGroup', 'leaveAdInterestGroup',
                        'deprecatedReplaceInURN', 'updateAdInterestGroups',
                        // F-83：真名是 deprecatedRunAdAuction…（此前清单里
                        // 少了一个 Ad，删除落空，18.6 上该 boolean 暴露）
                        'deprecatedRunAdAuctionEnforcesKAnonymity',
                        'protectedAudience']),
                    // 双平台真机都存在、必须保持的面（防误删）
                    kept: read(window, ['VideoDecoder', 'VideoFrame', 'AudioDecoder',
                        'EncodedAudioChunk', 'URLPattern', 'Highlight', 'BarcodeDetector',
                        'ImageCapture', 'MediaStreamTrackProcessor', 'navigation', 'GPU',
                        'FileSystemHandle', 'FileSystemFileHandle',
                        'FileSystemDirectoryHandle', 'FileSystemWritableFileStream']),
                    keptDoc: read(document, ['startViewTransition', 'hasStorageAccess',
                        'requestStorageAccess', 'fragmentDirective']),
                    keptNav: read(navigator, ['share', 'canShare', 'wakeLock', 'gpu']),
                };
            })(),
            // ---- JavaScriptCore 引擎面（iOS 目标；检测站四条独立判据）----
            // 取证：Playwright WebKit 27.2 实测 + WebKit main
            // Source/JavaScriptCore/runtime/{ErrorConstructor,ErrorPrototype}.cpp。
            // 注意 Error.captureStackTrace 不是 V8 专有（ErrorConstructor.cpp:52
            // 注册同名静态方法），检测站该文案已过时，与 SharedWorker 同类。
            jsc: (() => {
                const e = new Error('jsc');
                const dLine = descOf(e, 'line');
                const dCol = descOf(e, 'column');
                const dErrMsg = descOf(Error.prototype, 'message');
                const nativeEval = String(eval);
                const nativeAlert = String(alert);
                const myFn = function myFn() {};
                const errStack = (() => {
                    try { null.x(); return ''; } catch (x) { return String(x.stack || ''); }
                })();
                const thrownDesc = (() => {
                    try { null.x(); } catch (x) {
                        return descOf(x, 'line') ? 'own' : 'absent';
                    }
                })();
                return {
                    line: e.line, column: e.column,
                    lineDesc: dLine ? [dLine.writable, dLine.enumerable, dLine.configurable] : null,
                    colDesc: dCol ? [dCol.writable, dCol.enumerable, dCol.configurable] : null,
                    ownNames: Object.getOwnPropertyNames(e),
                    stackHead: String(e.stack || '').split('\\n')[0],
                    // JSC 栈帧 `fn@url:line:col`；V8 为 `    at fn (...)`。
                    hasV8StackTrace: /^\\s*at\\s+/m.test(String(e.stack || '')),
                    stackEngine: /@/.test(String(e.stack || '')) ? 'jsc' : 'v8',
                    // 原生函数 toString：JSC 多行缩进，V8 单行。
                    nativeEvalMultiLine: nativeEval.indexOf('\\n') !== -1,
                    nativeAlertMultiLine: nativeAlert.indexOf('\\n') !== -1,
                    nativeEval,
                    // 非原生函数不受改写影响
                    userFn: String(myFn),
                    // V8 专有：Error.prepareStackTrace 钩子（JSC 无）
                    hasPrepareStackTrace: typeof Error.prepareStackTrace !== 'undefined',
                    // JSC 专有：Error.prototype.message 是数据属性（V8 是访问器）
                    errProtoMessageIsData: !!(dErrMsg && !dErrMsg.get),
                    errProtoMessageVal: dErrMsg ? dErrMsg.value : 'ABSENT',
                    errProtoNameIsData: (() => {
                        const d = descOf(Error.prototype, 'name');
                        return !!(d && !d.get);
                    })(),
                    // 引擎内部抛出的 TypeError：V8 在 C++ 侧创建，不过 Error 陷阱
                    thrownLineDesc: thrownDesc,
                    thrownErrStack: errStack.split('\\n').slice(0, 2).join('|'),
                    // Proxy 透明性
                    instanceofOk: (e instanceof Error) && (e instanceof TypeError === false),
                    subclassOk: (() => {
                        try {
                            class Sub extends Error {}
                            const s = new Sub('x');
                            return [s instanceof Sub, s instanceof Error, s.name];
                        } catch (x) { return 'throw:' + x.name; }
                    })(),
                    errName: Error.name, errLen: Error.length,
                    errNameDesc: (() => {
                        const d = descOf(Error, 'name');
                        return d ? [d.writable, d.enumerable, d.configurable] : null;
                    })(),
                    errLenDesc: (() => {
                        const d = descOf(Error, 'length');
                        return d ? [d.writable, d.enumerable, d.configurable] : null;
                    })(),
                    statics: Object.getOwnPropertyNames(Error).filter((n) =>
                        ['captureStackTrace', 'stackTraceLimit', 'isError'].includes(n)),
                    captureStackTraceType: typeof Error.captureStackTrace,
                    // V8 专有全局/成员（WebKit 从未实现）
                    v8BI: (() => { try { return 'v8BreakIterator' in Intl; }
                        catch (x) { return 'ERR'; } })(),
                    wkTemp: (() => { try { return 'webkitTemporaryStorage' in navigator; }
                        catch (x) { return 'ERR'; } })(),
                    wkPersist: (() => { try { return 'webkitPersistentStorage' in navigator; }
                        catch (x) { return 'ERR'; } })(),
                };
            })(),
            // ---- WebKit 媒体面（P2-13）：AirPlay / EME 前缀面 ----
            // 桌面内核全缺席（实测），真机 Safari/CriOS 全存在。检测站按
            // 「声明 iOS 但无这些成员」判「现代 Blink」。取证见
            // app/mobile_cdp_injector.py 的「WebKit 媒体面」注释块。
            media: (() => {
                const P = HTMLMediaElement.prototype;
                const V = HTMLVideoElement.prototype;
                const v = document.createElement('video');
                const ctor = window.WebKitPlaybackTargetAvailabilityEvent;
                const mk = window.WebKitMediaKeys;
                const sessionC = window.WebKitMediaKeySession;
                const errC = window.WebKitMediaKeyError;
                const desc = (o, n) => {
                    const x = descOf(o, n);
                    return x ? [x.get ? 'accessor' : 'data', x.writable,
                                x.enumerable, x.configurable] : null;
                };
                return {
                    picker: [typeof P.webkitShowPlaybackTargetPicker,
                             'webkitShowPlaybackTargetPicker' in P,
                             desc(P, 'webkitShowPlaybackTargetPicker')],
                    pickerLen: P.webkitShowPlaybackTargetPicker
                        ? P.webkitShowPlaybackTargetPicker.length : null,
                    setKeys: [typeof P.webkitSetMediaKeys,
                              'webkitSetMediaKeys' in P,
                              desc(P, 'webkitSetMediaKeys')],
                    setKeysLen: P.webkitSetMediaKeys ? P.webkitSetMediaKeys.length : null,
                    wireless: [typeof v.webkitCurrentPlaybackTargetIsWireless,
                               desc(P, 'webkitCurrentPlaybackTargetIsWireless')],
                    wirelessVal: v.webkitCurrentPlaybackTargetIsWireless,
                    keys: [typeof v.webkitKeys, desc(P, 'webkitKeys')],
                    keysVal: v.webkitKeys,
                    presMode: desc(V, 'webkitPresentationMode'),
                    presVal: v.webkitPresentationMode,
                    // 真机：webkitPresentationMode 只在 HTMLVideoElement，不在
                    // HTMLMediaElement（容易挂错层级）
                    presOnMedia: desc(P, 'webkitPresentationMode'),
                    badRecv: (() => { try { P.webkitKeys; return 'ok'; }
                        catch (x) { return 'throw:' + x.name; } })(),
                    availCtor: ctor ? {
                        len: ctor.length, name: ctor.name,
                        own: Object.getOwnPropertyNames(ctor),
                        protoOwn: Object.getOwnPropertyNames(ctor.prototype),
                        availDesc: desc(ctor.prototype, 'availability'),
                        noArg: (() => { try { return new ctor('x').availability; }
                            catch (x) { return 'throw:' + x.name; } })(),
                        withArg: (() => { try {
                            return new ctor('x', {availability: 'available'}).availability;
                        } catch (x) { return 'throw:' + x.name; } })(),
                        tag: (() => { try {
                            return Object.prototype.toString.call(new ctor('x'));
                        } catch (x) { return 'throw:' + x.name; } })(),
                        instOf: (() => { try {
                            const e = new ctor('x');
                            return [e instanceof ctor, e instanceof Event];
                        } catch (x) { return 'throw:' + x.name; } })(),
                        noNew: (() => { try { ctor('x'); return 'ok'; }
                            catch (x) { return 'throw:' + x.name; } })(),
                        native: nativeStr(ctor),
                    } : null,
                    mk: mk ? {
                        len: mk.length, name: mk.name,
                        own: Object.getOwnPropertyNames(mk),
                        protoOwn: Object.getOwnPropertyNames(mk.prototype),
                        isTypeSupported: typeof mk.isTypeSupported,
                        supported: (() => { try { return mk.isTypeSupported('x', 'y'); }
                            catch (x) { return 'throw:' + x.name; } })(),
                        noNew: (() => { try { new mk('x'); return 'ok'; }
                            catch (x) { return 'throw:' + x.name; } })(),
                    } : null,
                    sessionProto: sessionC
                        ? Object.getOwnPropertyNames(sessionC.prototype) : null,
                    msgProto: window.WebKitMediaKeyMessageEvent
                        ? Object.getOwnPropertyNames(WebKitMediaKeyMessageEvent.prototype) : null,
                    neededProto: window.WebKitMediaKeyNeededEvent
                        ? Object.getOwnPropertyNames(WebKitMediaKeyNeededEvent.prototype) : null,
                    errCodes: errC ? ['MEDIA_KEYERR_UNKNOWN', 'MEDIA_KEYERR_CLIENT',
                        'MEDIA_KEYERR_SERVICE', 'MEDIA_KEYERR_OUTPUT',
                        'MEDIA_KEYERR_HARDWARECHANGE', 'MEDIA_KEYERR_DOMAIN']
                        .map((k) => [k, errC[k]]) : null,
                    errDesc: errC ? desc(errC, 'MEDIA_KEYERR_UNKNOWN') : null,
                    errProtoCodes: errC
                        ? Object.getOwnPropertyNames(errC.prototype).filter((n) =>
                            n.indexOf('MEDIA_KEYERR_') === 0) : null,
                };
            })(),
            // ---- Notification 面（WebKit Notification.idl 口径）----
            // 真机与桌面内核在静态成员/原型成员/选项缺省值上全线不同，
            // 取证见 app/mobile_cdp_injector.py 的「Notification 面」注释块。
            notif: (() => {
                const N = window.Notification;
                const out = { type: typeof N };
                if (typeof N !== 'function') { return out; }
                const P = N.prototype;
                const dd = (o, n) => {
                    const x = descOf(o, n);
                    return x ? [x.get ? 'accessor' : 'data', x.writable,
                                x.enumerable, x.configurable] : null;
                };
                out.len = N.length;
                out.own = Object.getOwnPropertyNames(N);
                out.protoOwn = Object.getOwnPropertyNames(P);
                out.permission = (() => { try { return N.permission; }
                    catch (e) { return 'throw:' + e.name; } })();
                out.permissionDesc = dd(N, 'permission');
                out.maxActionsIn = (() => { try { return 'maxActions' in N; }
                    catch (e) { return 'ERR'; } })();
                out.maxActions = (() => { try { return N.maxActions; }
                    catch (e) { return 'throw:' + e.name; } })();
                out.reqPermDesc = (() => {
                    const x = descOf(N, 'requestPermission');
                    return x ? [typeof x.value, x.writable, x.enumerable,
                                x.configurable, x.value.length] : null;
                })();
                out.chain = (() => {
                    const a = [];
                    let x = P;
                    for (let i = 0; i < 4 && x; i++) {
                        a.push(x === EventTarget.prototype
                            ? 'EventTarget.prototype'
                            : ((x.constructor && x.constructor.name) || 'obj'));
                        x = Object.getPrototypeOf(x);
                    }
                    return a;
                })();
                out.protoDesc = (() => {
                    const x = descOf(N, 'prototype');
                    return x ? [x.writable, x.enumerable, x.configurable] : null;
                })();
                out.tag = Object.prototype.toString.call(P);
                out.inst = (() => {
                    try {
                        const n = new N('t', {body: 'b', tag: 'tg',
                            icon: 'https://example.com/i.png', silent: true,
                            dir: 'rtl', lang: 'en', data: {a: 1}});
                        let hits = 0;
                        n.addEventListener('click', () => { hits++; });
                        n.dispatchEvent(new Event('click'));
                        return {
                            title: n.title, body: n.body, tag: n.tag,
                            icon: n.icon, silent: n.silent, dir: n.dir,
                            lang: n.lang, data: n.data, navigate: n.navigate,
                            own: Object.getOwnPropertyNames(n),
                            isET: n instanceof EventTarget,
                            isN: n instanceof N, hits,
                            show: String(n.show()),
                            close: String(n.close()),
                        };
                    } catch (e) { return 'throw:' + e.name; }
                })();
                out.defaults = (() => {
                    try {
                        const n = new N('t');
                        return {icon: n.icon, silent: n.silent, dir: n.dir,
                                lang: n.lang, body: n.body, tag: n.tag,
                                data: n.data, navigate: n.navigate};
                    } catch (e) { return 'throw:' + e.name; }
                })();
                out.silentFalse = (() => {
                    try { return new N('t', {silent: false}).silent; }
                    catch (e) { return 'throw:' + e.name; }
                })();
                out.noNew = (() => { try { N('t'); return 'ok'; }
                    catch (e) { return 'throw:' + e.name; } })();
                out.badRecv = (() => { try { P.title; return 'ok'; }
                    catch (e) { return 'throw:' + e.name; } })();
                out.badRecvNav = (() => { try { P.navigate; return 'ok'; }
                    catch (e) { return 'throw:' + e.name; } })();
                out.handlerLoop = (() => {
                    try {
                        const n = new N('t');
                        const f = () => {};
                        n.ondisplay = f;
                        const same = n.ondisplay === f;
                        n.ondisplay = null;
                        return [same, n.ondisplay];
                    } catch (e) { return 'throw:' + e.name; }
                })();
                out.showBadRecv = (() => { try { P.show(); return 'ok'; }
                    catch (e) { return 'throw:' + e.name; } })();
                out.native = nativeStr(N);
                return out;
            })(),
            // ---- WebKit 原生触控工厂：document.createTouch / createTouchList ----
            // 检测站按「声明 iOS 但无 createTouch」直接判「现代 Blink 内核」。
            // 真机形态（Playwright WebKit 27.2 实测，见 injector 第 12 块注释）：
            // 扩展四参全部生效、Touch 表面只有 webkit* 前缀成员、构造器不可构造。
            touchFactory: (() => {
                const D = Document.prototype;
                const out = {
                    ct: typeof document.createTouch,
                    ctl: typeof document.createTouchList,
                };
                // 原型面与工厂是否存在于无关：Android 上用来断言「没有被 iOS
                // 补丁改成 WebKit 口径」。
                out.touchProto = typeof Touch === 'function'
                    ? Object.getOwnPropertyNames(Touch.prototype) : null;
                out.touchListProto = typeof TouchList === 'function'
                    ? Object.getOwnPropertyNames(TouchList.prototype) : null;
                out.touchEventProto = typeof TouchEvent === 'function'
                    ? Object.getOwnPropertyNames(TouchEvent.prototype) : null;
                if (out.ct !== 'function' || out.ctl !== 'function') {
                    return out;
                }
                const dd = (o, n) => {
                    const x = descOf(o, n);
                    return x ? [x.get ? 'accessor' : 'data', x.writable,
                                x.enumerable, x.configurable] : null;
                };
                out.ctDesc = dd(D, 'createTouch');
                out.ctlDesc = dd(D, 'createTouchList');
                out.ctLen = document.createTouch.length;
                out.ctlLen = document.createTouchList.length;
                out.ctName = document.createTouch.name;
                out.native = nativeStr(document.createTouch);
                out.own = Object.getOwnPropertyNames(document.createTouch);
                // 构造函数：真机两者都不可构造（Illegal constructor）
                out.newTouch = (() => { try { new Touch({}); return 'ok'; }
                    catch (e) { return 'throw:' + e.name; } })();
                out.newTouchList = (() => { try { new TouchList(); return 'ok'; }
                    catch (e) { return 'throw:' + e.name; } })();
                out.touchLen = Touch.length;
                out.touchDesc = (() => {
                    const x = descOf(window, 'Touch');
                    return x ? [x.writable, x.enumerable, x.configurable] : null;
                })();
                // 全参调用：九项逐个回读
                out.full = (() => {
                    try {
                        const t = document.createTouch(
                            window, document.body, 7, 100, 200, 300, 400, 5, 6, 45, 0.75);
                        return {
                            identifier: t.identifier,
                            target: t.target === document.body,
                            pageX: t.pageX, pageY: t.pageY,
                            clientX: t.clientX, clientY: t.clientY,
                            screenX: t.screenX, screenY: t.screenY,
                            wkRX: t.webkitRadiusX, wkRY: t.webkitRadiusY,
                            wkRot: t.webkitRotationAngle, wkForce: t.webkitForce,
                            // 真机没有无前缀成员：`in` 为 false、读取为 undefined
                            hasForce: 'force' in t, hasRadiusX: 'radiusX' in t,
                            force: String(t.force), radiusX: String(t.radiusX),
                            rotationAngle: String(t.rotationAngle),
                            own: Object.getOwnPropertyNames(t),
                            tag: Object.prototype.toString.call(t),
                            instOf: t instanceof Touch,
                            protoOk: Object.getPrototypeOf(t) === Touch.prototype,
                        };
                    } catch (e) { return 'throw:' + e.name; }
                })();
                // 无参：target 为 null、数值项为 0
                out.minimal = (() => {
                    try {
                        const t = document.createTouch(window);
                        return {target: String(t.target), identifier: t.identifier,
                                pageX: t.pageX, pageY: t.pageY,
                                wkForce: t.webkitForce, own: Object.getOwnPropertyNames(t)};
                    } catch (e) { return 'throw:' + e.name; }
                })();
                // 字符串参数按 WebKit 语义强制转换
                out.coerce = (() => {
                    try {
                        const t = document.createTouch(
                            window, document.body, '7', '100', '200', 0, 0, '5', '6', 0, 0.5);
                        return [t.identifier, t.pageX, t.webkitRadiusX,
                                t.webkitRotationAngle, t.webkitForce];
                    } catch (e) { return 'throw:' + e.name; }
                })();
                // TouchList：索引与 item() 同源、越界为 null、空列表长度 0
                out.list = (() => {
                    try {
                        const t = document.createTouch(window, document.body, 1, 0, 0, 0, 0, 0, 0, 0, 0);
                        const t2 = document.createTouch(window, document.body, 2, 0, 0, 0, 0, 0, 0, 0, 0);
                        const tl = document.createTouchList(t, t2);
                        const tl0 = document.createTouchList();
                        return {
                            len: tl.length, isTL: tl instanceof TouchList,
                            same0: tl[0] === t, same1: tl[1] === t2,
                            item0: tl.item(0) === t,
                            itemNeg: String(tl.item(-1)), itemOOR: String(tl.item(5)),
                            own: Object.getOwnPropertyNames(tl),
                            protoOk: Object.getPrototypeOf(tl) === TouchList.prototype,
                            len0: tl0.length, isTL0: tl0 instanceof TouchList,
                        };
                    } catch (e) { return 'throw:' + e.name; }
                })();
                // 坏 receiver：两个工厂方法都走原生 receiver 校验
                out.badRecv = (() => { try { D.createTouch.call({}, window); return 'ok'; }
                    catch (e) { return 'throw:' + e.name; } })();
                out.badRecvList = (() => { try { D.createTouchList.call({}); return 'ok'; }
                    catch (e) { return 'throw:' + e.name; } })();
                return out;
            })(),
        },
        // ---- F-06 / F-17 / F-18 / F-31 / F-32 / F-33 / F-34：读数与成员面 ----
        poTypes: (typeof PerformanceObserver === 'function'
            && PerformanceObserver.supportedEntryTypes)
            ? Array.from(PerformanceObserver.supportedEntryTypes) : null,
        poFrozen: (typeof PerformanceObserver === 'function'
            && PerformanceObserver.supportedEntryTypes)
            ? Object.isFrozen(PerformanceObserver.supportedEntryTypes) : null,
        poDesc: (() => {
            try {
                const d = descOf(PerformanceObserver, 'supportedEntryTypes');
                if (!d) { return null; }
                return {get: typeof d.get, writable: d.writable,
                        enumerable: d.enumerable, configurable: d.configurable};
            } catch (e) { return 'ERR:' + e.name; }
        })(),
        poWriteBlocked: (() => {
            try {
                PerformanceObserver.supportedEntryTypes = ['x'];
                return JSON.stringify(PerformanceObserver.supportedEntryTypes);
            } catch (e) { return 'throw:' + e.name; }
        })(),
        audioState: (() => {
            try {
                const Ctor = window.AudioContext || window.webkitAudioContext;
                const c = new Ctor();
                const o = {state: c.state, baseState: c.baseLatency !== undefined};
                try { c.close(); } catch (e) {}
                return o;
            } catch (e) { return 'throw:' + e.name; }
        })(),
        // F-96：baseLatency 是 WebKit 的 framesPerBuffer(128)/sampleRate，
        // 关闭后归 0；Blink 除的是自己的缓冲深度（48k 256 / 44.1k 236），
        // 倍差单行可读（/tmp/f585、/tmp/f586）。
        audioLatency: await (async () => {
            try {
                const Ctor = window.AudioContext || window.webkitAudioContext;
                const o = {};
                const d = new Ctor();
                o.dflt = d.baseLatency;
                o.dfltSr = d.sampleRate;
                o.out = d.outputLatency;
                o.samples = d.baseLatency * d.sampleRate;
                const c44 = new Ctor({ sampleRate: 44100 });
                o.s44 = c44.baseLatency;
                o.s44Samples = c44.baseLatency * c44.sampleRate;
                const c96 = new Ctor({ sampleRate: 96000 });
                o.s96 = c96.baseLatency;
                try { c44.close(); } catch (e) {}
                try { c96.close(); } catch (e) {}
                const closed = new Ctor();
                const p = closed.close();
                o.closedIsPromise = !!(p && typeof p.then === 'function');
                await p;
                o.closedState = closed.state;
                o.closedBase = closed.baseLatency;
                return o;
            } catch (e) { return 'throw:' + e.name; }
        })(),
        audioMembers: (() => {
            const proto = window.AudioContext ? window.AudioContext.prototype : null;
            if (!proto) { return null; }
            return {
                sinkId: 'sinkId' in proto,
                setSinkId: 'setSinkId' in proto,
                onsinkchange: 'onsinkchange' in proto,
                playbackStats: 'playbackStats' in proto,
                basePlaybackStats: window.BaseAudioContext
                    ? ('playbackStats' in window.BaseAudioContext.prototype) : null,
            };
        })(),
        orientAngle: screen.orientation ? screen.orientation.angle : null,
        orientType: screen.orientation ? screen.orientation.type : null,
        // ScreenOrientation.lock()/unlock() are Chromium-only.  iOS Safari's
        // orientation object is read-only; keeping these values in the runtime
        // probe catches a regression in the prototype drop table.
        orientLock: screen.orientation ? typeof screen.orientation.lock : null,
        orientUnlock: screen.orientation ? typeof screen.orientation.unlock : null,
        orientLockIn: screen.orientation ? ('lock' in screen.orientation) : null,
        orientUnlockIn: screen.orientation ? ('unlock' in screen.orientation) : null,
        // F-90：iOS 普通浏览上下文里 Notification 整体缺席（Android 侧存在，
        // 故保留 permission 读值供 Android 断言）。
        notifPerm: typeof Notification === 'function' ? Notification.permission : null,
        notifAbsent: (() => {
            const out = {
                type: typeof Notification,
                inWin: 'Notification' in window,
                eventType: typeof NotificationEvent,
                pushManager: typeof PushManager,
                pushSub: typeof PushSubscription,
                pushOpts: typeof PushSubscriptionOptions,
                pushEvent: typeof PushEvent,
                pushMsg: typeof PushMessageData,
                winPushManager: (() => {
                    try { return typeof window.pushManager; } catch (e) { return 'ERR'; }
                })(),
                swrPush: (() => {
                    try {
                        const C = window.ServiceWorkerRegistration;
                        if (typeof C !== 'function') { return 'absent'; }
                        return 'pushManager' in C.prototype;
                    } catch (e) { return 'ERR'; }
                })(),
                // F-102：其余 Blink 专有 / pref 门控成员
                swrDrops: (() => {
                    try {
                        const C = window.ServiceWorkerRegistration;
                        if (typeof C !== 'function') { return 'absent'; }
                        const P = C.prototype;
                        const out = {};
                        ['sync', 'periodicSync', 'backgroundFetch',
                         'paymentManager', 'cookies', 'pushManager']
                            .forEach((n) => { out[n] = n in P; });
                        // 反向保留：navigationPreload 默认开，真机存在
                        out.navigationPreload = 'navigationPreload' in P;
                        return out;
                    } catch (e) { return 'ERR'; }
                })(),
            };
            return out;
        })(),
        consoleHasContext: 'context' in console,
        consoleHasCreateTask: 'createTask' in console,
        consoleHasMemory: 'memory' in console,
        consoleNames: Object.getOwnPropertyNames(console).sort(),
        // ---- F-26 / F-27：Chromium 专属原型成员应缺席 ----
        protoDrop: (() => {
            const pick = (ctorName, members) => {
                const C = window[ctorName];
                if (typeof C !== 'function') { return {ctor: 'absent'}; }
                const r = {};
                members.forEach((m) => { r[m] = m in C.prototype; });
                return r;
            };
            return {
                rtc: pick('RTCPeerConnection',
                    ['addStream', 'removeStream', 'createDTMFSender',
                     'getLocalStreams', 'getRemoteStreams',
                     'onaddstream', 'onremovestream']),
                fontFace: pick('FontFace', ['ascentOverride', 'descentOverride',
                    'lineGapOverride', 'variationSettings', 'variant']),
                inputIncremental: pick('HTMLInputElement', ['incremental']),
                pointerEvent: pick('PointerEvent', ['persistentDeviceId']),
                intersector: pick('IntersectionObserver', ['delay', 'trackVisibility']),
                xhr: pick('XMLHttpRequest',
                    ['setAttributionReporting', 'setPrivateToken']),
                element: pick('Element',
                    ['setHTML', 'moveBefore', 'elementTiming', 'fakeShadowRoot',
                     'activeViewTransition']),
                document: pick('Document',
                    ['exitPointerLock', 'requestStorageAccessFor', 'featurePolicy',
                     'hasPrivateToken', 'hasRedemptionRecord',
                     'hasUnpartitionedCookieAccess', 'wasDiscarded', 'prerendering']),
                screen: pick('Screen', ['isExtended', 'onchange']),
                eventTarget: pick('EventTarget', ['when']),
                anchor: pick('HTMLAnchorElement',
                    ['attributionSrc', 'interestForElement', 'browsingTopics',
                     'sharedStorageWritable']),
                file: pick('File', ['lastModifiedDate']),
                webgl: pick('WebGLRenderingContext',
                    ['makeXRCompatible', 'drawingBufferStorage', 'drawingBufferFormat',
                     'unpackColorSpace']),
                // F-106：四项的真实宿主是 WebGL2RenderingContext
                webgl2: pick('WebGL2RenderingContext',
                    ['makeXRCompatible', 'drawingBufferStorage', 'drawingBufferFormat',
                     'unpackColorSpace']),
                // F-103 / F-104 / F-105 / F-108 / F-109 / F-111 / F-112 / F-113
                mediaDevices: pick('MediaDevices', ['setCaptureHandleConfig']),
                mediaTrack: pick('MediaStreamTrack',
                    ['getCaptureHandle', 'oncapturehandlechange']),
                canvas2d: pick('CanvasRenderingContext2D',
                    ['fontKerning', 'fontStretch', 'fontVariantCaps', 'isContextLost',
                     'lang', 'textRendering']),
                // F-226：filter 也已移入 drops——它来自 `includes CanvasFilters`，
                // 而 WebKit 的 `CanvasFiltersEnabled` 默认 false，该 mixin 永不生成。
                canvas2dKeep: pick('CanvasRenderingContext2D', ['filter']),
                mediaMetadata: pick('MediaMetadata', ['chapterInfo']),
                mediaRecorder: pick('MediaRecorder', ['audioBitrateMode']),
                mediaKeys: pick('MediaKeys', ['getStatusForPolicy']),
                request: pick('Request', ['isHistoryNavigation', 'targetAddressSpace']),
                htmlElement: pick('HTMLElement',
                    ['editContext', 'virtualKeyboardPolicy', 'onpointerrawupdate',
                     'onbeforexrselect', 'oncontextlost', 'oncontextrestored',
                     'onscrollsnapchange', 'onscrollsnapchanging']),
                mediaElement: pick('HTMLMediaElement',
                    ['captureStream', 'controlsList', 'loading',
                     'setSinkId', 'sinkId', 'audioTracks', 'videoTracks',
                     'onsinkchange']),
                iframe: pick('HTMLIFrameElement',
                    ['adAuctionHeaders', 'allowPaymentRequest', 'browsingTopics',
                     'credentialless', 'csp', 'featurePolicy', 'privateToken',
                     'sharedStorageWritable']),
                area: pick('HTMLAreaElement', ['attributionSrc', 'interestForElement']),
                image: pick('HTMLImageElement',
                    ['attributionSrc', 'interestForElement', 'browsingTopics',
                     'sharedStorageWritable']),
                elementExtra: pick('Element',
                    ['startViewTransition', 'onbeforecopy', 'onbeforecut',
                     'onbeforepaste', 'onsearch']),
                // F-115 / F-117：WebKit 落点在 Element/HTMLElement，应保留
                handlerKeep: {
                    focusin: 'onfocusin' in document.body,
                    beforecopyBody: 'onbeforecopy' in document.body,
                    beforecopyRoot: 'onbeforecopy' in document.documentElement,
                    beforecopyDoc: 'onbeforecopy' in document,
                    ariaNotify: 'ariaNotify' in Element.prototype,
                    docSVT: 'startViewTransition' in Document.prototype,
                },
                // F-118 / F-119：WebKit 独有处理器。F-118 的 5 名在 Element 上
                // （[NotEnumerable]，root/body 按继承命中）；F-119 的 pageswap /
                // pagereveal 只转发到 body/frameset，root 必须仍为 false。
                webkitHandlers: (() => {
                    const names = ['onbeforeload', 'onwebkitneedkey',
                        'onwebkitpresentationmodechanged',
                        'onwebkitcurrentplaybacktargetiswirelesschanged',
                        'onwebkitplaybacktargetavailabilitychanged'];
                    const out = {root: {}, body: {}, own: {}, enum: {}};
                    for (const n of names) {
                        out.root[n] = n in document.documentElement;
                        out.body[n] = n in document.body;
                        const d = Object.getOwnPropertyDescriptor(
                            Element.prototype, n);
                        out.own[n] = !!d;
                        out.enum[n] = d ? d.enumerable : null;
                    }
                    out.pageswapBody = 'onpageswap' in document.body;
                    out.pagerevealBody = 'onpagereveal' in document.body;
                    out.pageswapRoot = 'onpageswap' in document.documentElement;
                    out.pagerevealRoot = 'onpagereveal' in document.documentElement;
                    out.pageswapWindow = 'onpageswap' in window;
                    const bp = Object.getOwnPropertyDescriptor(
                        HTMLBodyElement.prototype, 'onpageswap');
                    const fp2 = Object.getOwnPropertyDescriptor(
                        HTMLFrameSetElement.prototype, 'onpagereveal');
                    out.bodyOwn = !!bp;
                    out.frameOwn = !!fp2;
                    out.bodyEnum = bp ? bp.enumerable : null;
                    out.bodyNull = document.body.onpageswap;
                    out.bodyCtor = typeof HTMLBodyElement;
                    out.frameCtor = typeof HTMLFrameSetElement;
                    out.bodyProtoHas = (typeof HTMLBodyElement === 'function')
                        ? 'onpageswap' in HTMLBodyElement.prototype : false;
                    out.frameProtoHas = (typeof HTMLFrameSetElement === 'function')
                        ? 'onpagereveal' in HTMLFrameSetElement.prototype : false;
                    return out;
                })(),
                webglConst: (() => {
                    const P = window.WebGLRenderingContext;
                    if (!P) { return null; }
                    return {RGB8: 'RGB8' in P, RGBA8: 'RGBA8' in P};
                })(),
                imageData: pick('ImageData', ['pixelFormat']),
                viewport: pick('VisualViewport', ['onscrollend']),
            };
        })(),
        // ---- F-31：storage.estimate 口径（异步，见下方 out.storageEstimate）----
        // ---- F-19：container-only 查询应为 maybe（WebKit MIMETypeCache 语义）----
        canPlayIos: (() => {
            const v = document.createElement('video');
            const probe = (t) => { try { return v.canPlayType(t); } catch (e) { return 'ERR'; } };
            return {
                mpeg: probe('audio/mpeg'),
                mp3Codec: probe('audio/mpeg; codecs="mp3"'),
                aac: probe('audio/aac'),
                mp3: probe('audio/mp3'),
                flac: probe('audio/flac'),
                flacCodec: probe('audio/flac; codecs="flac"'),
                flacMp4: probe('audio/mp4; codecs="flac"'),
                quicktime: probe('video/quicktime'),
                dvh1: probe('video/mp4; codecs="dvh1.05.06"'),
                av01: probe('video/mp4; codecs="av01.0.05M.08"'),
                mp4a405: probe('audio/mp4; codecs="mp4a.40.5"'),
                avc1Codec: probe('video/mp4; codecs="avc1.42E01E"'),
                hls: probe('application/vnd.apple.mpegurl'),
                unknownH264: probe('video/h264'),
                emptyStr: probe(''),
                // ---- F-143：白名单语义验收串（清单 §49 修复顺序 2）----
                // 这些串旧实现全部透传宿主 Blink：opus/mp3-in-mp4 → probably、
                // x-matroska → maybe、hev1 版本化 → probably。
                opusMp4: probe('audio/mp4; codecs="opus"'),
                mp3Mp4: probe('audio/mp4; codecs="mp3"'),
                mkv: probe('video/x-matroska'),
                mkvCodec: probe('video/x-matroska; codecs="avc1"'),
                hev1Full: probe('video/mp4; codecs="hev1.1.6.L93.B0"'),
                avi: probe('video/avi'),
                // 白名单容器族（F-125）：容器命中且无 codecs → maybe
                gpp2: probe('video/3gpp2'),
                aiff: probe('audio/aiff'),
                basic: probe('audio/basic'),
                xm4a: probe('audio/x-m4a'),
                mp2t: probe('video/mp2t'),
                caf: probe('audio/x-caf'),
                aacp: probe('audio/aacp'),
                wavePcm: probe('audio/wave; codecs="1"'),
                // 白名单外 / 未知 codec 一律 ''
                oggContainer: probe('audio/ogg'),
                webmCodec: probe('video/webm; codecs="vp8"'),
                noArg: (function () {
                    try { return 'no-throw:' + v.canPlayType(); }
                    catch (e) { return e.name + ':' + e.message; }
                })(),
            };
        })(),
        // ---- F-25 / F-36：真机有、Chromium 缺的 WebKit 面 ----
        // async：wcInit 里要 await flush() 的拒绝值（F-203 那一句只在 promise
        // 落回页面时才可见，同步段两侧都只是 Promise）。
        addMembers: await (async () => {
            const has = (proto, names) => {
                const r = {};
                names.forEach((n) => {
                    let v;
                    try { v = proto[n]; } catch (e) { v = 'THROW'; }
                    r[n] = {inn: n in proto, type: typeof v};
                });
                return r;
            };
            const P = (n) => window[n] && window[n].prototype;
            const iface = {};
            ['AudioSession', 'MediaController', 'XMLHttpRequestProgressEvent',
             'SVGViewSpec', 'CSSValue', 'CSSPrimitiveValue', 'CSSValueList',
             'RGBColor', 'Rect', 'Counter', 'SVGPathSeg', 'MathMLMathElement',
             'DataCue', 'VTTRegion', 'ManagedMediaSource', 'ManagedSourceBuffer',
             'BufferedChangeEvent', 'VideoTrack', 'AudioTrack', 'VideoTrackList',
             'AudioTrackList', 'AudioTrackConfiguration', 'MediaRecorderErrorEvent',
             'OverconstrainedErrorEvent', 'FileSystemEntry', 'FileSystemDirectoryEntry',
             'FileSystemFileEntry', 'FileSystemDirectoryReader', 'Report',
             'FontFaceSet', 'StylePropertyMapReadOnly', 'CSSMathValue',
             'CSSNumericValue', 'CSSUnitValue', 'CSSKeywordValue', 'CSSImageValue',
             'CSSTransformComponent', 'CSSStyleValue', 'SpeechRecognitionResultList',
             'SpeechRecognitionResult', 'SpeechRecognitionAlternative',
             'ApplePayError', 'FileSystem',
             'TextTrack', 'TextTrackCue',
             // 内核原生提供、走 repair 路线的接口：构造文案必须已被换成
             // WebKit 短文案（Blink 长句 'Failed to construct …' 即漏网）。
             'AudioDecoder', 'AudioEncoder', 'VideoDecoder', 'VideoEncoder',
             'NavigationPreloadManager'].forEach((n) => {
                const C = window[n];
                if (typeof C !== 'function') { iface[n] = 'absent'; return; }
                const d = Object.getOwnPropertyDescriptor(window, n);
                const msgOf = (f) => {
                    try { f(); return 'ok'; }
                    catch (e) { return 'throw:' + e.name + ':'
                        + String(e.message).slice(0, 24); }
                };
                iface[n] = {len: C.length, ctor: msgOf(() => new C()),
                            noNew: msgOf(() => C()),
                            en: d && d.enumerable,
                            wr: d && d.writable,
                            tag: Object.prototype.toString.call(C.prototype),
                            proto: Object.getOwnPropertyNames(C.prototype)};
            });
            const wcMem = (function () {
                // 成员级文案（F-132 延伸）：接收者 / 参数个数 / 字典转换三层
                // 的口径，外加 Blink 独有的重载别名键（configure:1 等）。
                // iOS 要 WebKit 那一套，Android 保持宿主 Blink 原样。
                const msgOf = (f) => {
                    try { f(); return 'ok'; }
                    catch (e) { return 'T|' + e.name + '|' + e.message; }
                };
                const VALID = {
                    VideoDecoder: {codec: 'vp8'},
                    AudioDecoder: {codec: 'opus', sampleRate: 48000, numberOfChannels: 2},
                    VideoEncoder: {codec: 'vp8', width: 64, height: 64},
                    AudioEncoder: {codec: 'opus', sampleRate: 48000, numberOfChannels: 2},
                };
                const o = {};
                ['VideoDecoder', 'AudioDecoder', 'VideoEncoder', 'AudioEncoder']
                    .forEach((n) => {
                        const C = window[n];
                        if (typeof C !== 'function') { o[n] = 'absent'; return; }
                        const P = C.prototype;
                        const take = (n === 'VideoEncoder' || n === 'AudioEncoder')
                            ? 'encode' : 'decode';
                        const mk = () => new C({output: () => {}, error: () => {}});
                        const sd = Object.getOwnPropertyDescriptor(P, 'state');
                        o[n] = {
                            colon: Object.getOwnPropertyNames(P)
                                .some((k) => k.indexOf(':') > 0),
                            stateRecv: msgOf(() => sd.get.call({})),
                            cfgRecv: msgOf(() => P.configure.call({}, {codec: 'vp8'})),
                            cfgNoArgs: msgOf(() => mk().configure()),
                            cfgPrim: msgOf(() => mk().configure(5)),
                            cfgEmpty: msgOf(() => mk().configure({})),
                            takeRecv: msgOf(() => P[take].call({}, 5)),
                            takeNoArgs: msgOf(() => mk()[take]()),
                            takePrim: msgOf(() => mk()[take](5)),
                            closeRecv: msgOf(() => P.close.call({})),
                            flushRecv: msgOf(() => { P.flush.call({}).catch(() => {}); }),
                            okCfg: msgOf(() => { const x = mk(); x.configure(VALID[n]); x.close(); }),
                        };
                    });
                return o;
            })();
            const wcInit = await (async () => {
                // 构造器 init 字典（F-202）+ 闭合/未配置态（F-203）。期望串来自
                // /tmp/fb152s/mcinit6.py 的 WebKit 26.5 实测表（108 行）。iOS 要
                // WebKit 那一套，Android 保持宿主 Blink 原样（没人断言）。
                const msgOf = (f) => {
                    try { f(); return 'ok'; }
                    catch (e) { return 'T|' + e.name + '|' + e.message; }
                };
                const VALID = {
                    VideoDecoder: {codec: 'vp8'},
                    AudioDecoder: {codec: 'opus', sampleRate: 48000, numberOfChannels: 2},
                    VideoEncoder: {codec: 'vp8', width: 64, height: 64},
                    AudioEncoder: {codec: 'opus', sampleRate: 48000, numberOfChannels: 2},
                };
                // decode/encode 的参数必须是真实例：本层的顺序是
                // 接收者 → arity → 实例 → 状态，实例不对就轮不到状态那句。
                const argOf = (n) => {
                    if (n === 'VideoDecoder') {
                        return new EncodedVideoChunk({type: 'key', timestamp: 0,
                                                      duration: 1,
                                                      data: new Uint8Array(64)});
                    }
                    if (n === 'AudioDecoder') {
                        return new EncodedAudioChunk({type: 'key', timestamp: 0,
                                                      duration: 1,
                                                      data: new Uint8Array(64)});
                    }
                    if (n === 'VideoEncoder') {
                        // I420 8x8 需要 96 字节，给 128：尺寸不够会先报
                        // VideoFrame 的构造文案，测不到 codec 这一族。
                        return new VideoFrame(new Uint8Array(128),
                            {format: 'I420', codedWidth: 8, codedHeight: 8,
                             timestamp: 0, duration: 1000});
                    }
                    return new AudioData({format: 's16', sampleRate: 48000,
                                          numberOfFrames: 4, numberOfChannels: 1,
                                          timestamp: 0, data: new Uint8Array(8)});
                };
                const flushErr = async (x) => {
                    try { await x.flush(); return 'resolved'; }
                    catch (e) { return e.name + '|' + e.message; }
                };
                const o = {};
                for (const n of ['VideoDecoder', 'AudioDecoder',
                                 'VideoEncoder', 'AudioEncoder']) {
                    const C = window[n];
                    if (typeof C !== 'function') { o[n] = 'absent'; continue; }
                    const take = (n === 'VideoEncoder' || n === 'AudioEncoder')
                        ? 'encode' : 'decode';
                    const F = () => {};
                    let x;
                    try { x = new C({output: F, error: F}); }
                    catch (e) { o[n] = 'noctor|' + e.name + '|' + e.message; continue; }
                    const rows = {
                        noArgs: msgOf(() => new C()),
                        prim: msgOf(() => new C(5)),
                        nul: msgOf(() => new C(null)),
                        empty: msgOf(() => new C({})),
                        // outBad 报的是 error 缺失而不是 output——这条才真正
                        // 锁住「字典成员逆序转换」，正序写法过不了。
                        outBad: msgOf(() => new C({output: 1})),
                        errBad: msgOf(() => new C({error: 1})),
                        outUndef: msgOf(() => new C({output: undefined, error: F})),
                        getter: msgOf(() => {
                            const d = {output: F};
                            Object.defineProperty(d, 'error',
                                {get() { throw new Error('boom'); },
                                 enumerable: true, configurable: true});
                            return new C(d);
                        }),
                        freshTake: msgOf(() => x[take](argOf(n))),
                        flushFresh: await flushErr(x),
                        okCfg: msgOf(() => x.configure(VALID[n])),
                    };
                    x = new C({output: F, error: F});
                    try { x.configure(VALID[n]); } catch (e) {}
                    try { x.close(); } catch (e) {}
                    rows.closedCfg = msgOf(() => x.configure(VALID[n]));
                    rows.closedTake = msgOf(() => x[take](argOf(n)));
                    rows.closedReset = msgOf(() => x.reset());
                    rows.closedClose = msgOf(() => x.close());
                    rows.flushClosed = await flushErr(x);
                    o[n] = rows;
                }
                return o;
            })();
            const wcData = (() => {
                // 数据类构造器的 init 字典文案（F-202b）。期望串来自
                // /tmp/fb152s/mcrows.py 的 WebKit 26.5 实测表（66 行里 65 行
                // 与打了补丁的 152 完全一致；差的那行是 VideoFrame 图像形的
                // format，BGRA vs RGBA，属取值差异不在本条门禁内）。
                const msgOf = (f) => {
                    try { const r = f(); return r === undefined ? 'ok' : String(r); }
                    catch (e) { return 'T|' + e.name + '|' + e.message; }
                };
                const buf = new ArrayBuffer(256);
                const u8 = new Uint8Array(buf);
                const cv = new OffscreenCanvas(8, 8);
                // 不涂一笔的画布在 Blink 里是「no data」，会先撞 F-204② 的
                // Invalid source state，测不到这一族；WebKit 两种都收。
                cv.getContext('2d').fillRect(0, 0, 8, 8);
                const okVb = {format: 'I420', codedWidth: 8, codedHeight: 8,
                              timestamp: 0};
                const okAd = {format: 's16', sampleRate: 48000, numberOfFrames: 4,
                              numberOfChannels: 1, timestamp: 0,
                              data: new Uint8Array(8)};
                const okCh = {type: 'key', timestamp: 0, duration: 1, data: u8};
                const boom = (k) => {
                    const d = Object.assign({}, k);
                    Object.defineProperty(d, 'data',
                        {get() { throw new Error('boom'); },
                         enumerable: true, configurable: true});
                    return d;
                };
                const boomTs = () => {
                    const d = Object.assign({}, okVb);
                    Object.defineProperty(d, 'timestamp',
                        {get() { throw new Error('boom2'); },
                         enumerable: true, configurable: true});
                    return d;
                };
                const o = {};
                for (const n of ['EncodedVideoChunk', 'EncodedAudioChunk']) {
                    const C = self[n];
                    if (typeof C !== 'function') { o[n] = 'absent'; continue; }
                    o[n] = {
                        noArgs: msgOf(() => new C()),
                        prim: msgOf(() => new C(5)),
                        nul: msgOf(() => new C(null)),
                        empty: msgOf(() => new C({})),
                        typeBad: msgOf(() => new C({type: 'x', timestamp: 0,
                                                   data: u8})),
                        dataBad: msgOf(() => new C({type: 'key', timestamp: 0,
                                                   data: 5})),
                        // WebKit 的 chunk timestamp 是可选的，缺了取 0；Blink
                        // 必填。这条锁住 __wcDataSnap 的 tsFix 补值。
                        tsMissing: msgOf(() => new C({type: 'key', data: u8}).timestamp),
                        durNeg: msgOf(() => new C({type: 'key', timestamp: 0,
                                                  duration: -1, data: u8})),
                        durNaN: msgOf(() => new C({type: 'key', timestamp: 0,
                                                  duration: NaN, data: u8})),
                        tsInf: msgOf(() => new C({type: 'key', timestamp: Infinity,
                                                 data: u8})),
                        getter: msgOf(() => new C(boom(okCh))),
                        noNew: msgOf(() => C({type: 'key', timestamp: 0, data: u8})),
                        valid: msgOf(() => {
                            const x = new C(okCh);
                            return [x.type, x.timestamp, x.duration,
                                    x.byteLength].join();
                        }),
                    };
                }
                const C = self.AudioData;
                if (typeof C !== 'function') { o.AudioData = 'absent'; }
                else {
                    o.AudioData = {
                        noArgs: msgOf(() => new C()),
                        prim: msgOf(() => new C(5)),
                        nul: msgOf(() => new C(null)),
                        empty: msgOf(() => new C({})),
                        missFormat: msgOf(() => new C({sampleRate: 48000,
                            numberOfFrames: 4, numberOfChannels: 1, timestamp: 0,
                            data: u8})),
                        missSr: msgOf(() => new C({format: 's16',
                            numberOfFrames: 4, numberOfChannels: 1, timestamp: 0,
                            data: u8})),
                        missTs: msgOf(() => new C({format: 's16', sampleRate: 48000,
                            numberOfFrames: 4, numberOfChannels: 1, data: u8})),
                        formatBad: msgOf(() => new C(Object.assign({}, okAd,
                                                                    {format: 'x'}))),
                        dataBad: msgOf(() => new C(Object.assign({}, okAd,
                                                                  {data: 5}))),
                        srNaN: msgOf(() => new C(Object.assign({}, okAd,
                                                         {sampleRate: NaN}))),
                        tsInf: msgOf(() => new C(Object.assign({}, okAd,
                                                        {timestamp: Infinity}))),
                        ncNeg: msgOf(() => new C(Object.assign({}, okAd,
                                                     {numberOfChannels: -1}))),
                        nfBig: msgOf(() => new C(Object.assign({}, okAd,
                                                    {numberOfFrames: 4294967296}))),
                        getter: msgOf(() => new C(boom(okAd))),
                        noNew: msgOf(() => C(okAd)),
                        valid: msgOf(() => {
                            const x = new C(okAd);
                            return [x.format, x.sampleRate, x.numberOfFrames,
                                    x.numberOfChannels, x.timestamp,
                                    x.duration].join();
                        }),
                    };
                }
                const V = self.VideoFrame;
                if (typeof V !== 'function') { o.VideoFrame = 'absent'; }
                else {
                    o.VideoFrame = {
                        noArgs: msgOf(() => new V()),
                        prim: msgOf(() => new V(5)),
                        nul: msgOf(() => new V(null)),
                        emptyObj: msgOf(() => new V({})),
                        bufNoInit: msgOf(() => new V(new Uint8Array(128))),
                        bufInitPrim: msgOf(() => new V(new Uint8Array(128), 5)),
                        imgInitPrim: msgOf(() => new V(cv, 5)),
                        bufEmpty: msgOf(() => new V(u8, okVb)),
                        missFormat: msgOf(() => new V(u8, {codedWidth: 8,
                            codedHeight: 8, timestamp: 0})),
                        missCw: msgOf(() => new V(u8, {format: 'I420',
                            codedHeight: 8, timestamp: 0})),
                        missCh: msgOf(() => new V(u8, {format: 'I420',
                            codedWidth: 8, timestamp: 0})),
                        missTs: msgOf(() => new V(u8, {format: 'I420',
                            codedWidth: 8, codedHeight: 8})),
                        formatBad: msgOf(() => new V(u8, Object.assign({}, okVb,
                                                                       {format: 'x'}))),
                        cwNeg: msgOf(() => new V(u8, Object.assign({}, okVb,
                                                          {codedWidth: -1}))),
                        durNeg: msgOf(() => new V(u8, Object.assign({}, okVb,
                                                           {duration: -1}))),
                        tsStr: msgOf(() => new V(u8, Object.assign({}, okVb,
                                                          {timestamp: 'x'}))),
                        imgNoTs: msgOf(() => new V(cv, {duration: 1})),
                        alphaBad: msgOf(() => new V(cv, {alpha: 'x'})),
                        rectBad: msgOf(() => new V(cv, {visibleRect: 5})),
                        getter: msgOf(() => new V(u8, boomTs())),
                        noNew: msgOf(() => V(u8, okVb)),
                        validBuf: msgOf(() => {
                            const f = new V(u8, Object.assign({}, okVb,
                                                              {duration: 1000}));
                            return [f.format, f.codedWidth, f.codedHeight,
                                    f.timestamp, f.duration].join();
                        }),
                        validImg: msgOf(() => {
                            const f = new V(cv, {timestamp: 5, duration: 10});
                            return [f.timestamp, f.duration].join();
                        }),
                    };
                }
                return o;
            })();
            const wcCfg = await (async () => {
                // F-231①：configure 的能力判定跟 isConfigSupported 是同一张
                // WebKit 表，但失败要异步：同步返回时 state 已是 configured，
                // 下一个任务才报 NotSupportedError 并关实例。这一族此前只测
                // 了静态口（wcCodecs / wcIcs），实例口照收是漏网项。
                // 每条都等到判定窗口之后（60ms 足够）再读终态。
                if (typeof window.VideoDecoder !== 'function') { return 'absent'; }
                const wait = (ms) => new Promise((r) => setTimeout(r, ms));
                const one = async (Ctor, cfg) => {
                    const ev = [];
                    let d;
                    try { d = new Ctor({output: () => {},
                                        error: (e) => ev.push(e.name + '|' + e.message)}); }
                    catch (e) { return 'ctor:' + e.name; }
                    let st0;
                    try { d.configure(cfg); st0 = d.state; }
                    catch (e) { return 'sync:' + e.name + '|' + String(e.message).slice(0, 24); }
                    await wait(60);
                    let st = 'x';
                    try { st = d.state; } catch (e) {}
                    try { d.close(); } catch (e) {}
                    return 'st0=' + st0 + ',st=' + st
                        + (ev.length ? ',err=' + ev[0] : '');
                };
                const vd = (c) => ({codec: c, codedWidth: 16, codedHeight: 16});
                const VE = window.VideoEncoder;
                const out = {};
                for (const c of ['av01.0.04M.08', 'vp8.0', 'vp80', 'VP8',
                                 'vp09.01', 'vp09.00.10.08']) {
                    out[c] = await one(window.VideoDecoder, vd(c));
                }
                if (typeof VE === 'function') {
                    for (const c of ['av01.0.04M.08', 'vp8.0', 'vp80', 'VP8']) {
                        out['e_' + c] = await one(VE, {codec: c, width: 16, height: 16});
                    }
                    out['e_vp8'] = await one(VE, {codec: 'vp8', width: 16, height: 16});
                }
                out.vp8 = await one(window.VideoDecoder, vd('vp8'));
                // F-231① 的合成成功支：WebKit 收、Blink 在 configure 之后
                // 异步拒（`Unsupported configuration`）的那批——带非空
                // description 的 mp4a.40.* / flac / vorbis、opus+description、
                // Blink 窄解析不认的 pcm 变体。仿真走虚拟成功态，终态必须是
                // configured 且不出错；解码只有 flac 与 mp4a.40.* 会报 Cocoa
                // 那句。整表来自 /tmp/wcacc/js_audesc2.js 与 js_synthdec.js。
                if (typeof window.AudioDecoder === 'function') {
                    const D = (n) => new Uint8Array(n);
                    const ac = (c) => ({codec: c, sampleRate: 48000, numberOfChannels: 2});
                    const dec = async (cfg) => {
                        const ev = [];
                        let d;
                        try { d = new window.AudioDecoder({output: () => {},
                            error: (e) => ev.push(e.name + '|' + e.message)}); }
                        catch (e) { return 'ctor:' + e.name; }
                        try { d.configure(cfg); } catch (e) { return 'sync:' + e.name; }
                        let st0 = d.state;
                        try { d.decode(new EncodedAudioChunk({type: 'key', timestamp: 0,
                            data: D(4)})); } catch (e) { return 'dec:' + e.name; }
                        await wait(60);
                        let st = 'x';
                        try { st = d.state; } catch (e) {}
                        try { d.close(); } catch (e) {}
                        return 'st0=' + st0 + ',st=' + st
                            + (ev.length ? ',err=' + ev[0] : '');
                    };
                    out.ad_aacD = await one(window.AudioDecoder,
                        Object.assign(ac('mp4a.40.2'), {description: D(19)}));
                    out.ad_aacD_dec = await dec(
                        Object.assign(ac('mp4a.40.2'), {description: D(19)}));
                    out.ad_flacD = await one(window.AudioDecoder,
                        Object.assign(ac('flac'), {description: D(19)}));
                    out.ad_flacD_dec = await dec(
                        Object.assign(ac('flac'), {description: D(19)}));
                    out.ad_vorbD = await one(window.AudioDecoder,
                        Object.assign(ac('vorbis'), {description: D(19)}));
                    out.ad_vorbD_dec = await dec(
                        Object.assign(ac('vorbis'), {description: D(19)}));
                    out.ad_opusD = await one(window.AudioDecoder,
                        Object.assign(ac('opus'), {description: D(19)}));
                    out.ad_alawD_dec = await dec(
                        Object.assign(ac('alaw'), {description: D(19)}));
                    out.ad_pcmOdd = await one(window.AudioDecoder, ac('pcm--s16'));
                    out.ad_pcmD = await one(window.AudioDecoder,
                        Object.assign(ac('pcm-s16'), {description: D(0)}));
                }
                return out;
            })();
            const wcVal = (() => {
                // 数据类构造器过了「转换层」之后的**有效性**文案（F-205）。WebKit
                // 把这一族收进五句话：AudioData 一律 `Invalid init data`，
                // VideoFrame 按形状分 `buffer init is not valid` /
                // `overrideRect is not valid` / `VideoFrameInit is not valid`，
                // buffer 形字节不够再给 `Data is too small <收到> / <需要>`。
                // 整表逐行来自本采集器在 WebKit 26.5 上的实测（/tmp/fb152s/
                // mcvalrows2.py 直接把这段抠出来跑），74 行与打了补丁的 152 全等。
                // 单边接受的行不进表：AudioData.sampleRate 的 3000..768000 区间、
                // NV12 的奇数尺寸是接受域差，不是文案差（台账 §74）。
                const out = {};
                const t = (g, k, fn) => {
                    try {
                        const r = fn();
                        out[g][k] = (r === undefined || r === null)
                            ? 'ok'
                            : (typeof r === 'object' ? 'ok:obj' : 'ok:' + r);
                    } catch (e) { out[g][k] = e.name + '|' + e.message; }
                };
                const u8n = (n) => new Uint8Array(new ArrayBuffer(n));
                const okAd = {format: 's16', sampleRate: 48000,
                              numberOfFrames: 4, numberOfChannels: 1,
                              timestamp: 0, data: u8n(8)};
                out.Ad = {};
                if (typeof self.AudioData !== 'function') {
                    out.Ad = 'absent';
                } else {
                    // nc/nf 那几行先把字节给足，否则先撞上 data-too-small 那一句，
                    // 量不到「通道数/帧数不合法」。
                    const ad = (extra, n) => new AudioData(Object.assign(
                        {}, okAd, extra, {data: u8n(n)}));
                    t('Ad', 'nc0', () => ad({numberOfChannels: 0}, 4096));
                    t('Ad', 'ncBig', () => ad({numberOfChannels: 65536}, 4096));
                    t('Ad', 'nf0', () => ad({numberOfFrames: 0}, 4096));
                    t('Ad', 'nfMax', () => ad({numberOfFrames: 4294967295}, 4096));
                    t('Ad', 'nf1e9', () => ad({numberOfFrames: 1e9}, 4096));
                    t('Ad', 'durOvf', () => ad({numberOfFrames: 4294967295},
                                               65536).duration);
                    t('Ad', 'dataS16_1', () => ad({}, 1));
                    t('Ad', 'dataS16_7', () => ad({}, 7));
                    t('Ad', 'dataF32_8', () => ad({format: 'f32'}, 8));
                    t('Ad', 'dataU8_0', () => ad({format: 'u8'}, 0));
                    // WebKit 只要求 f32 sampleRate > 0（实测：0/-0/负数/负无穷小、
                    // false、'' 全拒）；Blink 还额外卡 3000..768000。F-206 之后
                    // 落在缝里的正向行由代造 + getter 回读补齐，可以进表了。
                    t('Ad', 'srZero', () => ad({sampleRate: 0}, 8));
                    t('Ad', 'srNegZero', () => ad({sampleRate: -0}, 8));
                    t('Ad', 'srNeg1', () => ad({sampleRate: -1}, 8));
                    t('Ad', 'srNegHalf', () => ad({sampleRate: -0.5}, 8));
                    t('Ad', 'srNegTiny', () => ad({sampleRate: -1e-9}, 8));
                    t('Ad', 'srNegBig', () => ad({sampleRate: -4294967296}, 8));
                    t('Ad', 'srFalse', () => ad({sampleRate: false}, 8));
                    t('Ad', 'srEmpty', () => ad({sampleRate: ''}, 8));
                    // 接受域：f32 > 0 但截断后落出内核区间；回读口径见台账 §95。
                    // 字节必须给足（s16 单声道 nf 帧要 2*nf），否则先撞 data-too-small。
                    const rd = (sr, nf) => {
                        const a = ad({sampleRate: sr,
                                      numberOfFrames: nf === undefined ? 8 : nf},
                                     nf === undefined ? 4096 : 4096);
                        const r = 'sr=' + a.sampleRate + ' du=' + a.duration;
                        a.close();
                        return r;
                    };
                    t('Ad', 'srTiny', () => rd(1e-6));
                    t('Ad', 'srHalf', () => rd(0.5));
                    t('Ad', 'srOne', () => rd(1));
                    t('Ad', 'srFrac2999', () => rd(2999.9, 7));
                    t('Ad', 'srFrac1_5', () => rd(1.5, 7));
                    t('Ad', 'sr1e10', () => rd(1e10));
                    t('Ad', 'sr1e12', () => rd(1e12));
                    t('Ad', 'srHuge', () => rd(1e20));
                    t('Ad', 'sr33e38', () => rd(3.4e38));
                    t('Ad', 'srUnder', () => rd(1e-46));
                    // 闭合态：两个数值成员都回 0 / null，且代造值不能漏出来。
                    t('Ad', 'closeRd', () => {
                        const a = ad({sampleRate: 44100.5, numberOfFrames: 7}, 4096);
                        const b = 'sr=' + a.sampleRate + ' du=' + a.duration;
                        a.close();
                        return b + ' | ' + a.sampleRate + ' ' + a.duration
                             + ' ' + a.numberOfFrames;
                    });
                    // 闭合态 clone：WebKit 报 detached，内核是另一句。
                    t('Ad', 'closeClone', () => {
                        const a = ad({}, 4096);
                        a.close();
                        a.clone();
                    });
                }
                const V = self.VideoFrame;
                out.Vb = {};
                if (typeof V !== 'function') {
                    out.Vb = 'absent';
                } else {
                    const iv = (extra, bytes) => new V(
                        u8n(bytes === undefined ? 96 : bytes),
                        Object.assign({format: 'I420', codedWidth: 8,
                                       codedHeight: 8, timestamp: 0}, extra));
                    t('Vb', 'cw0', () => iv({codedWidth: 0}, 4096));
                    t('Vb', 'ch0', () => iv({codedHeight: 0}, 4096));
                    t('Vb', 'dispZero', () => iv({displayWidth: 0,
                                                 displayHeight: 0}));
                    t('Vb', 'rectNegX', () => iv({visibleRect: {x: -1, y: 0,
                                            width: 4, height: 4}}));
                    t('Vb', 'rectNegY', () => iv({visibleRect: {x: 0, y: -1,
                                            width: 4, height: 4}}));
                    t('Vb', 'rectNegW', () => iv({visibleRect: {x: 0, y: 0,
                                            width: -1, height: 4}}));
                    t('Vb', 'rectNaN', () => iv({visibleRect: {x: NaN, y: 0,
                                           width: 4, height: 4}}));
                    t('Vb', 'rectOut', () => iv({visibleRect: {x: 4, y: 4,
                                           width: 8, height: 8}}));
                    t('Vb', 'rectOutR', () => iv({visibleRect: {x: 0, y: 0,
                                            width: 9, height: 4}}));
                    t('Vb', 'rectOutB', () => iv({visibleRect: {x: 0, y: 0,
                                            width: 4, height: 9}}));
                    // 宽或高缺失/为 0 是另一句 `overrideRect is not valid`。
                    t('Vb', 'rectZero', () => iv({visibleRect: {x: 0, y: 0,
                                            width: 0, height: 0}}));
                    t('Vb', 'rectZeroH', () => iv({visibleRect: {x: 0, y: 0,
                                             width: 4, height: 0}}));
                    t('Vb', 'rectPartial', () => iv({visibleRect: {x: 0, y: 0,
                                                width: 4}}));
                    t('Vb', 'rectPrim', () => iv({visibleRect: 5}));
                    // colorSpace 是非对象、或里面任一枚举不认识，WebKit 都只回
                    // 一句裸 Type error（嵌套那层不透出来）。
                    t('Vb', 'csBt709', () => iv({colorSpace: {primaries: 'bt709',
                            transfer: 'bt709', matrix: 'bt709'}}).colorSpace.primaries);
                    t('Vb', 'csBogus', () => iv({colorSpace: {primaries: 'bogus',
                            transfer: 'bogus', matrix: 'bogus'}}));
                    t('Vb', 'csNum', () => iv({colorSpace: {primaries: '2',
                            transfer: '2', matrix: '2'}}));
                    t('Vb', 'csNested', () => iv({colorSpace: {primaries: 'bt709',
                                                               transfer: 'zzz'}}));
                    // 每格式的平面字节数（4:2:0 色度按奇数向上取整），实测两侧
                    // 报的 <需要> 与此逐字一致。
                    const half = (w, h) => 2 * Math.ceil(w / 2) * Math.ceil(h / 2);
                    const needOf = {
                        I420: (w, h) => w * h + half(w, h),
                        NV12: (w, h) => w * h + half(w, h),
                        I420A: (w, h) => w * h * 2 + half(w, h),
                        RGBA: (w, h) => w * h * 4,
                        BGRA: (w, h) => w * h * 4,
                        RGBX: (w, h) => w * h * 4,
                    };
                    for (const fmt of Object.keys(needOf)) {
                        for (const wh of [[8, 8], [16, 9]]) {
                            const init = {format: fmt, codedWidth: wh[0],
                                          codedHeight: wh[1], timestamp: 0};
                            const k = fmt + '_' + wh[0] + 'x' + wh[1];
                            const need = needOf[fmt](wh[0], wh[1]);
                            t('Vb', k + '_one', () => new V(u8n(1), init));
                            t('Vb', k + '_short', () => new V(u8n(need - 1), init));
                        }
                    }
                    // F-210：I422/I444 在 WebKit 的字节门里按 4:2:0 的平面表算
                    // （= I420 的 need），过了才落到格式 switch 报 NotSupported；
                    // Blink 按自己的平面表算（8x8 的 I422 要 128、I444 要 192）。
                    // 所以 [WebKit-need, Blink-need) 这段两边报的是**不同的错**，
                    // 而不是「一边过一边拒」。下界行验证字节门仍在前，上界行验证
                    // 格式门确实报 NotSupported。
                    for (const fmt of ['I422', 'I444']) {
                        for (const wh of [[8, 8], [16, 9]]) {
                            const k = fmt + '_' + wh[0] + 'x' + wh[1];
                            const wk = needOf.I420(wh[0], wh[1]);
                            // Blink 的平面表：I422 色度两平面各 ceil(w/2)*h，
                            // I444 三个满平面。
                            const bl = fmt === 'I422'
                                ? wh[0] * wh[1]
                                  + 2 * Math.ceil(wh[0] / 2) * wh[1]
                                : wh[0] * wh[1] * 3;
                            const init = {format: fmt, codedWidth: wh[0],
                                          codedHeight: wh[1], timestamp: 0};
                            t('Vb', k + '_wkneed_1',
                              () => new V(u8n(wk - 1), init));
                            t('Vb', k + '_at_wkneed',
                              () => new V(u8n(wk), init));
                            t('Vb', k + '_at_blneed',
                              () => new V(u8n(bl), init));
                        }
                    }
                }
                out.Vi = {};
                if (typeof V !== 'function') {
                    out.Vi = 'absent';
                } else {
                    const cv = new OffscreenCanvas(8, 8);
                    // 不涂一笔的画布在 Blink 里是「no data」，会先撞 F-204② 的
                    // Invalid source state，量不到这一族；WebKit 两种都收。
                    cv.getContext('2d').fillRect(0, 0, 8, 8);
                    const vi = (o) => new V(cv, Object.assign({timestamp: 0}, o));
                    t('Vi', 'dispZero', () => vi({displayWidth: 0,
                                                  displayHeight: 0}));
                    t('Vi', 'dwOnly', () => vi({displayWidth: 4}));
                    t('Vi', 'dhOnly', () => vi({displayHeight: 4}));
                    t('Vi', 'rectNeg', () => vi({visibleRect: {x: -1, y: 0,
                                           width: 4, height: 4}}));
                    t('Vi', 'rectNegW', () => vi({visibleRect: {x: 0, y: 0,
                                            width: -1, height: 4}}));
                    t('Vi', 'rectNaN', () => vi({visibleRect: {x: NaN, y: 0,
                                           width: 4, height: 4}}));
                    t('Vi', 'rectOut', () => vi({visibleRect: {x: 4, y: 4,
                                           width: 8, height: 8}}));
                    t('Vi', 'rectOutR', () => vi({visibleRect: {x: 0, y: 0,
                                            width: 9, height: 4}}));
                    t('Vi', 'rectOutB', () => vi({visibleRect: {x: 0, y: 0,
                                            width: 4, height: 9}}));
                    t('Vi', 'rectZeroH', () => vi({visibleRect: {x: 0, y: 0,
                                             width: 4, height: 0}}));
                    t('Vi', 'rectPartial', () => vi({visibleRect: {x: 0, y: 0,
                                                width: 4}}));
                    t('Vi', 'rectMissingW', () => vi({visibleRect: {x: 0, y: 0,
                                                  height: 4}}));
                    t('Vi', 'rectPrim', () => vi({visibleRect: 5}));
                    t('Vi', 'alphaBad', () => vi({alpha: 'x'}));
                }
                // F-229：buffer 形 coded 尺寸 = trunc(visibleRect)、无偶对齐
                // （Blink 对 4:2:0/4:2:2 系向上取偶）；codedRect/visibleRect 的
                // 实例 identity（clone 共享、派生新造）；派生形 visibleRect 的
                // 上界用截断尺寸判；allocationSize 的 rect 校验塌成 WebKit 的
                // 两句 + 关闭态那句。
                out.Vc = {};
                if (typeof V !== 'function') {
                    out.Vc = 'absent';
                } else {
                    const cmk = (o) => new V(u8n(1 << 20), Object.assign(
                        {format: 'I420', codedWidth: 8, codedHeight: 8,
                         timestamp: 0}, o));
                    const D = (v) => v.codedWidth + 'x' + v.codedHeight
                        + ' cr=' + v.codedRect.width + 'x' + v.codedRect.height
                        + ' vr=' + v.visibleRect.width + 'x'
                        + v.visibleRect.height;
                    t('Vc', 'cd_c9x7', () => { const v = cmk({codedWidth: 9,
                        codedHeight: 7}); const r = D(v); v.close(); return r; });
                    t('Vc', 'cd_vr53', () => { const v = cmk({codedWidth: 9,
                        codedHeight: 7, visibleRect: {x: 0, y: 0,
                        width: 5, height: 3}});
                        const r = D(v); v.close(); return r; });
                    t('Vc', 'cd_vr_frac', () => { const v = cmk({codedWidth: 9,
                        codedHeight: 7, visibleRect: {x: 0, y: 0,
                        width: 5.9, height: 3.9}});
                        const r = D(v); v.close(); return r; });
                    t('Vc', 'cd_rgba9x7', () => { const v = cmk({format: 'RGBA',
                        codedWidth: 9, codedHeight: 7});
                        const r = D(v); v.close(); return r; });
                    t('Vc', 'cd_deriv', () => { const s = cmk({codedWidth: 9,
                        codedHeight: 7}); const v = new V(s, {});
                        const r = D(v); v.close(); s.close(); return r; });
                    t('Vc', 'cd_clone', () => { const s = cmk({codedWidth: 9,
                        codedHeight: 7}); const v = s.clone();
                        const r = D(v); v.close(); s.close(); return r; });
                    t('Vc', 'id_clone_cr', () => { const s = cmk({codedWidth: 9,
                        codedHeight: 7}); const c = s.clone();
                        const r = (c.codedRect === s.codedRect) ? 'same' : 'diff';
                        c.close(); s.close(); return r; });
                    t('Vc', 'id_clone_vr', () => { const s = cmk({codedWidth: 9,
                        codedHeight: 7}); const c = s.clone();
                        const r = (c.visibleRect === s.visibleRect) ? 'same' : 'diff';
                        c.close(); s.close(); return r; });
                    t('Vc', 'id_deriv_cr', () => { const s = cmk({codedWidth: 9,
                        codedHeight: 7}); const v = new V(s, {});
                        const r = (v.codedRect === s.codedRect) ? 'same' : 'diff';
                        v.close(); s.close(); return r; });
                    t('Vc', 'db_w95', () => { const s = cmk({codedWidth: 9,
                        codedHeight: 7});
                        const v = new V(s, {visibleRect: {x: 0, y: 0,
                            width: 9.5, height: 7}});
                        const r = D(v); v.close(); s.close(); return r; });
                    t('Vc', 'db_cv_w95', () => {
                        const c = new OffscreenCanvas(9, 7);
                        c.getContext('2d').fillRect(0, 0, 9, 7);
                        const v = new V(c, {timestamp: 0,
                            visibleRect: {x: 0, y: 0, width: 9.5, height: 7}});
                        const r = D(v); v.close(); return r; });
                    const A = (rect) => { const v = cmk({codedWidth: 9,
                        codedHeight: 7});
                        const r = v.allocationSize({planeIndex: 0, rect: rect});
                        v.close(); return r; };
                    t('Vc', 'as_w10', () => A({x: 0, y: 0, width: 10, height: 7}));
                    t('Vc', 'as_x1w8', () => A({x: 1, y: 0, width: 8, height: 7}));
                    t('Vc', 'as_w0', () => A({x: 0, y: 0, width: 0, height: 7}));
                    t('Vc', 'as_xneg', () => A({x: -1, y: 0, width: 9, height: 7}));
                    t('Vc', 'as_wnan', () => A({x: 0, y: 0, width: NaN,
                                                height: 7}));
                    t('Vc', 'as_null', () => { const v = cmk({codedWidth: 9,
                        codedHeight: 7});
                        const r = v.allocationSize({planeIndex: 0, rect: null});
                        v.close(); return r; });
                    t('Vc', 'as_def', () => { const v = cmk({codedWidth: 9,
                        codedHeight: 7});
                        const r = v.allocationSize({planeIndex: 0});
                        v.close(); return r; });
                    t('Vc', 'as_closed', () => { const v = cmk({codedWidth: 9,
                        codedHeight: 7}); v.close();
                        return v.allocationSize({planeIndex: 0}); });
                }
                // F-229②：图像形的 colorSpace / format 按源类型分叉。HTML
                // `<canvas>` 源 WebKit 不填色域（四个成员全 null）且忽略显式
                // 传入的 colorSpace；OffscreenCanvas 源色域一致但 format 是
                // BGRA（Blink 给 RGBA）。派生形与 clone 都沿袭源。
                out.Vd = {};
                if (typeof V !== 'function') {
                    out.Vd = 'absent';
                } else {
                    const cvs = (w, h) => {
                        const c = document.createElement('canvas');
                        c.width = w; c.height = h;
                        c.getContext('2d').fillRect(0, 0, w, h);
                        return c;
                    };
                    const ocs = (w, h) => {
                        const c = new OffscreenCanvas(w, h);
                        c.getContext('2d').fillRect(0, 0, w, h);
                        return c;
                    };
                    const CSS = (c) => '[' + c.primaries + '|' + c.transfer
                        + '|' + c.matrix + '|' + c.fullRange + ']';
                    t('Vd', 'html_cs', () => {
                        const v = new V(cvs(8, 8), {timestamp: 0});
                        const r = CSS(v.colorSpace) + ' ' + v.format;
                        v.close(); return r; });
                    t('Vd', 'html_cs_exp', () => {
                        const v = new V(cvs(8, 8), {timestamp: 0,
                            colorSpace: {primaries: 'bt470bg',
                                transfer: 'smpte170m', matrix: 'bt470bg',
                                fullRange: true}});
                        const r = CSS(v.colorSpace); v.close(); return r; });
                    t('Vd', 'oc_cs', () => {
                        const v = new V(ocs(8, 8), {timestamp: 0});
                        const r = CSS(v.colorSpace) + ' ' + v.format;
                        v.close(); return r; });
                    t('Vd', 'buf_cs', () => {
                        const v = new V(u8n(1 << 20), {format: 'I420',
                            codedWidth: 8, codedHeight: 8, timestamp: 0});
                        const r = CSS(v.colorSpace); v.close(); return r; });
                    t('Vd', 'buf_cs_exp', () => {
                        const v = new V(u8n(1 << 20), {format: 'I420',
                            codedWidth: 8, codedHeight: 8, timestamp: 0,
                            colorSpace: {primaries: 'bt470bg',
                                transfer: 'smpte170m', matrix: 'bt470bg',
                                fullRange: true}});
                        const r = CSS(v.colorSpace); v.close(); return r; });
                    t('Vd', 'html_chain', () => {
                        const v0 = new V(cvs(8, 8), {timestamp: 0});
                        const v1 = new V(v0, {});
                        const r = CSS(v1.colorSpace) + ' ' + v1.format;
                        v1.close(); v0.close(); return r; });
                    t('Vd', 'oc_chain', () => {
                        const v0 = new V(ocs(8, 8), {timestamp: 0});
                        const v1 = new V(v0, {});
                        const r = CSS(v1.colorSpace) + ' ' + v1.format;
                        v1.close(); v0.close(); return r; });
                    t('Vd', 'html_clone', () => {
                        const v0 = new V(cvs(8, 8), {timestamp: 0});
                        const c = v0.clone();
                        const r = CSS(c.colorSpace) + ' ' + c.format;
                        c.close(); v0.close(); return r; });
                    t('Vd', 'oc_clone', () => {
                        const v0 = new V(ocs(8, 8), {timestamp: 0});
                        const c = v0.clone();
                        const r = CSS(c.colorSpace) + ' ' + c.format;
                        c.close(); v0.close(); return r; });
                    t('Vd', 'html_9x7', () => {
                        const v = new V(cvs(9, 7), {timestamp: 0});
                        const r = v.format + ' ' + v.codedWidth + 'x'
                            + v.codedHeight;
                        v.close(); return r; });
                }
                // F-230：`VideoColorSpace` 的枚举接受域（WebKit 三个 IDL 比
                // Blink 宽 24 个值）、构造器/getter/toJSON 的文案、字典读取序
                // （字典序，不是 IDL 序）、`toJSON()` 的键序。28 行。
                out.Ve = {};
                const CS = self.VideoColorSpace;
                if (typeof CS !== 'function') {
                    out.Ve = 'absent';
                } else {
                    t('Ve', 'arity', () => CS.length + '|' + CS.name);
                    t('Ve', 'noNew', () => CS());
                    t('Ve', 'new0', () => { const c = new CS();
                        return [c.primaries, c.transfer, c.matrix,
                            c.fullRange].join('/'); });
                    t('Ve', 'newNum', () => { new CS(1); });
                    t('Ve', 'newSym', () => { new CS(Symbol('x')); });
                    t('Ve', 'badPrim', () => { new CS({primaries: 'zzz'}); });
                    t('Ve', 'badMat', () => { new CS({matrix: 'www'}); });
                    t('Ve', 'badCase', () => { new CS({primaries: 'BT709'}); });
                    t('Ve', 'symVal', () => {
                        new CS({primaries: Symbol('x')}); });
                    t('Ve', 'bigVal', () => { new CS({transfer: 10n}); });
                    t('Ve', 'ok240', () => String(
                        new CS({primaries: 'smpte240m'}).primaries));
                    t('Ve', 'okFilm', () => String(
                        new CS({primaries: 'film'}).primaries));
                    t('Ve', 'ok470m', () => String(
                        new CS({transfer: 'bt470m'}).transfer));
                    t('Ve', 'okLog', () => String(
                        new CS({transfer: 'logSqrt'}).transfer));
                    t('Ve', 'ok4281', () => String(
                        new CS({transfer: 'smpteSt4281'}).transfer));
                    t('Ve', 'okYcc', () => String(
                        new CS({matrix: 'yCgCo'}).matrix));
                    t('Ve', 'okFcc', () => String(
                        new CS({matrix: 'fcc'}).matrix));
                    t('Ve', 'okCl', () => String(
                        new CS({matrix: 'bt2020-cl'}).matrix));
                    t('Ve', 'okUnspec', () => String(
                        new CS({primaries: 'unspecified'}).primaries));
                    t('Ve', 'frSym', () => String(
                        new CS({fullRange: Symbol('x')}).fullRange));
                    t('Ve', 'readOrder', () => { const log = [];
                        const d = {};
                        for (const k of ['primaries', 'transfer', 'matrix',
                            'fullRange']) {
                            Object.defineProperty(d, k, {get() {
                                log.push(k); return undefined; },
                                enumerable: true});
                        }
                        new CS(d); return log.join(','); });
                    t('Ve', 'getterBrand', () => Object
                        .getOwnPropertyDescriptor(CS.prototype, 'primaries')
                        .get.call({}));
                    t('Ve', 'jsonOrder', () => JSON.stringify(new CS(
                        {primaries: 'bt709', fullRange: false})));
                    t('Ve', 'jsonKeys', () => Object.keys(
                        new CS().toJSON()).join(','));
                    t('Ve', 'jsonBrand', () => CS.prototype.toJSON.call({}));
                    t('Ve', 'jsonShadow', () => {
                        const c = new CS({primaries: 'bt709'});
                        Object.defineProperty(c, 'primaries',
                            {value: 'zzz', enumerable: true});
                        return JSON.stringify(c.toJSON()); });
                    t('Ve', 'protoOwn', () => Object.getOwnPropertyNames(
                        CS.prototype).join(','));
                    t('Ve', 'tag', () => Object.prototype
                        .toString.call(new CS()));
                }
                // F-211：NV12 的奇数可见尺寸在 WebKit 造不出内部资源
                // （宽度或高度为奇数即拒，判据是截断后的 visibleRect），
                // 以及 I422A 在创建路径里没有实现（裸 Type error，且格式门
                // 早于字节门）。13 行。
                out.Vf = {};
                if (typeof V !== 'function') {
                    out.Vf = 'absent';
                } else {
                    const mk = (o) => new V(new Uint8Array(1 << 20),
                        Object.assign({format: 'I420', codedWidth: 8,
                            codedHeight: 8, timestamp: 0}, o));
                    t('Vf', 'i422a', () => { const v = mk({format: 'I422A'});
                        v.close(); return 'ok'; });
                    t('Vf', 'i422a_8B', () => {
                        const v = new V(new Uint8Array(8), {format: 'I422A',
                            codedWidth: 8, codedHeight: 8, timestamp: 0});
                        v.close(); return 'ok'; });
                    t('Vf', 'nv12_8x8', () => { const v = mk({format: 'NV12'});
                        const r = v.codedWidth + 'x' + v.codedHeight;
                        v.close(); return r; });
                    t('Vf', 'nv12_9x7', () => { const v = mk({format: 'NV12',
                        codedWidth: 9, codedHeight: 7});
                        v.close(); return 'ok'; });
                    t('Vf', 'nv12_8x9', () => { const v = mk({format: 'NV12',
                        codedWidth: 8, codedHeight: 9});
                        v.close(); return 'ok'; });
                    t('Vf', 'nv12_9x8', () => { const v = mk({format: 'NV12',
                        codedWidth: 9, codedHeight: 8});
                        v.close(); return 'ok'; });
                    t('Vf', 'nv12_2x3', () => { const v = mk({format: 'NV12',
                        codedWidth: 2, codedHeight: 3});
                        v.close(); return 'ok'; });
                    t('Vf', 'nv12_3x5_novr', () => {
                        const v = mk({format: 'NV12', codedWidth: 3,
                            codedHeight: 5}); v.close(); return 'ok'; });
                    t('Vf', 'nv12_vr_3x5', () => {
                        const v = mk({format: 'NV12', visibleRect: {x: 0,
                            y: 0, width: 3, height: 5}});
                        v.close(); return 'ok'; });
                    t('Vf', 'nv12_vr_4x4', () => {
                        const v = mk({format: 'NV12', visibleRect: {x: 0,
                            y: 0, width: 4, height: 4}});
                        const r = v.codedWidth + 'x' + v.codedHeight
                            + ' vis=' + v.visibleRect.width + 'x'
                            + v.visibleRect.height;
                        v.close(); return r; });
                    t('Vf', 'nv12_vr_frac', () => {
                        const v = mk({format: 'NV12', visibleRect: {x: 0,
                            y: 0, width: 3.9, height: 5.9}});
                        v.close(); return 'ok'; });
                    t('Vf', 'nv12_disp_3x5', () => {
                        const v = mk({format: 'NV12', displayWidth: 3,
                            displayHeight: 5});
                        const r = v.codedWidth + 'x' + v.codedHeight
                            + ' vis=' + v.visibleRect.width + 'x'
                            + v.visibleRect.height;
                        v.close(); return r; });
                    t('Vf', 'nv12_c0', () => { const v = mk({format: 'NV12',
                        codedWidth: 0, codedHeight: 8});
                        v.close(); return 'ok'; });
                }
                // F-204②：`new VideoFrame(<图像源>)` 的源状态门。Blink 把
                // canvas 零尺寸、关掉的 VideoFrame 源、没画过的
                // OffscreenCanvas 全塌成 `Invalid source state`，WebKit 分开
                // 报；这一门在 `timestamp is not provided` 之**前**。19 行
                // 逐字来自 WebKit 26.5 实测（js_gate_src.js）。
                out.Vg = {};
                if (typeof V !== 'function') {
                    out.Vg = 'absent';
                } else {
                    const gs = (src, d) => {
                        const v = new V(src, d === undefined
                            ? {timestamp: 0} : d);
                        const r = v.format + ' ' + v.codedWidth + 'x'
                            + v.codedHeight;
                        v.close(); return r; };
                    t('Vg', 'oc_zero', () => gs(new OffscreenCanvas(0, 0)));
                    t('Vg', 'oc_0x8', () => gs(new OffscreenCanvas(0, 8)));
                    t('Vg', 'oc_8x8', () => gs(new OffscreenCanvas(8, 8)));
                    t('Vg', 'oc_1x1', () => gs(new OffscreenCanvas(1, 1)));
                    t('Vg', 'oc_nots', () => gs(new OffscreenCanvas(0, 0), {}));
                    t('Vg', 'html_zero', () =>
                        gs(document.createElement('canvas')));
                    t('Vg', 'html_0x8', () => { const c =
                        document.createElement('canvas');
                        c.width = 0; c.height = 8; return gs(c); });
                    t('Vg', 'html_8x8', () => { const c =
                        document.createElement('canvas');
                        c.width = 8; c.height = 8; return gs(c); });
                    t('Vg', 'html_ok_nots', () => { const c =
                        document.createElement('canvas');
                        c.width = 8; c.height = 8; return gs(c, {}); });
                    t('Vg', 'img_noSrc', () => gs(new Image()));
                    t('Vg', 'img_emptySrc', () => { const i = new Image();
                        i.src = ''; return gs(i); });
                    t('Vg', 'img_hash', () => { const i = new Image();
                        i.src = '#'; return gs(i); });
                    t('Vg', 'img_data', () => { const i = new Image();
                        i.src = 'data:,x'; return gs(i); });
                    t('Vg', 'img_http', () => { const i = new Image();
                        i.src = 'https://x.invalid/a.png'; return gs(i); });
                    t('Vg', 'vid_noSrc', () =>
                        gs(document.createElement('video')));
                    t('Vg', 'vid_srcEmpty', () => { const e =
                        document.createElement('video');
                        e.src = ''; return gs(e); });
                    t('Vg', 'svg_noHref', () => gs(document.createElementNS(
                        'http://www.w3.org/2000/svg', 'image')));
                    t('Vg', 'vf_closed', () => { const c =
                        document.createElement('canvas');
                        c.width = 8; c.height = 8;
                        const v0 = new V(c, {timestamp: 0}); v0.close();
                        return gs(v0); });
                    t('Vg', 'vf_closed_nots', () => { const c =
                        document.createElement('canvas');
                        c.width = 8; c.height = 8;
                        const v0 = new V(c, {timestamp: 0}); v0.close();
                        return gs(v0, {}); });
                }
                // F-204①：`configure` / `flush` 之后的第一块必须是
                // `type: 'key'`。WebKit 只有一个 `m_isKeyChunkRequired` 标志
                // （不看载荷、不看 config 有没有 description），Blink 多两道
                // 同步门。22 行逐字来自 WebKit 26.5 实测（js_f204a7/a8.js）。
                out.Vh = {};
                if (typeof self.VideoDecoder !== 'function') {
                    out.Vh = 'absent';
                } else {
                    const VD = self.VideoDecoder;
                    const vdesc = new Uint8Array([1, 0x42, 0xE0, 0x1E,
                        0xFF, 0xE1, 0x00, 0x04, 0x67, 0x42, 0xE0, 0x1E,
                        0x01, 0x00, 0x04, 0x68, 0xCE, 0x3C, 0x80]);
                    const vcfg = (o) => Object.assign({codec: 'avc1.42E01E',
                        codedWidth: 16, codedHeight: 16,
                        description: vdesc}, o || {});
                    const vpay = new Uint8Array([0x10, 0x00, 0x00, 0x9d,
                        0x01, 0x2a]);
                    const vc = (o) => new EncodedVideoChunk(Object.assign(
                        {type: 'key', timestamp: 0, data: vpay}, o || {}));
                    const vmk = (cfg) => {
                        const d = new VD({output: () => {},
                            error: () => {}});
                        if (cfg) { d.configure(cfg); }
                        return d;
                    };
                    t('Vh', 'k_desc', () => vmk(vcfg()).decode(vc()));
                    t('Vh', 'd_desc', () => vmk(vcfg())
                        .decode(vc({type: 'delta'})));
                    t('Vh', 'd_nodesc', () => vmk(vcfg({description: undefined}))
                        .decode(vc({type: 'delta'})));
                    t('Vh', 'k_nodesc', () => vmk(vcfg({description: undefined}))
                        .decode(vc()));
                    t('Vh', 'k_then_badkey', () => { const d = vmk(vcfg());
                        d.decode(vc()); return d.decode(vc({timestamp: 1})); });
                    t('Vh', 'k_then_delta', () => { const d = vmk(vcfg());
                        d.decode(vc());
                        return d.decode(vc({type: 'delta', timestamp: 1})); });
                    t('Vh', 'vp8_k', () => vmk({codec: 'vp8', codedWidth: 16,
                        codedHeight: 16}).decode(vc()));
                    t('Vh', 'vp8_d', () => vmk({codec: 'vp8', codedWidth: 16,
                        codedHeight: 16}).decode(vc({type: 'delta'})));
                    t('Vh', 'vp8_k_badk', () => {
                        const d = vmk({codec: 'vp8', codedWidth: 16,
                            codedHeight: 16});
                        d.decode(vc()); return d.decode(vc({timestamp: 1})); });
                    t('Vh', 'flush_d', () => { const d = vmk(vcfg());
                        d.decode(vc()); d.flush();
                        return d.decode(vc({type: 'delta', timestamp: 1})); });
                    t('Vh', 'reset_d', () => { const d = vmk(vcfg());
                        d.decode(vc()); d.reset();
                        return d.decode(vc({type: 'delta', timestamp: 1})); });
                    t('Vh', 'recfg_d', () => { const d = vmk(vcfg());
                        d.decode(vc()); d.configure(vcfg());
                        return d.decode(vc({type: 'delta', timestamp: 1})); });
                    t('Vh', 'gate_vs_type', () => vmk(vcfg()).decode({}));
                    t('Vh', 'gate_vs_noarg', () => vmk(vcfg()).decode());
                    t('Vh', 'uncfg_vs_type', () => vmk(null).decode({}));
                    t('Vh', 'closed_delta', () => { const d = vmk(vcfg());
                        d.close(); return d.decode(vc({type: 'delta'})); });
                    t('Vh', 'closed_vs_type', () => { const d = vmk(vcfg());
                        d.close(); return d.decode({}); });
                    t('Vh', 'flush_gate_sync', () => { const d = vmk(vcfg());
                        d.decode(vc()); d.flush();
                        return d.decode(vc({type: 'delta', timestamp: 1})); });
                    t('Vh', 'k_close_d', () => { const d = vmk(vcfg());
                        d.decode(vc()); d.close();
                        return d.decode(vc({type: 'delta'})); });
                    if (typeof self.AudioDecoder !== 'function') {
                        out.Vh.ad_delta = 'absent';
                        out.Vh.ad_key = 'absent';
                        out.Vh.ad_flush_d = 'absent';
                    } else {
                        const AD = self.AudioDecoder;
                        const amk = () => {
                            const d = new AD({output: () => {},
                                error: () => {}});
                            d.configure({codec: 'opus', sampleRate: 48000,
                                numberOfChannels: 2});
                            return d;
                        };
                        const ac = (t2) => new EncodedAudioChunk({type: t2,
                            timestamp: 0,
                            data: new Uint8Array([0xf8, 0xff, 0xfe])});
                        t('Vh', 'ad_delta', () => amk().decode(ac('delta')));
                        t('Vh', 'ad_key', () => amk().decode(ac('key')));
                        t('Vh', 'ad_flush_d', () => { const d = amk();
                            d.decode(ac('key')); d.flush();
                            return d.decode(new EncodedAudioChunk({
                                type: 'delta', timestamp: 1,
                                data: new Uint8Array([0xf8, 0xff, 0xfe])})); });
                    }
                }
                // F-208：图像形 VideoFrameInit 的两个数值成员。WebKit 不带
                // [EnforceRange]（'x'/Infinity→0、-1 回绕、1e20 模 2^64），Blink
                // 按安全整数校；且 WebKit 存进去的 timestamp 是 MediaTime 往返
                // 后的值（33231590→33231589），这个往返不幂等，只能回读。
                // 整组 19 行在 WebKit 26.5 上实测，逐字进表。
                out.Vn = {};
                if (typeof V !== 'function') {
                    out.Vn = 'absent';
                } else {
                    const vrd = (f) => {
                        const r = 'ts=' + f.timestamp + ' dur=' + f.duration;
                        f.close();
                        return r;
                    };
                    const vb = (o) => new V(u8n(96), Object.assign(
                        {format: 'I420', codedWidth: 8, codedHeight: 8,
                         timestamp: 0}, o));
                    // vi 是上面 Vi 块里的 const（块作用域），这里要自己再拿一份。
                    const ncv = new OffscreenCanvas(8, 8);
                    ncv.getContext('2d').fillRect(0, 0, 8, 8);
                    const vi = (o) => new V(ncv,
                        Object.assign({timestamp: 0}, o));
                    t('Vn', 'tsStr', () => vrd(vi({timestamp: 'x'})));
                    t('Vn', 'tsNeg1', () => vrd(vi({timestamp: -1})));
                    t('Vn', 'tsInf', () => vrd(vi({timestamp: Infinity})));
                    t('Vn', 'ts1e20', () => vrd(vi({timestamp: 1e20})));
                    t('Vn', 'ts2p53', () => vrd(vi({timestamp: 9007199254740992})));
                    t('Vn', 'duNeg1', () => vrd(vi({duration: -1})));
                    t('Vn', 'duInf', () => vrd(vi({duration: Infinity})));
                    t('Vn', 'du1e20', () => vrd(vi({duration: 1e20})));
                    t('Vn', 'du0', () => vrd(vi({duration: 0})));
                    t('Vn', 'duMiss', () => vrd(vi({})));
                    // duration:0 是 has_value，会盖掉来源的 5——不是「假值不覆盖」。
                    t('Vn', 'duSrc0', () => {
                        const f = vi({timestamp: -1, duration: 5});
                        const c = new V(f, {duration: 0});
                        const r = vrd(c); f.close(); return r; });
                    // 派生/克隆：PT 从来源的 double 重新往返一次，链上稳定。
                    t('Vn', 'derRT', () => {
                        const f = vb({timestamp: 33231590});
                        const c = new V(f); const r = vrd(c);
                        c.close(); f.close(); return r; });
                    t('Vn', 'derInh', () => {
                        const f = vb({timestamp: -2990270, duration: 7});
                        const c = new V(f); const r = vrd(c);
                        c.close(); f.close(); return r; });
                    t('Vn', 'derTs0', () => {
                        const f = vb({timestamp: -2990270, duration: 7});
                        const c = new V(f, {timestamp: 0}); const r = vrd(c);
                        c.close(); f.close(); return r; });
                    t('Vn', 'cloneB', () => {
                        const f = vb({timestamp: -2990270, duration: 7});
                        const c = f.clone(); const r = vrd(c);
                        c.close(); f.close(); return r; });
                    // buffer 形带 [EnforceRange]，-1 两侧都拒，且这句是 WebKit
                    // 自己的区间句（不是 Blink 的不带值那句）。
                    t('Vn', 'bufNeg', () => vrd(vb({timestamp: -1, duration: -1})));
                    t('Vn', 'bigInt', () => vrd(vi({timestamp: 0n})));
                    t('Vn', 'bigObj', () => vrd(vi(
                        {timestamp: {valueOf() { return 1n; }}})));
                    t('Vn', 'closeRd', () => {
                        const f = vi({timestamp: 3, duration: -1});
                        f.close();
                        return 'ts=' + f.timestamp + ' dur=' + f.duration; });
                }
                // F-207：`AudioDataCopyToOptions`。两类差：WebKit 的
                // allocationSize 可省 options（planeIndex 有 IDL 默认值 0），
                // Blink 必填；以及四类异常的措辞（planeIndex 按平面/交错分
                // 两句、frameOffset/frameCount 各一句、detach 那句、缓冲区
                // 不足那句）。24 行逐字来自 WebKit 26.5 实测。
                out.At = {};
                if (typeof self.AudioData !== 'function') {
                    out.At = 'absent';
                } else {
                    const amk = (fmt, nc, nf) => new AudioData({data: u8n(65536),
                        format: fmt,
                        numberOfChannels: nc === undefined ? 2 : nc,
                        numberOfFrames: nf === undefined ? 8 : nf,
                        sampleRate: 48000, timestamp: 0});
                    const as16 = amk('s16'), afpl = amk('f32-planar');
                    t('At', 'asNone', () => as16.allocationSize());
                    t('At', 'asEmpty', () => as16.allocationSize({}));
                    t('At', 'asNull', () => as16.allocationSize(null));
                    t('At', 'asUndef', () => as16.allocationSize(undefined));
                    t('At', 'asArr', () => as16.allocationSize([]));
                    t('At', 'asFn', () => as16.allocationSize(function () {}));
                    t('At', 'asSym', () => as16.allocationSize(Symbol('q')));
                    t('At', 'asPrim', () => as16.allocationSize(5));
                    t('At', 'asPi1Inter', () =>
                        as16.allocationSize({planeIndex: 1}));
                    t('At', 'asPi2Planar', () =>
                        afpl.allocationSize({planeIndex: 2}));
                    t('At', 'asFo8', () =>
                        as16.allocationSize({planeIndex: 0, frameOffset: 8}));
                    t('At', 'asFc9', () =>
                        as16.allocationSize({planeIndex: 0, frameCount: 9}));
                    t('At', 'asFmtBogus', () =>
                        as16.allocationSize({format: 'bogus'}));
                    t('At', 'asClosed', () => {
                        const x = amk('s16'); x.close();
                        return x.allocationSize({planeIndex: 0}); });
                    // 字典转换在 detach 判定之前：关闭态配坏 format 报的是
                    // Type error 而不是 detached。
                    t('At', 'asClosedFmt', () => {
                        const x = amk('s16'); x.close();
                        return x.allocationSize({planeIndex: 0, format: 'bogus'}); });
                    t('At', 'ctNone', () => { amk('s16').copyTo(); });
                    t('At', 'ctDestOnly', () => { amk('s16').copyTo(u8n(64)); });
                    // copyTo(buf, undefined) 在 WebKit 是成功的（undefined 转成
                    // 空字典），只有真缺参才报 Not enough arguments。
                    t('At', 'ctDestUndef', () => {
                        amk('s16').copyTo(u8n(64), undefined); });
                    t('At', 'ctSmall', () => {
                        amk('s16').copyTo(u8n(4), {planeIndex: 0}); });
                    t('At', 'ctPi1Inter', () => {
                        amk('s16').copyTo(u8n(64), {planeIndex: 1}); });
                    t('At', 'ctClosed', () => {
                        const x = amk('s16'); x.close();
                        x.copyTo(u8n(64), {planeIndex: 0}); });
                    t('At', 'ctDest5', () => {
                        amk('s16').copyTo(5, {planeIndex: 0}); });
                    t('At', 'ctSym', () => {
                        amk('s16').copyTo(u8n(64), Symbol('q')); });
                    // WebKit 的 allocationSize 声明为可省，arity 是 0；Blink 原生 1。
                    const aad = Object.getOwnPropertyDescriptor(
                        AudioData.prototype, 'allocationSize');
                    const acd = Object.getOwnPropertyDescriptor(
                        AudioData.prototype, 'copyTo');
                    t('At', 'arity', () => [aad.value.length,
                                            acd.value.length].join(','));
                }
                return out;
            })();
            const wcRtc = (() => {
                // RTCPeerConnection 的字典转换 / ICE URL 校验链 / 反射面
                // （F-232）。真机是 JSC 绑定 + libwebrtc：成员按字母序读、
                // 文案一律裸句、URL 先整表过滤再逐条校验。Blink 这几层全
                // 不同，整层由注入器接管。整表逐行来自 WebKit 26.5 实测
                // （/tmp/wcacc/js_rtc{27,28,29,30,31}.js）。
                const out = {};
                const t = (k, fn) => {
                    try {
                        const r = fn();
                        out[k] = (r === undefined || r === null)
                            ? 'ok'
                            : (typeof r === 'object' ? 'ok:obj' : 'ok:' + r);
                    } catch (e) { out[k] = e.name + '|' + e.message; }
                };
                if (typeof self.RTCPeerConnection !== 'function') {
                    return 'absent';
                }
                const C = self.RTCPeerConnection;
                const mk = (cfg) => {
                    const pc = new C(cfg);
                    const r = JSON.stringify(pc.getConfiguration().iceServers);
                    pc.close();
                    return r;
                };
                const srv = (u, extra) => mk({iceServers: [
                    Object.assign({urls: u}, extra || {})]});
                // 构造参数：非对象一律裸 `Type error`；null/undefined/数组/
                // 函数/Date 都当空字典；不带 new 是独立一句。
                t('ctorNum', () => { new C(4); });
                t('ctorStr', () => { new C('x'); });
                t('ctorBig', () => { new C(4n); });
                t('ctorNull', () => { new C(null); });
                t('ctorArr', () => { new C([]); });
                t('ctorBare', () => { C(); });
                // [EnforceRange] octet：向零截断，报截断后的值。
                t('poolBig', () => { new C({iceCandidatePoolSize: 4n}); });
                t('poolSym', () => { new C({iceCandidatePoolSize: Symbol('q')}); });
                t('poolNeg', () => { new C({iceCandidatePoolSize: -1.5}); });
                t('poolOver', () => { new C({iceCandidatePoolSize: 256.7}); });
                t('poolNaN', () => { new C({iceCandidatePoolSize: NaN}); });
                t('poolNegHalf', () => new C({iceCandidatePoolSize: -0.5})
                    .getConfiguration().iceCandidatePoolSize);
                t('poolRound', () => new C({iceCandidatePoolSize: 255.9})
                    .getConfiguration().iceCandidatePoolSize);
                // 枚举：大小写不符也是裸 `Type error`；targetLatency 的
                // `standard` 只有 Blink 认。
                t('tlStandard', () => { new C({targetLatency: 'standard'}); });
                t('tlNone', () => new C({targetLatency: 'none'})
                    .getConfiguration().targetLatency);
                t('tlNum', () => { new C({targetLatency: 1}); });
                t('bpBad', () => { new C({bundlePolicy: 'max'}); });
                t('vpBig', () => { new C({iceTransportPolicy: 4n}); });
                // 序列层：非对象 → `Value is not a sequence`；对象无可调用
                // @@iterator → `Type error`；urls 的联合多一句 callable。
                t('seqSym', () => { new C({iceServers: Symbol()}); });
                t('seqStr', () => { new C({certificates: 'x'}); });
                t('iterNoncall', () => srv({[Symbol.iterator]: 5}));
                t('iterUndef', () => srv({[Symbol.iterator]: undefined}));
                t('elNull', () => mk({iceServers: [null]}));
                t('elNum', () => mk({iceServers: [4]}));
                t('elNoUrls', () => mk({iceServers: [{}]}));
                t('urlsSym', () => srv(Symbol()));
                // ICE URL 校验链。
                t('uRel', () => srv('abc'));
                t('uEmpty', () => srv(''));
                t('uMailto', () => srv('mailto:x'));
                t('uHttp', () => srv('http://x'));
                t('uSlash', () => srv('stun:x/'));
                t('uLocal', () => srv('stun:x.local'));
                t('uLocalPort', () => srv('stun:x.local:3478'));
                t('uZero', () => srv('stun://0.0.0.0:3478'));
                t('uPort6000', () => srv('stun:x:6000'));
                t('uPortBig', () => srv('stun:x:99999'));
                t('uStunQ', () => srv('stun:x?y'));
                t('uTurnQ', () => srv('turn:x?transport=udp', {
                    username: 'u', credential: 'c'}));
                t('uTurnNoCred', () => srv('turn:x'));
                t('uTurnOk', () => srv('turn:x', {username: 'u', credential: 'c'}));
                t('uArr0', () => srv([]));
                t('uArr', () => srv([' stun:a ', 'stun:b.local', 'stun:c']));
                // 反射面：7 个键、字母序、每次新造、URL 原样回显。
                t('reflKeys', () => {
                    const pc = new C();
                    const r = Object.keys(pc.getConfiguration()).join(',');
                    pc.close();
                    return r;
                });
                t('reflFresh', () => {
                    const pc = new C();
                    const a = pc.getConfiguration();
                    const b = pc.getConfiguration();
                    const r = (a === b) + '|'
                        + (a.iceServers === b.iceServers) + '|'
                        + (Object.getPrototypeOf(a) === Object.prototype);
                    pc.close();
                    return r;
                });
                t('reflRaw', () => {
                    const pc = new C({iceServers: [{urls: ' STUN:b '}]});
                    const r = JSON.stringify(pc.getConfiguration());
                    pc.close();
                    return r;
                });
                t('reflOmit', () => {
                    const pc = new C({iceServers: [{urls: 'stun:a',
                        username: undefined}]});
                    const r = JSON.stringify(pc.getConfiguration().iceServers[0]);
                    pc.close();
                    return r;
                });
                // 关闭态：getConfiguration 仍可读，setConfiguration 报
                // InvalidStateError（close() 幂等）。
                t('closedGet', () => {
                    const pc = new C();
                    pc.close();
                    return Object.keys(pc.getConfiguration()).length;
                });
                t('closedSet', () => {
                    const pc = new C();
                    pc.close();
                    pc.setConfiguration({});
                });
                t('closedClose', () => {
                    const pc = new C();
                    pc.close();
                    pc.close();
                    return 'ok';
                });
                // 接收者校验在字典转换之前。
                t('brandGet', () => C.prototype.getConfiguration.call({}));
                t('brandSet', () => C.prototype.setConfiguration.call({}, 5));
                return out;
            })();
            const wcRtc2 = (() => {
                // RTCSessionDescription / RTCIceCandidate / createDataChannel
                // （F-233）。真机是 JSC 绑定：字典成员按字母序读、报错裸句、
                // 只读成员没有 setter；Blink 按 IDL 声明序读且每句都带
                // `Failed to ...` 前缀。整表逐行来自 WebKit 26.5 实测
                // （/tmp/wcacc/js_rtc4{1..9}.js）。
                const out = {};
                const t = (k, fn) => {
                    try {
                        const r = fn();
                        out[k] = (r === undefined || r === null)
                            ? 'ok'
                            : (typeof r === 'object' ? 'ok:obj' : 'ok:' + r);
                    } catch (e) { out[k] = e.name + '|' + e.message; }
                };
                if (typeof self.RTCSessionDescription !== 'function'
                        || typeof self.RTCIceCandidate !== 'function'
                        || typeof self.RTCPeerConnection !== 'function') {
                    return 'absent';
                }
                const SD = self.RTCSessionDescription;
                const IC = self.RTCIceCandidate;
                const C = self.RTCPeerConnection;
                const pc = () => new C();
                const closed = () => { const p = pc(); p.close(); return p; };
                // 构造函数：length、零参、非对象、type 必填、读序 sdp→type。
                t('sdLen', () => SD.length);
                t('icLen', () => IC.length);
                t('dcLen', () => C.prototype.createDataChannel.length);
                t('sdNoArg', () => { new SD(); });
                t('sdNum', () => { new SD(5); });
                t('sdMissingType', () => { new SD({}); });
                t('sdBadType', () => { new SD({type: 'x'}); });
                t('sdSdpSym', () => { new SD({sdp: Symbol('q')}); });
                t('sdReadOrder', () => { const o = {sdp: 'v'};
                    Object.defineProperty(o, 'type',
                        {get() { throw new RangeError('b'); }});
                    return new SD(o); });
                // 只读成员：没有 setter（写了静默丢弃）。
                t('sdNoSet', () => {
                    const d = Object.getOwnPropertyDescriptor(SD.prototype, 'type');
                    return String(typeof d.set) + ',' + String(d.enumerable)
                        + ',' + String(d.configurable);
                });
                t('sdJson', () => Object.keys(
                    new SD({type: 'offer', sdp: 'v'}).toJSON()).join(','));
                t('sdBrand', () => Object.getOwnPropertyDescriptor(
                    SD.prototype, 'type').get.call({}));
                t('sdToJsonBrand', () => SD.prototype.toJSON.call({}));
                t('sdProto', () => Object.getOwnPropertyNames(SD.prototype).join(','));
                t('icProto', () => Object.getOwnPropertyNames(IC.prototype).join(','));
                // sdpMLineIndex 是普通 ToUint16（模 65536），不是 EnforceRange。
                t('icWrap', () => String(new IC({candidate: 'c', sdpMid: '0',
                    sdpMLineIndex: 65536}).sdpMLineIndex));
                t('icBothNull', () => { new IC({candidate: 'c'}); });
                t('icReadOrder', () => { const seen = [];
                    const o = {};
                    ['candidate', 'sdpMid', 'sdpMLineIndex', 'usernameFragment']
                        .forEach((n) => Object.defineProperty(o, n,
                            {enumerable: true, get() { seen.push(n);
                                return undefined; }}));
                    try { new IC(o); } catch (e) {}
                    return seen.join(','); });
                t('icJson', () => Object.keys(new IC({candidate: 'c', sdpMid: '0',
                    sdpMLineIndex: 1, usernameFragment: 'u'}).toJSON()).join(','));
                t('icComp', () => { const c = new IC({sdpMid: '0',
                    candidate: 'candidate:1 3 udp 3 1.1.1.1 4 typ host'});
                    return String(c.foundation) + '|' + String(c.component); });
                t('icCompBad', () => { const c = new IC({sdpMid: '0',
                    candidate: 'garbage'});
                    return String(c.foundation) + '|' + String(c.component); });
                // createDataChannel：转换 → 零参 → 关闭态 → 字节长 →
                // negotiated/id → 互斥 → id 上限。
                t('dcNoArg', () => closed().createDataChannel());
                t('dcClosed', () => closed().createDataChannel('x'));
                t('dcLabelLong', () => closed().createDataChannel(
                    'a'.repeat(65536)));
                t('dcProtoLong', () => closed().createDataChannel(
                    'x', {protocol: 'a'.repeat(65536)}));
                t('dcNegNoId', () => { const p = pc(); try {
                    return p.createDataChannel('x', {negotiated: true});
                } finally { p.close(); } });
                t('dcBoth', () => { const p = pc(); try {
                    return p.createDataChannel('x', {maxRetransmits: 1,
                        maxPacketLifeTime: 1});
                } finally { p.close(); } });
                t('dcIdBig', () => { const p = pc(); try {
                    return p.createDataChannel('x',
                        {negotiated: true, id: 65535});
                } finally { p.close(); } });
                t('dcBrand', () => C.prototype.createDataChannel.call({}, 'x'));
                t('dcReadOrder', () => { const seen = [];
                    const o = {};
                    ['id', 'maxPacketLifeTime', 'maxRetransmits', 'negotiated',
                        'ordered', 'protocol'].forEach((n) =>
                        Object.defineProperty(o, n, {enumerable: true,
                            get() { seen.push(n); return undefined; }}));
                    const p = pc();
                    try { p.createDataChannel('x', o); } catch (e) {}
                    finally { p.close(); }
                    return seen.join(','); });
                return out;
            })();
            const c2d = document.createElement('canvas').getContext('2d');
            const m = new MouseEvent('click');
            const w = new WheelEvent('wheel');
            const k = new KeyboardEvent('keydown');
            const v = document.createElement('video');
            const rng = new Range();
            const ffn = new FontFace('x', 'url(x)');
            return {
                c2d: has(P('CanvasRenderingContext2D'),
                    ['setLineWidth', 'setStrokeColor', 'setFillColor', 'setLineCap',
                     'setLineJoin', 'setMiterLimit', 'setShadow', 'clearShadow',
                     'webkitLineDash', 'webkitLineDashOffset']),
                c2dLive: {dash: c2d.webkitLineDash, dashOffset: c2d.webkitLineDashOffset,
                          // 这些是 iOS 专有面；Android 上不存在，探针不能炸。
                          fillAfterSet: (() => {
                              if (typeof c2d.setFillColor !== 'function') { return 'absent'; }
                              c2d.setFillColor('#123456');
                              return c2d.fillStyle; })(),
                          shadowAfterSet: (() => {
                              if (typeof c2d.setShadow !== 'function') { return 'absent'; }
                              c2d.setShadow(3, 4, 5, 'red');
                              return [c2d.shadowOffsetX,
                                      c2d.shadowOffsetY,
                                      c2d.shadowBlur,
                                      c2d.shadowColor]; })(),
                          clearShadow: (() => {
                              if (typeof c2d.clearShadow !== 'function') { return 'absent'; }
                              c2d.clearShadow();
                              return [c2d.shadowOffsetX,
                                      c2d.shadowBlur]; })()},
                mouse: has(MouseEvent.prototype, ['webkitForce']),
                mouseLive: m.webkitForce,
                mouseConst: {own: MouseEvent.WEBKIT_FORCE_AT_MOUSE_DOWN,
                             force: MouseEvent.WEBKIT_FORCE_AT_FORCE_MOUSE_DOWN,
                             proto: MouseEvent.prototype.WEBKIT_FORCE_AT_MOUSE_DOWN},
                wheel: {inn: 'webkitDirectionInvertedFromDevice'
                            in WheelEvent.prototype,
                        val: w.webkitDirectionInvertedFromDevice},
                kbd: {inn: 'keyIdentifier' in KeyboardEvent.prototype,
                      val: k.keyIdentifier},
                media: (() => {
                    // 整个媒体面是 iOS 专有补丁；Android 上多数成员不存在，
                    // 探针逐项兜底，避免 TypeError 中断整个 state 采集。
                    const safe = (f) => { try { return f(); } catch (e) { return 'absent'; } };
                    return {
                        fastSeek: 'fastSeek' in HTMLMediaElement.prototype,
                        getStartDate: safe(() => String(v.getStartDate())),
                        vpqKeys: safe(() => Object.keys(v.getVideoPlaybackQuality()).sort()),
                        audioTracks: safe(() => String(v.audioTracks)),
                        videoTracks: safe(() => String(v.videoTracks)),
                        controller: safe(() => String(v.controller)),
                        mediaGroup: safe(() => v.mediaGroup),
                        wirelessDisabled: safe(() => v.webkitWirelessVideoPlaybackDisabled),
                        autoPip: safe(() => v.autoPictureInPicture),
                        showPicker: safe(() => typeof v.webkitShowPlaybackTargetPicker),
                        curWireless: safe(() => v.webkitCurrentPlaybackTargetIsWireless),
                        presMode: safe(() => v.webkitSupportsPresentationMode('inline')),
                        setPres: safe(() => typeof v.webkitSetPresentationMode),
                    };
                })(),
                srcBuf: has(P('SourceBuffer'),
                    ['audioTracks', 'textTracks', 'videoTracks']),
                range: {inn: 'compareNode' in Range.prototype,
                        consts: [Range.NODE_BEFORE, Range.NODE_AFTER,
                                 Range.NODE_BEFORE_AND_AFTER, Range.NODE_INSIDE],
                        protoConst: Range.prototype.NODE_BEFORE},
                metrics: (() => { const mm = c2d.measureText('Hg');
                    return {asc: mm.emHeightAscent, desc: mm.emHeightDescent}; })(),
                // F-93②：通用族的 canvas 度量。WebKit 的 sans-serif→Helvetica、
                // serif→Times、monospace→Courier，与 Blink 在 macOS 上的
                // Arial/Times New Roman/Menlo 映射可区分——「声明 Safari
                // 但 sans-serif 是 Arial 宽度」是一行判据。
                fontFam: (() => {
                    const out = {};
                    for (const f of ['monospace', 'serif', 'sans-serif',
                                     'cursive', 'fantasy']) {
                        c2d.font = '40px ' + f;
                        out[f] = [Math.round(c2d.measureText('iiiiiiiiii').width * 100) / 100,
                                  Math.round(c2d.measureText('mmmmmmmmmm').width * 100) / 100];
                    }
                    c2d.font = '40px monospace';
                    out.monoEq = c2d.measureText('iiiiiiiiii').width
                                 === c2d.measureText('mmmmmmmmmm').width;
                    return out;
                })(),
                fontFace: {inn: 'width' in FontFace.prototype, val: ffn.width},
                cssDecl: has(P('CSSStyleDeclaration'),
                    ['cssRules', 'getPropertyCSSValue']),
                track: {inn: 'onconfigurationchange'
                            in MediaStreamTrack.prototype},
                workerErr: {inn: 'onmessageerror' in Worker.prototype},
                handlers: (() => {
                    // F-77 D4：真机 27.2 实测，12 个事件属性在 Window /
                    // Document / HTMLElement / SVGElement 四处都有；可枚举性
                    // 只有 copy/cut/paste 为 true，Force Touch 与 touch 家族
                    // 九个为 false（/tmp/f77p/hosts.py）。
                    const names = ['oncopy', 'oncut', 'onpaste',
                        'onwebkitmouseforcechanged', 'onwebkitmouseforcedown',
                        'onwebkitmouseforceup', 'onwebkitmouseforcewillbegin',
                        'ontouchforcechange', 'ontouchstart', 'ontouchmove',
                        'ontouchend', 'ontouchcancel'];
                    const hosts = {win: window, doc: Document.prototype,
                                   el: HTMLElement.prototype,
                                   svg: SVGElement.prototype};
                    const out = {};
                    Object.keys(hosts).forEach((h) => {
                        const r = {};
                        names.forEach((n) => {
                            const d = Object.getOwnPropertyDescriptor(hosts[h], n);
                            r[n] = d ? (d.enumerable ? 'e' : 'ne') : 'absent';
                        });
                        out[h] = r;
                    });
                    const before = window.oncopy;
                    const fn = () => {};
                    window.oncopy = fn;
                    const after = window.oncopy;
                    window.oncopy = null;
                    return {hosts: out, before: String(before),
                            assign: after === fn, reset: window.oncopy === null};
                })(),
                // F-224：HTMLElement.prototype 的自有成员顺序。Blink 自有序
                // （constructor 排尾、offset* 与 popover 位置全错），重排表
                // （_IOS_PROTO_ORDER）与前后时序（处理器安装 vs 成员删除 vs
                // 重排）任一环节出错都会在这里显形。
                htOrder: Object.getOwnPropertyNames(HTMLElement.prototype),
                globals: (() => {
                    // F-77 D3 三个全局项的真机形态：webkitIndexedDB 是只读
                    // getter（同一对象）、openDatabase 是 get/set 访问器且
                    // getter 返回 JSC 内部函数（typeof 为 "undefined"）、
                    // safari 是普通数据属性。
                    const d = (n) => {
                        const x = Object.getOwnPropertyDescriptor(window, n);
                        return x ? [x.enumerable, x.configurable,
                                    typeof x.get, typeof x.set,
                                    typeof x.value] : null;
                    };
                    const odb = window.openDatabase;
                    const safari = window.safari;
                    const gpc = Object.getOwnPropertyDescriptor(
                        Navigator.prototype, 'globalPrivacyControl');
                    const out = {
                        webkitIndexedDB: typeof window.webkitIndexedDB,
                        openDatabase: typeof window.openDatabase,
                        gDesc: {webkitIndexedDB: d('webkitIndexedDB'),
                                openDatabase: d('openDatabase'),
                                safari: d('safari')},
                        gpcDesc: gpc ? [gpc.enumerable, gpc.configurable,
                                        typeof gpc.get, typeof gpc.set] : null,
                        gpcVal: navigator.globalPrivacyControl,
                        gpcNative: gpc && gpc.get ? nativeStr(gpc.get) : null,
                        // F-84：AudioSession 是 Singleton 双暴露面。
                        audio: (() => {
                            const d = Object.getOwnPropertyDescriptor(
                                Navigator.prototype, 'audioSession');
                            const a = navigator.audioSession;
                            return {
                                desc: d ? [d.enumerable, d.configurable,
                                           typeof d.get, typeof d.set,
                                           d.get && d.get.length] : null,
                                tag: a === undefined ? null
                                    : Object.prototype.toString.call(a),
                                same: navigator.audioSession === a,
                                own: a ? Object.getOwnPropertyNames(a) : null,
                                type: a ? a.type : null,
                                inst: a ? (a instanceof window.AudioSession) : null,
                            };
                        })(),
                        sameIDB: window.webkitIndexedDB === window.indexedDB,
                        odbNull: odb == null,
                        odbUndef: odb === undefined,
                        odbLen: odb && typeof odb.length === 'number' ? odb.length : null,
                        odbOwn: odb ? Object.getOwnPropertyNames(odb) : null,
                        odbCall: (() => {
                            try { odb(); return 'ok'; }
                            catch (e) { return e.name + ':' + e.message; }
                        })(),
                        safariTag: safari && safari.pushNotification
                            ? String(safari.pushNotification) : null,
                    };
                    // F-29 / F-30：表单控件默认样式（真机 system-ui + 18/21px）
                    const mk = (tag) => {
                        const el = document.createElement(tag);
                        if (tag === 'button') { el.textContent = '确定'; }
                        document.body.appendChild(el);
                        return el;
                    };
                    const snap = (el) => {
                        const cs = getComputedStyle(el);
                        return {ff: cs.fontFamily, fs: cs.fontSize,
                                h: el.getBoundingClientRect().height};
                    };
                    const btn = mk('button');
                    const inp = mk('input');
                    const sel = mk('select');
                    const ta = mk('textarea');
                    out.form = {button: snap(btn), input: snap(inp),
                                select: snap(sel), textarea: snap(ta)};
                    out.uaStyle = (() => {
                        const st = document.getElementById('__wk_uaform');
                        return st ? {present: true, len: st.textContent.length,
                                     sheets: document.styleSheets.length}
                                  : {present: false};
                    })();
                    [btn, inp, sel, ta].forEach((e) => e.remove());
                    return out;
                })(),
                iface: iface,
                wcMem: wcMem,
                wcInit: wcInit,
                wcData: wcData,
                wcVal: wcVal,
                wcRtc: wcRtc,
                wcRtc2: wcRtc2,
                wcCfg: wcCfg,
                staticAdd: {dvbpe: 'BYTES_PER_ELEMENT' in DataView,
                            regMultiline: 'multiline' in RegExp,
                            regDollar1: '$1' in RegExp,
                            symDispose: 'dispose' in Symbol,
                            symAsyncDispose: 'asyncDispose' in Symbol},
            };
        })(),
        ownProps: Object.getOwnPropertyNames(nav).filter((n) =>
            ['platform','userAgent','maxTouchPoints','mobile','deviceMemory',
             'userAgentData','vendor','getBattery','standalone','connection'].includes(n)),
        integrity: {
            webglGetParameterNative: nativeStr(WebGLRenderingContext.prototype.getParameter),
            webgl2GetParameterNative: nativeStr(WebGL2RenderingContext.prototype.getParameter),
            fnToStringNative: nativeStr(Function.prototype.toString),
            canvasToDataUrlNative: nativeStr(HTMLCanvasElement.prototype.toDataURL),
            canvasGetImageDataNative: nativeStr(CanvasRenderingContext2D.prototype.getImageData),
            colorDepthGetterNative: (() => { const d = descOf(Screen.prototype, 'colorDepth'); return d && d.get ? nativeStr(d.get) : null; })(),
            deviceMemoryGetterNative: (() => { const d = descOf(Navigator.prototype, 'deviceMemory'); return d && d.get ? nativeStr(d.get) : null; })(),
            colorDepthEnumerable: (() => { const d = descOf(Screen.prototype, 'colorDepth'); return d ? d.enumerable : null; })(),
            uaDataOwnProps: nav.userAgentData ? Object.getOwnPropertyNames(nav.userAgentData) : null,
        },
    };
    // ---- F-20：permissions.query 分州读数 ----
    out.perms = {};
    for (const name of ['geolocation', 'notifications', 'camera', 'microphone',
                        'accelerometer', 'gyroscope', 'magnetometer', 'midi',
                        'background-fetch', 'display-capture', 'background-sync',
                        'clipboard-read', 'clipboard-write', 'persistent-storage',
                        'local-fonts', 'window-management', 'payment-handler',
                        'screen-wake-lock', 'storage-access', 'push',
                        'bogus-permission-name']) {
        try {
            const st = await nav.permissions.query({name: name});
            out.perms[name] = st.state;
        } catch (e) { out.perms[name] = 'throw:' + e.name; }
    }
    // ---- F-31：storage.estimate 配额与字段集 ----
    out.storageEstimate = null;
    try {
        if (nav.storage && nav.storage.estimate) {
            const r = await nav.storage.estimate();
            out.storageEstimate = {
                quota: r.quota, usage: r.usage,
                keys: Object.keys(r).sort(),
                usageDetails: 'usageDetails' in r,
            };
        }
    } catch (e) { out.storageEstimate = 'throw:' + e.name; }
    // ---- F-32：enumerateDevices 应无 audiooutput ----
    out.deviceKinds = (() => {
        try {
            if (!nav.mediaDevices || !nav.mediaDevices.enumerateDevices) { return null; }
            return nav.mediaDevices.enumerateDevices();
        } catch (e) { return 'throw:' + e.name; }
    })();
    // ---- F-94：getSupportedConstraints 走 WebKit 逐项回填的白名单 ----
    // Blink 返回引擎全能力 36 项，WebKit 只回填 MediaDevices.cpp 里显式
    // 赋值的键（17.x 15 项 / 18.0+ 17 项）。键序是字母序。
    out.supportedConstraints = (() => {
        try {
            const md = nav.mediaDevices;
            if (!md || typeof md.getSupportedConstraints !== 'function') { return null; }
            const c = md.getSupportedConstraints();
            return {
                keys: Object.keys(c),
                count: Object.keys(c).length,
                voiceIsolation: 'voiceIsolation' in c,
                backgroundBlur: 'backgroundBlur' in c,
                powerEfficient: 'powerEfficient' in c,
                torch: 'torch' in c,
                zoom: 'zoom' in c,
                allTrue: Object.keys(c).every((k) => c[k] === true),
            };
        } catch (e) { return 'throw:' + e.name; }
    })();
    out.deviceKinds = out.deviceKinds && typeof out.deviceKinds.then === 'function'
        ? await out.deviceKinds.then((ds) => ds.map((d) => d.kind),
                                   (e) => 'throw:' + e.name)
        : out.deviceKinds;
    // ---- F-95：Android navigator.contacts（存在面 + 行为层）----
    // Blink 桌面内核缺这个腿，Android 真机有 ContactsManager。这里量存在性 +
    // 一个最小化的行为：getProperties(['id']) 应该返回一个字段数组（≥1）。
    out.contacts = (() => {
        try {
            if (!('contacts' in nav)) { return null; }
            return {
                exists: true,
                CM: typeof ContactsManager,
                select: typeof nav.contacts.select,
                getProperties: typeof nav.contacts.getProperties,
            };
        } catch (e) { return 'throw:' + e.name; }
    })();
    if (nav.userAgentData) {
        out.uaData = {
            brands: nav.userAgentData.brands,
            mobile: nav.userAgentData.mobile,
            platform: nav.userAgentData.platform,
        };
        try {
            out.uaDataHigh = await nav.userAgentData.getHighEntropyValues(
                ['architecture','bitness','model','platformVersion','uaFullVersion','fullVersionList','wow64']);
        } catch (e) { out.uaDataHigh = 'error: ' + e.message; }
    }
    if (typeof nav.getBattery === 'function') {
        try {
            const b = await nav.getBattery();
            const C = typeof BatteryManager === 'function' ? BatteryManager : null;
            const P = C && C.prototype;
            const desc = (name) => {
                try {
                    const d = P && Object.getOwnPropertyDescriptor(P, name);
                    return d ? {get: typeof d.get, set: typeof d.set,
                                enumerable: d.enumerable, configurable: d.configurable}
                              : null;
                } catch (e) { return null; }
            };
            let eventRoundTrip = false;
            let eventOwn = null;
            try {
                const handler = () => {};
                b.onlevelchange = handler;
                eventRoundTrip = b.onlevelchange === handler;
                eventOwn = Object.getOwnPropertyNames(b);
                b.onlevelchange = null;
            } catch (e) { eventRoundTrip = false; }
            out.battery = {
                level: b.level, charging: b.charging,
                chargingTime: b.chargingTime,
                dischargingTime: b.dischargingTime,
                listenable: typeof b.addEventListener === 'function',
                ctor: typeof C,
                ctorName: C && C.name,
                ctorNative: nativeStr(C),
                tag: Object.prototype.toString.call(b),
                instanceof: !!(C && b instanceof C),
                proto: !!(P && Object.getPrototypeOf(b) === P),
                eventRoundTrip,
                eventOwn,
                events: ['onchargingchange', 'onchargingtimechange',
                         'ondischargingtimechange', 'onlevelchange']
                    .map((name) => [name, desc(name)]),
            };
        } catch (e) { out.battery = 'error: ' + e.message; }
    }
    // ---- speechSynthesis 语音列表（BrowserScan 只取数量作为 OS 判定输入）----
    out.voices = await new Promise((resolve) => {
        try {
            if (!window.speechSynthesis) return resolve(-1);
            const s = speechSynthesis;
            const v0 = s.getVoices();
            if (v0.length) return resolve(v0.length);
            s.addEventListener('voiceschanged', () => resolve(s.getVoices().length));
            setTimeout(() => resolve(s.getVoices().length), 1200);
        } catch (e) { resolve(-2); }
    });
    // ---- BrowserScan webglNoise 复刻：纯红三角形，R 应恒等于 A ----
    out.webglNoiseSample = null;
    out.webglNoise = (() => {
        try {
            const t = document.createElement('canvas');
            t.width = 41; t.height = 41;
            const e = t.getContext('webgl2') || t.getContext('webgl');
            if (!e) return -1;
            const vsrc = "attribute vec2 attrVertex; void main () {gl_Position = vec4(attrVertex,0,1);}";
            const fsrc = "void main() {gl_FragColor = vec4(1,0,0,1);}";
            const c = e.createBuffer();
            e.bindBuffer(e.ARRAY_BUFFER, c);
            e.bufferData(e.ARRAY_BUFFER, new Float32Array([0, 1, -1, -1, 1, -1]), e.STATIC_DRAW);
            const a = e.createProgram();
            const r = e.createShader(e.VERTEX_SHADER);
            e.shaderSource(r, vsrc); e.compileShader(r);
            const E = e.createShader(e.FRAGMENT_SHADER);
            e.shaderSource(E, fsrc); e.compileShader(E);
            e.attachShader(a, r); e.attachShader(a, E);
            e.linkProgram(a); e.useProgram(a);
            const loc = e.getAttribLocation(a, 'attrVertex');
            e.enableVertexAttribArray(loc);
            e.vertexAttribPointer(loc, 2, e.FLOAT, false, 0, 0);
            e.drawArrays(e.TRIANGLES, 0, 3);
            const d = new Uint8Array(e.drawingBufferWidth * e.drawingBufferHeight * 4);
            e.readPixels(0, 0, e.drawingBufferWidth, e.drawingBufferHeight,
                         e.RGBA, e.UNSIGNED_BYTE, d);
            const sample = [];
            let bad = 0;
            for (let T = 0; T < d.length; T += 4) {
                if (d[T] !== d[T + 3]) {
                    bad += 1;
                    if (sample.length < 20) sample.push(T, d[T], d[T + 1], d[T + 2], d[T + 3]);
                }
            }
            out.webglNoiseSample = sample;
            return bad;
        } catch (err) { return -2; }
    })();
    // ---- BrowserScan E()：getParameter(UNMASKED_RENDERER) 调用吞吐计时 ----
    // Z = 5ms 窗口内调用数 / 实际毫秒；原生约 2-3，纯 JS 缓存返回每毫秒数万次。
    out.glPerfZ = (() => {
        try {
            const R = document.createElement('canvas');
            const Y = R.getContext('webgl2') || R.getContext('webgl');
            if (!Y) return -1;
            const te = Y.getExtension('WEBGL_debug_renderer_info');
            if (!te) return -1;
            var h = performance.now(), I = 0;
            while (5 > performance.now() - h) {
                for (let k = 0; k < 10; k++) { Y.getParameter(te.UNMASKED_RENDERER_WEBGL); }
                I += 10;
            }
            h = performance.now() - h;
            return Math.round(I / h);
        } catch (err) { return -2; }
    })();
    const gl = (() => {
        try {
            const c = document.createElement('canvas');
            const g = c.getContext('webgl2') || c.getContext('webgl');
            if (!g) return null;
            const dbg = g.getExtension('WEBGL_debug_renderer_info');
            return {
                vendor: dbg ? g.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : null,
                renderer: dbg ? g.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : null,
            };
        } catch (e) { return { error: String(e) }; }
    })();
    out.webgl = gl;
    // ---- 媒体查询面（全平台）：CDP setDeviceMetricsOverride(mobile=True) 的
    // 触控/悬停语义。仿真通道断开（内核还原全部 Emulation 覆盖）时立即回落
    // 宿主桌面值 pointer:fine / hover:hover —— 检测报告 12 项的共同根因。----
    out.mediaQueries = (function () {
        var q = function (s) { try { return matchMedia(s).matches; } catch (e) { return null; } };
        return {
            pointerCoarse: q('(pointer: coarse)'),
            pointerFine: q('(pointer: fine)'),
            hoverNone: q('(hover: none)'),
            hoverHover: q('(hover: hover)'),
            anyPointerCoarse: q('(any-pointer: coarse)'),
            anyHoverNone: q('(any-hover: none)'),
            // 色域：iPhone 7 及以后全系 Display P3 屏，(color-gamut: p3) 恒为
            // true；宿主桌面显示器多为 sRGB。由 CDP setEmulatedMedia 原生注入
            // （app/mobile_cdp_injector.py 页面路径与 OOPIF 路径各自下发），
            // 不跨页面继承——新 page 目标需重新下发，故此处按当前页读。
            p3: q('(color-gamut: p3)'),
            srgb: q('(color-gamut: srgb)'),
            // HDR 屏（F-12）：iPhone X/XS/11 Pro 及 12 以后全系为 true，
            // SE 系列 false。CDP 不支持仿真该特性，由 matchMedia 补丁按机型给值。
            dynamicRangeHigh: q('(dynamic-range: high)'),
            dynamicRangeStandard: q('(dynamic-range: standard)'),
            dynamicRangeMedia: (function () {
                try { return matchMedia('(dynamic-range: high)').media; }
                catch (e) { return null; }
            })(),
        };
    })();
    // ---- 音频采样率：真机 OfflineAudioContext 采样率恒为精确整数；内核
    // audio 伪装会按种子微扰（实测宿主 44100 → 伪装 44100.01171875），
    // 移动端已强制 --disable-spoofing=audio 回到真机口径。----
    out.audioSampleRate = (function () {
        var r = {};
        try { r.s44100 = new OfflineAudioContext(1, 64, 44100).sampleRate; }
        catch (e) { r.s44100 = null; }
        try { r.s48000 = new OfflineAudioContext(1, 64, 48000).sampleRate; }
        catch (e) { r.s48000 = null; }
        return r;
    })();
    // ---- F-132：主世界 WebCodecs 静态 isConfigSupported（原生 Blink 类
    // 只包静态，原型/构造器保持原生，VideoFrame 品牌校验不受影响）----
    out.wcIcs = await (async function () {
        try {
            var C = window.VideoDecoder;
            if (typeof C !== 'function') { return { absent: true }; }
            var d = Object.getOwnPropertyDescriptor(C, 'isConfigSupported');
            // 真机 WebKit 把参数校验放在 Promise 内部（`isConfigSupported`
            // 本身不抛，返回的 promise 以 TypeError 拒绝，/tmp/f600 实测）；
            // 只看同步返回会误判成「没校验」。这里一律 await 取值。
            // 必须用 apply 透传实参个数：`isConfigSupported(undefined)` 走的是
            // 配置转换（报 codec 必填），只有零实参才报 `Not enough arguments`
            // （真机 /tmp/f601/probe2.py 实测）。
            var msg = async function () {
                try { await C.isConfigSupported.apply(C, arguments); return 'no-throw'; }
                catch (e) { return e.name + ':' + e.message; }
            };
            var A = window.AudioEncoder;
            // AudioEncoder/AudioDecoder 是 Safari 26 才有的面（BCD
            // safari_ios 26），低版本 profile 上两者都缺席——这里返回
            // 'absent' 让断言按版本推导，而不是误判成「校验缺失」。
            var amsg = async function (cfg) {
                if (typeof A !== 'function' || !A.isConfigSupported) {
                    return 'absent';
                }
                try { await A.isConfigSupported(cfg); return 'no-throw'; }
                catch (e) { return e.name + ':' + e.message; }
            };
            var q = function (c) {
                return C.isConfigSupported({ codec: c })
                    .then(function (r) { return !!r.supported; },
                          function () { return 'ERR'; });
            };
            var qe = function (c) {
                return window.VideoEncoder.isConfigSupported(
                    { codec: c, width: 640, height: 480 })
                    .then(function (r) { return !!r.supported; },
                          function () { return 'ERR'; });
            };
            var qa = function (c) {
                var D = window.AudioDecoder;
                if (typeof D !== 'function' || !D.isConfigSupported) {
                    return Promise.resolve('absent');
                }
                return D.isConfigSupported(
                    { codec: c, numberOfChannels: 2, sampleRate: 48000 })
                    .then(function (r) { return !!r.supported; },
                          function () { return 'ERR'; });
            };
            var qae = function (c) {
                if (typeof A !== 'function' || !A.isConfigSupported) {
                    return Promise.resolve('absent');
                }
                return A.isConfigSupported(
                    { codec: c, numberOfChannels: 2, sampleRate: 48000 })
                    .then(function (r) { return !!r.supported; },
                          function () { return 'ERR'; });
            };
            // F-146 的 10 处背离逐项固化：vp8.0 legacy / vp09 单位数字段 /
            // ad 的 flac·vorbis·mp4a.67·mp4a.40.23 / ae 的 mp3·flac·vorbis
            // 基线全 no；vp09.02.10.10 已在上方矩阵（vp09p2=yes）。
            var m = await Promise.all([
                q('vp8'), q('avc1.42E01E'), q('hvc1.1.6.L93.B0'),
                q('hev1.1.6.L93.B0'), q('vp09.00.10.08'), q('vp09.02.10.10'),
                q('av01.0.05M.08'), q('h264'), q('vp9'),
                qe('avc1.42E01E'), qe('hvc1.1.6.L93.B0'), qe('av01.0.05M.08'),
                qa('opus'), qa('pcm-s16'), qa('pcm-s20'),
                q('vp8.0'), q('vp09.0.10.8'),
                qa('flac'), qa('vorbis'), qa('mp4a.67'), qa('mp4a.40.23'),
                qae('mp3'), qae('flac'), qae('vorbis'),
            ]);
            return {
                type: typeof C.isConfigSupported,
                own: !!d,
                desc: d ? [d.enumerable, d.configurable, d.writable] : null,
                length: C.isConfigSupported.length,
                native: nativeStr(C.isConfigSupported),
                noArg: await msg(),
                emptyCfg: await msg({}),
                aeNoRate: await amsg({ codec: 'opus', numberOfChannels: 2 }),
                vp8: m[0], avc1: m[1], hvc1: m[2], hev1: m[3], vp09: m[4],
                vp09p2: m[5], av01: m[6], h264: m[7], vp9: m[8],
                eAvc1: m[9], eHevc: m[10], eAv01: m[11],
                adOpus: m[12], adPcm: m[13], adPcmBad: m[14],
                vp8Legacy: m[15], vp09Single: m[16],
                adFlac: m[17], adVorbis: m[18], adMp4a67: m[19],
                adMp4a4023: m[20], aeMp3: m[21], aeFlac: m[22],
                aeVorbis: m[23],
                // 品牌校验未被破坏：VideoFrame 仍是原生类
                vfNative: (function () {
                    try {
                        return typeof window.VideoFrame === 'function'
                            && /\\[native code\\]/.test(String(window.VideoFrame));
                    } catch (e) { return false; }
                })(),
            };
        } catch (e) { return 'ERR:' + e.name; }
    })();
    // ---- F-135：mediaCapabilities 收口（原型两方法，构造器/实例保持原生）----
    // 期望值锚定 Playwright WebKit 27.2 实测（见 mcDec/mcEnc 逐项注释）；
    // 三态编码 S/m/p = supported/smooth/powerEfficient。
    out.mcCap = (function () {
        var C = window.MediaCapabilities;
        var P = C && C.prototype;
        var d = P ? descOf(P, 'decodingInfo') : null;
        var e = P ? descOf(P, 'encodingInfo') : null;
        return {
            ctor: typeof C,
            inst: !!(navigator.mediaCapabilities instanceof C),
            decDesc: d ? [d.writable, d.enumerable, d.configurable] : null,
            encDesc: e ? [e.writable, e.enumerable, e.configurable] : null,
            decLen: P && P.decodingInfo ? P.decodingInfo.length : null,
            encLen: P && P.encodingInfo ? P.encodingInfo.length : null,
            ctorNative: nativeStr(C),
        };
    })();
    out.mcDec = await (async function () {
        var mc = navigator.mediaCapabilities;
        if (!mc) { return { absent: true }; }
        var t = function (cfg) {
            return mc.decodingInfo(cfg).then(function (r) {
                return (r.supported ? 'S' : '-') + (r.smooth ? 'm' : '-')
                    + (r.powerEfficient ? 'p' : '-');
            }, function (err) { return 'REJ:' + err.name + ':' + err.message; });
        };
        var V = function (ct) {
            return {type: 'file', video: {contentType: ct, width: 1280,
                    height: 720, bitrate: 2000000, framerate: 30}};
        };
        var A = function (ct) {
            return {type: 'file', audio: {contentType: ct, channels: 2,
                    samplerate: 48000, bitrate: 128000}};
        };
        var W = function (ct) {
            return {type: 'webrtc', video: {contentType: ct, width: 1280,
                    height: 720, bitrate: 2000000, framerate: 30}};
        };
        var o = {};
        o.avc1 = await t(V('video/mp4; codecs="avc1.42E01E"'));
        o.hvc1 = await t(V('video/mp4; codecs="hvc1.1.6.L93.B0"'));
        o.hev1 = await t(V('video/mp4; codecs="hev1.1.6.L93.B0"'));
        o.vp9mp4 = await t(V('video/mp4; codecs="vp09.00.10.08"'));
        o.vp9webm = await t(V('video/webm; codecs="vp9"'));
        o.av01 = await t(V('video/mp4; codecs="av01.0.05M.08"'));
        o.mp4v = await t(V('video/mp4; codecs="mp4v.20.9"'));
        o.mp4Bare = await t(V('video/mp4'));
        o.mp4a = await t(A('audio/mp4; codecs="mp4a.40.2"'));
        o.aacBare = await t(A('audio/mp4; codecs="aac"'));
        o.flac = await t(A('audio/mp4; codecs="flac"'));
        o.opusMp4 = await t(A('audio/mp4; codecs="opus"'));
        o.oggOpus = await t(A('audio/ogg; codecs="opus"'));
        o.alac = await t(A('audio/mp4; codecs="alac"'));
        o.unqAvc1 = await t(V('video/mp4;codecs=avc1.42E01E'));
        o.unqTrail = await t(V('video/mp4;codecs=avc1.42E01E;x=1'));
        o.noArg = await mc.decodingInfo().then(function () { return 'no-throw'; },
            function (err) { return 'REJ:' + err.name + ':' + err.message; });
        o.badRecv = await window.MediaCapabilities.prototype.decodingInfo.call(
            {}, V('video/mp4')).then(
            function () { return 'no-throw'; },
            function (err) { return 'REJ:' + err.name + ':' + err.message; });
        // WebRTC 解码走 LibWebRTCProvider 的接收能力表（与 file 路径不同源）
        o.rtcVp8 = await t(W('video/VP8'));
        o.rtcVp9 = await t(W('video/VP9'));
        o.rtcAv1 = await t(W('video/AV1'));
        o.rtcH264 = await t(W('video/H264'));
        o.rtcH265 = await t(W('video/H265'));
        o.rtcFlexfec = await t(W('video/flexfec-03'));
        return o;
    })();
    out.mcEnc = await (async function () {
        var mc = navigator.mediaCapabilities;
        if (!mc) { return { absent: true }; }
        var t = function (cfg) {
            return mc.encodingInfo(cfg).then(function (r) {
                return (r.supported ? 'S' : '-') + (r.smooth ? 'm' : '-')
                    + (r.powerEfficient ? 'p' : '-');
            }, function (err) { return 'REJ:' + err.name + ':' + err.message; });
        };
        var V = function (ct) {
            return {type: 'webrtc', video: {contentType: ct, width: 1280,
                    height: 720, bitrate: 2000000, framerate: 30}};
        };
        var o = {};
        o.h264 = await t(V('video/H264'));
        o.h265 = await t(V('video/H265'));
        o.vp8 = await t(V('video/VP8'));
        o.vp9 = await t(V('video/VP9'));
        o.av1 = await t(V('video/AV1'));
        o.rtx = await t(V('video/rtx'));
        o.red = await t(V('video/red'));
        o.ulpfec = await t(V('video/ulpfec'));
        // FEC 只收不发：接收能力表有 flexfec-03，发送能力表没有
        o.flexfec = await t(V('video/flexfec-03'));
        o.opus = await t({type: 'webrtc', audio: {contentType: 'audio/opus',
                channels: 2, samplerate: 48000, bitrate: 128000}});
        o.record = await t({type: 'record', video: {
                contentType: 'video/mp4; codecs="avc1.42E01E"', width: 1280,
                height: 720, bitrate: 2000000, framerate: 30}});
        o.noArg = await mc.encodingInfo().then(function () { return 'no-throw'; },
            function (err) { return 'REJ:' + err.name + ':' + err.message; });
        return o;
    })();
    return out;
}"""

# 竞态测试探针页：内联脚本在「文档起点」抓取指纹值（早于任何网络加载），
# 若首个文档在补丁生效前执行，这里抓到的就是原生的宿主值。
RACE_PROBE_HTML = """<!doctype html><html><head><script>
window.__probe = {
  ua: navigator.userAgent,
  touch: navigator.maxTouchPoints,
  colorDepth: screen.colorDepth,
  memory: navigator.deviceMemory,
  hasUaData: !!navigator.userAgentData,
  // iOS Chrome（CriOS）检测面：文档起点即应存在（init 脚本先于页面脚本）
  gcr: typeof window.__gCrWeb !== 'undefined',
  gcrWindowId: (window.__gCrWeb && window.__gCrWeb.windowId) || null,
  wk: !!(window.webkit && window.webkit.messageHandlers),
  hist: /invokeOnHost/.test(String(window.history.pushState)),
  scroll: /setWebViewScrollViewIsDragging/.test(String(window.scrollTo)),
  chromeType: typeof window.chrome,
  // 内核 152 起 window.chrome 为 configurable:true，iOS 侧整条删除；
  // chromeRuntime 保留作 Android 侧判据（Android 真机有该对象、无 runtime）。
  chromeRuntime: (function () { try { return typeof window.chrome === 'object'
    && window.chrome !== null && 'runtime' in window.chrome; }
    catch (e) { return 'ERR'; } })(),
  webgl: (function () { try { var g = document.createElement('canvas').getContext('webgl');
    var e = g.getExtension('WEBGL_debug_renderer_info');
    return e ? g.getParameter(e.UNMASKED_RENDERER_WEBGL) : null; } catch (err) { return 'err'; } })(),
  tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
  lang: navigator.language,
  langs: navigator.languages,
  id: navigator.userAgent.indexOf('PJZ110') >= 0 ? 1 : 0
};
</script></head><body>probe</body></html>"""

# ---- 跨域 iframe（OOPIF）/ Worker 探针 ----
# 父页 127.0.0.1 与子帧 localhost 属不同 site（站点隔离下必为 OOPIF）；
# 两侧都指向本脚本内置服务器，全程无外部网络依赖。
# 子帧首个文档的内联脚本在「文档起点」读取全部信号并回传父页：
# 任何字段仍是宿主值（macOS 1440x900/DPR2/横向/Linux x86_64）都会被断言捕获。
OOPIF_MAIN_HTML = """<!doctype html><html><head><script>
window.msgs = [];
window.addEventListener('message', function (e) { window.msgs.push(e.data); });
// 页面文档起点的 Worker：early 为脚本首行读取（验证注入先于首行），
// late 为 300ms 后读取（多客户端场景下 resume 竞争不影响最终一致性断言）
try {
  var code = 'postMessage({early: navigator.platform, uaP: navigator.userAgentData ? navigator.userAgentData.platform : null, lang: navigator.language, langs: navigator.languages});'
    + 'setTimeout(function () { postMessage({late: navigator.platform, devMem: navigator.deviceMemory, lang: navigator.language, langs: navigator.languages,'
    + ' connType: (navigator.connection && ("type" in navigator.connection)) ? navigator.connection.type : "<none>",'
    + ' uaP: navigator.userAgentData ? navigator.userAgentData.platform : null'
    + ' , connDlMax: (navigator.connection && ("downlinkMax" in navigator.connection)) ? navigator.connection.downlinkMax : "<absent>"'
    + ' , connOnType: (navigator.connection && ("ontypechange" in navigator.connection)) ? (navigator.connection.ontypechange === null ? "null" : typeof navigator.connection.ontypechange) : "<absent>"'
    + ' , glRenderer: (function () { try { var g = new OffscreenCanvas(8, 8).getContext("webgl");'
    + ' var d = g && g.getExtension("WEBGL_debug_renderer_info");'
    + ' return d ? [g.getParameter(d.UNMASKED_VENDOR_WEBGL), g.getParameter(d.UNMASKED_RENDERER_WEBGL)] : null;'
    + ' } catch (e) { return "ERR"; } })()'
    + ' , glExt: (function () { try { var g = new OffscreenCanvas(8, 8).getContext("webgl");'
    + ' if (!g) { return null; } var e = g.getSupportedExtensions() || [];'
    + ' return {count: e.length, s3tc: e.some(function (x) { return /s3tc/i.test(x); }),'
    + ' bptc: e.some(function (x) { return /bptc/i.test(x); }),'
    + ' pvrtc: e.some(function (x) { return /pvrtc/i.test(x); }),'
    + ' polygon: e.some(function (x) { return /polygon_mode/i.test(x); }),'
    + ' timer: e.some(function (x) { return /disjoint_timer_query/i.test(x); }),'
    + ' maxTex: g.getParameter(g.MAX_TEXTURE_SIZE)}; } catch (e) { return "ERR"; } })()'
    + ' , platW: (function () { var ns = ["IdleDetector","WebSocketStream","ImageDecoder","FileSystemObserver","Scheduler","scheduler","VideoDecoder","BarcodeDetector","URLPattern","WebGL2RenderingContext","Notification","PushManager","PushSubscription","PushSubscriptionOptions","PressureObserver","PressureRecord"];'
    + ' var o = {}; for (var i = 0; i < ns.length; i++) { try { o[ns[i]] = typeof self[ns[i]]; } catch (e) { o[ns[i]] = "ERR"; } } return o; })()'
    // F-239：workerAdd.globalDrops 全表（32 名）。名单由 _worker_global_drops()
    // 从表本身生成，不在 HTML 里手抄——上一轮的泄漏正是「表里 32 名、探针
    // 只测了 6 名」的盲区。platW 只带固定的小名单（含正对照），这里覆盖整表。
    + ' , wkDrop: (function () { var ns = __WORKER_DROPS__;'
    + ' var o = {}; for (var i = 0; i < ns.length; i++) { try { o[ns[i]] = typeof self[ns[i]]; } catch (e) { o[ns[i]] = "ERR"; } } return o; })()'
    + ' , intlV8: (function () { try { return "v8BreakIterator" in Intl; } catch (e) { return "ERR"; } })()'
    + ' , intlOwn: (function () { try { return Object.getOwnPropertyNames(Intl).indexOf("v8BreakIterator") !== -1; } catch (e) { return "ERR"; } })()'
    // Worker 作用域补建面（F-37 / F-38）：真机 WebKit Worker 有、Chromium
    // Worker 没有的 43 个接口 + 真机 WorkerNavigator 的成员面 + 反方向删除。
    + ' , wkAdd: (function () { var ns = ["FontFaceSet","CSSUnitValue","CSSMathSum","CSSTransformValue","CSSStyleValue","AudioDecoder","VideoDecoder","AudioEncoder","VideoEncoder","ManagedMediaSource","MediaStreamTrack","NavigationPreloadManager","Report","StylePropertyMapReadOnly","BufferedChangeEvent","VideoTrackGenerator","CSSSkewX","CSSTransformComponent","ServiceWorker","ServiceWorkerContainer","ServiceWorkerRegistration"];'
    + ' var o = {}; for (var i = 0; i < ns.length; i++) { try { o[ns[i]] = typeof self[ns[i]]; } catch (e) { o[ns[i]] = "ERR"; } } return o; })()'
    + ' , wkNav: (function () { try { return Object.getOwnPropertyNames(WorkerNavigator.prototype); } catch (e) { return "ERR"; } })()'
    // F-237：Worker 侧的 hardwareConcurrency 值。真机 WKWebView 的 Worker
    // 读到的是**同一个** NavigatorBase::hardwareConcurrency 结果（4/8），
    // 与页面逐值相同；宿主内核若未覆盖，Worker 会读回宿主真实核数，形成
    // 同环境下「页面 4 / Worker 8」的自相矛盾——这正是检测方的对拍点。
    + ' , wkHw: (function () { try { return navigator.hardwareConcurrency; } catch (e) { return "ERR"; } })()'
    // F-92：Worker 作用域的量。真机 32px sans-serif 的 emHeight 与页面逐值
    // 相同（29.640625 / 7.359375），Chromium 侧两名缺席、hangingBaseline 取
    // 整数 intAscent、且接收者/缺参文案是 Blink 口径。
    + ' , wkEm: (function () { try {'
    + ' if (typeof OffscreenCanvas === "undefined") { return "NO_OC"; }'
    + ' var c = new OffscreenCanvas(8, 8).getContext("2d");'
    + ' c.font = "32px sans-serif"; c.textBaseline = "alphabetic";'
    + ' var m = c.measureText("Hg");'
    + ' var bad = ""; try { OffscreenCanvasRenderingContext2D.prototype.measureText.call({}); bad = "no-throw"; }'
    + ' catch (e) { bad = e.name + ": " + e.message; }'
    + ' var na = ""; try { c.measureText(); na = "no-throw"; } catch (e) { na = e.name + ": " + e.message; }'
    + ' var ff = null; try { var f = new FontFace("A", "local(Helvetica)"); ff = [f.width, (function(){ f.width = "75%"; return f.width; })()]; } catch (e) { ff = "ERR"; }'
    + ' return {asc: m.emHeightAscent, desc: m.emHeightDescent,'
    + ' hang: m.hangingBaseline, ideo: m.ideographicBaseline,'
    + ' fba: m.fontBoundingBoxAscent, fbd: m.fontBoundingBoxDescent,'
    + ' own: Object.getOwnPropertyNames(m), proto: Object.getOwnPropertyNames(TextMetrics.prototype),'
    + ' bad: bad, na: na, ff: ff}; } catch (e) { return "ERR:" + e.message; } })()'
    // F-77 D3：真机 Worker 的 navigator.serviceWorker 是 WorkerNavigator
    // 原型上的只读 getter，每次读同一个 ServiceWorkerContainer 实例；
    // GPC 在 Worker 侧不存在（页面侧才有，见 pageGpc）。
    + ' , wkSw: (function () { try {'
    + ' var s = navigator.serviceWorker;'
    + ' var d = Object.getOwnPropertyDescriptor(WorkerNavigator.prototype, "serviceWorker");'
    + ' return {tag: Object.prototype.toString.call(s),'
    + ' own: Object.getOwnPropertyNames(s),'
    + ' same: s === navigator.serviceWorker,'
    + ' ctrl: s.controller,'
    + ' d: d ? [d.enumerable, d.configurable, typeof d.get, typeof d.set,'
    + ' d.get && d.get.length] : null};'
    + ' } catch (e) { return "ERR:" + e.name; } })()'
    + ' , wkGpc: (function () { try { return "globalPrivacyControl" in WorkerNavigator.prototype; } catch (e) { return "ERR"; } })()'
    + ' , wkCss: (function () { try { var v = new self.CSSUnitValue(5, "px");'
    + ' var s = String(self.CSSStyleValue.prototype.toString); var L = String.fromCharCode(10);'
    + ' return [String(v), v.type().length, String(new self.CSSMathSum(v, new self.CSSUnitValue(2, "px"))),'
    + ' s === "function toString() {" + L + "    [native code]" + L + "}",'
    + ' self.CSSNumericArray.prototype[Symbol.iterator] === self.CSSNumericArray.prototype.values];'
    + ' } catch (e) { return "ERR:" + e.name; } })()'
    + ' , wkBrand: (function () { try { self.CSSMathSum.prototype.values.get.call({}); return "no-throw"; }'
    + ' catch (e) { return e.name + ":" + e.message; } })()'
    + ' , wkLeak: (function () { return [typeof self.__wkStage, typeof self.__wkErr]; })()'
    // F-130 / F-134：Worker 侧 ManagedMediaSource.isTypeSupported 与页面同口径
    + ' , wkMms: (function () { try { var C = self.ManagedMediaSource;'
    + ' if (typeof C !== "function") { return {absent: true}; }'
    + ' var p = function (t) { try { return C.isTypeSupported(t); } catch (e) { return "ERR:" + e.name; } };'
    + ' var d = Object.getOwnPropertyDescriptor(C, "isTypeSupported");'
    + ' return {type: typeof C.isTypeSupported, own: !!d,'
    + ' desc: d ? [d.enumerable, d.configurable, d.writable] : null,'
    + ' length: typeof C.isTypeSupported === "function" ? C.isTypeSupported.length : null,'
    + ' cases: {mp4: p("video/mp4"), mp4Codecs: p("video/mp4; codecs=avc1.42E01E"),'
    + ' webm: p("video/webm"), webmVp9: p("video/webm; codecs=vp9"),'
    + ' audioWebm: p("audio/webm"), ogg: p("audio/ogg"), upper: p("VIDEO/MP4")},'
    + ' msMp4: self.MediaSource.isTypeSupported("video/mp4"),'
    + ' msWebm: self.MediaSource.isTypeSupported("video/webm"),'
    // F-142：Worker 侧 MediaSource.isTypeSupported 必须单独包装（它不是
    // 补建出来的接口，走不到 __wkAddIfaceW），否则 Worker 仍是 Blink 口径。
    + ' msOwn: !!Object.getOwnPropertyDescriptor(self.MediaSource, "isTypeSupported"),'
    + ' msLen: self.MediaSource.isTypeSupported.length,'
    + ' msNoArg: (function () { try { self.MediaSource.isTypeSupported(); return "no-throw"; }'
    + ' catch (e) { return e.name + ":" + e.message; } })(),'
    // F-133：Worker 的 WebCodecs 是 Blink 原生全局，补建链路会整条跳过，
    // 静态 isConfigSupported 必须单独包成 WebKit 口径（异常文案 + 表）。
    + ' msVp9: self.MediaSource.isTypeSupported("video/webm; codecs=vp9")};'
    + ' } catch (e) { return "ERR:" + e.name; } })()'
    + ' , wcIcs: (function () { try {'
    + ' var C = self.VideoDecoder; if (typeof C !== "function") { return {absent: true}; }'
    + ' var d = Object.getOwnPropertyDescriptor(C, "isConfigSupported");'
    // 真机 WebKit 的参数校验在 Promise 内部（同步返回不抛，返回的 promise
    // 以 TypeError 拒绝，/tmp/f600 实测），所以三个取值必须 await 后回传。
    // 实参个数用 apply 透传：`isConfigSupported(undefined)` 报 codec 必填，
    // 只有零实参才报 `Not enough arguments`（/tmp/f601/probe2.py 实测）。
    + ' var msg = function () { return C.isConfigSupported.apply(C, arguments)'
    + ' .then(function () { return "no-throw"; },'
    + ' function (e) { return e.name + ":" + e.message; }); };'
    + ' var A = self.AudioEncoder;'
    // AudioEncoder 是 Safari 26 的面（BCD safari_ios 26），低版本 Worker 里
    // 根本没有，取属性即 TypeError——这里返回 "absent" 交给断言按版本推导。
    + ' var amsg = function (cfg) { if (typeof A !== "function"'
    + ' || typeof A.isConfigSupported !== "function") {'
    + ' return Promise.resolve("absent"); }'
    + ' return A.isConfigSupported(cfg)'
    + ' .then(function () { return "no-throw"; },'
    + ' function (e) { return e.name + ":" + e.message; }); };'
    + ' self.__wcIcsP = Promise.all([msg(), msg({}),'
    + ' amsg({codec: "opus", numberOfChannels: 2})]).then(function (v) {'
    + ' return {type: typeof C.isConfigSupported, own: !!d,'
    + ' desc: d ? [d.enumerable, d.configurable, d.writable] : null,'
    + ' length: C.isConfigSupported.length,'
    + ' noArg: v[0], emptyCfg: v[1], aeNoRate: v[2]}; });'
    + ' return {type: typeof C.isConfigSupported, own: !!d,'
    + ' desc: d ? [d.enumerable, d.configurable, d.writable] : null,'
    + ' length: C.isConfigSupported.length,'
    + ' wcP: ((self.__wcP = (function () {'
    + ' var E = self.VideoEncoder, A = self.AudioDecoder;'
    + ' var q = function (c) { return C.isConfigSupported({codec: c})'
    + ' .then(function (r) { return !!r.supported; }, function () { return "ERR"; }); };'
    + ' var qe = function (c) { return E.isConfigSupported('
    + ' {codec: c, width: 640, height: 480})'
    + ' .then(function (r) { return !!r.supported; }, function () { return "ERR"; }); };'
    + ' var qa = function (c) { if (!A || typeof A.isConfigSupported !== "function") {'
    + ' return Promise.resolve("absent"); } return A.isConfigSupported('
    + ' {codec: c, numberOfChannels: 2, sampleRate: 48000})'
    + ' .then(function (r) { return !!r.supported; }, function () { return "ERR"; }); };'
    // F-146 背离项固化：ad/ae 的 flac·vorbis·mp3·mp4a.67·mp4a.40.23 与
    // vp8.0 legacy / vp09 单位数字段，基线全 no（ae 需独立变量取 AudioEncoder）。
    + ' var AE = self.AudioEncoder;'
    + ' var qae = function (c) { if (!AE || typeof AE.isConfigSupported !== "function") {'
    + ' return Promise.resolve("absent"); } return AE.isConfigSupported('
    + ' {codec: c, numberOfChannels: 2, sampleRate: 48000})'
    + ' .then(function (r) { return !!r.supported; }, function () { return "ERR"; }); };'
    + ' return Promise.all([q("vp8"), q("avc1.42E01E"), q("hvc1.1.6.L93.B0"),'
    + ' q("hev1.1.6.L93.B0"), q("vp09.00.10.08"), q("vp09.02.10.10"),'
    + ' q("av01.0.05M.08"), q("h264"), q("vp9"),'
    + ' qe("avc1.42E01E"), qe("hvc1.1.6.L93.B0"), qe("av01.0.05M.08"),'
    + ' qa("opus"), qa("pcm-s16"), qa("pcm-s20"),'
    + ' q("vp8.0"), q("vp09.0.10.8"),'
    + ' qa("flac"), qa("vorbis"), qa("mp4a.67"), qa("mp4a.40.23"),'
    + ' qae("mp3"), qae("flac"), qae("vorbis")]).then(function (v) {'
    + ' return {vp8: v[0], avc1: v[1], hvc1: v[2], hev1: v[3], vp09: v[4],'
    + ' vp09p2: v[5], av01: v[6], h264: v[7], vp9: v[8],'
    + ' eAvc1: v[9], eHevc: v[10], eAv01: v[11],'
    + ' adOpus: v[12], adPcm: v[13], adPcmBad: v[14],'
    + ' vp8Legacy: v[15], vp09Single: v[16],'
    + ' adFlac: v[17], adVorbis: v[18], adMp4a67: v[19], adMp4a4023: v[20],'
    + ' aeMp3: v[21], aeFlac: v[22], aeVorbis: v[23]}; }); })()) && 0)};'
    + ' } catch (e) { return "ERR:" + e.name; } })()'
    // 构造文案（F-133 延伸）：WebCodecs 四个与 NavigationPreloadManager 是
    // 内核在 Worker 首脚本开始时才装到全局上的，只有插桩断点那一层（晚层）
    // 看得见原生；真机（WebKit 26.5）两个方向都是短文案，Blink 长句
    // `Failed to construct 'X': …` 即漏网。顺带验一次实例仍是真原生实例。
    + ' , wkCtor: (function () {'
    + ' var msgOf = function (f) { try { f(); return "ok"; }'
    + ' catch (e) { return "throw:" + e.name + ":"'
    + ' + String(e.message).slice(0, 24); } };'
    + ' var NS = ["AudioDecoder","AudioEncoder","VideoDecoder","VideoEncoder",'
    + ' "NavigationPreloadManager","FontFaceSet"];'
    + ' var o = {};'
    + ' for (var i = 0; i < NS.length; i++) {'
    + ' var n = NS[i], F = null;'
    + ' try { F = self[n]; } catch (e) { o[n] = "ERR"; continue; }'
    + ' if (typeof F !== "function") { o[n] = "absent"; continue; }'
    + ' o[n] = {len: F.length, ctor: msgOf(function () { new F(); }),'
    + ' noNew: msgOf(function () { F(); }),'
    + ' ctorSame: F.prototype.constructor === F};'
    + ' }'
    + ' try { var d = new self.AudioDecoder({output: function () {},'
    + ' error: function () {}});'
    + ' o.__ad = {state: d.state, dq: d.decodeQueueSize,'
    + ' realProto: Object.getPrototypeOf(d) === self.AudioDecoder.prototype};'
    + ' d.close(); } catch (e) { o.__ad = "ERR:" + e.name + ":"'
    + ' + String(e.message).slice(0, 24); }'
    + ' return o; })()'
    // 成员级文案（F-132/F-147 延伸，第六十一轮）：与 page 侧 wcMem 同一组
    // 用例，逐个对比 WebKit 的接收者/缺参/类型三类长句。flush 不包：两侧
    // `flush.call({})` 都同步返回 Promise，包了反而造新差异。
    + ' , wkMem: (function () {'
    + ' var msgOf = function (f) { try { f(); return "ok"; }'
    + ' catch (e) { return "T|" + e.name + "|" + e.message; } };'
    + ' var VALID = {VideoDecoder: {codec: "vp8"},'
    + ' AudioDecoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2},'
    + ' VideoEncoder: {codec: "vp8", width: 64, height: 64},'
    + ' AudioEncoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2}};'
    + ' var NS = ["VideoDecoder","AudioDecoder","VideoEncoder","AudioEncoder"];'
    + ' var o = {};'
    + ' for (var i = 0; i < NS.length; i++) { (function (n) {'
    + ' var C = self[n];'
    + ' if (typeof C !== "function") { o[n] = "absent"; return; }'
    + ' var P = C.prototype;'
    + ' var take = (n === "VideoEncoder" || n === "AudioEncoder")'
    + ' ? "encode" : "decode";'
    + ' var mk = function () { return new C({output: function () {},'
    + ' error: function () {}}); };'
    + ' var names = Object.getOwnPropertyNames(P), colon = false;'
    + ' for (var j = 0; j < names.length; j++) {'
    + ' if (names[j].indexOf(":") > 0) { colon = true; } }'
    + ' var sd = Object.getOwnPropertyDescriptor(P, "state");'
    + ' if (!sd || typeof sd.get !== "function") { o[n] = "nostate"; return; }'
    + ' o[n] = {colon: colon,'
    + ' stateRecv: msgOf(function () { sd.get.call({}); }),'
    + ' cfgRecv: msgOf(function () { P.configure.call({}, {codec: "vp8"}); }),'
    + ' cfgNoArgs: msgOf(function () { mk().configure(); }),'
    + ' cfgPrim: msgOf(function () { mk().configure(5); }),'
    + ' cfgEmpty: msgOf(function () { mk().configure({}); }),'
    + ' takeRecv: msgOf(function () { P[take].call({}, 5); }),'
    + ' takeNoArgs: msgOf(function () { mk()[take](); }),'
    + ' takePrim: msgOf(function () { mk()[take](5); }),'
    + ' closeRecv: msgOf(function () { P.close.call({}); }),'
    + ' flushRecv: msgOf(function () {'
    + ' P.flush.call({}).catch(function () {}); }),'
    + ' okCfg: msgOf(function () { var x = mk(); x.configure(VALID[n]);'
    + ' x.close(); })};'
    + ' })(NS[i]); }'
    + ' return o; })()'
    // 构造器 init 字典 + 闭合态（F-202/F-203）：与 page 侧 wcInit 同一组用例。
    // flush 那两句只在 promise 拒绝里（本采集器同步），由 page 侧断言。
    + ' , wkInit: (function () {'
    + ' var msgOf = function (f) { try { f(); return "ok"; }'
    + ' catch (e) { return "T|" + e.name + "|" + e.message; } };'
    + ' var VALID = {VideoDecoder: {codec: "vp8"},'
    + ' AudioDecoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2},'
    + ' VideoEncoder: {codec: "vp8", width: 64, height: 64},'
    + ' AudioEncoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2}};'
    + ' var NS = ["VideoDecoder","AudioDecoder","VideoEncoder","AudioEncoder"];'
    + ' var argOf = function (n) {'
    + ' if (n === "VideoDecoder") { return new self.EncodedVideoChunk('
    + ' {type: "key", timestamp: 0, duration: 1, data: new Uint8Array(64)}); }'
    + ' if (n === "AudioDecoder") { return new self.EncodedAudioChunk('
    + ' {type: "key", timestamp: 0, duration: 1, data: new Uint8Array(64)}); }'
    + ' if (n === "VideoEncoder") { return new self.VideoFrame('
    + ' new Uint8Array(128), {format: "I420", codedWidth: 8, codedHeight: 8,'
    + ' timestamp: 0, duration: 1000}); }'
    + ' return new self.AudioData({format: "s16", sampleRate: 48000,'
    + ' numberOfFrames: 4, numberOfChannels: 1, timestamp: 0,'
    + ' data: new Uint8Array(8)}); };'
    + ' var o = {};'
    + ' for (var i = 0; i < NS.length; i++) { (function (n) {'
    + ' var C = self[n];'
    + ' if (typeof C !== "function") { o[n] = "absent"; return; }'
    + ' var take = (n === "VideoEncoder" || n === "AudioEncoder")'
    + ' ? "encode" : "decode";'
    + ' var F = function () {}; var x;'
    + ' try { x = new C({output: F, error: F}); }'
    + ' catch (e) { o[n] = "noctor|" + e.name + "|" + e.message; return; }'
    + ' o[n] = {noArgs: msgOf(function () { new C(); }),'
    + ' prim: msgOf(function () { new C(5); }),'
    + ' nul: msgOf(function () { new C(null); }),'
    + ' empty: msgOf(function () { new C({}); }),'
    + ' outBad: msgOf(function () { new C({output: 1}); }),'
    + ' errBad: msgOf(function () { new C({error: 1}); }),'
    + ' outUndef: msgOf(function () { new C({output: undefined, error: F}); }),'
    + ' getter: msgOf(function () { var d = {output: F};'
    + ' Object.defineProperty(d, "error", {get: function () {'
    + ' throw new Error("boom"); }, enumerable: true, configurable: true});'
    + ' new C(d); }),'
    + ' freshTake: msgOf(function () { x[take](argOf(n)); }),'
    + ' okCfg: msgOf(function () { x.configure(VALID[n]); })};'
    + ' x = new C({output: F, error: F});'
    + ' try { x.configure(VALID[n]); } catch (e) {}'
    + ' try { x.close(); } catch (e) {}'
    + ' o[n].closedCfg = msgOf(function () { x.configure(VALID[n]); });'
    + ' o[n].closedTake = msgOf(function () { x[take](argOf(n)); });'
    + ' o[n].closedReset = msgOf(function () { x.reset(); });'
    + ' o[n].closedClose = msgOf(function () { x.close(); });'
    + ' })(NS[i]); }'
    + ' return o; })()'
    // 数据类构造器 init 字典（F-202b）：与 page 侧 wcData 同一组用例，全部
    // 同步，不需要 promise 通道。Worker 里 __wcPatchDataCtors 也挂过，这一条
    // 就是量它有没有生效（少一行就说明 Worker 作用域没接管）。
    + ' , wkData: (function () {'
    + ' var msgOf = function (f) { try { var r = f();'
    + ' return r === undefined ? "ok" : String(r); }'
    + ' catch (e) { return "T|" + e.name + "|" + e.message; } };'
    + ' var u8 = new Uint8Array(new ArrayBuffer(256));'
    + ' var cv = new OffscreenCanvas(8, 8);'
    + ' cv.getContext("2d").fillRect(0, 0, 8, 8);'
    + ' var okVb = {format: "I420", codedWidth: 8, codedHeight: 8, timestamp: 0};'
    + ' var okAd = {format: "s16", sampleRate: 48000, numberOfFrames: 4,'
    + ' numberOfChannels: 1, timestamp: 0, data: new Uint8Array(8)};'
    + ' var okCh = {type: "key", timestamp: 0, duration: 1, data: u8};'
    + ' var mix = function (base, k, v) { var d = {};'
    + ' for (var p in base) { d[p] = base[p]; } d[k] = v; return d; };'
    + ' var boom = function (base, key, label) { var d = {};'
    + ' for (var p in base) { if (p !== key) d[p] = base[p]; }'
    + ' Object.defineProperty(d, key, {get: function () {'
    + ' throw new Error(label); }, enumerable: true, configurable: true});'
    + ' return d; };'
    + ' var o = {};'
    + ' for (var i = 0; i < 2; i++) { (function (n) {'
    + ' var C = self[n];'
    + ' if (typeof C !== "function") { o[n] = "absent"; return; }'
    + ' o[n] = {noArgs: msgOf(function () { new C(); }),'
    + ' prim: msgOf(function () { new C(5); }),'
    + ' nul: msgOf(function () { new C(null); }),'
    + ' empty: msgOf(function () { new C({}); }),'
    + ' typeBad: msgOf(function () { new C(mix(okCh, "type", "x")); }),'
    + ' dataBad: msgOf(function () { new C(mix(okCh, "data", 5)); }),'
    + ' tsMissing: msgOf(function () {'
    + ' return new C({type: "key", data: u8}).timestamp; }),'
    + ' durNeg: msgOf(function () { new C(mix(okCh, "duration", -1)); }),'
    + ' durNaN: msgOf(function () { new C(mix(okCh, "duration", NaN)); }),'
    + ' tsInf: msgOf(function () { new C(mix(okCh, "timestamp", Infinity)); }),'
    + ' getter: msgOf(function () { new C(boom(okCh, "data", "boom")); }),'
    + ' noNew: msgOf(function () { C(okCh); }),'
    + ' valid: msgOf(function () { var x = new C(okCh);'
    + ' return [x.type, x.timestamp, x.duration, x.byteLength].join(); })};'
    + ' })(["EncodedVideoChunk","EncodedAudioChunk"][i]); }'
    + ' (function () {'
    + ' var C = self.AudioData;'
    + ' if (typeof C !== "function") { o.AudioData = "absent"; return; }'
    + ' o.AudioData = {noArgs: msgOf(function () { new C(); }),'
    + ' prim: msgOf(function () { new C(5); }),'
    + ' nul: msgOf(function () { new C(null); }),'
    + ' empty: msgOf(function () { new C({}); }),'
    + ' missFormat: msgOf(function () { new C({sampleRate: 48000,'
    + ' numberOfFrames: 4, numberOfChannels: 1, timestamp: 0, data: u8}); }),'
    + ' missSr: msgOf(function () { new C({format: "s16", numberOfFrames: 4,'
    + ' numberOfChannels: 1, timestamp: 0, data: u8}); }),'
    + ' missTs: msgOf(function () { new C({format: "s16", sampleRate: 48000,'
    + ' numberOfFrames: 4, numberOfChannels: 1, data: u8}); }),'
    + ' formatBad: msgOf(function () { new C(mix(okAd, "format", "x")); }),'
    + ' dataBad: msgOf(function () { new C(mix(okAd, "data", 5)); }),'
    + ' srNaN: msgOf(function () { new C(mix(okAd, "sampleRate", NaN)); }),'
    + ' tsInf: msgOf(function () { new C(mix(okAd, "timestamp", Infinity)); }),'
    + ' ncNeg: msgOf(function () { new C(mix(okAd, "numberOfChannels", -1)); }),'
    + ' nfBig: msgOf(function () {'
    + ' new C(mix(okAd, "numberOfFrames", 4294967296)); }),'
    + ' getter: msgOf(function () { new C(boom(okAd, "data", "boom")); }),'
    + ' noNew: msgOf(function () { C(okAd); }),'
    + ' valid: msgOf(function () { var x = new C(okAd);'
    + ' return [x.format, x.sampleRate, x.numberOfFrames, x.numberOfChannels,'
    + ' x.timestamp, x.duration].join(); })};'
    + ' })();'
    + ' o.VideoFrame = (function () {'
    + ' var V = self.VideoFrame;'
    + ' if (typeof V !== "function") { return "absent"; }'
    + ' return {noArgs: msgOf(function () { new V(); }),'
    + ' prim: msgOf(function () { new V(5); }),'
    + ' nul: msgOf(function () { new V(null); }),'
    + ' emptyObj: msgOf(function () { new V({}); }),'
    + ' bufNoInit: msgOf(function () { new V(new Uint8Array(128)); }),'
    + ' bufInitPrim: msgOf(function () { new V(new Uint8Array(128), 5); }),'
    + ' imgInitPrim: msgOf(function () { new V(cv, 5); }),'
    + ' bufEmpty: msgOf(function () { return new V(u8, okVb); }),'
    + ' missFormat: msgOf(function () { new V(u8, {codedWidth: 8,'
    + ' codedHeight: 8, timestamp: 0}); }),'
    + ' missCw: msgOf(function () { new V(u8, {format: "I420",'
    + ' codedHeight: 8, timestamp: 0}); }),'
    + ' missCh: msgOf(function () { new V(u8, {format: "I420",'
    + ' codedWidth: 8, timestamp: 0}); }),'
    + ' missTs: msgOf(function () { new V(u8, {format: "I420", codedWidth: 8,'
    + ' codedHeight: 8}); }),'
    + ' formatBad: msgOf(function () { new V(u8, mix(okVb, "format", "x")); }),'
    + ' cwNeg: msgOf(function () { new V(u8, mix(okVb, "codedWidth", -1)); }),'
    + ' durNeg: msgOf(function () { new V(u8, mix(okVb, "duration", -1)); }),'
    + ' tsStr: msgOf(function () { new V(u8, mix(okVb, "timestamp", "x")); }),'
    + ' imgNoTs: msgOf(function () { new V(cv, {duration: 1}); }),'
    + ' alphaBad: msgOf(function () { new V(cv, {alpha: "x"}); }),'
    + ' rectBad: msgOf(function () { new V(cv, {visibleRect: 5}); }),'
    + ' getter: msgOf(function () { new V(u8, boom(okVb, "timestamp", "boom2")); }),'
    + ' noNew: msgOf(function () { V(u8, okVb); }),'
    + ' validBuf: msgOf(function () { var f = new V(u8, mix(okVb, "duration", 1000));'
    + ' return [f.format, f.codedWidth, f.codedHeight, f.timestamp,'
    + ' f.duration].join(); }),'
    + ' validImg: msgOf(function () { var f = new V(cv, {timestamp: 5, duration: 10});'
    + ' return [f.timestamp, f.duration].join(); })};'
    + ' })();'
    + ' return o; })()'
    // 数据类构造器过了转换层之后的**有效性**文案（F-205）：与页面侧 wcVal 同一
    // 组用例、同一张期望表（74 行，逐行来自 WebKit 26.5 实测）。页面那行量的是
    // 页面作用域，这一行量 Worker 作用域里接管是否同样生效。
    + ' , wkVal: (function () {'
    + ' var out = {};'
    + ' var t = function (g, k, fn) { try { var r = fn();'
    + ' out[g][k] = (r === undefined || r === null) ? "ok"'
    + ' : (typeof r === "object" ? "ok:obj" : "ok:" + r); }'
    + ' catch (e) { out[g][k] = e.name + "|" + e.message; } };'
    + ' var u8n = function (n) { return new Uint8Array(new ArrayBuffer(n)); };'
    + ' var asg = function () { var d = {};'
    + ' for (var ai = 0; ai < arguments.length; ai++) { var s = arguments[ai];'
    + ' for (var p in s) { d[p] = s[p]; } } return d; };'
    + ' var okAd = {format: "s16", sampleRate: 48000, numberOfFrames: 4,'
    + ' numberOfChannels: 1, timestamp: 0, data: u8n(8)};'
    + ' out.Ad = {};'
    + ' if (typeof self.AudioData !== "function") { out.Ad = "absent"; }'
    + ' else {'
    + ' var ad = function (extra, n) {'
    + ' return new AudioData(asg(okAd, extra, {data: u8n(n)})); };'
    + ' t("Ad", "nc0", function () { ad({numberOfChannels: 0}, 4096); });'
    + ' t("Ad", "ncBig", function () { ad({numberOfChannels: 65536}, 4096); });'
    + ' t("Ad", "nf0", function () { ad({numberOfFrames: 0}, 4096); });'
    + ' t("Ad", "nfMax", function () {'
    + ' ad({numberOfFrames: 4294967295}, 4096); });'
    + ' t("Ad", "nf1e9", function () { ad({numberOfFrames: 1e9}, 4096); });'
    + ' t("Ad", "durOvf", function () {'
    + ' return ad({numberOfFrames: 4294967295}, 65536).duration; });'
    + ' t("Ad", "dataS16_1", function () { ad({}, 1); });'
    + ' t("Ad", "dataS16_7", function () { ad({}, 7); });'
    + ' t("Ad", "dataF32_8", function () { ad({format: "f32"}, 8); });'
    + ' t("Ad", "dataU8_0", function () { ad({format: "u8"}, 0); });'
    + ' t("Ad", "srZero", function () { ad({sampleRate: 0}, 8); });'
    + ' t("Ad", "srNegZero", function () { ad({sampleRate: -0}, 8); });'
    + ' t("Ad", "srNeg1", function () { ad({sampleRate: -1}, 8); });'
    + ' t("Ad", "srNegHalf", function () { ad({sampleRate: -0.5}, 8); });'
    + ' t("Ad", "srNegTiny", function () { ad({sampleRate: -1e-9}, 8); });'
    + ' t("Ad", "srNegBig", function () { ad({sampleRate: -4294967296}, 8); });'
    + ' t("Ad", "srFalse", function () { ad({sampleRate: false}, 8); });'
    + ' t("Ad", "srEmpty", function () { ad({sampleRate: ""}, 8); });'
    + ' var rd = function (sr, nf) { var a = ad({sampleRate: sr,'
    + ' numberOfFrames: nf === undefined ? 8 : nf}, 4096);'
    + ' var r = "sr=" + a.sampleRate + " du=" + a.duration;'
    + ' a.close(); return r; };'
    + ' t("Ad", "srTiny", function () { return rd(1e-6); });'
    + ' t("Ad", "srHalf", function () { return rd(0.5); });'
    + ' t("Ad", "srOne", function () { return rd(1); });'
    + ' t("Ad", "srFrac2999", function () { return rd(2999.9, 7); });'
    + ' t("Ad", "srFrac1_5", function () { return rd(1.5, 7); });'
    + ' t("Ad", "sr1e10", function () { return rd(1e10); });'
    + ' t("Ad", "sr1e12", function () { return rd(1e12); });'
    + ' t("Ad", "srHuge", function () { return rd(1e20); });'
    + ' t("Ad", "sr33e38", function () { return rd(3.4e38); });'
    + ' t("Ad", "srUnder", function () { return rd(1e-46); });'
    + ' t("Ad", "closeRd", function () {'
    + ' var a = ad({sampleRate: 44100.5, numberOfFrames: 7}, 4096);'
    + ' var b = "sr=" + a.sampleRate + " du=" + a.duration;'
    + ' a.close();'
    + ' return b + " | " + a.sampleRate + " " + a.duration'
    + ' + " " + a.numberOfFrames; });'
    + ' t("Ad", "closeClone", function () {'
    + ' var a = ad({}, 4096); a.close(); a.clone(); });'
    + ' }'
    + ' var V = self.VideoFrame;'
    + ' out.Vb = {};'
    + ' if (typeof V !== "function") { out.Vb = "absent"; }'
    + ' else {'
    + ' var iv = function (extra, bytes) { return new V('
    + ' u8n(bytes === undefined ? 96 : bytes),'
    + ' asg({format: "I420", codedWidth: 8, codedHeight: 8, timestamp: 0},'
    + ' extra)); };'
    + ' var R = function (x, y, w, h) {'
    + ' var o = {x: x, y: y};'
    + ' if (w !== "skip") { o.width = w; }'
    + ' if (h !== "skip") { o.height = h; } return o; };'
    + ' t("Vb", "cw0", function () { iv({codedWidth: 0}, 4096); });'
    + ' t("Vb", "ch0", function () { iv({codedHeight: 0}, 4096); });'
    + ' t("Vb", "dispZero", function () {'
    + ' iv({displayWidth: 0, displayHeight: 0}); });'
    + ' t("Vb", "rectNegX", function () { iv({visibleRect: R(-1, 0, 4, 4)}); });'
    + ' t("Vb", "rectNegY", function () { iv({visibleRect: R(0, -1, 4, 4)}); });'
    + ' t("Vb", "rectNegW", function () { iv({visibleRect: R(0, 0, -1, 4)}); });'
    + ' t("Vb", "rectNaN", function () { iv({visibleRect: R(NaN, 0, 4, 4)}); });'
    + ' t("Vb", "rectOut", function () { iv({visibleRect: R(4, 4, 8, 8)}); });'
    + ' t("Vb", "rectOutR", function () { iv({visibleRect: R(0, 0, 9, 4)}); });'
    + ' t("Vb", "rectOutB", function () { iv({visibleRect: R(0, 0, 4, 9)}); });'
    + ' t("Vb", "rectZero", function () { iv({visibleRect: R(0, 0, 0, 0)}); });'
    + ' t("Vb", "rectZeroH", function () { iv({visibleRect: R(0, 0, 4, 0)}); });'
    + ' t("Vb", "rectPartial", function () {'
    + ' iv({visibleRect: R(0, 0, 4, "skip")}); });'
    + ' t("Vb", "rectPrim", function () { iv({visibleRect: 5}); });'
    + ' var CS = function (c) { return {primaries: c, transfer: c, matrix: c}; };'
    + ' t("Vb", "csBt709", function () {'
    + ' return iv({colorSpace: CS("bt709")}).colorSpace.primaries; });'
    + ' t("Vb", "csBogus", function () { iv({colorSpace: CS("bogus")}); });'
    + ' t("Vb", "csNum", function () { iv({colorSpace: CS("2")}); });'
    + ' t("Vb", "csNested", function () {'
    + ' iv({colorSpace: {primaries: "bt709", transfer: "zzz"}}); });'
    + ' var half = function (w, h) {'
    + ' return 2 * Math.ceil(w / 2) * Math.ceil(h / 2); };'
    + ' var needOf = {'
    + ' I420: function (w, h) { return w * h + half(w, h); },'
    + ' NV12: function (w, h) { return w * h + half(w, h); },'
    + ' I420A: function (w, h) { return w * h * 2 + half(w, h); },'
    + ' RGBA: function (w, h) { return w * h * 4; },'
    + ' BGRA: function (w, h) { return w * h * 4; },'
    + ' RGBX: function (w, h) { return w * h * 4; } };'
    + ' var FMTS = ["I420", "NV12", "I420A", "RGBA", "BGRA", "RGBX"];'
    + ' var DIMS = [[8, 8], [16, 9]];'
    + ' for (var fi = 0; fi < FMTS.length; fi++) {'
    + ' for (var di = 0; di < DIMS.length; di++) { (function (fmt, wh) {'
    + ' var init = {format: fmt, codedWidth: wh[0], codedHeight: wh[1],'
    + ' timestamp: 0};'
    + ' var k = fmt + "_" + wh[0] + "x" + wh[1];'
    + ' var need = needOf[fmt](wh[0], wh[1]);'
    + ' t("Vb", k + "_one", function () { new V(u8n(1), init); });'
    + ' t("Vb", k + "_short", function () { new V(u8n(need - 1), init); });'
    + ' })(FMTS[fi], DIMS[di]); } }'
    + ' var WF = [["I422", 8, 8], ["I422", 16, 9],'
    + ' ["I444", 8, 8], ["I444", 16, 9]];'
    + ' for (var wi = 0; wi < WF.length; wi++) { (function (fmt, w, h) {'
    + ' var wk = needOf.I420(w, h);'
    + ' var bl = fmt === "I422"'
    + ' ? w * h + 2 * Math.ceil(w / 2) * h : w * h * 3;'
    + ' var init = {format: fmt, codedWidth: w, codedHeight: h,'
    + ' timestamp: 0};'
    + ' var k = fmt + "_" + w + "x" + h;'
    + ' t("Vb", k + "_wkneed_1", function () { new V(u8n(wk - 1), init); });'
    + ' t("Vb", k + "_at_wkneed", function () { new V(u8n(wk), init); });'
    + ' t("Vb", k + "_at_blneed", function () { new V(u8n(bl), init); });'
    + ' })(WF[wi][0], WF[wi][1], WF[wi][2]); }'
    + ' }'
    + ' out.Vi = {};'
    + ' if (typeof V !== "function") { out.Vi = "absent"; }'
    + ' else {'
    + ' var cv = new OffscreenCanvas(8, 8);'
    + ' cv.getContext("2d").fillRect(0, 0, 8, 8);'
    + ' var vi = function (o) { return new V(cv, asg({timestamp: 0}, o)); };'
    + ' t("Vi", "dispZero", function () {'
    + ' vi({displayWidth: 0, displayHeight: 0}); });'
    + ' t("Vi", "dwOnly", function () { vi({displayWidth: 4}); });'
    + ' t("Vi", "dhOnly", function () { vi({displayHeight: 4}); });'
    + ' t("Vi", "rectNeg", function () { vi({visibleRect: R(-1, 0, 4, 4)}); });'
    + ' t("Vi", "rectNegW", function () { vi({visibleRect: R(0, 0, -1, 4)}); });'
    + ' t("Vi", "rectNaN", function () { vi({visibleRect: R(NaN, 0, 4, 4)}); });'
    + ' t("Vi", "rectOut", function () { vi({visibleRect: R(4, 4, 8, 8)}); });'
    + ' t("Vi", "rectOutR", function () { vi({visibleRect: R(0, 0, 9, 4)}); });'
    + ' t("Vi", "rectOutB", function () { vi({visibleRect: R(0, 0, 4, 9)}); });'
    + ' t("Vi", "rectZeroH", function () { vi({visibleRect: R(0, 0, 4, 0)}); });'
    + ' t("Vi", "rectPartial", function () {'
    + ' vi({visibleRect: R(0, 0, 4, "skip")}); });'
    + ' t("Vi", "rectMissingW", function () {'
    + ' vi({visibleRect: R(0, 0, "skip", 4)}); });'
    + ' t("Vi", "rectPrim", function () { vi({visibleRect: 5}); });'
    + ' t("Vi", "alphaBad", function () { vi({alpha: "x"}); });'
    + ' }'
    + ' out.Vc = {};'
    + ' if (typeof V !== "function") { out.Vc = "absent"; }'
    + ' else {'
    + ' var cmk = function (o) { return new V(u8n(1 << 20),'
    + ' asg({format: "I420", codedWidth: 8, codedHeight: 8, timestamp: 0},'
    + ' o)); };'
    + ' var D = function (v) { return v.codedWidth + "x" + v.codedHeight'
    + ' + " cr=" + v.codedRect.width + "x" + v.codedRect.height'
    + ' + " vr=" + v.visibleRect.width + "x" + v.visibleRect.height; };'
    + ' t("Vc", "cd_c9x7", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7});'
    + ' var r = D(v); v.close(); return r; });'
    + ' t("Vc", "cd_vr53", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7,'
    + ' visibleRect: R(0, 0, 5, 3)}); var r = D(v); v.close(); return r; });'
    + ' t("Vc", "cd_vr_frac", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7,'
    + ' visibleRect: R(0, 0, 5.9, 3.9)}); var r = D(v); v.close(); return r; });'
    + ' t("Vc", "cd_rgba9x7", function () {'
    + ' var v = cmk({format: "RGBA", codedWidth: 9, codedHeight: 7});'
    + ' var r = D(v); v.close(); return r; });'
    + ' t("Vc", "cd_deriv", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7}); var v = new V(s, {});'
    + ' var r = D(v); v.close(); s.close(); return r; });'
    + ' t("Vc", "cd_clone", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7}); var v = s.clone();'
    + ' var r = D(v); v.close(); s.close(); return r; });'
    + ' t("Vc", "id_clone_cr", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7}); var c = s.clone();'
    + ' var r = (c.codedRect === s.codedRect) ? "same" : "diff";'
    + ' c.close(); s.close(); return r; });'
    + ' t("Vc", "id_clone_vr", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7}); var c = s.clone();'
    + ' var r = (c.visibleRect === s.visibleRect) ? "same" : "diff";'
    + ' c.close(); s.close(); return r; });'
    + ' t("Vc", "id_deriv_cr", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7}); var v = new V(s, {});'
    + ' var r = (v.codedRect === s.codedRect) ? "same" : "diff";'
    + ' v.close(); s.close(); return r; });'
    + ' t("Vc", "db_w95", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7});'
    + ' var v = new V(s, {visibleRect: R(0, 0, 9.5, 7)});'
    + ' var r = D(v); v.close(); s.close(); return r; });'
    + ' t("Vc", "db_cv_w95", function () {'
    + ' var c = new OffscreenCanvas(9, 7);'
    + ' c.getContext("2d").fillRect(0, 0, 9, 7);'
    + ' var v = new V(c, {timestamp: 0, visibleRect: R(0, 0, 9.5, 7)});'
    + ' var r = D(v); v.close(); return r; });'
    + ' var A = function (rect) {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7});'
    + ' var r = v.allocationSize({planeIndex: 0, rect: rect});'
    + ' v.close(); return r; };'
    + ' t("Vc", "as_w10", function () { return A(R(0, 0, 10, 7)); });'
    + ' t("Vc", "as_x1w8", function () { return A(R(1, 0, 8, 7)); });'
    + ' t("Vc", "as_w0", function () { return A(R(0, 0, 0, 7)); });'
    + ' t("Vc", "as_xneg", function () { return A(R(-1, 0, 9, 7)); });'
    + ' t("Vc", "as_wnan", function () { return A(R(0, 0, NaN, 7)); });'
    + ' t("Vc", "as_null", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7});'
    + ' var r = v.allocationSize({planeIndex: 0, rect: null});'
    + ' v.close(); return r; });'
    + ' t("Vc", "as_def", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7});'
    + ' var r = v.allocationSize({planeIndex: 0}); v.close(); return r; });'
    + ' t("Vc", "as_closed", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7}); v.close();'
    + ' return v.allocationSize({planeIndex: 0}); });'
    + ' }'
    // Worker 作用域没有 `document`，HTML `<canvas>` 源造不出来——Vd 组在这里
    // 只量 OffscreenCanvas 与 buffer 两种源，页面侧的 html_* 行由页面断言管。
    + ' out.Vd = {};'
    + ' if (typeof V !== "function") { out.Vd = "absent"; }'
    + ' else {'
    + ' var ocs = function (w, h) { var c = new OffscreenCanvas(w, h);'
    + ' c.getContext("2d").fillRect(0, 0, w, h); return c; };'
    + ' var CSS = function (c) { return "[" + c.primaries + "|" + c.transfer'
    + ' + "|" + c.matrix + "|" + c.fullRange + "]"; };'
    + ' t("Vd", "oc_cs", function () {'
    + ' var v = new V(ocs(8, 8), {timestamp: 0});'
    + ' var r = CSS(v.colorSpace) + " " + v.format; v.close(); return r; });'
    + ' t("Vd", "buf_cs", function () {'
    + ' var v = new V(u8n(1 << 20), {format: "I420", codedWidth: 8,'
    + ' codedHeight: 8, timestamp: 0});'
    + ' var r = CSS(v.colorSpace); v.close(); return r; });'
    + ' t("Vd", "buf_cs_exp", function () {'
    + ' var v = new V(u8n(1 << 20), {format: "I420", codedWidth: 8,'
    + ' codedHeight: 8, timestamp: 0,'
    + ' colorSpace: {primaries: "bt470bg", transfer: "smpte170m",'
    + ' matrix: "bt470bg", fullRange: true}});'
    + ' var r = CSS(v.colorSpace); v.close(); return r; });'
    + ' t("Vd", "oc_chain", function () {'
    + ' var v0 = new V(ocs(8, 8), {timestamp: 0});'
    + ' var v1 = new V(v0, {});'
    + ' var r = CSS(v1.colorSpace) + " " + v1.format;'
    + ' v1.close(); v0.close(); return r; });'
    + ' t("Vd", "oc_clone", function () {'
    + ' var v0 = new V(ocs(8, 8), {timestamp: 0});'
    + ' var c = v0.clone();'
    + ' var r = CSS(c.colorSpace) + " " + c.format;'
    + ' c.close(); v0.close(); return r; });'
    + ' }'
    + ' out.Ve = {};'
    + ' var CS = self.VideoColorSpace;'
    + ' if (typeof CS !== "function") { out.Ve = "absent"; }'
    + ' else {'
    + ' t("Ve", "arity", function () { return CS.length + "|" + CS.name; });'
    + ' t("Ve", "noNew", function () { return CS(); });'
    + ' t("Ve", "new0", function () { var c = new CS();'
    + ' return [c.primaries, c.transfer, c.matrix, c.fullRange].join("/"); });'
    + ' t("Ve", "newNum", function () { new CS(1); });'
    + ' t("Ve", "newSym", function () { new CS(Symbol("x")); });'
    + ' t("Ve", "badPrim", function () { new CS({primaries: "zzz"}); });'
    + ' t("Ve", "badMat", function () { new CS({matrix: "www"}); });'
    + ' t("Ve", "badCase", function () { new CS({primaries: "BT709"}); });'
    + ' t("Ve", "symVal", function () { new CS({primaries: Symbol("x")}); });'
    + ' t("Ve", "bigVal", function () { new CS({transfer: 10n}); });'
    + ' t("Ve", "ok240", function () { return String('
    + ' new CS({primaries: "smpte240m"}).primaries); });'
    + ' t("Ve", "okFilm", function () { return String('
    + ' new CS({primaries: "film"}).primaries); });'
    + ' t("Ve", "ok470m", function () { return String('
    + ' new CS({transfer: "bt470m"}).transfer); });'
    + ' t("Ve", "okLog", function () { return String('
    + ' new CS({transfer: "logSqrt"}).transfer); });'
    + ' t("Ve", "ok4281", function () { return String('
    + ' new CS({transfer: "smpteSt4281"}).transfer); });'
    + ' t("Ve", "okYcc", function () { return String('
    + ' new CS({matrix: "yCgCo"}).matrix); });'
    + ' t("Ve", "okFcc", function () { return String('
    + ' new CS({matrix: "fcc"}).matrix); });'
    + ' t("Ve", "okCl", function () { return String('
    + ' new CS({matrix: "bt2020-cl"}).matrix); });'
    + ' t("Ve", "okUnspec", function () { return String('
    + ' new CS({primaries: "unspecified"}).primaries); });'
    + ' t("Ve", "frSym", function () { return String('
    + ' new CS({fullRange: Symbol("x")}).fullRange); });'
    + ' t("Ve", "readOrder", function () { var log = []; var d = {};'
    + ' ["primaries", "transfer", "matrix", "fullRange"].forEach(function (k) {'
    + ' Object.defineProperty(d, k, {get: function () {'
    + ' log.push(k); return undefined; }, enumerable: true}); });'
    + ' new CS(d); return log.join(","); });'
    + ' t("Ve", "getterBrand", function () { return Object'
    + ' .getOwnPropertyDescriptor(CS.prototype, "primaries")'
    + ' .get.call({}); });'
    + ' t("Ve", "jsonOrder", function () { return JSON.stringify(new CS('
    + ' {primaries: "bt709", fullRange: false})); });'
    + ' t("Ve", "jsonKeys", function () { return Object.keys('
    + ' new CS().toJSON()).join(","); });'
    + ' t("Ve", "jsonBrand", function () { return CS.prototype.toJSON'
    + ' .call({}); });'
    + ' t("Ve", "jsonShadow", function () {'
    + ' var c = new CS({primaries: "bt709"});'
    + ' Object.defineProperty(c, "primaries",'
    + ' {value: "zzz", enumerable: true});'
    + ' return JSON.stringify(c.toJSON()); });'
    + ' t("Ve", "protoOwn", function () { return Object.getOwnPropertyNames('
    + ' CS.prototype).join(","); });'
    + ' t("Ve", "tag", function () { return Object.prototype'
    + ' .toString.call(new CS()); });'
    + ' }'
    + ' out.Vf = {};'
    + ' if (typeof V !== "function") { out.Vf = "absent"; }'
    + ' else {'
    + ' var mkv = function (o) { var d = {format: "I420", codedWidth: 8,'
    + ' codedHeight: 8, timestamp: 0};'
    + ' for (var k in o) { d[k] = o[k]; }'
    + ' return new V(new Uint8Array(1 << 20), d); };'
    + ' t("Vf", "i422a", function () { var v = mkv({format: "I422A"});'
    + ' v.close(); return "ok"; });'
    + ' t("Vf", "i422a_8B", function () {'
    + ' var v = new V(new Uint8Array(8), {format: "I422A", codedWidth: 8,'
    + ' codedHeight: 8, timestamp: 0}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_8x8", function () { var v = mkv({format: "NV12"});'
    + ' var r = v.codedWidth + "x" + v.codedHeight; v.close(); return r; });'
    + ' t("Vf", "nv12_9x7", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 9, codedHeight: 7}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_8x9", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 8, codedHeight: 9}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_9x8", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 9, codedHeight: 8}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_2x3", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 2, codedHeight: 3}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_3x5_novr", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 3, codedHeight: 5}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_vr_3x5", function () { var v = mkv({format: "NV12",'
    + ' visibleRect: {x: 0, y: 0, width: 3, height: 5}});'
    + ' v.close(); return "ok"; });'
    + ' t("Vf", "nv12_vr_4x4", function () { var v = mkv({format: "NV12",'
    + ' visibleRect: {x: 0, y: 0, width: 4, height: 4}});'
    + ' var r = v.codedWidth + "x" + v.codedHeight + " vis="'
    + ' + v.visibleRect.width + "x" + v.visibleRect.height;'
    + ' v.close(); return r; });'
    + ' t("Vf", "nv12_vr_frac", function () { var v = mkv({format: "NV12",'
    + ' visibleRect: {x: 0, y: 0, width: 3.9, height: 5.9}});'
    + ' v.close(); return "ok"; });'
    + ' t("Vf", "nv12_disp_3x5", function () { var v = mkv({format: "NV12",'
    + ' displayWidth: 3, displayHeight: 5});'
    + ' var r = v.codedWidth + "x" + v.codedHeight + " vis="'
    + ' + v.visibleRect.width + "x" + v.visibleRect.height;'
    + ' v.close(); return r; });'
    + ' t("Vf", "nv12_c0", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 0, codedHeight: 8}); v.close(); return "ok"; });'
    + ' }'
    + ' out.Vg = {};'
    + ' if (typeof V !== "function") { out.Vg = "absent"; }'
    + ' else {'
    + ' var gs = function (src, d) {'
    + ' var v = new V(src, d === undefined ? {timestamp: 0} : d);'
    + ' var r = v.format + " " + v.codedWidth + "x" + v.codedHeight;'
    + ' v.close(); return r; };'
    + ' t("Vg", "oc_zero", function () { return gs(new OffscreenCanvas(0, 0)); });'
    + ' t("Vg", "oc_0x8", function () { return gs(new OffscreenCanvas(0, 8)); });'
    + ' t("Vg", "oc_8x8", function () { return gs(new OffscreenCanvas(8, 8)); });'
    + ' t("Vg", "oc_1x1", function () { return gs(new OffscreenCanvas(1, 1)); });'
    + ' t("Vg", "oc_nots", function () {'
    + ' return gs(new OffscreenCanvas(0, 0), {}); });'
    + ' }'
    + ' out.Vh = {};'
    + ' if (typeof self.VideoDecoder !== "function") { out.Vh = "absent"; }'
    + ' else {'
    + ' var VD = self.VideoDecoder;'
    + ' var vdesc = new Uint8Array([1, 0x42, 0xE0, 0x1E, 0xFF, 0xE1,'
    + ' 0x00, 0x04, 0x67, 0x42, 0xE0, 0x1E, 0x01, 0x00, 0x04, 0x68, 0xCE,'
    + ' 0x3C, 0x80]);'
    + ' var vpay = new Uint8Array([0x10, 0x00, 0x00, 0x9d, 0x01, 0x2a]);'
    + ' var vcfg = function (o) {'
    + ' return asg({codec: "avc1.42E01E", codedWidth: 16, codedHeight: 16,'
    + ' description: vdesc}, o || {}); };'
    + ' var vc = function (o) { return new EncodedVideoChunk('
    + ' asg({type: "key", timestamp: 0, data: vpay}, o || {})); };'
    + ' var vmk = function (cfg) { var d = new VD({output: function () {},'
    + ' error: function () {}}); if (cfg) { d.configure(cfg); } return d; };'
    + ' t("Vh", "k_desc", function () { return vmk(vcfg()).decode(vc()); });'
    + ' t("Vh", "d_desc", function () {'
    + ' return vmk(vcfg()).decode(vc({type: "delta"})); });'
    + ' t("Vh", "d_nodesc", function () {'
    + ' return vmk(vcfg({description: undefined}))'
    + '.decode(vc({type: "delta"})); });'
    + ' t("Vh", "k_nodesc", function () {'
    + ' return vmk(vcfg({description: undefined})).decode(vc()); });'
    + ' t("Vh", "k_then_badkey", function () { var d = vmk(vcfg());'
    + ' d.decode(vc()); return d.decode(vc({timestamp: 1})); });'
    + ' t("Vh", "k_then_delta", function () { var d = vmk(vcfg());'
    + ' d.decode(vc()); return d.decode(vc({type: "delta", timestamp: 1})); });'
    + ' t("Vh", "vp8_k", function () {'
    + ' return vmk({codec: "vp8", codedWidth: 16, codedHeight: 16})'
    + '.decode(vc()); });'
    + ' t("Vh", "vp8_d", function () {'
    + ' return vmk({codec: "vp8", codedWidth: 16, codedHeight: 16})'
    + '.decode(vc({type: "delta"})); });'
    + ' t("Vh", "vp8_k_badk", function () { var d = vmk({codec: "vp8",'
    + ' codedWidth: 16, codedHeight: 16}); d.decode(vc());'
    + ' return d.decode(vc({timestamp: 1})); });'
    + ' t("Vh", "flush_d", function () { var d = vmk(vcfg()); d.decode(vc());'
    + ' d.flush(); return d.decode(vc({type: "delta", timestamp: 1})); });'
    + ' t("Vh", "reset_d", function () { var d = vmk(vcfg()); d.decode(vc());'
    + ' d.reset(); return d.decode(vc({type: "delta", timestamp: 1})); });'
    + ' t("Vh", "recfg_d", function () { var d = vmk(vcfg()); d.decode(vc());'
    + ' d.configure(vcfg());'
    + ' return d.decode(vc({type: "delta", timestamp: 1})); });'
    + ' t("Vh", "gate_vs_type", function () { return vmk(vcfg()).decode({}); });'
    + ' t("Vh", "gate_vs_noarg", function () { return vmk(vcfg()).decode(); });'
    + ' t("Vh", "uncfg_vs_type", function () {'
    + ' return vmk(null).decode({}); });'
    + ' t("Vh", "closed_delta", function () { var d = vmk(vcfg()); d.close();'
    + ' return d.decode(vc({type: "delta"})); });'
    + ' t("Vh", "closed_vs_type", function () { var d = vmk(vcfg());'
    + ' d.close(); return d.decode({}); });'
    + ' t("Vh", "flush_gate_sync", function () { var d = vmk(vcfg());'
    + ' d.decode(vc()); d.flush();'
    + ' return d.decode(vc({type: "delta", timestamp: 1})); });'
    + ' t("Vh", "k_close_d", function () { var d = vmk(vcfg());'
    + ' d.decode(vc()); d.close();'
    + ' return d.decode(vc({type: "delta"})); });'
    + ' if (typeof self.AudioDecoder !== "function") {'
    + ' out.Vh.ad_delta = "absent"; out.Vh.ad_key = "absent";'
    + ' out.Vh.ad_flush_d = "absent";'
    + ' } else {'
    + ' var AD = self.AudioDecoder;'
    + ' var amk = function () { var d = new AD({output: function () {},'
    + ' error: function () {}}); d.configure({codec: "opus",'
    + ' sampleRate: 48000, numberOfChannels: 2}); return d; };'
    + ' var ac = function (ty) { return new EncodedAudioChunk({type: ty,'
    + ' timestamp: 0, data: new Uint8Array([0xf8, 0xff, 0xfe])}); };'
    + ' t("Vh", "ad_delta", function () {'
    + ' return amk().decode(ac("delta")); });'
    + ' t("Vh", "ad_key", function () { return amk().decode(ac("key")); });'
    + ' t("Vh", "ad_flush_d", function () { var d = amk();'
    + ' d.decode(ac("key")); d.flush();'
    + ' return d.decode(new EncodedAudioChunk({type: "delta", timestamp: 1,'
    + ' data: new Uint8Array([0xf8, 0xff, 0xfe])})); });'
    + ' }'
    + ' }'
    + ' out.Vn = {};'
    + ' if (typeof V !== "function") { out.Vn = "absent"; }'
    + ' else {'
    + ' var vrd = function (f) {'
    + ' var r = "ts=" + f.timestamp + " dur=" + f.duration; f.close();'
    + ' return r; };'
    + ' var vb = function (o) { return new V(u8n(96),'
    + ' asg({format: "I420", codedWidth: 8, codedHeight: 8, timestamp: 0},'
    + ' o)); };'
    + ' t("Vn", "tsStr", function () { return vrd(vi({timestamp: "x"})); });'
    + ' t("Vn", "tsNeg1", function () { return vrd(vi({timestamp: -1})); });'
    + ' t("Vn", "tsInf", function () {'
    + ' return vrd(vi({timestamp: Infinity})); });'
    + ' t("Vn", "ts1e20", function () { return vrd(vi({timestamp: 1e20})); });'
    + ' t("Vn", "ts2p53", function () {'
    + ' return vrd(vi({timestamp: 9007199254740992})); });'
    + ' t("Vn", "duNeg1", function () { return vrd(vi({duration: -1})); });'
    + ' t("Vn", "duInf", function () {'
    + ' return vrd(vi({duration: Infinity})); });'
    + ' t("Vn", "du1e20", function () { return vrd(vi({duration: 1e20})); });'
    + ' t("Vn", "du0", function () { return vrd(vi({duration: 0})); });'
    + ' t("Vn", "duMiss", function () { return vrd(vi({})); });'
    + ' t("Vn", "duSrc0", function () {'
    + ' var f = vi({timestamp: -1, duration: 5});'
    + ' var c = new V(f, {duration: 0});'
    + ' var r = vrd(c); f.close(); return r; });'
    + ' t("Vn", "derRT", function () {'
    + ' var f = vb({timestamp: 33231590});'
    + ' var c = new V(f); var r = vrd(c);'
    + ' c.close(); f.close(); return r; });'
    + ' t("Vn", "derInh", function () {'
    + ' var f = vb({timestamp: -2990270, duration: 7});'
    + ' var c = new V(f); var r = vrd(c);'
    + ' c.close(); f.close(); return r; });'
    + ' t("Vn", "derTs0", function () {'
    + ' var f = vb({timestamp: -2990270, duration: 7});'
    + ' var c = new V(f, {timestamp: 0}); var r = vrd(c);'
    + ' c.close(); f.close(); return r; });'
    + ' t("Vn", "cloneB", function () {'
    + ' var f = vb({timestamp: -2990270, duration: 7});'
    + ' var c = f.clone(); var r = vrd(c);'
    + ' c.close(); f.close(); return r; });'
    + ' t("Vn", "bufNeg", function () {'
    + ' return vrd(vb({timestamp: -1, duration: -1})); });'
    + ' t("Vn", "bigInt", function () { return vrd(vi({timestamp: 0n})); });'
    + ' t("Vn", "bigObj", function () {'
    + ' return vrd(vi({timestamp: {valueOf: function () { return 1n; }}})); });'
    + ' t("Vn", "closeRd", function () {'
    + ' var f = vi({timestamp: 3, duration: -1}); f.close();'
    + ' return "ts=" + f.timestamp + " dur=" + f.duration; });'
    + ' }'
    + ' out.At = {};'
    + ' if (typeof self.AudioData !== "function") { out.At = "absent"; }'
    + ' else {'
    + ' var amk = function (fmt, nc, nf) { return new AudioData({'
    + ' data: u8n(65536), format: fmt,'
    + ' numberOfChannels: nc === undefined ? 2 : nc,'
    + ' numberOfFrames: nf === undefined ? 8 : nf,'
    + ' sampleRate: 48000, timestamp: 0}); };'
    + ' var as16 = amk("s16"), afpl = amk("f32-planar");'
    + ' t("At", "asNone", function () { return as16.allocationSize(); });'
    + ' t("At", "asEmpty", function () { return as16.allocationSize({}); });'
    + ' t("At", "asNull", function () { return as16.allocationSize(null); });'
    + ' t("At", "asUndef", function () {'
    + ' return as16.allocationSize(undefined); });'
    + ' t("At", "asArr", function () { return as16.allocationSize([]); });'
    + ' t("At", "asFn", function () {'
    + ' return as16.allocationSize(function () {}); });'
    + ' t("At", "asSym", function () {'
    + ' return as16.allocationSize(Symbol("q")); });'
    + ' t("At", "asPrim", function () { return as16.allocationSize(5); });'
    + ' t("At", "asPi1Inter", function () {'
    + ' return as16.allocationSize({planeIndex: 1}); });'
    + ' t("At", "asPi2Planar", function () {'
    + ' return afpl.allocationSize({planeIndex: 2}); });'
    + ' t("At", "asFo8", function () {'
    + ' return as16.allocationSize({planeIndex: 0, frameOffset: 8}); });'
    + ' t("At", "asFc9", function () {'
    + ' return as16.allocationSize({planeIndex: 0, frameCount: 9}); });'
    + ' t("At", "asFmtBogus", function () {'
    + ' return as16.allocationSize({format: "bogus"}); });'
    + ' t("At", "asClosed", function () {'
    + ' var x = amk("s16"); x.close();'
    + ' return x.allocationSize({planeIndex: 0}); });'
    + ' t("At", "asClosedFmt", function () {'
    + ' var x = amk("s16"); x.close();'
    + ' return x.allocationSize({planeIndex: 0, format: "bogus"}); });'
    + ' t("At", "ctNone", function () { amk("s16").copyTo(); });'
    + ' t("At", "ctDestOnly", function () {'
    + ' amk("s16").copyTo(u8n(64)); });'
    + ' t("At", "ctDestUndef", function () {'
    + ' amk("s16").copyTo(u8n(64), undefined); });'
    + ' t("At", "ctSmall", function () {'
    + ' amk("s16").copyTo(u8n(4), {planeIndex: 0}); });'
    + ' t("At", "ctPi1Inter", function () {'
    + ' amk("s16").copyTo(u8n(64), {planeIndex: 1}); });'
    + ' t("At", "ctClosed", function () {'
    + ' var x = amk("s16"); x.close();'
    + ' x.copyTo(u8n(64), {planeIndex: 0}); });'
    + ' t("At", "ctDest5", function () {'
    + ' amk("s16").copyTo(5, {planeIndex: 0}); });'
    + ' t("At", "ctSym", function () {'
    + ' amk("s16").copyTo(u8n(64), Symbol("q")); });'
    + ' t("At", "arity", function () {'
    + ' var aad = Object.getOwnPropertyDescriptor('
    + ' AudioData.prototype, "allocationSize");'
    + ' var acd = Object.getOwnPropertyDescriptor('
    + ' AudioData.prototype, "copyTo");'
    + ' return [aad.value.length, acd.value.length].join(","); });'
    + ' }'
    + ' return out; })()'
    // flush 的拒绝值（F-203）：本采集器同步，这一族挂到 self.__wcFlushP 上，
    // 由末尾的 Promise.all 与 __wcIcsP 同一通道回传。
    + ' , wcFlushP: (function () {'
    + ' var VALID = {VideoDecoder: {codec: "vp8"},'
    + ' AudioDecoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2},'
    + ' VideoEncoder: {codec: "vp8", width: 64, height: 64},'
    + ' AudioEncoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2}};'
    + ' var NS = ["VideoDecoder","AudioDecoder","VideoEncoder","AudioEncoder"];'
    + ' var o = {}; var jobs = [];'
    + ' for (var i = 0; i < NS.length; i++) { (function (n) {'
    + ' var C = self[n];'
    + ' if (typeof C !== "function") { o[n] = "absent"; return; }'
    + ' var F = function () {}; var x = new C({output: F, error: F});'
    + ' var rec = function (k, p) { jobs.push(p.then(function () {'
    + ' o[k] = "resolved"; }, function (e) { o[k] = e.name + "|" + e.message; })); };'
    + ' rec(n + ".fresh", x.flush());'
    + ' try { x.configure(VALID[n]); x.close(); } catch (e) {}'
    + ' rec(n + ".closed", x.flush());'
    + ' })(NS[i]); }'
    + ' self.__wcFlushP = Promise.all(jobs).then(function () { return o; });'
    + ' return {pending: true}; })()'
    // F-231①：configure 的行为与 isConfigSupported 同表——同步收下、state 变
    // configured，下一个任务才报 NotSupportedError 并关实例。Worker 里的
    // VideoDecoder 是 Blink 原生全局（补建链路整条跳过），实例口必须单独量。
    // 与 wcFlushP 同一形状：字面量里只放占位（Promise 进 postMessage 会
    // DataCloneError），真值挂在 self.__wcCfgP 上由末尾 Promise.all 取回。
    + ' , wcCfgP: (function () {'
    + ' var V = self.VideoDecoder;'
    + ' if (typeof V !== "function") {'
    + ' self.__wcCfgP = Promise.resolve("absent"); return {pending: true}; }'
    + ' var one = function (Ctor, cfg) {'
    + ' var ev = [];'
    + ' var d;'
    + ' try { d = new Ctor({output: function () {},'
    + ' error: function (e) { ev.push(e.name + "|" + e.message); }}); }'
    + ' catch (e) { return Promise.resolve("ctor:" + e.name); }'
    + ' var st0;'
    + ' try { d.configure(cfg); st0 = d.state; }'
    + ' catch (e) { return Promise.resolve("sync:" + e.name); }'
    + ' return new Promise(function (r) { setTimeout(r, 60); })'
    + ' .then(function () {'
    + ' var st = "x";'
    + ' try { st = d.state; } catch (e) {}'
    + ' try { d.close(); } catch (e) {}'
    + ' return "st0=" + st0 + ",st=" + st'
    + ' + (ev.length ? ",err=" + ev[0] : ""); }); };'
    + ' var vd = function (c) {'
    + ' return {codec: c, codedWidth: 16, codedHeight: 16}; };'
    + ' var CS = ["av01.0.04M.08", "vp8.0", "vp80", "VP8", "vp09.01",'
    + ' "vp09.00.10.08"];'
    + ' var jobs = [];'
    + ' for (var i = 0; i < CS.length; i++) { jobs.push(one(V, vd(CS[i]))); }'
    + ' var VE = self.VideoEncoder;'
    + ' var EC = ["av01.0.04M.08", "vp8.0", "vp80", "VP8"];'
    + ' if (typeof VE === "function") {'
    + ' for (var i = 0; i < EC.length; i++) {'
    + ' jobs.push(one(VE, {codec: EC[i], width: 16, height: 16})); }'
    + ' jobs.push(one(VE, {codec: "vp8", width: 16, height: 16})); }'
    + ' jobs.push(one(V, vd("vp8")));'
    + ' self.__wcCfgP = Promise.all(jobs).then(function (v) {'
    + ' var o = {}; var k = 0, i;'
    + ' for (i = 0; i < CS.length; i++) { o[CS[i]] = v[k++]; }'
    + ' if (typeof VE === "function") {'
    + ' for (i = 0; i < EC.length; i++) { o["e_" + EC[i]] = v[k++]; }'
    + ' o["e_vp8"] = v[k++]; }'
    + ' o.vp8 = v[k];'
    + ' return o; });'
    + ' return {pending: true}; })()'
    + ' , mediaW: (function () { var ns = ["WebKitPlaybackTargetAvailabilityEvent","WebKitMediaKeys","WebKitMediaKeySession","WebKitMediaKeyMessageEvent","WebKitMediaKeyNeededEvent","WebKitMediaKeyError","HTMLMediaElement","HTMLVideoElement"];'
    + ' var o = {}; for (var i = 0; i < ns.length; i++) { try { o[ns[i]] = typeof self[ns[i]]; } catch (e) { o[ns[i]] = "ERR"; } } return o; })()'
    + '}); Promise.all([self.__wcP, self.__wcIcsP, self.__wcFlushP'
    + ' || Promise.resolve({}), self.__wcCfgP || Promise.resolve({})]).then(function (v) {'
    + ' postMessage({wcCodecs: v[0], wcIcs: v[1], wcFlush: v[2], wcCfg: v[3]});'
    + ' }, function () {'
    + ' postMessage({wcCodecs: "ERR"}); }); }, 300);';
  var w = new Worker(URL.createObjectURL(new Blob([code], { type: 'text/javascript' })));
  window.workerData = {};
  w.onmessage = function (ev) { for (var k in ev.data) { window.workerData[k] = ev.data[k]; } };
} catch (e) { window.workerErr = String(e); }
// 跨域 iframe（不同 site → OOPIF）
// allow 委托传感器权限：devicemotion 受 accelerometer/gyroscope Permissions
// Policy 门控（默认 allowlist=self），未委托的跨域子帧真机同样拿不到事件。
var f = document.createElement('iframe');
f.src = 'http://localhost:__PORT__/oopif-probe';
f.width = 320; f.height = 240;
f.setAttribute('allow', 'accelerometer; gyroscope; magnetometer');
document.documentElement.appendChild(f);
</script></head><body>main</body></html>"""

OOPIF_PROBE_HTML = """<!doctype html><html><head><script>
window.__early = {
  platform: navigator.platform,
  cd: screen.colorDepth,
  sw: screen.width, sh: screen.height,
  availW: screen.availWidth, availH: screen.availHeight,
  dpr: devicePixelRatio,
  maxTouch: navigator.maxTouchPoints,
  coarse: matchMedia('(pointer: coarse)').matches,
  orientation: screen.orientation ? screen.orientation.type : null,
  uaP: navigator.userAgentData ? navigator.userAgentData.platform : null,
  uaMobile: navigator.userAgentData ? navigator.userAgentData.mobile : null,
  // iOS Chrome：init 脚本对子帧同样生效，CriOS 检测面在 OOPIF 内也应成立
  gcr: typeof window.__gCrWeb !== 'undefined',
  wk: !!(window.webkit && window.webkit.messageHandlers),
  hist: /invokeOnHost/.test(String(window.history.pushState)),
  chromeType: typeof window.chrome,
  // 内核 152 起 window.chrome 为 configurable:true，iOS 侧整条删除；
  // chromeRuntime 保留作 Android 侧判据（Android 真机有该对象、无 runtime）。
  chromeRuntime: (function () { try { return typeof window.chrome === 'object'
    && window.chrome !== null && 'runtime' in window.chrome; }
    catch (e) { return 'ERR'; } })(),
  gl: 'ERR'
};
try {
  var g = document.createElement('canvas').getContext('webgl');
  var ext = g && g.getExtension('WEBGL_debug_renderer_info');
  window.__early.gl = ext ? g.getParameter(ext.UNMASKED_RENDERER_WEBGL) : null;
} catch (e) {}
try {
  var code = 'postMessage({early: navigator.platform, lang: navigator.language, langs: navigator.languages});'
    + 'setTimeout(function () { postMessage({late: navigator.platform, devMem: navigator.deviceMemory,'
    + ' lang: navigator.language, langs: navigator.languages,'
    + ' connType: (navigator.connection && ("type" in navigator.connection)) ? navigator.connection.type : "<none>",'
    + ' uaP: navigator.userAgentData ? navigator.userAgentData.platform : null'
    + ' , connDlMax: (navigator.connection && ("downlinkMax" in navigator.connection)) ? navigator.connection.downlinkMax : "<absent>"'
    + ' , connOnType: (navigator.connection && ("ontypechange" in navigator.connection)) ? (navigator.connection.ontypechange === null ? "null" : typeof navigator.connection.ontypechange) : "<absent>"'
    + ' , glRenderer: (function () { try { var g = new OffscreenCanvas(8, 8).getContext("webgl");'
    + ' var d = g && g.getExtension("WEBGL_debug_renderer_info");'
    + ' return d ? [g.getParameter(d.UNMASKED_VENDOR_WEBGL), g.getParameter(d.UNMASKED_RENDERER_WEBGL)] : null;'
    + ' } catch (e) { return "ERR"; } })()'
    + ' , glExt: (function () { try { var g = new OffscreenCanvas(8, 8).getContext("webgl");'
    + ' if (!g) { return null; } var e = g.getSupportedExtensions() || [];'
    + ' return {count: e.length, s3tc: e.some(function (x) { return /s3tc/i.test(x); }),'
    + ' bptc: e.some(function (x) { return /bptc/i.test(x); }),'
    + ' pvrtc: e.some(function (x) { return /pvrtc/i.test(x); }),'
    + ' polygon: e.some(function (x) { return /polygon_mode/i.test(x); }),'
    + ' timer: e.some(function (x) { return /disjoint_timer_query/i.test(x); }),'
    + ' maxTex: g.getParameter(g.MAX_TEXTURE_SIZE)}; } catch (e) { return "ERR"; } })()'
    + ' , platW: (function () { var ns = ["IdleDetector","WebSocketStream","ImageDecoder","FileSystemObserver","Scheduler","scheduler","VideoDecoder","BarcodeDetector","URLPattern","WebGL2RenderingContext","Notification","PushManager","PushSubscription","PushSubscriptionOptions","PressureObserver","PressureRecord"];'
    + ' var o = {}; for (var i = 0; i < ns.length; i++) { try { o[ns[i]] = typeof self[ns[i]]; } catch (e) { o[ns[i]] = "ERR"; } } return o; })()'
    // F-239：workerAdd.globalDrops 全表（32 名）。名单由 _worker_global_drops()
    // 从表本身生成，不在 HTML 里手抄——上一轮的泄漏正是「表里 32 名、探针
    // 只测了 6 名」的盲区。platW 只带固定的小名单（含正对照），这里覆盖整表。
    + ' , wkDrop: (function () { var ns = __WORKER_DROPS__;'
    + ' var o = {}; for (var i = 0; i < ns.length; i++) { try { o[ns[i]] = typeof self[ns[i]]; } catch (e) { o[ns[i]] = "ERR"; } } return o; })()'
    + ' , intlV8: (function () { try { return "v8BreakIterator" in Intl; } catch (e) { return "ERR"; } })()'
    + ' , intlOwn: (function () { try { return Object.getOwnPropertyNames(Intl).indexOf("v8BreakIterator") !== -1; } catch (e) { return "ERR"; } })()'
    // Worker 作用域补建面（F-37 / F-38）：真机 WebKit Worker 有、Chromium
    // Worker 没有的 43 个接口 + 真机 WorkerNavigator 的成员面 + 反方向删除。
    + ' , wkAdd: (function () { var ns = ["FontFaceSet","CSSUnitValue","CSSMathSum","CSSTransformValue","CSSStyleValue","AudioDecoder","VideoDecoder","AudioEncoder","VideoEncoder","ManagedMediaSource","MediaStreamTrack","NavigationPreloadManager","Report","StylePropertyMapReadOnly","BufferedChangeEvent","VideoTrackGenerator","CSSSkewX","CSSTransformComponent","ServiceWorker","ServiceWorkerContainer","ServiceWorkerRegistration"];'
    + ' var o = {}; for (var i = 0; i < ns.length; i++) { try { o[ns[i]] = typeof self[ns[i]]; } catch (e) { o[ns[i]] = "ERR"; } } return o; })()'
    + ' , wkNav: (function () { try { return Object.getOwnPropertyNames(WorkerNavigator.prototype); } catch (e) { return "ERR"; } })()'
    // F-237：Worker 侧的 hardwareConcurrency 值。真机 WKWebView 的 Worker
    // 读到的是**同一个** NavigatorBase::hardwareConcurrency 结果（4/8），
    // 与页面逐值相同；宿主内核若未覆盖，Worker 会读回宿主真实核数，形成
    // 同环境下「页面 4 / Worker 8」的自相矛盾——这正是检测方的对拍点。
    + ' , wkHw: (function () { try { return navigator.hardwareConcurrency; } catch (e) { return "ERR"; } })()'
    // F-92：Worker 作用域的量。真机 32px sans-serif 的 emHeight 与页面逐值
    // 相同（29.640625 / 7.359375），Chromium 侧两名缺席、hangingBaseline 取
    // 整数 intAscent、且接收者/缺参文案是 Blink 口径。
    + ' , wkEm: (function () { try {'
    + ' if (typeof OffscreenCanvas === "undefined") { return "NO_OC"; }'
    + ' var c = new OffscreenCanvas(8, 8).getContext("2d");'
    + ' c.font = "32px sans-serif"; c.textBaseline = "alphabetic";'
    + ' var m = c.measureText("Hg");'
    + ' var bad = ""; try { OffscreenCanvasRenderingContext2D.prototype.measureText.call({}); bad = "no-throw"; }'
    + ' catch (e) { bad = e.name + ": " + e.message; }'
    + ' var na = ""; try { c.measureText(); na = "no-throw"; } catch (e) { na = e.name + ": " + e.message; }'
    + ' var ff = null; try { var f = new FontFace("A", "local(Helvetica)"); ff = [f.width, (function(){ f.width = "75%"; return f.width; })()]; } catch (e) { ff = "ERR"; }'
    + ' return {asc: m.emHeightAscent, desc: m.emHeightDescent,'
    + ' hang: m.hangingBaseline, ideo: m.ideographicBaseline,'
    + ' fba: m.fontBoundingBoxAscent, fbd: m.fontBoundingBoxDescent,'
    + ' own: Object.getOwnPropertyNames(m), proto: Object.getOwnPropertyNames(TextMetrics.prototype),'
    + ' bad: bad, na: na, ff: ff}; } catch (e) { return "ERR:" + e.message; } })()'
    // F-77 D3：真机 Worker 的 navigator.serviceWorker 是 WorkerNavigator
    // 原型上的只读 getter，每次读同一个 ServiceWorkerContainer 实例；
    // GPC 在 Worker 侧不存在（页面侧才有，见 pageGpc）。
    + ' , wkSw: (function () { try {'
    + ' var s = navigator.serviceWorker;'
    + ' var d = Object.getOwnPropertyDescriptor(WorkerNavigator.prototype, "serviceWorker");'
    + ' return {tag: Object.prototype.toString.call(s),'
    + ' own: Object.getOwnPropertyNames(s),'
    + ' same: s === navigator.serviceWorker,'
    + ' ctrl: s.controller,'
    + ' d: d ? [d.enumerable, d.configurable, typeof d.get, typeof d.set,'
    + ' d.get && d.get.length] : null};'
    + ' } catch (e) { return "ERR:" + e.name; } })()'
    + ' , wkGpc: (function () { try { return "globalPrivacyControl" in WorkerNavigator.prototype; } catch (e) { return "ERR"; } })()'
    + ' , wkCss: (function () { try { var v = new self.CSSUnitValue(5, "px");'
    + ' var s = String(self.CSSStyleValue.prototype.toString); var L = String.fromCharCode(10);'
    + ' return [String(v), v.type().length, String(new self.CSSMathSum(v, new self.CSSUnitValue(2, "px"))),'
    + ' s === "function toString() {" + L + "    [native code]" + L + "}",'
    + ' self.CSSNumericArray.prototype[Symbol.iterator] === self.CSSNumericArray.prototype.values];'
    + ' } catch (e) { return "ERR:" + e.name; } })()'
    + ' , wkBrand: (function () { try { self.CSSMathSum.prototype.values.get.call({}); return "no-throw"; }'
    + ' catch (e) { return e.name + ":" + e.message; } })()'
    + ' , wkLeak: (function () { return [typeof self.__wkStage, typeof self.__wkErr]; })()'
    // F-130 / F-134：Worker 侧 ManagedMediaSource.isTypeSupported 与页面同口径
    + ' , wkMms: (function () { try { var C = self.ManagedMediaSource;'
    + ' if (typeof C !== "function") { return {absent: true}; }'
    + ' var p = function (t) { try { return C.isTypeSupported(t); } catch (e) { return "ERR:" + e.name; } };'
    + ' var d = Object.getOwnPropertyDescriptor(C, "isTypeSupported");'
    + ' return {type: typeof C.isTypeSupported, own: !!d,'
    + ' desc: d ? [d.enumerable, d.configurable, d.writable] : null,'
    + ' length: typeof C.isTypeSupported === "function" ? C.isTypeSupported.length : null,'
    + ' cases: {mp4: p("video/mp4"), mp4Codecs: p("video/mp4; codecs=avc1.42E01E"),'
    + ' webm: p("video/webm"), webmVp9: p("video/webm; codecs=vp9"),'
    + ' audioWebm: p("audio/webm"), ogg: p("audio/ogg"), upper: p("VIDEO/MP4")},'
    + ' msMp4: self.MediaSource.isTypeSupported("video/mp4"),'
    + ' msWebm: self.MediaSource.isTypeSupported("video/webm"),'
    // F-142：Worker 侧 MediaSource.isTypeSupported 必须单独包装（它不是
    // 补建出来的接口，走不到 __wkAddIfaceW），否则 Worker 仍是 Blink 口径。
    + ' msOwn: !!Object.getOwnPropertyDescriptor(self.MediaSource, "isTypeSupported"),'
    + ' msLen: self.MediaSource.isTypeSupported.length,'
    + ' msNoArg: (function () { try { self.MediaSource.isTypeSupported(); return "no-throw"; }'
    + ' catch (e) { return e.name + ":" + e.message; } })(),'
    // F-133：Worker 的 WebCodecs 是 Blink 原生全局，补建链路会整条跳过，
    // 静态 isConfigSupported 必须单独包成 WebKit 口径（异常文案 + 表）。
    + ' msVp9: self.MediaSource.isTypeSupported("video/webm; codecs=vp9")};'
    + ' } catch (e) { return "ERR:" + e.name; } })()'
    + ' , wcIcs: (function () { try {'
    + ' var C = self.VideoDecoder; if (typeof C !== "function") { return {absent: true}; }'
    + ' var d = Object.getOwnPropertyDescriptor(C, "isConfigSupported");'
    // 真机 WebKit 的参数校验在 Promise 内部（同步返回不抛，返回的 promise
    // 以 TypeError 拒绝，/tmp/f600 实测），所以三个取值必须 await 后回传。
    // 实参个数用 apply 透传：`isConfigSupported(undefined)` 报 codec 必填，
    // 只有零实参才报 `Not enough arguments`（/tmp/f601/probe2.py 实测）。
    + ' var msg = function () { return C.isConfigSupported.apply(C, arguments)'
    + ' .then(function () { return "no-throw"; },'
    + ' function (e) { return e.name + ":" + e.message; }); };'
    + ' var A = self.AudioEncoder;'
    // AudioEncoder 是 Safari 26 的面（BCD safari_ios 26），低版本 Worker 里
    // 根本没有，取属性即 TypeError——这里返回 "absent" 交给断言按版本推导。
    + ' var amsg = function (cfg) { if (typeof A !== "function"'
    + ' || typeof A.isConfigSupported !== "function") {'
    + ' return Promise.resolve("absent"); }'
    + ' return A.isConfigSupported(cfg)'
    + ' .then(function () { return "no-throw"; },'
    + ' function (e) { return e.name + ":" + e.message; }); };'
    + ' self.__wcIcsP = Promise.all([msg(), msg({}),'
    + ' amsg({codec: "opus", numberOfChannels: 2})]).then(function (v) {'
    + ' return {type: typeof C.isConfigSupported, own: !!d,'
    + ' desc: d ? [d.enumerable, d.configurable, d.writable] : null,'
    + ' length: C.isConfigSupported.length,'
    + ' noArg: v[0], emptyCfg: v[1], aeNoRate: v[2]}; });'
    + ' return {type: typeof C.isConfigSupported, own: !!d,'
    + ' desc: d ? [d.enumerable, d.configurable, d.writable] : null,'
    + ' length: C.isConfigSupported.length,'
    + ' wcP: ((self.__wcP = (function () {'
    + ' var E = self.VideoEncoder, A = self.AudioDecoder;'
    + ' var q = function (c) { return C.isConfigSupported({codec: c})'
    + ' .then(function (r) { return !!r.supported; }, function () { return "ERR"; }); };'
    + ' var qe = function (c) { return E.isConfigSupported('
    + ' {codec: c, width: 640, height: 480})'
    + ' .then(function (r) { return !!r.supported; }, function () { return "ERR"; }); };'
    + ' var qa = function (c) { if (!A || typeof A.isConfigSupported !== "function") {'
    + ' return Promise.resolve("absent"); } return A.isConfigSupported('
    + ' {codec: c, numberOfChannels: 2, sampleRate: 48000})'
    + ' .then(function (r) { return !!r.supported; }, function () { return "ERR"; }); };'
    // F-146 背离项固化：ad/ae 的 flac·vorbis·mp3·mp4a.67·mp4a.40.23 与
    // vp8.0 legacy / vp09 单位数字段，基线全 no（ae 需独立变量取 AudioEncoder）。
    + ' var AE = self.AudioEncoder;'
    + ' var qae = function (c) { if (!AE || typeof AE.isConfigSupported !== "function") {'
    + ' return Promise.resolve("absent"); } return AE.isConfigSupported('
    + ' {codec: c, numberOfChannels: 2, sampleRate: 48000})'
    + ' .then(function (r) { return !!r.supported; }, function () { return "ERR"; }); };'
    + ' return Promise.all([q("vp8"), q("avc1.42E01E"), q("hvc1.1.6.L93.B0"),'
    + ' q("hev1.1.6.L93.B0"), q("vp09.00.10.08"), q("vp09.02.10.10"),'
    + ' q("av01.0.05M.08"), q("h264"), q("vp9"),'
    + ' qe("avc1.42E01E"), qe("hvc1.1.6.L93.B0"), qe("av01.0.05M.08"),'
    + ' qa("opus"), qa("pcm-s16"), qa("pcm-s20"),'
    + ' q("vp8.0"), q("vp09.0.10.8"),'
    + ' qa("flac"), qa("vorbis"), qa("mp4a.67"), qa("mp4a.40.23"),'
    + ' qae("mp3"), qae("flac"), qae("vorbis")]).then(function (v) {'
    + ' return {vp8: v[0], avc1: v[1], hvc1: v[2], hev1: v[3], vp09: v[4],'
    + ' vp09p2: v[5], av01: v[6], h264: v[7], vp9: v[8],'
    + ' eAvc1: v[9], eHevc: v[10], eAv01: v[11],'
    + ' adOpus: v[12], adPcm: v[13], adPcmBad: v[14],'
    + ' vp8Legacy: v[15], vp09Single: v[16],'
    + ' adFlac: v[17], adVorbis: v[18], adMp4a67: v[19], adMp4a4023: v[20],'
    + ' aeMp3: v[21], aeFlac: v[22], aeVorbis: v[23]}; }); })()) && 0)};'
    + ' } catch (e) { return "ERR:" + e.name; } })()'
    // 构造文案（F-133 延伸）：WebCodecs 四个与 NavigationPreloadManager 是
    // 内核在 Worker 首脚本开始时才装到全局上的，只有插桩断点那一层（晚层）
    // 看得见原生；真机（WebKit 26.5）两个方向都是短文案，Blink 长句
    // `Failed to construct 'X': …` 即漏网。顺带验一次实例仍是真原生实例。
    + ' , wkCtor: (function () {'
    + ' var msgOf = function (f) { try { f(); return "ok"; }'
    + ' catch (e) { return "throw:" + e.name + ":"'
    + ' + String(e.message).slice(0, 24); } };'
    + ' var NS = ["AudioDecoder","AudioEncoder","VideoDecoder","VideoEncoder",'
    + ' "NavigationPreloadManager","FontFaceSet"];'
    + ' var o = {};'
    + ' for (var i = 0; i < NS.length; i++) {'
    + ' var n = NS[i], F = null;'
    + ' try { F = self[n]; } catch (e) { o[n] = "ERR"; continue; }'
    + ' if (typeof F !== "function") { o[n] = "absent"; continue; }'
    + ' o[n] = {len: F.length, ctor: msgOf(function () { new F(); }),'
    + ' noNew: msgOf(function () { F(); }),'
    + ' ctorSame: F.prototype.constructor === F};'
    + ' }'
    + ' try { var d = new self.AudioDecoder({output: function () {},'
    + ' error: function () {}});'
    + ' o.__ad = {state: d.state, dq: d.decodeQueueSize,'
    + ' realProto: Object.getPrototypeOf(d) === self.AudioDecoder.prototype};'
    + ' d.close(); } catch (e) { o.__ad = "ERR:" + e.name + ":"'
    + ' + String(e.message).slice(0, 24); }'
    + ' return o; })()'
    // 成员级文案（F-132/F-147 延伸，第六十一轮）：与 page 侧 wcMem 同一组
    // 用例，逐个对比 WebKit 的接收者/缺参/类型三类长句。flush 不包：两侧
    // `flush.call({})` 都同步返回 Promise，包了反而造新差异。
    + ' , wkMem: (function () {'
    + ' var msgOf = function (f) { try { f(); return "ok"; }'
    + ' catch (e) { return "T|" + e.name + "|" + e.message; } };'
    + ' var VALID = {VideoDecoder: {codec: "vp8"},'
    + ' AudioDecoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2},'
    + ' VideoEncoder: {codec: "vp8", width: 64, height: 64},'
    + ' AudioEncoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2}};'
    + ' var NS = ["VideoDecoder","AudioDecoder","VideoEncoder","AudioEncoder"];'
    + ' var o = {};'
    + ' for (var i = 0; i < NS.length; i++) { (function (n) {'
    + ' var C = self[n];'
    + ' if (typeof C !== "function") { o[n] = "absent"; return; }'
    + ' var P = C.prototype;'
    + ' var take = (n === "VideoEncoder" || n === "AudioEncoder")'
    + ' ? "encode" : "decode";'
    + ' var mk = function () { return new C({output: function () {},'
    + ' error: function () {}}); };'
    + ' var names = Object.getOwnPropertyNames(P), colon = false;'
    + ' for (var j = 0; j < names.length; j++) {'
    + ' if (names[j].indexOf(":") > 0) { colon = true; } }'
    + ' var sd = Object.getOwnPropertyDescriptor(P, "state");'
    + ' if (!sd || typeof sd.get !== "function") { o[n] = "nostate"; return; }'
    + ' o[n] = {colon: colon,'
    + ' stateRecv: msgOf(function () { sd.get.call({}); }),'
    + ' cfgRecv: msgOf(function () { P.configure.call({}, {codec: "vp8"}); }),'
    + ' cfgNoArgs: msgOf(function () { mk().configure(); }),'
    + ' cfgPrim: msgOf(function () { mk().configure(5); }),'
    + ' cfgEmpty: msgOf(function () { mk().configure({}); }),'
    + ' takeRecv: msgOf(function () { P[take].call({}, 5); }),'
    + ' takeNoArgs: msgOf(function () { mk()[take](); }),'
    + ' takePrim: msgOf(function () { mk()[take](5); }),'
    + ' closeRecv: msgOf(function () { P.close.call({}); }),'
    + ' flushRecv: msgOf(function () {'
    + ' P.flush.call({}).catch(function () {}); }),'
    + ' okCfg: msgOf(function () { var x = mk(); x.configure(VALID[n]);'
    + ' x.close(); })};'
    + ' })(NS[i]); }'
    + ' return o; })()'
    // 构造器 init 字典 + 闭合态（F-202/F-203）：与 page 侧 wcInit 同一组用例。
    // flush 那两句只在 promise 拒绝里（本采集器同步），由 page 侧断言。
    + ' , wkInit: (function () {'
    + ' var msgOf = function (f) { try { f(); return "ok"; }'
    + ' catch (e) { return "T|" + e.name + "|" + e.message; } };'
    + ' var VALID = {VideoDecoder: {codec: "vp8"},'
    + ' AudioDecoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2},'
    + ' VideoEncoder: {codec: "vp8", width: 64, height: 64},'
    + ' AudioEncoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2}};'
    + ' var NS = ["VideoDecoder","AudioDecoder","VideoEncoder","AudioEncoder"];'
    + ' var argOf = function (n) {'
    + ' if (n === "VideoDecoder") { return new self.EncodedVideoChunk('
    + ' {type: "key", timestamp: 0, duration: 1, data: new Uint8Array(64)}); }'
    + ' if (n === "AudioDecoder") { return new self.EncodedAudioChunk('
    + ' {type: "key", timestamp: 0, duration: 1, data: new Uint8Array(64)}); }'
    + ' if (n === "VideoEncoder") { return new self.VideoFrame('
    + ' new Uint8Array(128), {format: "I420", codedWidth: 8, codedHeight: 8,'
    + ' timestamp: 0, duration: 1000}); }'
    + ' return new self.AudioData({format: "s16", sampleRate: 48000,'
    + ' numberOfFrames: 4, numberOfChannels: 1, timestamp: 0,'
    + ' data: new Uint8Array(8)}); };'
    + ' var o = {};'
    + ' for (var i = 0; i < NS.length; i++) { (function (n) {'
    + ' var C = self[n];'
    + ' if (typeof C !== "function") { o[n] = "absent"; return; }'
    + ' var take = (n === "VideoEncoder" || n === "AudioEncoder")'
    + ' ? "encode" : "decode";'
    + ' var F = function () {}; var x;'
    + ' try { x = new C({output: F, error: F}); }'
    + ' catch (e) { o[n] = "noctor|" + e.name + "|" + e.message; return; }'
    + ' o[n] = {noArgs: msgOf(function () { new C(); }),'
    + ' prim: msgOf(function () { new C(5); }),'
    + ' nul: msgOf(function () { new C(null); }),'
    + ' empty: msgOf(function () { new C({}); }),'
    + ' outBad: msgOf(function () { new C({output: 1}); }),'
    + ' errBad: msgOf(function () { new C({error: 1}); }),'
    + ' outUndef: msgOf(function () { new C({output: undefined, error: F}); }),'
    + ' getter: msgOf(function () { var d = {output: F};'
    + ' Object.defineProperty(d, "error", {get: function () {'
    + ' throw new Error("boom"); }, enumerable: true, configurable: true});'
    + ' new C(d); }),'
    + ' freshTake: msgOf(function () { x[take](argOf(n)); }),'
    + ' okCfg: msgOf(function () { x.configure(VALID[n]); })};'
    + ' x = new C({output: F, error: F});'
    + ' try { x.configure(VALID[n]); } catch (e) {}'
    + ' try { x.close(); } catch (e) {}'
    + ' o[n].closedCfg = msgOf(function () { x.configure(VALID[n]); });'
    + ' o[n].closedTake = msgOf(function () { x[take](argOf(n)); });'
    + ' o[n].closedReset = msgOf(function () { x.reset(); });'
    + ' o[n].closedClose = msgOf(function () { x.close(); });'
    + ' })(NS[i]); }'
    + ' return o; })()'
    // 数据类构造器 init 字典（F-202b）：与 page 侧 wcData 同一组用例，全部
    // 同步，不需要 promise 通道。Worker 里 __wcPatchDataCtors 也挂过，这一条
    // 就是量它有没有生效（少一行就说明 Worker 作用域没接管）。
    + ' , wkData: (function () {'
    + ' var msgOf = function (f) { try { var r = f();'
    + ' return r === undefined ? "ok" : String(r); }'
    + ' catch (e) { return "T|" + e.name + "|" + e.message; } };'
    + ' var u8 = new Uint8Array(new ArrayBuffer(256));'
    + ' var cv = new OffscreenCanvas(8, 8);'
    + ' cv.getContext("2d").fillRect(0, 0, 8, 8);'
    + ' var okVb = {format: "I420", codedWidth: 8, codedHeight: 8, timestamp: 0};'
    + ' var okAd = {format: "s16", sampleRate: 48000, numberOfFrames: 4,'
    + ' numberOfChannels: 1, timestamp: 0, data: new Uint8Array(8)};'
    + ' var okCh = {type: "key", timestamp: 0, duration: 1, data: u8};'
    + ' var mix = function (base, k, v) { var d = {};'
    + ' for (var p in base) { d[p] = base[p]; } d[k] = v; return d; };'
    + ' var boom = function (base, key, label) { var d = {};'
    + ' for (var p in base) { if (p !== key) d[p] = base[p]; }'
    + ' Object.defineProperty(d, key, {get: function () {'
    + ' throw new Error(label); }, enumerable: true, configurable: true});'
    + ' return d; };'
    + ' var o = {};'
    + ' for (var i = 0; i < 2; i++) { (function (n) {'
    + ' var C = self[n];'
    + ' if (typeof C !== "function") { o[n] = "absent"; return; }'
    + ' o[n] = {noArgs: msgOf(function () { new C(); }),'
    + ' prim: msgOf(function () { new C(5); }),'
    + ' nul: msgOf(function () { new C(null); }),'
    + ' empty: msgOf(function () { new C({}); }),'
    + ' typeBad: msgOf(function () { new C(mix(okCh, "type", "x")); }),'
    + ' dataBad: msgOf(function () { new C(mix(okCh, "data", 5)); }),'
    + ' tsMissing: msgOf(function () {'
    + ' return new C({type: "key", data: u8}).timestamp; }),'
    + ' durNeg: msgOf(function () { new C(mix(okCh, "duration", -1)); }),'
    + ' durNaN: msgOf(function () { new C(mix(okCh, "duration", NaN)); }),'
    + ' tsInf: msgOf(function () { new C(mix(okCh, "timestamp", Infinity)); }),'
    + ' getter: msgOf(function () { new C(boom(okCh, "data", "boom")); }),'
    + ' noNew: msgOf(function () { C(okCh); }),'
    + ' valid: msgOf(function () { var x = new C(okCh);'
    + ' return [x.type, x.timestamp, x.duration, x.byteLength].join(); })};'
    + ' })(["EncodedVideoChunk","EncodedAudioChunk"][i]); }'
    + ' (function () {'
    + ' var C = self.AudioData;'
    + ' if (typeof C !== "function") { o.AudioData = "absent"; return; }'
    + ' o.AudioData = {noArgs: msgOf(function () { new C(); }),'
    + ' prim: msgOf(function () { new C(5); }),'
    + ' nul: msgOf(function () { new C(null); }),'
    + ' empty: msgOf(function () { new C({}); }),'
    + ' missFormat: msgOf(function () { new C({sampleRate: 48000,'
    + ' numberOfFrames: 4, numberOfChannels: 1, timestamp: 0, data: u8}); }),'
    + ' missSr: msgOf(function () { new C({format: "s16", numberOfFrames: 4,'
    + ' numberOfChannels: 1, timestamp: 0, data: u8}); }),'
    + ' missTs: msgOf(function () { new C({format: "s16", sampleRate: 48000,'
    + ' numberOfFrames: 4, numberOfChannels: 1, data: u8}); }),'
    + ' formatBad: msgOf(function () { new C(mix(okAd, "format", "x")); }),'
    + ' dataBad: msgOf(function () { new C(mix(okAd, "data", 5)); }),'
    + ' srNaN: msgOf(function () { new C(mix(okAd, "sampleRate", NaN)); }),'
    + ' tsInf: msgOf(function () { new C(mix(okAd, "timestamp", Infinity)); }),'
    + ' ncNeg: msgOf(function () { new C(mix(okAd, "numberOfChannels", -1)); }),'
    + ' nfBig: msgOf(function () {'
    + ' new C(mix(okAd, "numberOfFrames", 4294967296)); }),'
    + ' getter: msgOf(function () { new C(boom(okAd, "data", "boom")); }),'
    + ' noNew: msgOf(function () { C(okAd); }),'
    + ' valid: msgOf(function () { var x = new C(okAd);'
    + ' return [x.format, x.sampleRate, x.numberOfFrames, x.numberOfChannels,'
    + ' x.timestamp, x.duration].join(); })};'
    + ' })();'
    + ' o.VideoFrame = (function () {'
    + ' var V = self.VideoFrame;'
    + ' if (typeof V !== "function") { return "absent"; }'
    + ' return {noArgs: msgOf(function () { new V(); }),'
    + ' prim: msgOf(function () { new V(5); }),'
    + ' nul: msgOf(function () { new V(null); }),'
    + ' emptyObj: msgOf(function () { new V({}); }),'
    + ' bufNoInit: msgOf(function () { new V(new Uint8Array(128)); }),'
    + ' bufInitPrim: msgOf(function () { new V(new Uint8Array(128), 5); }),'
    + ' imgInitPrim: msgOf(function () { new V(cv, 5); }),'
    + ' bufEmpty: msgOf(function () { return new V(u8, okVb); }),'
    + ' missFormat: msgOf(function () { new V(u8, {codedWidth: 8,'
    + ' codedHeight: 8, timestamp: 0}); }),'
    + ' missCw: msgOf(function () { new V(u8, {format: "I420",'
    + ' codedHeight: 8, timestamp: 0}); }),'
    + ' missCh: msgOf(function () { new V(u8, {format: "I420",'
    + ' codedWidth: 8, timestamp: 0}); }),'
    + ' missTs: msgOf(function () { new V(u8, {format: "I420", codedWidth: 8,'
    + ' codedHeight: 8}); }),'
    + ' formatBad: msgOf(function () { new V(u8, mix(okVb, "format", "x")); }),'
    + ' cwNeg: msgOf(function () { new V(u8, mix(okVb, "codedWidth", -1)); }),'
    + ' durNeg: msgOf(function () { new V(u8, mix(okVb, "duration", -1)); }),'
    + ' tsStr: msgOf(function () { new V(u8, mix(okVb, "timestamp", "x")); }),'
    + ' imgNoTs: msgOf(function () { new V(cv, {duration: 1}); }),'
    + ' alphaBad: msgOf(function () { new V(cv, {alpha: "x"}); }),'
    + ' rectBad: msgOf(function () { new V(cv, {visibleRect: 5}); }),'
    + ' getter: msgOf(function () { new V(u8, boom(okVb, "timestamp", "boom2")); }),'
    + ' noNew: msgOf(function () { V(u8, okVb); }),'
    + ' validBuf: msgOf(function () { var f = new V(u8, mix(okVb, "duration", 1000));'
    + ' return [f.format, f.codedWidth, f.codedHeight, f.timestamp,'
    + ' f.duration].join(); }),'
    + ' validImg: msgOf(function () { var f = new V(cv, {timestamp: 5, duration: 10});'
    + ' return [f.timestamp, f.duration].join(); })};'
    + ' })();'
    + ' return o; })()'
    // 数据类构造器过了转换层之后的**有效性**文案（F-205）：与页面侧 wcVal 同一
    // 组用例、同一张期望表（74 行，逐行来自 WebKit 26.5 实测）。页面那行量的是
    // 页面作用域，这一行量 Worker 作用域里接管是否同样生效。
    + ' , wkVal: (function () {'
    + ' var out = {};'
    + ' var t = function (g, k, fn) { try { var r = fn();'
    + ' out[g][k] = (r === undefined || r === null) ? "ok"'
    + ' : (typeof r === "object" ? "ok:obj" : "ok:" + r); }'
    + ' catch (e) { out[g][k] = e.name + "|" + e.message; } };'
    + ' var u8n = function (n) { return new Uint8Array(new ArrayBuffer(n)); };'
    + ' var asg = function () { var d = {};'
    + ' for (var ai = 0; ai < arguments.length; ai++) { var s = arguments[ai];'
    + ' for (var p in s) { d[p] = s[p]; } } return d; };'
    + ' var okAd = {format: "s16", sampleRate: 48000, numberOfFrames: 4,'
    + ' numberOfChannels: 1, timestamp: 0, data: u8n(8)};'
    + ' out.Ad = {};'
    + ' if (typeof self.AudioData !== "function") { out.Ad = "absent"; }'
    + ' else {'
    + ' var ad = function (extra, n) {'
    + ' return new AudioData(asg(okAd, extra, {data: u8n(n)})); };'
    + ' t("Ad", "nc0", function () { ad({numberOfChannels: 0}, 4096); });'
    + ' t("Ad", "ncBig", function () { ad({numberOfChannels: 65536}, 4096); });'
    + ' t("Ad", "nf0", function () { ad({numberOfFrames: 0}, 4096); });'
    + ' t("Ad", "nfMax", function () {'
    + ' ad({numberOfFrames: 4294967295}, 4096); });'
    + ' t("Ad", "nf1e9", function () { ad({numberOfFrames: 1e9}, 4096); });'
    + ' t("Ad", "durOvf", function () {'
    + ' return ad({numberOfFrames: 4294967295}, 65536).duration; });'
    + ' t("Ad", "dataS16_1", function () { ad({}, 1); });'
    + ' t("Ad", "dataS16_7", function () { ad({}, 7); });'
    + ' t("Ad", "dataF32_8", function () { ad({format: "f32"}, 8); });'
    + ' t("Ad", "dataU8_0", function () { ad({format: "u8"}, 0); });'
    + ' t("Ad", "srZero", function () { ad({sampleRate: 0}, 8); });'
    + ' t("Ad", "srNegZero", function () { ad({sampleRate: -0}, 8); });'
    + ' t("Ad", "srNeg1", function () { ad({sampleRate: -1}, 8); });'
    + ' t("Ad", "srNegHalf", function () { ad({sampleRate: -0.5}, 8); });'
    + ' t("Ad", "srNegTiny", function () { ad({sampleRate: -1e-9}, 8); });'
    + ' t("Ad", "srNegBig", function () { ad({sampleRate: -4294967296}, 8); });'
    + ' t("Ad", "srFalse", function () { ad({sampleRate: false}, 8); });'
    + ' t("Ad", "srEmpty", function () { ad({sampleRate: ""}, 8); });'
    + ' var rd = function (sr, nf) { var a = ad({sampleRate: sr,'
    + ' numberOfFrames: nf === undefined ? 8 : nf}, 4096);'
    + ' var r = "sr=" + a.sampleRate + " du=" + a.duration;'
    + ' a.close(); return r; };'
    + ' t("Ad", "srTiny", function () { return rd(1e-6); });'
    + ' t("Ad", "srHalf", function () { return rd(0.5); });'
    + ' t("Ad", "srOne", function () { return rd(1); });'
    + ' t("Ad", "srFrac2999", function () { return rd(2999.9, 7); });'
    + ' t("Ad", "srFrac1_5", function () { return rd(1.5, 7); });'
    + ' t("Ad", "sr1e10", function () { return rd(1e10); });'
    + ' t("Ad", "sr1e12", function () { return rd(1e12); });'
    + ' t("Ad", "srHuge", function () { return rd(1e20); });'
    + ' t("Ad", "sr33e38", function () { return rd(3.4e38); });'
    + ' t("Ad", "srUnder", function () { return rd(1e-46); });'
    + ' t("Ad", "closeRd", function () {'
    + ' var a = ad({sampleRate: 44100.5, numberOfFrames: 7}, 4096);'
    + ' var b = "sr=" + a.sampleRate + " du=" + a.duration;'
    + ' a.close();'
    + ' return b + " | " + a.sampleRate + " " + a.duration'
    + ' + " " + a.numberOfFrames; });'
    + ' t("Ad", "closeClone", function () {'
    + ' var a = ad({}, 4096); a.close(); a.clone(); });'
    + ' }'
    + ' var V = self.VideoFrame;'
    + ' out.Vb = {};'
    + ' if (typeof V !== "function") { out.Vb = "absent"; }'
    + ' else {'
    + ' var iv = function (extra, bytes) { return new V('
    + ' u8n(bytes === undefined ? 96 : bytes),'
    + ' asg({format: "I420", codedWidth: 8, codedHeight: 8, timestamp: 0},'
    + ' extra)); };'
    + ' var R = function (x, y, w, h) {'
    + ' var o = {x: x, y: y};'
    + ' if (w !== "skip") { o.width = w; }'
    + ' if (h !== "skip") { o.height = h; } return o; };'
    + ' t("Vb", "cw0", function () { iv({codedWidth: 0}, 4096); });'
    + ' t("Vb", "ch0", function () { iv({codedHeight: 0}, 4096); });'
    + ' t("Vb", "dispZero", function () {'
    + ' iv({displayWidth: 0, displayHeight: 0}); });'
    + ' t("Vb", "rectNegX", function () { iv({visibleRect: R(-1, 0, 4, 4)}); });'
    + ' t("Vb", "rectNegY", function () { iv({visibleRect: R(0, -1, 4, 4)}); });'
    + ' t("Vb", "rectNegW", function () { iv({visibleRect: R(0, 0, -1, 4)}); });'
    + ' t("Vb", "rectNaN", function () { iv({visibleRect: R(NaN, 0, 4, 4)}); });'
    + ' t("Vb", "rectOut", function () { iv({visibleRect: R(4, 4, 8, 8)}); });'
    + ' t("Vb", "rectOutR", function () { iv({visibleRect: R(0, 0, 9, 4)}); });'
    + ' t("Vb", "rectOutB", function () { iv({visibleRect: R(0, 0, 4, 9)}); });'
    + ' t("Vb", "rectZero", function () { iv({visibleRect: R(0, 0, 0, 0)}); });'
    + ' t("Vb", "rectZeroH", function () { iv({visibleRect: R(0, 0, 4, 0)}); });'
    + ' t("Vb", "rectPartial", function () {'
    + ' iv({visibleRect: R(0, 0, 4, "skip")}); });'
    + ' t("Vb", "rectPrim", function () { iv({visibleRect: 5}); });'
    + ' var CS = function (c) { return {primaries: c, transfer: c, matrix: c}; };'
    + ' t("Vb", "csBt709", function () {'
    + ' return iv({colorSpace: CS("bt709")}).colorSpace.primaries; });'
    + ' t("Vb", "csBogus", function () { iv({colorSpace: CS("bogus")}); });'
    + ' t("Vb", "csNum", function () { iv({colorSpace: CS("2")}); });'
    + ' t("Vb", "csNested", function () {'
    + ' iv({colorSpace: {primaries: "bt709", transfer: "zzz"}}); });'
    + ' var half = function (w, h) {'
    + ' return 2 * Math.ceil(w / 2) * Math.ceil(h / 2); };'
    + ' var needOf = {'
    + ' I420: function (w, h) { return w * h + half(w, h); },'
    + ' NV12: function (w, h) { return w * h + half(w, h); },'
    + ' I420A: function (w, h) { return w * h * 2 + half(w, h); },'
    + ' RGBA: function (w, h) { return w * h * 4; },'
    + ' BGRA: function (w, h) { return w * h * 4; },'
    + ' RGBX: function (w, h) { return w * h * 4; } };'
    + ' var FMTS = ["I420", "NV12", "I420A", "RGBA", "BGRA", "RGBX"];'
    + ' var DIMS = [[8, 8], [16, 9]];'
    + ' for (var fi = 0; fi < FMTS.length; fi++) {'
    + ' for (var di = 0; di < DIMS.length; di++) { (function (fmt, wh) {'
    + ' var init = {format: fmt, codedWidth: wh[0], codedHeight: wh[1],'
    + ' timestamp: 0};'
    + ' var k = fmt + "_" + wh[0] + "x" + wh[1];'
    + ' var need = needOf[fmt](wh[0], wh[1]);'
    + ' t("Vb", k + "_one", function () { new V(u8n(1), init); });'
    + ' t("Vb", k + "_short", function () { new V(u8n(need - 1), init); });'
    + ' })(FMTS[fi], DIMS[di]); } }'
    + ' var WF = [["I422", 8, 8], ["I422", 16, 9],'
    + ' ["I444", 8, 8], ["I444", 16, 9]];'
    + ' for (var wi = 0; wi < WF.length; wi++) { (function (fmt, w, h) {'
    + ' var wk = needOf.I420(w, h);'
    + ' var bl = fmt === "I422"'
    + ' ? w * h + 2 * Math.ceil(w / 2) * h : w * h * 3;'
    + ' var init = {format: fmt, codedWidth: w, codedHeight: h,'
    + ' timestamp: 0};'
    + ' var k = fmt + "_" + w + "x" + h;'
    + ' t("Vb", k + "_wkneed_1", function () { new V(u8n(wk - 1), init); });'
    + ' t("Vb", k + "_at_wkneed", function () { new V(u8n(wk), init); });'
    + ' t("Vb", k + "_at_blneed", function () { new V(u8n(bl), init); });'
    + ' })(WF[wi][0], WF[wi][1], WF[wi][2]); }'
    + ' }'
    + ' out.Vi = {};'
    + ' if (typeof V !== "function") { out.Vi = "absent"; }'
    + ' else {'
    + ' var cv = new OffscreenCanvas(8, 8);'
    + ' cv.getContext("2d").fillRect(0, 0, 8, 8);'
    + ' var vi = function (o) { return new V(cv, asg({timestamp: 0}, o)); };'
    + ' t("Vi", "dispZero", function () {'
    + ' vi({displayWidth: 0, displayHeight: 0}); });'
    + ' t("Vi", "dwOnly", function () { vi({displayWidth: 4}); });'
    + ' t("Vi", "dhOnly", function () { vi({displayHeight: 4}); });'
    + ' t("Vi", "rectNeg", function () { vi({visibleRect: R(-1, 0, 4, 4)}); });'
    + ' t("Vi", "rectNegW", function () { vi({visibleRect: R(0, 0, -1, 4)}); });'
    + ' t("Vi", "rectNaN", function () { vi({visibleRect: R(NaN, 0, 4, 4)}); });'
    + ' t("Vi", "rectOut", function () { vi({visibleRect: R(4, 4, 8, 8)}); });'
    + ' t("Vi", "rectOutR", function () { vi({visibleRect: R(0, 0, 9, 4)}); });'
    + ' t("Vi", "rectOutB", function () { vi({visibleRect: R(0, 0, 4, 9)}); });'
    + ' t("Vi", "rectZeroH", function () { vi({visibleRect: R(0, 0, 4, 0)}); });'
    + ' t("Vi", "rectPartial", function () {'
    + ' vi({visibleRect: R(0, 0, 4, "skip")}); });'
    + ' t("Vi", "rectMissingW", function () {'
    + ' vi({visibleRect: R(0, 0, "skip", 4)}); });'
    + ' t("Vi", "rectPrim", function () { vi({visibleRect: 5}); });'
    + ' t("Vi", "alphaBad", function () { vi({alpha: "x"}); });'
    + ' }'
    + ' out.Vc = {};'
    + ' if (typeof V !== "function") { out.Vc = "absent"; }'
    + ' else {'
    + ' var cmk = function (o) { return new V(u8n(1 << 20),'
    + ' asg({format: "I420", codedWidth: 8, codedHeight: 8, timestamp: 0},'
    + ' o)); };'
    + ' var D = function (v) { return v.codedWidth + "x" + v.codedHeight'
    + ' + " cr=" + v.codedRect.width + "x" + v.codedRect.height'
    + ' + " vr=" + v.visibleRect.width + "x" + v.visibleRect.height; };'
    + ' t("Vc", "cd_c9x7", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7});'
    + ' var r = D(v); v.close(); return r; });'
    + ' t("Vc", "cd_vr53", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7,'
    + ' visibleRect: R(0, 0, 5, 3)}); var r = D(v); v.close(); return r; });'
    + ' t("Vc", "cd_vr_frac", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7,'
    + ' visibleRect: R(0, 0, 5.9, 3.9)}); var r = D(v); v.close(); return r; });'
    + ' t("Vc", "cd_rgba9x7", function () {'
    + ' var v = cmk({format: "RGBA", codedWidth: 9, codedHeight: 7});'
    + ' var r = D(v); v.close(); return r; });'
    + ' t("Vc", "cd_deriv", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7}); var v = new V(s, {});'
    + ' var r = D(v); v.close(); s.close(); return r; });'
    + ' t("Vc", "cd_clone", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7}); var v = s.clone();'
    + ' var r = D(v); v.close(); s.close(); return r; });'
    + ' t("Vc", "id_clone_cr", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7}); var c = s.clone();'
    + ' var r = (c.codedRect === s.codedRect) ? "same" : "diff";'
    + ' c.close(); s.close(); return r; });'
    + ' t("Vc", "id_clone_vr", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7}); var c = s.clone();'
    + ' var r = (c.visibleRect === s.visibleRect) ? "same" : "diff";'
    + ' c.close(); s.close(); return r; });'
    + ' t("Vc", "id_deriv_cr", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7}); var v = new V(s, {});'
    + ' var r = (v.codedRect === s.codedRect) ? "same" : "diff";'
    + ' v.close(); s.close(); return r; });'
    + ' t("Vc", "db_w95", function () {'
    + ' var s = cmk({codedWidth: 9, codedHeight: 7});'
    + ' var v = new V(s, {visibleRect: R(0, 0, 9.5, 7)});'
    + ' var r = D(v); v.close(); s.close(); return r; });'
    + ' t("Vc", "db_cv_w95", function () {'
    + ' var c = new OffscreenCanvas(9, 7);'
    + ' c.getContext("2d").fillRect(0, 0, 9, 7);'
    + ' var v = new V(c, {timestamp: 0, visibleRect: R(0, 0, 9.5, 7)});'
    + ' var r = D(v); v.close(); return r; });'
    + ' var A = function (rect) {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7});'
    + ' var r = v.allocationSize({planeIndex: 0, rect: rect});'
    + ' v.close(); return r; };'
    + ' t("Vc", "as_w10", function () { return A(R(0, 0, 10, 7)); });'
    + ' t("Vc", "as_x1w8", function () { return A(R(1, 0, 8, 7)); });'
    + ' t("Vc", "as_w0", function () { return A(R(0, 0, 0, 7)); });'
    + ' t("Vc", "as_xneg", function () { return A(R(-1, 0, 9, 7)); });'
    + ' t("Vc", "as_wnan", function () { return A(R(0, 0, NaN, 7)); });'
    + ' t("Vc", "as_null", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7});'
    + ' var r = v.allocationSize({planeIndex: 0, rect: null});'
    + ' v.close(); return r; });'
    + ' t("Vc", "as_def", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7});'
    + ' var r = v.allocationSize({planeIndex: 0}); v.close(); return r; });'
    + ' t("Vc", "as_closed", function () {'
    + ' var v = cmk({codedWidth: 9, codedHeight: 7}); v.close();'
    + ' return v.allocationSize({planeIndex: 0}); });'
    + ' }'
    // Worker 作用域没有 `document`，HTML `<canvas>` 源造不出来——Vd 组在这里
    // 只量 OffscreenCanvas 与 buffer 两种源，页面侧的 html_* 行由页面断言管。
    + ' out.Vd = {};'
    + ' if (typeof V !== "function") { out.Vd = "absent"; }'
    + ' else {'
    + ' var ocs = function (w, h) { var c = new OffscreenCanvas(w, h);'
    + ' c.getContext("2d").fillRect(0, 0, w, h); return c; };'
    + ' var CSS = function (c) { return "[" + c.primaries + "|" + c.transfer'
    + ' + "|" + c.matrix + "|" + c.fullRange + "]"; };'
    + ' t("Vd", "oc_cs", function () {'
    + ' var v = new V(ocs(8, 8), {timestamp: 0});'
    + ' var r = CSS(v.colorSpace) + " " + v.format; v.close(); return r; });'
    + ' t("Vd", "buf_cs", function () {'
    + ' var v = new V(u8n(1 << 20), {format: "I420", codedWidth: 8,'
    + ' codedHeight: 8, timestamp: 0});'
    + ' var r = CSS(v.colorSpace); v.close(); return r; });'
    + ' t("Vd", "buf_cs_exp", function () {'
    + ' var v = new V(u8n(1 << 20), {format: "I420", codedWidth: 8,'
    + ' codedHeight: 8, timestamp: 0,'
    + ' colorSpace: {primaries: "bt470bg", transfer: "smpte170m",'
    + ' matrix: "bt470bg", fullRange: true}});'
    + ' var r = CSS(v.colorSpace); v.close(); return r; });'
    + ' t("Vd", "oc_chain", function () {'
    + ' var v0 = new V(ocs(8, 8), {timestamp: 0});'
    + ' var v1 = new V(v0, {});'
    + ' var r = CSS(v1.colorSpace) + " " + v1.format;'
    + ' v1.close(); v0.close(); return r; });'
    + ' t("Vd", "oc_clone", function () {'
    + ' var v0 = new V(ocs(8, 8), {timestamp: 0});'
    + ' var c = v0.clone();'
    + ' var r = CSS(c.colorSpace) + " " + c.format;'
    + ' c.close(); v0.close(); return r; });'
    + ' }'
    + ' out.Ve = {};'
    + ' var CS = self.VideoColorSpace;'
    + ' if (typeof CS !== "function") { out.Ve = "absent"; }'
    + ' else {'
    + ' t("Ve", "arity", function () { return CS.length + "|" + CS.name; });'
    + ' t("Ve", "noNew", function () { return CS(); });'
    + ' t("Ve", "new0", function () { var c = new CS();'
    + ' return [c.primaries, c.transfer, c.matrix, c.fullRange].join("/"); });'
    + ' t("Ve", "newNum", function () { new CS(1); });'
    + ' t("Ve", "newSym", function () { new CS(Symbol("x")); });'
    + ' t("Ve", "badPrim", function () { new CS({primaries: "zzz"}); });'
    + ' t("Ve", "badMat", function () { new CS({matrix: "www"}); });'
    + ' t("Ve", "badCase", function () { new CS({primaries: "BT709"}); });'
    + ' t("Ve", "symVal", function () { new CS({primaries: Symbol("x")}); });'
    + ' t("Ve", "bigVal", function () { new CS({transfer: 10n}); });'
    + ' t("Ve", "ok240", function () { return String('
    + ' new CS({primaries: "smpte240m"}).primaries); });'
    + ' t("Ve", "okFilm", function () { return String('
    + ' new CS({primaries: "film"}).primaries); });'
    + ' t("Ve", "ok470m", function () { return String('
    + ' new CS({transfer: "bt470m"}).transfer); });'
    + ' t("Ve", "okLog", function () { return String('
    + ' new CS({transfer: "logSqrt"}).transfer); });'
    + ' t("Ve", "ok4281", function () { return String('
    + ' new CS({transfer: "smpteSt4281"}).transfer); });'
    + ' t("Ve", "okYcc", function () { return String('
    + ' new CS({matrix: "yCgCo"}).matrix); });'
    + ' t("Ve", "okFcc", function () { return String('
    + ' new CS({matrix: "fcc"}).matrix); });'
    + ' t("Ve", "okCl", function () { return String('
    + ' new CS({matrix: "bt2020-cl"}).matrix); });'
    + ' t("Ve", "okUnspec", function () { return String('
    + ' new CS({primaries: "unspecified"}).primaries); });'
    + ' t("Ve", "frSym", function () { return String('
    + ' new CS({fullRange: Symbol("x")}).fullRange); });'
    + ' t("Ve", "readOrder", function () { var log = []; var d = {};'
    + ' ["primaries", "transfer", "matrix", "fullRange"].forEach(function (k) {'
    + ' Object.defineProperty(d, k, {get: function () {'
    + ' log.push(k); return undefined; }, enumerable: true}); });'
    + ' new CS(d); return log.join(","); });'
    + ' t("Ve", "getterBrand", function () { return Object'
    + ' .getOwnPropertyDescriptor(CS.prototype, "primaries")'
    + ' .get.call({}); });'
    + ' t("Ve", "jsonOrder", function () { return JSON.stringify(new CS('
    + ' {primaries: "bt709", fullRange: false})); });'
    + ' t("Ve", "jsonKeys", function () { return Object.keys('
    + ' new CS().toJSON()).join(","); });'
    + ' t("Ve", "jsonBrand", function () { return CS.prototype.toJSON'
    + ' .call({}); });'
    + ' t("Ve", "jsonShadow", function () {'
    + ' var c = new CS({primaries: "bt709"});'
    + ' Object.defineProperty(c, "primaries",'
    + ' {value: "zzz", enumerable: true});'
    + ' return JSON.stringify(c.toJSON()); });'
    + ' t("Ve", "protoOwn", function () { return Object.getOwnPropertyNames('
    + ' CS.prototype).join(","); });'
    + ' t("Ve", "tag", function () { return Object.prototype'
    + ' .toString.call(new CS()); });'
    + ' }'
    + ' out.Vf = {};'
    + ' if (typeof V !== "function") { out.Vf = "absent"; }'
    + ' else {'
    + ' var mkv = function (o) { var d = {format: "I420", codedWidth: 8,'
    + ' codedHeight: 8, timestamp: 0};'
    + ' for (var k in o) { d[k] = o[k]; }'
    + ' return new V(new Uint8Array(1 << 20), d); };'
    + ' t("Vf", "i422a", function () { var v = mkv({format: "I422A"});'
    + ' v.close(); return "ok"; });'
    + ' t("Vf", "i422a_8B", function () {'
    + ' var v = new V(new Uint8Array(8), {format: "I422A", codedWidth: 8,'
    + ' codedHeight: 8, timestamp: 0}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_8x8", function () { var v = mkv({format: "NV12"});'
    + ' var r = v.codedWidth + "x" + v.codedHeight; v.close(); return r; });'
    + ' t("Vf", "nv12_9x7", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 9, codedHeight: 7}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_8x9", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 8, codedHeight: 9}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_9x8", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 9, codedHeight: 8}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_2x3", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 2, codedHeight: 3}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_3x5_novr", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 3, codedHeight: 5}); v.close(); return "ok"; });'
    + ' t("Vf", "nv12_vr_3x5", function () { var v = mkv({format: "NV12",'
    + ' visibleRect: {x: 0, y: 0, width: 3, height: 5}});'
    + ' v.close(); return "ok"; });'
    + ' t("Vf", "nv12_vr_4x4", function () { var v = mkv({format: "NV12",'
    + ' visibleRect: {x: 0, y: 0, width: 4, height: 4}});'
    + ' var r = v.codedWidth + "x" + v.codedHeight + " vis="'
    + ' + v.visibleRect.width + "x" + v.visibleRect.height;'
    + ' v.close(); return r; });'
    + ' t("Vf", "nv12_vr_frac", function () { var v = mkv({format: "NV12",'
    + ' visibleRect: {x: 0, y: 0, width: 3.9, height: 5.9}});'
    + ' v.close(); return "ok"; });'
    + ' t("Vf", "nv12_disp_3x5", function () { var v = mkv({format: "NV12",'
    + ' displayWidth: 3, displayHeight: 5});'
    + ' var r = v.codedWidth + "x" + v.codedHeight + " vis="'
    + ' + v.visibleRect.width + "x" + v.visibleRect.height;'
    + ' v.close(); return r; });'
    + ' t("Vf", "nv12_c0", function () { var v = mkv({format: "NV12",'
    + ' codedWidth: 0, codedHeight: 8}); v.close(); return "ok"; });'
    + ' }'
    + ' out.Vg = {};'
    + ' if (typeof V !== "function") { out.Vg = "absent"; }'
    + ' else {'
    + ' var gs = function (src, d) {'
    + ' var v = new V(src, d === undefined ? {timestamp: 0} : d);'
    + ' var r = v.format + " " + v.codedWidth + "x" + v.codedHeight;'
    + ' v.close(); return r; };'
    + ' t("Vg", "oc_zero", function () { return gs(new OffscreenCanvas(0, 0)); });'
    + ' t("Vg", "oc_0x8", function () { return gs(new OffscreenCanvas(0, 8)); });'
    + ' t("Vg", "oc_8x8", function () { return gs(new OffscreenCanvas(8, 8)); });'
    + ' t("Vg", "oc_1x1", function () { return gs(new OffscreenCanvas(1, 1)); });'
    + ' t("Vg", "oc_nots", function () {'
    + ' return gs(new OffscreenCanvas(0, 0), {}); });'
    + ' }'
    + ' out.Vh = {};'
    + ' if (typeof self.VideoDecoder !== "function") { out.Vh = "absent"; }'
    + ' else {'
    + ' var VD = self.VideoDecoder;'
    + ' var vdesc = new Uint8Array([1, 0x42, 0xE0, 0x1E, 0xFF, 0xE1,'
    + ' 0x00, 0x04, 0x67, 0x42, 0xE0, 0x1E, 0x01, 0x00, 0x04, 0x68, 0xCE,'
    + ' 0x3C, 0x80]);'
    + ' var vpay = new Uint8Array([0x10, 0x00, 0x00, 0x9d, 0x01, 0x2a]);'
    + ' var vcfg = function (o) {'
    + ' return asg({codec: "avc1.42E01E", codedWidth: 16, codedHeight: 16,'
    + ' description: vdesc}, o || {}); };'
    + ' var vc = function (o) { return new EncodedVideoChunk('
    + ' asg({type: "key", timestamp: 0, data: vpay}, o || {})); };'
    + ' var vmk = function (cfg) { var d = new VD({output: function () {},'
    + ' error: function () {}}); if (cfg) { d.configure(cfg); } return d; };'
    + ' t("Vh", "k_desc", function () { return vmk(vcfg()).decode(vc()); });'
    + ' t("Vh", "d_desc", function () {'
    + ' return vmk(vcfg()).decode(vc({type: "delta"})); });'
    + ' t("Vh", "d_nodesc", function () {'
    + ' return vmk(vcfg({description: undefined}))'
    + '.decode(vc({type: "delta"})); });'
    + ' t("Vh", "k_nodesc", function () {'
    + ' return vmk(vcfg({description: undefined})).decode(vc()); });'
    + ' t("Vh", "k_then_badkey", function () { var d = vmk(vcfg());'
    + ' d.decode(vc()); return d.decode(vc({timestamp: 1})); });'
    + ' t("Vh", "k_then_delta", function () { var d = vmk(vcfg());'
    + ' d.decode(vc()); return d.decode(vc({type: "delta", timestamp: 1})); });'
    + ' t("Vh", "vp8_k", function () {'
    + ' return vmk({codec: "vp8", codedWidth: 16, codedHeight: 16})'
    + '.decode(vc()); });'
    + ' t("Vh", "vp8_d", function () {'
    + ' return vmk({codec: "vp8", codedWidth: 16, codedHeight: 16})'
    + '.decode(vc({type: "delta"})); });'
    + ' t("Vh", "vp8_k_badk", function () { var d = vmk({codec: "vp8",'
    + ' codedWidth: 16, codedHeight: 16}); d.decode(vc());'
    + ' return d.decode(vc({timestamp: 1})); });'
    + ' t("Vh", "flush_d", function () { var d = vmk(vcfg()); d.decode(vc());'
    + ' d.flush(); return d.decode(vc({type: "delta", timestamp: 1})); });'
    + ' t("Vh", "reset_d", function () { var d = vmk(vcfg()); d.decode(vc());'
    + ' d.reset(); return d.decode(vc({type: "delta", timestamp: 1})); });'
    + ' t("Vh", "recfg_d", function () { var d = vmk(vcfg()); d.decode(vc());'
    + ' d.configure(vcfg());'
    + ' return d.decode(vc({type: "delta", timestamp: 1})); });'
    + ' t("Vh", "gate_vs_type", function () { return vmk(vcfg()).decode({}); });'
    + ' t("Vh", "gate_vs_noarg", function () { return vmk(vcfg()).decode(); });'
    + ' t("Vh", "uncfg_vs_type", function () {'
    + ' return vmk(null).decode({}); });'
    + ' t("Vh", "closed_delta", function () { var d = vmk(vcfg()); d.close();'
    + ' return d.decode(vc({type: "delta"})); });'
    + ' t("Vh", "closed_vs_type", function () { var d = vmk(vcfg());'
    + ' d.close(); return d.decode({}); });'
    + ' t("Vh", "flush_gate_sync", function () { var d = vmk(vcfg());'
    + ' d.decode(vc()); d.flush();'
    + ' return d.decode(vc({type: "delta", timestamp: 1})); });'
    + ' t("Vh", "k_close_d", function () { var d = vmk(vcfg());'
    + ' d.decode(vc()); d.close();'
    + ' return d.decode(vc({type: "delta"})); });'
    + ' if (typeof self.AudioDecoder !== "function") {'
    + ' out.Vh.ad_delta = "absent"; out.Vh.ad_key = "absent";'
    + ' out.Vh.ad_flush_d = "absent";'
    + ' } else {'
    + ' var AD = self.AudioDecoder;'
    + ' var amk = function () { var d = new AD({output: function () {},'
    + ' error: function () {}}); d.configure({codec: "opus",'
    + ' sampleRate: 48000, numberOfChannels: 2}); return d; };'
    + ' var ac = function (ty) { return new EncodedAudioChunk({type: ty,'
    + ' timestamp: 0, data: new Uint8Array([0xf8, 0xff, 0xfe])}); };'
    + ' t("Vh", "ad_delta", function () {'
    + ' return amk().decode(ac("delta")); });'
    + ' t("Vh", "ad_key", function () { return amk().decode(ac("key")); });'
    + ' t("Vh", "ad_flush_d", function () { var d = amk();'
    + ' d.decode(ac("key")); d.flush();'
    + ' return d.decode(new EncodedAudioChunk({type: "delta", timestamp: 1,'
    + ' data: new Uint8Array([0xf8, 0xff, 0xfe])})); });'
    + ' }'
    + ' }'
    + ' out.Vn = {};'
    + ' if (typeof V !== "function") { out.Vn = "absent"; }'
    + ' else {'
    + ' var vrd = function (f) {'
    + ' var r = "ts=" + f.timestamp + " dur=" + f.duration; f.close();'
    + ' return r; };'
    + ' var vb = function (o) { return new V(u8n(96),'
    + ' asg({format: "I420", codedWidth: 8, codedHeight: 8, timestamp: 0},'
    + ' o)); };'
    + ' t("Vn", "tsStr", function () { return vrd(vi({timestamp: "x"})); });'
    + ' t("Vn", "tsNeg1", function () { return vrd(vi({timestamp: -1})); });'
    + ' t("Vn", "tsInf", function () {'
    + ' return vrd(vi({timestamp: Infinity})); });'
    + ' t("Vn", "ts1e20", function () { return vrd(vi({timestamp: 1e20})); });'
    + ' t("Vn", "ts2p53", function () {'
    + ' return vrd(vi({timestamp: 9007199254740992})); });'
    + ' t("Vn", "duNeg1", function () { return vrd(vi({duration: -1})); });'
    + ' t("Vn", "duInf", function () {'
    + ' return vrd(vi({duration: Infinity})); });'
    + ' t("Vn", "du1e20", function () { return vrd(vi({duration: 1e20})); });'
    + ' t("Vn", "du0", function () { return vrd(vi({duration: 0})); });'
    + ' t("Vn", "duMiss", function () { return vrd(vi({})); });'
    + ' t("Vn", "duSrc0", function () {'
    + ' var f = vi({timestamp: -1, duration: 5});'
    + ' var c = new V(f, {duration: 0});'
    + ' var r = vrd(c); f.close(); return r; });'
    + ' t("Vn", "derRT", function () {'
    + ' var f = vb({timestamp: 33231590});'
    + ' var c = new V(f); var r = vrd(c);'
    + ' c.close(); f.close(); return r; });'
    + ' t("Vn", "derInh", function () {'
    + ' var f = vb({timestamp: -2990270, duration: 7});'
    + ' var c = new V(f); var r = vrd(c);'
    + ' c.close(); f.close(); return r; });'
    + ' t("Vn", "derTs0", function () {'
    + ' var f = vb({timestamp: -2990270, duration: 7});'
    + ' var c = new V(f, {timestamp: 0}); var r = vrd(c);'
    + ' c.close(); f.close(); return r; });'
    + ' t("Vn", "cloneB", function () {'
    + ' var f = vb({timestamp: -2990270, duration: 7});'
    + ' var c = f.clone(); var r = vrd(c);'
    + ' c.close(); f.close(); return r; });'
    + ' t("Vn", "bufNeg", function () {'
    + ' return vrd(vb({timestamp: -1, duration: -1})); });'
    + ' t("Vn", "bigInt", function () { return vrd(vi({timestamp: 0n})); });'
    + ' t("Vn", "bigObj", function () {'
    + ' return vrd(vi({timestamp: {valueOf: function () { return 1n; }}})); });'
    + ' t("Vn", "closeRd", function () {'
    + ' var f = vi({timestamp: 3, duration: -1}); f.close();'
    + ' return "ts=" + f.timestamp + " dur=" + f.duration; });'
    + ' }'
    + ' out.At = {};'
    + ' if (typeof self.AudioData !== "function") { out.At = "absent"; }'
    + ' else {'
    + ' var amk = function (fmt, nc, nf) { return new AudioData({'
    + ' data: u8n(65536), format: fmt,'
    + ' numberOfChannels: nc === undefined ? 2 : nc,'
    + ' numberOfFrames: nf === undefined ? 8 : nf,'
    + ' sampleRate: 48000, timestamp: 0}); };'
    + ' var as16 = amk("s16"), afpl = amk("f32-planar");'
    + ' t("At", "asNone", function () { return as16.allocationSize(); });'
    + ' t("At", "asEmpty", function () { return as16.allocationSize({}); });'
    + ' t("At", "asNull", function () { return as16.allocationSize(null); });'
    + ' t("At", "asUndef", function () {'
    + ' return as16.allocationSize(undefined); });'
    + ' t("At", "asArr", function () { return as16.allocationSize([]); });'
    + ' t("At", "asFn", function () {'
    + ' return as16.allocationSize(function () {}); });'
    + ' t("At", "asSym", function () {'
    + ' return as16.allocationSize(Symbol("q")); });'
    + ' t("At", "asPrim", function () { return as16.allocationSize(5); });'
    + ' t("At", "asPi1Inter", function () {'
    + ' return as16.allocationSize({planeIndex: 1}); });'
    + ' t("At", "asPi2Planar", function () {'
    + ' return afpl.allocationSize({planeIndex: 2}); });'
    + ' t("At", "asFo8", function () {'
    + ' return as16.allocationSize({planeIndex: 0, frameOffset: 8}); });'
    + ' t("At", "asFc9", function () {'
    + ' return as16.allocationSize({planeIndex: 0, frameCount: 9}); });'
    + ' t("At", "asFmtBogus", function () {'
    + ' return as16.allocationSize({format: "bogus"}); });'
    + ' t("At", "asClosed", function () {'
    + ' var x = amk("s16"); x.close();'
    + ' return x.allocationSize({planeIndex: 0}); });'
    + ' t("At", "asClosedFmt", function () {'
    + ' var x = amk("s16"); x.close();'
    + ' return x.allocationSize({planeIndex: 0, format: "bogus"}); });'
    + ' t("At", "ctNone", function () { amk("s16").copyTo(); });'
    + ' t("At", "ctDestOnly", function () {'
    + ' amk("s16").copyTo(u8n(64)); });'
    + ' t("At", "ctDestUndef", function () {'
    + ' amk("s16").copyTo(u8n(64), undefined); });'
    + ' t("At", "ctSmall", function () {'
    + ' amk("s16").copyTo(u8n(4), {planeIndex: 0}); });'
    + ' t("At", "ctPi1Inter", function () {'
    + ' amk("s16").copyTo(u8n(64), {planeIndex: 1}); });'
    + ' t("At", "ctClosed", function () {'
    + ' var x = amk("s16"); x.close();'
    + ' x.copyTo(u8n(64), {planeIndex: 0}); });'
    + ' t("At", "ctDest5", function () {'
    + ' amk("s16").copyTo(5, {planeIndex: 0}); });'
    + ' t("At", "ctSym", function () {'
    + ' amk("s16").copyTo(u8n(64), Symbol("q")); });'
    + ' t("At", "arity", function () {'
    + ' var aad = Object.getOwnPropertyDescriptor('
    + ' AudioData.prototype, "allocationSize");'
    + ' var acd = Object.getOwnPropertyDescriptor('
    + ' AudioData.prototype, "copyTo");'
    + ' return [aad.value.length, acd.value.length].join(","); });'
    + ' }'
    + ' return out; })()'
    // flush 的拒绝值（F-203）：本采集器同步，这一族挂到 self.__wcFlushP 上，
    // 由末尾的 Promise.all 与 __wcIcsP 同一通道回传。
    + ' , wcFlushP: (function () {'
    + ' var VALID = {VideoDecoder: {codec: "vp8"},'
    + ' AudioDecoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2},'
    + ' VideoEncoder: {codec: "vp8", width: 64, height: 64},'
    + ' AudioEncoder: {codec: "opus", sampleRate: 48000, numberOfChannels: 2}};'
    + ' var NS = ["VideoDecoder","AudioDecoder","VideoEncoder","AudioEncoder"];'
    + ' var o = {}; var jobs = [];'
    + ' for (var i = 0; i < NS.length; i++) { (function (n) {'
    + ' var C = self[n];'
    + ' if (typeof C !== "function") { o[n] = "absent"; return; }'
    + ' var F = function () {}; var x = new C({output: F, error: F});'
    + ' var rec = function (k, p) { jobs.push(p.then(function () {'
    + ' o[k] = "resolved"; }, function (e) { o[k] = e.name + "|" + e.message; })); };'
    + ' rec(n + ".fresh", x.flush());'
    + ' try { x.configure(VALID[n]); x.close(); } catch (e) {}'
    + ' rec(n + ".closed", x.flush());'
    + ' })(NS[i]); }'
    + ' self.__wcFlushP = Promise.all(jobs).then(function () { return o; });'
    + ' return {pending: true}; })()'
    + ' , mediaW: (function () { var ns = ["WebKitPlaybackTargetAvailabilityEvent","WebKitMediaKeys","WebKitMediaKeySession","WebKitMediaKeyMessageEvent","WebKitMediaKeyNeededEvent","WebKitMediaKeyError","HTMLMediaElement","HTMLVideoElement"];'
    + ' var o = {}; for (var i = 0; i < ns.length; i++) { try { o[ns[i]] = typeof self[ns[i]]; } catch (e) { o[ns[i]] = "ERR"; } } return o; })()'
    // F-227：Worker 原型成员序。名单由 page 侧传入（与门禁同一真源），
    // 只回传这些构造器的自有成员名——全量扫描约 300 个原型没必要。
    + ' , protoNames: (function (names) {'
    + ' var o = {};'
    + ' for (var i = 0; i < names.length; i++) {'
    + ' var n = names[i], v = null, p = null;'
    + ' try { v = self[n]; } catch (e) { o[n] = null; continue; }'
    + ' try { p = v && v.prototype; } catch (e) { o[n] = null; continue; }'
    + ' if (!p) { o[n] = null; continue; }'
    + ' try { o[n] = Object.getOwnPropertyNames(p); } catch (e) { o[n] = null; }'
    + ' }'
    + ' return o; })(__PROTO_NAMES__)'
    + '}); Promise.all([self.__wcP, self.__wcIcsP, self.__wcFlushP'
    + ' || Promise.resolve({})]).then(function (v) {'
    + ' postMessage({wcCodecs: v[0], wcIcs: v[1], wcFlush: v[2]}); }, function () {'
    + ' postMessage({wcCodecs: "ERR"}); }); }, 300);';
  var w = new Worker(URL.createObjectURL(new Blob([code], { type: 'text/javascript' })));
  window.__workerData = {};
  w.onmessage = function (ev) { for (var k in ev.data) { window.__workerData[k] = ev.data[k]; } };
} catch (e) { window.__workerErr = String(e); }
// 传感器面：跨域 iframe（OOPIF 进程）内 devicemotion 数值流（父页已按
// Permissions Policy 声明 allow 委托；未委托时内核抑制，与真机同规则）
window.__dmCount = 0;
window.__dmNumeric = 0;
try {
  window.addEventListener('devicemotion', function (e) {
    window.__dmCount++;
    var g = e.accelerationIncludingGravity;
    if (g && (typeof g.x === 'number' || typeof g.y === 'number' || typeof g.z === 'number')) {
      window.__dmNumeric++;
    }
  }, true);
} catch (e) {}
setTimeout(function () {
  var out = {};
  for (var k in window.__early) { out[k] = window.__early[k]; }
  out.worker = window.__workerData || null;
  out.workerErr = window.__workerErr || null;
  out.dm = window.__dmCount;
  out.dmNumeric = window.__dmNumeric;
  parent.postMessage(out, '*');
}, 1300);
</script></head><body>probe</body></html>"""

# F-228：Service Worker 作用域的探针。SW 是第三个全局（页面 / 专用 Worker /
# 服务 Worker），前两者的补丁路径在 F-227 已核；SW 走 build_worker_merged_patch
# 的 defer 安装器（暂停态只能发一条命令），原型顺序段是同一条通道带过去的。
# 页面侧注册后由 SW 在 activate 里把结果 postMessage 回所有 client。
SW_PROBE_HTML = """<!doctype html><html><head><script>
window.__swGot = null; window.__swErr = null;
try {
  navigator.serviceWorker.addEventListener('message', function (e) {
    window.__swGot = e.data;
  });
  navigator.serviceWorker.register('/sw-probe.js', {scope: '/'}).catch(function (e) {
    window.__swErr = String(e);
  });
} catch (e) { window.__swErr = String(e); }
</script></head><body>sw probe</body></html>"""

# SW 内部脚本：等首个 activate 后扫原型序。__PROTO_NAMES__ 与专用 Worker
# 探针同一真源（_worker_probe_names），表里加构造器时两边同步。
# F-228 另外回传全局面：SW 独占的差集表（workerAdd.swGlobalDrops）只在这条
# 通道应用，专用 Worker 的探针看不到，必须在这里核对。
SW_PROBE_JS = """self.addEventListener('install', function (e) { self.skipWaiting(); });
self.addEventListener('activate', function (e) {
  e.waitUntil((async function () {
    var names = __PROTO_NAMES__, o = {};
    for (var i = 0; i < names.length; i++) {
      var n = names[i], v = null, p = null;
      try { v = self[n]; } catch (err) { o[n] = null; continue; }
      try { p = v && v.prototype; } catch (err) { o[n] = null; continue; }
      if (!p) { o[n] = null; continue; }
      try { o[n] = Object.getOwnPropertyNames(p); } catch (err) { o[n] = null; }
    }
    var swNames = __SW_NAMES__, sg = {};
    for (var j = 0; j < swNames.length; j++) {
      try { sg[swNames[j]] = (swNames[j] in self); } catch (err) { sg[swNames[j]] = null; }
    }
    var navDropped = {};
    try {
      var N = self.navigator;
      navDropped.permissions = ('permissions' in N);
      navDropped.mediaCapabilities = ('mediaCapabilities' in N);
    } catch (err) {}
    var cs = await self.clients.matchAll({includeUncontrolled: true, type: 'all'});
    for (var k = 0; k < cs.length; k++) {
      try { cs[k].postMessage({protoNames: o, swGlobals: sg,
                               swNav: navDropped}); } catch (err) {}
    }
  })());
});"""

# 二次客户端（Playwright 自身会话）读取跨域 frame 的即时值：
# 验证 OOPIF 补丁对任意客户端口径均一致
FRAME_LIVE_JS = """(async () => ({
  platform: navigator.platform,
  cd: screen.colorDepth,
  sw: screen.width, sh: screen.height,
  dpr: devicePixelRatio,
  maxTouch: navigator.maxTouchPoints,
  coarse: matchMedia('(pointer: coarse)').matches,
  uaP: navigator.userAgentData ? navigator.userAgentData.platform : null,
  gcr: typeof window.__gCrWeb !== 'undefined',
  wk: !!(window.webkit && window.webkit.messageHandlers),
  hist: /invokeOnHost/.test(String(window.history.pushState)),
  chromeType: typeof window.chrome,
  // 内核 152 起 window.chrome 为 configurable:true，iOS 侧整条删除；
  // chromeRuntime 保留作 Android 侧判据（Android 真机有该对象、无 runtime）。
  chromeRuntime: (function () { try { return typeof window.chrome === 'object'
    && window.chrome !== null && 'runtime' in window.chrome; }
    catch (e) { return 'ERR'; } })(),
  // WebAuthn 平台认证器：CDP 虚拟认证器按 target 下发，OOPIF 是独立 target，
  // 必须单独确认——只在主文档生效时，三方 iframe 里的 uvpaa 仍为 false。
  uvpaa: window.PublicKeyCredential
    ? await PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable()
    : null,
  condMediation: window.PublicKeyCredential
    ? await PublicKeyCredential.isConditionalMediationAvailable()
    : null,
}))()"""

# Accept-CH 高熵头回送探针：/accept-ch 的响应声明高熵提示，页面同源 fetch
# 触发第二次请求；服务器端记录两次请求实际收到的头（真机 Chrome 在声明后
# 对同源后续请求附上高熵 Sec-CH-UA-*，Safari 则始终没有 UA-CH 头）
ACCEPT_CH_VALUE = (
    "Sec-CH-UA-Model, Sec-CH-UA-Platform-Version, Sec-CH-UA-Arch, "
    "Sec-CH-UA-Bitness, Sec-CH-UA-Full-Version-List, Sec-CH-UA-Full-Version, "
    "Sec-CH-UA-WoW64, DPR, Sec-CH-DPR, Device-Memory, "
    "Sec-CH-Device-Memory, Viewport-Width, Sec-CH-Viewport-Width, "
    "Viewport-Height, Sec-CH-Viewport-Height"
)

ACCEPT_CH_HTML = """<!doctype html><html><head><script>
fetch('/accept-ch-second').catch(function () {});
</script></head><body>accept-ch</body></html>"""

# iOS Chrome POST 重放面（B1-7）：真机 CriOS 的 POST 导航由宿主重放，
# 最终文档的 window 上带 __crPostRequestWorkaround 命名空间 + 两个回执通道；
# GET 文档上这三者都不存在。表单提交是唯一能产生真实 POST 导航的途径。
POST_FORM_HTML = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<form id="pf" method="POST" action="/post-target">
<input name="a" value="1"><button type="submit">go</button></form>
</body></html>"""
POST_TARGET_HTML = """<!doctype html><html><body>posted</body></html>"""
# 主状态页（STATE_JS 的落点）。必须带 viewport meta：无此 meta 时 Chromium 退回
# 980px 的桌面布局视口，innerWidth/innerHeight 量出来是 980/1636 而不是 CSS
# 尺寸——那量的是「页面没声明视口」，与仿真是否把视口做成移动端无关。
# `lang="en"` 同理：-webkit-locale 继承文档语言，缺 lang 时真机 WebKit 也返回
# `auto`（/tmp/f608/wk_locale.py 实测），带 lang 才量得到 `en` 这个口径。
PROBE_HTML = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
              '<meta name="viewport" content="width=device-width,initial-scale=1">'
              '</head><body>probe</body></html>')
CRIOS_POST_JS = """() => {
  const mh = window.webkit && window.webkit.messageHandlers;
  const ns = window.__crPostRequestWorkaround;
  const fn = ns && ns.runPostRequest;
  return {
    path: location.pathname,
    present: typeof ns !== 'undefined',
    type: typeof ns,
    keys: ns ? Object.keys(ns) : null,
    runLen: typeof fn === 'function' ? fn.length : null,
    runNative: typeof fn === 'function' ? /\\[native code\\]/.test(String(fn)) : null,
    chanSuccess: mh ? ('POSTSuccessHandler' in mh) : null,
    chanError: mh ? ('POSTErrorHandler' in mh) : null,
    chanInvoke: mh ? ('crwebinvoke' in mh) : null,
    chanOwn: mh ? Object.getOwnPropertyNames(mh) : null,
    mhProtoOwn: mh ? Object.getOwnPropertyNames(Object.getPrototypeOf(mh)) : null,
    flagLeak: Object.prototype.hasOwnProperty.call(window, '__fpwbPostNav'),
    runSrc: typeof fn === 'function' ? String(fn) : null,
    cookie: document.cookie,
  };
}"""

# WebGPU 适配器信息：安全上下文（localhost/127.0.0.1）下读取 GPUAdapterInfo；
# 真机 Android Chrome 报内核 Dawn gpu_info 映射的代际级架构名（qualcomm/
# adreno-Nxx、arm/valhall·gen-5、samsung/rdna-N、img-tec/d-series，见
# _android_webgpu），宿主 Apple GPU（"apple"/"metal-*"）会在跨 API 对照下暴露。
WEBGPU_JS = """(async () => {
  const out = { hasGpu: !!navigator.gpu };
  if (!navigator.gpu) { return out; }
  try {
    const a = await navigator.gpu.requestAdapter();
    if (!a) { out.adapter = null; return out; }
    const i = a.info || {};
    out.vendor = i.vendor;
    out.architecture = i.architecture;
    out.device = i.device;
    out.description = i.description;
    out.protoOk = Object.getPrototypeOf(i) === GPUAdapterInfo.prototype;
    // ---- F-185：适配器层 limits/features 按 WebKit 源码常量；无效设备语义 ----
    // 适配器 limits 表逐项入指纹（creepjs getWebGpu 的 limitsData hashMini），
    // 三项 buffer 上限按 iOS 分支 = min(GB, maxBufferLength/3) → 1073741824。
    out.lim = {};
    for (const k of ['maxBindGroups', 'maxTextureDimension2D', 'maxUniformBufferBindingSize',
                     'maxStorageBufferBindingSize', 'maxBufferSize',
                     'minUniformBufferOffsetAlignment', 'maxVertexAttributes']) {
      out.lim[k] = a.limits[k];
    }
    out.featSize = a.features.size;
    out.featHas16 = a.features.has('shader-f16');
    out.featDrop = a.features.has('dual-source-blending');
    // ② 第二次 requestDevice 解析为**无效设备**（不是 reject），features 空集
    const d1 = await a.requestDevice();
    const d2 = await a.requestDevice({label: 'I'});
    out.third = {
      isDev: Object.getPrototypeOf(d2) === GPUDevice.prototype,
      label: d2.label,
      featSize: d2.features.size,
      limBG: d2.limits.maxBindGroups,
      lost: await Promise.race([d2.lost.then(x => ({reason: x.reason, msg: x.message})),
                                new Promise(r => setTimeout(() => r('pending'), 500))]),
      lostSame: d2.lost === d2.lost,
    };
    d2.destroy();
    // ③ 有效设备 destroy 后的 lost 文案：WebKit 恒为 ""（GPUDevice.cpp:156）
    d1.destroy();
    out.validLost = await Promise.race([d1.lost.then(x => ({reason: x.reason, msg: x.message})),
                                        new Promise(r => setTimeout(() => r('pending'), 500))]);
  } catch (e) { out.err = String(e); }
  return out;
})()"""

# 媒体设备枚举：真机 Android Chrome 枚举前后两个摄像头（videoinput ×2）；
# 未授权时 label/deviceId/groupId 全为空串（Chromium 语义）。
MEDIA_JS = """(async () => {
  const out = {};
  try {
    const ds = await navigator.mediaDevices.enumerateDevices();
    const counts = {};
    ds.forEach(d => { counts[d.kind] = (counts[d.kind] || 0) + 1; });
    out.counts = counts;
    out.total = ds.length;
    out.allMasked = ds.every(d => d.deviceId === '' && d.label === '' && d.groupId === '');
    out.protoOk = ds.every(d => d instanceof MediaDeviceInfo);
  } catch (e) { out.err = String(e); }
  return out;
})()"""


# 输入事件层探针：记录页面实际收到的事件类型（pointer 事件带 pointerType）。
# 移动端自动化的真机等价路径是 CDP 触摸派发（Input.dispatchTouchEvent）：
# 真机点击序列 = pointerdown:touch → touchstart → pointerup:touch → touchend
# →（兼容鼠标）mousedown → mouseup → click:touch。桌面鼠标序列在手机上不存在，
# 是行为型风控（Cloudflare/DataDome/极验等）最直接的一层证据。
EVENT_CAPTURE_JS = r"""() => {
  window.__ev = [];
  const rec = (e) => window.__ev.push(e.type + (e.pointerType !== undefined ? ':' + e.pointerType : ''));
  for (const t of ['pointerover','pointerenter','pointermove','pointerdown','mousedown','touchstart',
                   'mousemove','touchmove','pointerup','mouseup','touchend','click']) {
    document.addEventListener(t, rec, true);
  }
  let hit = document.getElementById('__mobile_input_probe');
  if (!hit) {
    hit = document.createElement('div');
    hit.id = '__mobile_input_probe';
    hit.style.cssText = 'position:fixed;inset:0;z-index:2147483647;background:transparent';
    document.body.appendChild(hit);
  }
  return 'ok';
}"""


async def _mouse_click(page) -> None:
    await page.mouse.move(120, 300)
    await page.mouse.down()
    await asyncio.sleep(0.05)
    await page.mouse.up()


async def input_event_probe(page) -> dict:
    """真机输入语义探针（移动端自动化路径）。

    1) CDP 触摸派发（Input.dispatchTouchEvent）——移动端自动化的真机等价
       路径：应产生完整触摸序列 + 兼容鼠标事件 + click（pointerType=touch）。
       注意 `page.touchscreen.tap` 在 connect_over_cdp 的默认上下文不可用
       （无 hasTouch），CDP 原始派发才是可用路径。
    2) Playwright 鼠标点击——应答必须正常返回：内核的
       Emulation.setEmitTouchEventsForMouse 转换会吞掉 mousePressed/Released
       的 CDP 应答（fp-chromium 148 实测，152 复核一致：启用后 mousePressed
       命令 6s 内无应答），一旦启用，Playwright 点击永久挂起。
       本项即该回归的守卫（详见 docs/移动端大厂检测对抗优化方案.md 事件层）。
    3) 触摸拖拽剖面（P2-4）：真机拖拽的 touchmove 带速度/压力曲线，松手后
       内核按松手速度发起原生 fling。这里用 app/mobile_input.py 的真实路径
       拖一次，读 event.timeStamp 间隔、force 序列与松手后的 scrollY 增量。
    """
    out: dict = {"touch": [], "mouse": [], "mouse_ok": False}
    await page.evaluate(EVENT_CAPTURE_JS)
    try:
        cdp = await page.context.new_cdp_session(page)
        await cdp.send("Input.dispatchTouchEvent", {
            "type": "touchStart",
            "touchPoints": [{"x": 160, "y": 420, "radiusX": 1, "radiusY": 1,
                             "force": 1, "id": 1}],
        })
        await cdp.send("Input.dispatchTouchEvent",
                       {"type": "touchEnd", "touchPoints": []})
        await asyncio.sleep(0.3)
        out["touch"] = await page.evaluate("() => (window.__ev || []).splice(0)")
    except Exception as exc:  # noqa: BLE001
        out["touch_error"] = f"{type(exc).__name__}: {exc}"[:160]
    try:
        out["drag"] = await _drag_profile_probe(page)
    except Exception as exc:  # noqa: BLE001
        out["drag_error"] = f"{type(exc).__name__}: {exc}"[:160]
    try:
        await asyncio.wait_for(_mouse_click(page), 5)
        out["mouse_ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["mouse_error"] = type(exc).__name__
    await asyncio.sleep(0.25)
    out["mouse"] = await page.evaluate("() => (window.__ev || []).splice(0)")
    # 滚轮：触屏没有 wheel，输入代理把滚量换算成一次单指拖拽。
    # 需要可滚动页面（拖拽探针收尾时已移除自己的撑高块，这里自建）。
    try:
        await page.evaluate(
            "() => { const d = document.createElement('div');"
            " d.id = '__wheel_spacer'; d.style.cssText = 'height:4000px;width:1px';"
            " document.body.appendChild(d); window.scrollTo(0, 0); }")
        await asyncio.sleep(0.05)
        before = await page.evaluate("() => window.scrollY")
        await asyncio.wait_for(page.mouse.wheel(0, 400), 8)
        await asyncio.sleep(0.4)
        after = await page.evaluate("() => window.scrollY")
        out["wheel_delta"] = after - before
        out["wheel"] = await page.evaluate("() => (window.__ev || []).splice(0)")
    except Exception as exc:  # noqa: BLE001
        out["wheel_error"] = f"{type(exc).__name__}: {exc}"[:160]
    await page.evaluate(
        "() => { const el = document.getElementById('__mobile_input_probe');"
        " if (el) el.remove();"
        " const sp = document.getElementById('__wheel_spacer'); if (sp) sp.remove();"
        " window.scrollTo(0, 0); }")
    return out


DRAG_CAPTURE_JS = r"""() => {
  // 探针页本身只有一行文字；拖拽要读 scrollY，先撑出可滚动高度。
  // html/body 的默认 margin 会改变可拖拽范围，这里统一抹平。
  document.documentElement.style.cssText = 'margin:0;padding:0;overflow:auto';
  document.body.style.cssText = 'margin:0;padding:0';
  const spacer = document.createElement('div');
  spacer.id = '__drag_spacer';
  spacer.style.cssText = 'height:6000px;width:1px';
  document.body.appendChild(spacer);
  window.scrollTo(0, 0);
  window.__drag = [];
  document.addEventListener('touchstart', (e) => {
    window.__dragStart = e.touches[0].clientY;
  }, true);
  document.addEventListener('touchmove', (e) => {
    const t = e.touches[0];
    // 压力/接触面积的成员名随平台口径不同：Chromium 是 force/radiusX，
    // WebKit（iOS 目标）只有 webkitForce/webkitRadiusX。
    window.__drag.push({ts: e.timeStamp, y: t.clientY,
                        f: t.force !== undefined ? t.force : t.webkitForce,
                        r: t.radiusX !== undefined ? t.radiusX : t.webkitRadiusX});
  }, true);
  return {h: innerHeight, sh: document.documentElement.scrollHeight};
}"""


async def _drag_profile_probe(page) -> dict:
    """触摸拖拽剖面：时间戳间隔 / 位移 / force / 松手后惯性位移。"""
    from app.mobile_input import touch_input

    out: dict = {}
    await page.evaluate(DRAG_CAPTURE_JS)
    await asyncio.sleep(0.1)
    # 起手点取视口中部、行程 600px、20 帧：每帧约 30px。帧数再少松手
    # 速度过高（fling 溢出断言量级），再多每帧位移过小、加速段被内核
    # 的 touchmove 合并吃掉。
    await touch_input(page).scroll(160, 900, 600, steps=20)
    await asyncio.sleep(0.05)
    at_release = await page.evaluate("() => window.scrollY")
    await asyncio.sleep(0.8)
    after = await page.evaluate("() => window.scrollY")
    ev = await page.evaluate("() => window.__drag || []")
    start_y = await page.evaluate("() => window.__dragStart ?? null")
    out["moves"] = len(ev)
    out["atRelease"] = at_release
    out["after"] = after
    out["fling"] = after - at_release
    out["startY"] = start_y
    out["endY"] = ev[-1]["y"] if ev else None
    if len(ev) >= 3:
        out["tsDeltas"] = [round(ev[i + 1]["ts"] - ev[i]["ts"], 1)
                           for i in range(len(ev) - 1)]
        out["dy"] = [round(ev[i + 1]["y"] - ev[i]["y"], 1)
                     for i in range(len(ev) - 1)]
        out["force"] = [round(float(e["f"]), 3) if e["f"] is not None else None
                        for e in ev]
        out["radius"] = [round(float(e["r"]), 2) if e["r"] is not None else None
                         for e in ev]
    await page.evaluate("() => { const el = document.getElementById('__drag_spacer');"
                        " if (el) el.remove(); window.scrollTo(0, 0); }")
    return out


# 传感器面探针：真机 Chrome Android 有持续数值事件流（devicemotion 60Hz 级、
# deviceorientation 随传感器更新派发）；桌面内核只在注册监听时派发一次全 null
# 的「无传感器」哨兵事件——连续数值流是模拟器/桌面装手机最直接的判据之一。
# iOS 侧另有 WebKit 专有的 requestPermission 静态方法（iOS 14.5+）与
# DeviceOrientationEvent.absolute 缺失、deviceorientationabsolute 不存在三个面。
SENSOR_PROBE_JS = r"""async () => {
  const S = window.__sensor = {
    requestPermission: {
      motion: typeof (window.DeviceMotionEvent || {}).requestPermission,
      orientation: typeof (window.DeviceOrientationEvent || {}).requestPermission,
    },
    orientationAbsoluteInProto: (typeof DeviceOrientationEvent === 'function')
      && ('absolute' in DeviceOrientationEvent.prototype),
    onDeviceOrientationAbsolute: 'ondeviceorientationabsolute' in window,
    counts: { motion: 0, motionNumeric: 0, orientation: 0, orientationNumeric: 0,
              orientationAbsolute: 0, orientationAbsoluteNumeric: 0 },
    lastMotion: null, lastOrientation: null, lastOrientationAbsolute: null,
    orientationGaps: null,
  };
  const oTimes = [];
  const num = (v) => typeof v === 'number' && isFinite(v);
  window.addEventListener('devicemotion', (e) => {
    S.counts.motion++;
    const aig = e.accelerationIncludingGravity, acc = e.acceleration, rr = e.rotationRate;
    if (aig && (num(aig.x) || num(aig.y) || num(aig.z))) S.counts.motionNumeric++;
    S.lastMotion = { trusted: e.isTrusted, interval: e.interval,
      aig: aig ? [aig.x, aig.y, aig.z] : null,
      acc: acc ? [acc.x, acc.y, acc.z] : null,
      rr: rr ? [rr.alpha, rr.beta, rr.gamma] : null };
  }, true);
  const orient = (e) => ({ trusted: e.isTrusted, a: e.alpha, b: e.beta, g: e.gamma,
                           abs: e.absolute });
  window.addEventListener('deviceorientation', (e) => {
    S.counts.orientation++;
    oTimes.push(e.timeStamp);
    if (num(e.alpha) || num(e.beta) || num(e.gamma)) S.counts.orientationNumeric++;
    S.lastOrientation = orient(e);
  }, true);
  window.addEventListener('deviceorientationabsolute', (e) => {
    S.counts.orientationAbsolute++;
    if (num(e.alpha) || num(e.beta) || num(e.gamma)) S.counts.orientationAbsoluteNumeric++;
    S.lastOrientationAbsolute = orient(e);
  }, true);
  await new Promise((r) => setTimeout(r, 1500));
  // 派发节奏：相邻事件的 timeStamp 间隔（真机传感器采样抖动的直接读数）
  const gaps = [];
  for (let i = 1; i < oTimes.length; i++) gaps.push(+(oTimes[i] - oTimes[i - 1]).toFixed(1));
  if (gaps.length) {
    const sorted = [...gaps].sort((a, b) => a - b);
    const at = (q) => sorted[Math.min(sorted.length - 1, Math.floor(q * sorted.length))];
    S.orientationGaps = { n: gaps.length, min: sorted[0], median: at(0.5),
                          p90: at(0.9), max: sorted[sorted.length - 1],
                          distinct: new Set(gaps).size };
  }
  return S;
}"""


# requestPermission 语义探针（仅 iOS 有该方法）。
# 必须在「无自动化激活污染」的独立页面 + 裸 CDP Runtime.evaluate 上测：
# Playwright 的 evaluate 默认以 userGesture=true 执行（实现细节），会给
# 文档授予瞬时激活——同一文档内永远测不到「无手势」分支。两段语义：
#   - 无手势调用 → 真机 reject NotAllowedError（WebKit 原文案）；
#   - CDP 触摸点击按钮（真实手势）→ 真机弹系统授权框、Promise 保持
#     pending 直到用户作答；仿真不弹框也不伪造授权结果，同样保持 pending。
REQUEST_PERMISSION_CALL_JS = (
    "(() => { const r = window.__rpNoGesture = { state: 'pending' };"
    " const ua = navigator.userActivation;"
    " r.activation = ua ? { active: ua.isActive, sticky: ua.hasBeenActive } : null;"
    " DeviceMotionEvent.requestPermission().then("
    "  (v) => { r.state = 'resolved:' + v; },"
    "  (e) => { r.state = 'rejected:' + (e && e.name); });"
    " return 'called'; })()")


REQUEST_PERMISSION_GESTURE_JS = (
    "(() => { const btn = document.createElement('button');"
    " btn.id = '__rp_probe'; btn.textContent = 'rp';"
    " btn.style.cssText = 'position:fixed;left:0;top:0;width:240px;height:240px;'"
    "  + 'z-index:2147483647;background:transparent;border:0';"
    " window.__rpGesture = { state: 'pending' };"
    " btn.addEventListener('click', () => { const ua = navigator.userActivation;"
    "  window.__rpGesture.activation = ua ? { active: ua.isActive, sticky: ua.hasBeenActive } : null;"
    "  DeviceMotionEvent.requestPermission().then("
    "   (v) => { window.__rpGesture.state = 'resolved:' + v; },"
    "   (e) => { window.__rpGesture.state = 'rejected:' + (e && e.name); }); });"
    " document.body.appendChild(btn); return 'ok'; })()")


async def sensor_probe(page) -> dict:
    """传感器面：Android 连续数值流 + iOS WebKit 权限面/语义。"""
    out: dict = await page.evaluate(SENSOR_PROBE_JS)
    if (out.get("requestPermission") or {}).get("motion") == "function":
        out.update(await _request_permission_probe(page))
    return out


# 自动播放策略（F-28）：无用户激活时未静音媒体 play() 必拒，静音放行。
AUTOPLAY_JS = """async () => {
  // 1x1 静音 wav
  const WAV = 'data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEARKwA'
            + 'AIhYAQACABAAZGF0YQAAAAA=';
  const attempt = async (opts) => {
    const a = document.createElement('audio');
    a.src = WAV;
    if (opts.muted) { a.muted = true; }
    if (opts.playsInline) { a.playsInline = true; }
    if (opts.volume !== undefined) { a.volume = opts.volume; }
    document.body.appendChild(a);
    let r;
    try {
      r = await Promise.race([
        a.play().then(() => 'resolved',
                      (e) => 'rejected:' + e.name + ':' + e.message),
        new Promise((res) => setTimeout(() => res('pending'), 600)),
      ]);
    } catch (e) {
      r = 'sync-throw:' + e.name;
    } finally { try { a.remove(); } catch (e) {} }
    return r;
  };
  const act = navigator.userActivation;
  return {
    active: !!(act && act.isActive),
    plain: await attempt({}),
    muted: await attempt({muted: true, playsInline: true}),
    volumeZero: await attempt({volume: 0}),
  };
}"""


async def autoplay_probe(ws_endpoint: str) -> dict:
    """自动播放策略（F-28）：在全新标签页上以原始 CDP 测量。

    必须绕开 Playwright：其 evaluate 固定带 userGesture=true，页面永远
    处于「有激活」状态，量不到无手势那一侧。
    """
    import itertools

    import websockets

    probe: dict = {}
    async with websockets.connect(ws_endpoint, max_size=64 * 1024 * 1024,
                                  ping_interval=None, proxy=None) as ws:
        ids = itertools.count(1)
        pending: dict = {}

        async def reader():
            async for raw in ws:
                msg = json.loads(raw)
                mid = msg.get("id")
                if mid is None:
                    continue
                fut = pending.pop(mid, None)
                if fut and not fut.done():
                    fut.set_result(msg)

        rt = asyncio.create_task(reader())
        async def send(method: str, params: dict | None = None,
                       sid: str | None = None, timeout: float = 15.0) -> dict:
            mid = next(ids)
            msg: dict = {"id": mid, "method": method}
            if params:
                msg["params"] = params
            if sid:
                msg["sessionId"] = sid
            fut = asyncio.get_running_loop().create_future()
            pending[mid] = fut
            await ws.send(json.dumps(msg))
            try:
                return await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                return {"__timeout__": True}

        try:
            res = await send("Target.createTarget", {"url": "about:blank"})
            target_id = (res.get("result") or {}).get("targetId")
            if not target_id:
                return {"__stage__": "createTarget", "__res__": res}
            at = await send("Target.attachToTarget",
                            {"targetId": target_id, "flatten": True})
            sid = (at.get("result") or {}).get("sessionId")
            if not sid:
                return {"__stage__": "attach", "__res__": at}
            await send("Runtime.enable", {}, sid=sid)
            # 等 mobile session 的 targetCreated 处理器把补丁挂到该 target 上
            # （与 race_test 同理，轮询一个已知补丁标记）。
            for _ in range(40):
                chk = await send("Runtime.evaluate", {
                    "expression": "typeof window.__mobilePatch === 'number'",
                    "returnByValue": True,
                }, sid=sid, timeout=3.0)
                if ((chk.get("result") or {}).get("result") or {}).get("value"):
                    break
                await asyncio.sleep(0.15)
            r = await send("Runtime.evaluate", {
                # AUTOPLAY_JS 是函数表达式；原始 CDP 不会自动调用（Playwright
                # 的 evaluate 才会），这里显式执行。
                "expression": "(" + AUTOPLAY_JS + ")()",
                "awaitPromise": True,
                "returnByValue": True, "userGesture": False,
            }, sid=sid, timeout=20.0)
            val = (((r.get("result") or {}).get("result")) or {}).get("value")
            if isinstance(val, dict):
                probe = val
            else:
                probe = {"__raw__": r}
            await send("Target.closeTarget", {"targetId": target_id})
        finally:
            rt.cancel()
    return probe


# 安全区读数：自定义属性接住 env()，未定义的变量读到空串、0 读 "0px"
SAFE_AREA_JS = """() => {
  const el = document.createElement('div');
  el.style.setProperty('--t', 'env(safe-area-inset-top)');
  el.style.setProperty('--b', 'env(safe-area-inset-bottom)');
  el.style.setProperty('--tm', 'env(safe-area-max-inset-top)');
  document.documentElement.appendChild(el);
  const cs = getComputedStyle(el);
  const out = {top: cs.getPropertyValue('--t').trim(),
               bottom: cs.getPropertyValue('--b').trim(),
               topMax: cs.getPropertyValue('--tm').trim(),
               viewportFitCover: !!document.querySelector('meta[name="viewport" i]')
                 && /viewport-fit=cover/i.test(
                      document.querySelector('meta[name="viewport" i]').content || '')};
  el.remove();
  return out;
}"""


# F-238：横向溢出页的视口读数面。
# 真机 iOS（WebKit）在声明 `width=device-width` 的页面上**不做**
# shrink-to-fit——内容比布局视口宽时，`innerWidth` 仍等于布局视口宽。
# Blink 会把 layout viewport 撑到内容宽度并施加补偿初始缩放，于是
# `innerWidth` / `innerHeight` / `visualViewport.width|height|scale` 全部偏离
# （744×1033 的 iPad mini 上 1200px 宽的内容：WebKit 报 744/1033/744@1，
# 裸 Blink 报 1200/1667/1200@0.62）。纯**读数**分歧：元素 rect、媒体查询、
# CSS 100vw、`documentElement.clientWidth` 两内核一致。
VP_OVERFLOW_JS = """() => {
  const de = document.documentElement, v = window.visualViewport;
  return {
    innerW: innerWidth, innerH: innerHeight,
    clientW: de.clientWidth, clientH: de.clientHeight,
    scrollW: de.scrollWidth,
    vvW: v ? Math.round(v.width * 1000) / 1000 : null,
    vvH: v ? Math.round(v.height * 1000) / 1000 : null,
    vvS: v ? Math.round(v.scale * 1000) / 1000 : null
  };
}"""


async def viewport_overflow_probe(page, port: int) -> dict:
    """F-238：横向溢出页上的顶层文档视口读数。"""
    try:
        await page.goto(f"http://127.0.0.1:{port}/vp-overflow",
                        wait_until="domcontentloaded", timeout=15000)
        await asyncio.sleep(0.25)
        return await page.evaluate(VP_OVERFLOW_JS)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"[:120]}


async def safe_area_probe(page, port: int) -> dict:
    """读取仿真在 cover/plain 页面及跨导航后的安全区值。"""
    out: dict = {}
    for name, path in (("cover", "/safe-area-cover"),
                       ("plain", "/safe-area-plain"),
                       ("coverAgain", "/safe-area-cover")):
        try:
            await page.goto(f"http://127.0.0.1:{port}{path}",
                            wait_until="domcontentloaded", timeout=15000)
            # 判定在 DOMContentLoaded 之后的 CDP 往返里完成，留一个短窗口
            await asyncio.sleep(0.25)
            out[name] = await page.evaluate(SAFE_AREA_JS)
        except Exception as exc:  # noqa: BLE001
            out[name] = {"error": f"{type(exc).__name__}: {exc}"[:120]}
    return out


async def _request_permission_probe(page) -> dict:
    """iOS requestPermission 两段语义（独立页面 + 裸 CDP，见上注）。"""
    out: dict = {}
    fresh = None
    try:
        fresh = await page.context.new_page()
        cdp = await fresh.context.new_cdp_session(fresh)
        await cdp.send("Page.enable")
        await cdp.send("Page.navigate", {"url": page.url})
        await asyncio.sleep(1.0)

        async def raw(expr):
            res = await cdp.send("Runtime.evaluate",
                                 {"expression": expr, "returnByValue": True})
            return res.get("result", {}).get("value")

        out["freshPage"] = await raw("location.href")
        out["noGestureCalls"] = await raw(REQUEST_PERMISSION_CALL_JS)
        await asyncio.sleep(0.6)
        out["noGesture"] = await raw("window.__rpNoGesture")
        await raw(REQUEST_PERMISSION_GESTURE_JS)
        await cdp.send("Input.dispatchTouchEvent", {
            "type": "touchStart",
            "touchPoints": [{"x": 120, "y": 120, "radiusX": 1, "radiusY": 1,
                             "force": 1, "id": 1}],
        })
        await cdp.send("Input.dispatchTouchEvent",
                       {"type": "touchEnd", "touchPoints": []})
        await asyncio.sleep(0.5)
        out["gesture"] = await raw("window.__rpGesture")
    except Exception as exc:  # noqa: BLE001
        out["requestPermissionError"] = f"{type(exc).__name__}: {exc}"[:160]
    finally:
        if fresh is not None:
            try:
                await fresh.close()
            except Exception:  # noqa: BLE001
                pass
    return out


def _sensor_magnitude(values) -> float | None:
    """向量模长；含 None/非数值时返回 None。"""
    if not isinstance(values, list) or not values:
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
               for v in values):
        return None
    return math.sqrt(sum(float(v) ** 2 for v in values))


def _aig_from_orientation(beta_deg: float, gamma_deg: float) -> tuple:
    """真机自洽关系：由 deviceorientation 的 beta/gamma 反推重力方向。

    aig = (−g·cosβ·sinγ, g·sinβ, g·cosβ·cosγ)，与注入层的姿态生成同源。
    """
    beta = math.radians(float(beta_deg))
    gamma = math.radians(float(gamma_deg))
    return (-9.80665 * math.cos(beta) * math.sin(gamma),
            9.80665 * math.sin(beta),
            9.80665 * math.cos(beta) * math.cos(gamma))


# F-43：各 locale 的星期空格口径（真机 WebKit 实测，2026-10-21）
# 表里是「显式组合（year+month+day+weekday）是否在『日』后留空格」；
# dateStyle full 一律留空格（引擎模板自带）
_INTL_WEEK_SPACE = {
    "zh-CN": True, "zh-Hans-CN": True, "zh-SG": True, "zh-MO": True,
    "zh-HK": True, "zh-Hant-HK": True, "ja-JP": True,
    "zh-TW": False, "zh-Hant": False,
}
# 真机里窄星期（narrow）也有空格的 locale
_INTL_NARROW_SPACE = {
    "zh-CN", "zh-Hans-CN", "zh-SG", "zh-MO", "zh-HK", "zh-Hant-HK",
}
# F-43：真机时区名位置口径（显式 timeZoneName / dateStyle full 两条路径）
# 2026-10-20T06:05:09Z @ America/Los_Angeles → 本地 2026-10-19 23:05:09
_INTL_TZ_EXP = {
    "zh-CN": "GMT-7 23:05",
    "zh-SG": "GMT-7晚上11:05",
    "zh-HK": "下午11:05 [PDT]",
    "zh-MO": "晚上11:05 [PDT]",
    "zh-TW": "PDT 晚上11:05",
    "zh-Hant": "PDT 晚上11:05",
    "zh-Hant-HK": "下午11:05 [PDT]",
    "ja-JP": "23:05 GMT-7",
}
_INTL_TZ_STYLE = {
    "zh-CN": "2026年10月19日 星期一 北美太平洋夏令时间23:05:09",
    "zh-SG": "2026年10月19日 星期一 北美太平洋夏令时间晚上11:05:09",
    "zh-HK": "2026年10月19日 星期一 下午11:05:09 [北美太平洋夏令時間]",
    "zh-MO": "2026年10月19日 星期一 晚上11:05:09 [北美太平洋夏令時間]",
    "zh-TW": "2026年10月19日 星期一 太平洋夏令時間 晚上11:05:09",
    "zh-Hant": "2026年10月19日 星期一 太平洋夏令時間 晚上11:05:09",
    "zh-Hant-HK": "2026年10月19日 星期一 北美太平洋夏令時間 下午11:05:09",
    "ja-JP": "2026年10月19日 月曜日 23時05分09秒 米国太平洋夏時間",
}


def _accept_language_matches(header: str | None, languages) -> bool:
    """Accept-Language 头是否与 navigator.languages 同构。

    Android Chrome 把语族按 q=0.9 追加；iPad Safari 的 JS 列表只有
    首选项，但 HTTP 头仍可带 WebKit 的语族 fallback。故单项列表要求头
    的首段精确相等，多项列表才要求第二段为 q=0.9。
    """
    if not header or not isinstance(languages, (list, tuple)) or not languages:
        return False
    parts = [p.strip().lower() for p in str(header).split(",") if p.strip()]
    head = parts[0]
    if head != str(languages[0]).lower():
        return False
    if len(languages) == 1:
        return head == str(languages[0]).lower()
    if len(parts) < 2:
        return False
    second = parts[1]
    if ";" not in second:
        return False
    lang, _, weight = second.partition(";")
    if lang.strip() != str(languages[1]).lower():
        return False
    return weight.strip().replace(" ", "") == "q=0.9"


def _intl_tz_ok(locales: dict) -> bool:
    if not locales:
        return False
    for loc, want in _INTL_TZ_EXP.items():
        row = locales.get(loc)
        if not isinstance(row, dict) or row.get("tzExp") != want:
            return False
    for loc, want in _INTL_TZ_STYLE.items():
        row = locales.get(loc)
        if not isinstance(row, dict) or row.get("tzStyle") != want:
            return False
    return True


# F-43：真机 12 小时制 dayPeriod（下标 = 本地小时）
_INTL_DP_HOURS = {
    "zh-CN": ["凌晨"] * 5 + ["早上"] * 3 + ["上午"] * 4 + ["中午"]
             + ["下午"] * 6 + ["晚上"] * 5,
    "zh-TW": ["凌晨"] * 5 + ["清晨"] * 3 + ["上午"] * 4 + ["中午"]
             + ["下午"] * 6 + ["晚上"] * 5,
    "zh-HK": ["上午"] * 12 + ["下午"] * 12,
}


def _intl_locale_ok(locales: dict) -> bool:
    """逐 locale 核对「日 星期」空格：full/显式/mdy 一致，narrow 按表。"""
    if not locales:
        return False
    for loc, want in _INTL_WEEK_SPACE.items():
        row = locales.get(loc)
        if not isinstance(row, dict):
            return False
        full = row.get("dateFull", "")
        exp = row.get("exp", "")
        dy = row.get("dy", "")
        narrow = row.get("narrow", "")
        if want:
            # 真机：dateStyle 与显式组合都在「日」后留空格
            if "日 " not in full or "日 " not in exp:
                return False
            # 只有「日」而无月份时简繁把「日」换成空格（19 星期一）；
            # 日文的「19日」是日期后缀，不在此列
            if loc != "ja-JP" and "日" in dy and "日 " not in dy:
                return False
        else:
            # zh-TW/zh-Hant：dateStyle 有空格（引擎自带），显式组合没有
            if "日 " in exp or "日 " in dy:
                return False
        # 窄星期：只有表里的 locale 插空格
        if ("日 " in narrow) != (loc in _INTL_NARROW_SPACE):
            return False
    return True


def _intl_dp_ok(rows_by_loc: dict) -> bool:
    if not rows_by_loc:
        return False
    for loc, want in _INTL_DP_HOURS.items():
        got = rows_by_loc.get(loc)
        if not isinstance(got, list) or len(got) != 24:
            return False
        if list(got) != want:
            return False
    return True


async def race_test(ws_endpoint: str) -> dict:
    """模拟用户新开标签页：目标被本会话门控 → 首个文档必须在补丁生效后执行。

    使用原始 CDP 且不引入 Playwright 客户端（Playwright 自身也使用
    waitForDebuggerOnStart 门控并会抢先 resume，会掩盖真实竞态）。
    """
    import itertools
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import websockets

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = RACE_PROBE_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # noqa: A003
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http_port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    probe: dict = {}
    try:
        async with websockets.connect(ws_endpoint, max_size=64 * 1024 * 1024,
                                      ping_interval=None, proxy=None) as ws:
            ids = itertools.count(1)
            pending: dict = {}

            async def reader():
                async for raw in ws:
                    msg = json.loads(raw)
                    mid = msg.get("id")
                    if mid is None:
                        continue
                    fut = pending.pop(mid, None)
                    if fut and not fut.done():
                        fut.set_result(msg)

            rt = asyncio.create_task(reader())

            async def send(method: str, params: dict | None = None,
                           sid: str | None = None, timeout: float = 6.0) -> dict:
                mid = next(ids)
                msg: dict = {"id": mid, "method": method}
                if params:
                    msg["params"] = params
                if sid:
                    msg["sessionId"] = sid
                fut = asyncio.get_running_loop().create_future()
                pending[mid] = fut
                await ws.send(json.dumps(msg))
                try:
                    return await asyncio.wait_for(fut, timeout)
                except asyncio.TimeoutError:
                    return {"__timeout__": True}

            try:
                # 用户开新标签页（此时页面 target 被会话以 waitForDebuggerOnStart 暂停）
                res = await send("Target.createTarget", {"url": "about:blank"})
                target_id = (res.get("result") or {}).get("targetId")
                if not target_id:
                    return {}
                at = await send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
                sid = (at.get("result") or {}).get("sessionId")
                if not sid:
                    return {}
                await send("Page.enable", {}, sid=sid)
                # 门控下该命令的响应会在会话 resume 后才返回（超时可忽略）
                await send("Page.navigate", {"url": f"http://127.0.0.1:{http_port}/"},
                           sid=sid, timeout=3.0)
                for _ in range(40):
                    await asyncio.sleep(0.2)
                    r = await send("Runtime.evaluate",
                                   {"expression": "window.__probe || null",
                                    "returnByValue": True}, sid=sid, timeout=3.0)
                    val = (((r.get("result") or {}).get("result")) or {}).get("value")
                    if isinstance(val, dict):
                        probe = val
                        break
                await send("Target.closeTarget", {"targetId": target_id})
            finally:
                rt.cancel()
    finally:
        server.shutdown()
    return probe


HEAL_PROBE_JS = (
    "(() => ({ touch: navigator.maxTouchPoints,"
    # F-235：桌面模式下 iPad 的 UA 是 Macintosh，`uaMobile` 走 UA 判会漏成
    # false；触控位数是与身份无关的设备类别判据（真 Mac 恒 0）。
    " uaMobile: /Android|iPhone|iPad/.test(navigator.userAgent)"
    " || navigator.maxTouchPoints > 1,"
    " coarse: matchMedia('(pointer: coarse)').matches,"
    " plat: (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform }))()"
)

# F-224：HTMLElement.prototype 的目标自有成员序。真机 WebKit 27.2 移动上下文
# 实测 151 名（/tmp/htkeys2/wk.json），此处在其第 12 位插 autocapitalize——
# 真机基线里没有它（BCD safari_ios=10.3，§60 决定保留），按 HTMLElement.idl
# 的位置（spellcheck 之后）。顺序表同时是成员白名单：缺一个就会被重排删掉。
_HTM_PROTO_ORDER = [
    "constructor", "title", "lang", "translate", "dir", "cue", "cuebackground",
    "hidden", "accessKey", "accessKeyLabel", "draggable", "spellcheck",
    "autocapitalize", "innerText", "inert", "headingOffset", "headingReset",
    "popover", "outerText", "autocorrect", "webkitdropzone", "writingSuggestions",
    "style", "attributeStyleMap", "onbeforecopy", "onbeforecut", "onbeforepaste",
    "contentEditable", "enterKeyHint", "isContentEditable", "inputMode",
    "onabort", "onauxclick", "onbeforeinput", "onbeforematch", "onbeforetoggle",
    "onblur", "oncancel", "oncanplay", "oncanplaythrough", "onchange", "onclick",
    "onclose", "oncommand", "oncontentvisibilityautostatechange", "oncontextmenu",
    "oncopy", "oncuechange", "oncut", "ondblclick", "ondrag", "ondragend",
    "ondragenter", "ondragleave", "ondragover", "ondragstart", "ondrop",
    "ondurationchange", "onemptied", "onended", "onerror", "onfocus",
    "onformdata", "oninput", "oninvalid", "onkeydown", "onkeypress", "onkeyup",
    "onload", "onloadeddata", "onloadedmetadata", "onloadstart", "onmousedown",
    "onmouseenter", "onmouseleave", "onmousemove", "onmouseout", "onmouseover",
    "onmouseup", "onpaste", "onpause", "onplay", "onplaying", "onprogress",
    "onratechange", "onreset", "onresize", "onscroll", "onscrollend",
    "onsecuritypolicyviolation", "onseeked", "onseeking", "onselect",
    "onslotchange", "onstalled", "onsubmit", "onsuspend", "ontimeupdate",
    "ontoggle", "onvolumechange", "onwaiting", "onwebkitanimationend",
    "onwebkitanimationiteration", "onwebkitanimationstart",
    "onwebkittransitionend", "onwheel", "onmousewheel", "ontouchcancel",
    "ontouchend", "ontouchmove", "ontouchstart", "ontouchforcechange",
    "onwebkitmouseforcechanged", "onwebkitmouseforcedown",
    "onwebkitmouseforcewillbegin", "onwebkitmouseforceup", "onanimationstart",
    "onanimationiteration", "onanimationend", "onanimationcancel",
    "ontransitionrun", "ontransitionstart", "ontransitionend",
    "ontransitioncancel", "ongotpointercapture", "onlostpointercapture",
    "onpointerdown", "onpointermove", "onpointerup", "onpointercancel",
    "onpointerover", "onpointerout", "onpointerenter", "onpointerleave",
    "onselectstart", "onselectionchange", "offsetParent", "offsetTop",
    "offsetLeft", "offsetWidth", "offsetHeight", "dataset", "nonce", "autofocus",
    "tabIndex", "click", "attachInternals", "showPopover", "hidePopover",
    "togglePopover", "focus", "blur",
]


async def heal_test(manager, profile_id: str, ws_endpoint: str) -> dict:
    """断线自愈回归：仿真通道静默断开 → 看门狗自动重连 → 全页面重放。

    复现事故形态（检测站 12 项失真的共同根因）：CDP 连接断开后内核会还原
    全部 Emulation 覆盖、文档起点补丁脚本随之失效，此后打开的标签页完全
    裸奔（宿主 GPU / maxTouchPoints=0 / pointer:fine）；已存在文档只剩 JS
    层补丁，媒体查询回落宿主值。看门狗必须在秒级自动重连，并把仿真与补丁
    重新覆盖到所有已存在页面（含断线期间新开的标签页）。
    """
    import itertools

    import websockets

    out: dict = {"state_before": manager.emulation_state(profile_id)}
    inst = manager.get_instance(profile_id)
    sess = (getattr(inst, "extra", None) or {}).get("mobile_session") if inst else None
    if sess is None or not hasattr(sess, "_watchdog"):
        out["error"] = "未找到带看门狗的移动仿真会话"
        return out

    # 断开：模拟通道静默死亡。读循环立即标记不健康（看门狗 1s 内进入重连）
    out["verified_before"] = getattr(sess, "emulation_verified", None)
    await sess._ws.close()
    await asyncio.sleep(0.1)
    out["state_down"] = manager.emulation_state(profile_id)

    async with websockets.connect(ws_endpoint, max_size=64 * 1024 * 1024,
                                  ping_interval=None, proxy=None) as ws:
        ids = itertools.count(1)
        pending: dict = {}

        async def reader():
            async for raw in ws:
                msg = json.loads(raw)
                mid = msg.get("id")
                fut = pending.pop(mid, None) if mid is not None else None
                if fut and not fut.done():
                    fut.set_result(msg)

        rt = asyncio.create_task(reader())

        async def send(method: str, params: dict | None = None,
                       sid: str | None = None, timeout: float = 6.0) -> dict:
            mid = next(ids)
            msg: dict = {"id": mid, "method": method}
            if params:
                msg["params"] = params
            if sid:
                msg["sessionId"] = sid
            fut = asyncio.get_running_loop().create_future()
            pending[mid] = fut
            await ws.send(json.dumps(msg))
            try:
                return await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                return {"__timeout__": True}

        async def read_page(target_id: str) -> dict:
            at = await send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
            sid = (at.get("result") or {}).get("sessionId")
            if not sid:
                return {}
            try:
                # 其他客户端（Playwright / 会话）可能把新目标门控在暂停态
                await send("Runtime.runIfWaitingForDebugger", {}, sid=sid, timeout=2.0)
                r = await send("Runtime.evaluate",
                               {"expression": HEAL_PROBE_JS, "returnByValue": True},
                               sid=sid, timeout=3.0)
                return (((r.get("result") or {}).get("result")) or {}).get("value") or {}
            finally:
                await send("Target.detachFromTarget", {"sessionId": sid}, timeout=2.0)

        try:
            # 断线期间新开标签页：此刻无门控、无补丁 → 裸奔（事故形态）
            res = await send("Target.createTarget", {"url": "about:blank"})
            outage_tid = (res.get("result") or {}).get("targetId") or ""
            out["outage_bare"] = await read_page(outage_tid) if outage_tid else {}

            # 等看门狗重连（探活间隔 10s 上限 + 连接耗时）
            for _ in range(40):
                await asyncio.sleep(0.5)
                if sess.healthy:
                    break
            out["healthy"] = bool(sess.healthy)
            out["reconnects"] = int(getattr(sess, "reconnect_count", 0))
            out["ua_guard_count"] = int(getattr(sess, "ua_guard_count", 0))
            out["state_after"] = manager.emulation_state(profile_id)
            await asyncio.sleep(0.5)
            out["outage_healed"] = await read_page(outage_tid) if outage_tid else {}
            tl = (await send("Target.getTargets")).get("result", {}).get("targetInfos", [])
            healed_main: dict = {}
            for t in tl:
                if t.get("type") == "page" and t.get("targetId") != outage_tid:
                    healed_main = await read_page(t["targetId"])
                    break
            out["main_healed"] = healed_main
            if outage_tid:
                await send("Target.closeTarget", {"targetId": outage_tid}, timeout=2.0)
        finally:
            rt.cancel()
    return out


async def main() -> int:
    target_os = (sys.argv[1] if len(sys.argv) > 1 else "android").lower()
    mode = (sys.argv[2] if len(sys.argv) > 2 else "generate").lower()
    browser = (sys.argv[3] if len(sys.argv) > 3 else None)
    if target_os not in ("android", "ios") or (
            browser is not None
            and browser not in (("chrome",) if target_os == "android" else ("safari", "chrome_ios"))):
        print("用法: mobile_launch_verify.py [android|ios] [generate|preset] [safari|chrome_ios]")
        return 2

    ok, msg = is_available()
    if not ok:
        print("❌ fp-chromium 内核未安装：", msg)
        print("   安装：bash scripts/install_fpchromium.sh")
        return 1

    ensure_dirs()
    db.init_db()

    # VERIFY_DEVICE 可固定机型：随机抽机会漏掉 iPad 这类分支路径。
    # VERIFY_OS_VERSION 可再钉住系统版本：版本池同样是按权重抽的，
    # 不钉住时「按版本分叉」的断言（如 F-122 的 iOS <18.4 半支）跑不跑
    # 得到全看抽签——抽到 18.6 时那一支永远没有实例，绿了也说明不了问题。
    # 版本须落在该机型版本池内（由生成器校验，越界直接抛）。
    # VERIFY_DESKTOP_MODE 可显式钉住 F-235 形态（1=桌面模式身份 / 0=移动身份）；
    # 缺省交给生成器按机型取默认，验证脚本不替它做决定。
    _dm_env = (os.environ.get("VERIFY_DESKTOP_MODE") or "").strip()
    _dm = None if _dm_env == "" else _dm_env not in ("0", "false", "False")
    _os_env = (os.environ.get("VERIFY_OS_VERSION") or "").strip() or None
    fp = create_fingerprint(target_os, mode, browser=browser,
                            device_model=os.environ.get("VERIFY_DEVICE") or None,
                            os_version=_os_env,
                            desktop_mode=_dm)
    fpd = fp["fingerprint"]
    nav = fpd["navigator"]
    screen = fpd["screen"]
    extra = fpd["mobileExtra"]
    vc = fpd["videoCard"]
    ua_ch = extra.get("uaCh")
    dpr = screen["devicePixelRatio"]
    css_w, css_h = screen["cssWidth"], screen["cssHeight"]
    vp_h = screen["cssViewportHeight"]

    print(f"== 指纹预期（{target_os} / {mode}）==")
    # F-237：机型标称 SoC 核数（档案 SSOT），用来对拍 WebKit 的 4/8 钳位分档。
    # 查不到档案时退回指纹里的值——那本身就是钳位后的读数，两条断言仍然成立
    # （值域 {4,8} 与分档自洽），只是交叉校验退化为自洽校验。
    _dev_rec = find_device(target_os, fp["device_model"], fp["manufacturer"])
    _device_cores = int((_dev_rec or {}).get("cpu_cores")
                        or nav.get("hardwareConcurrency") or 8)
    print("  机型      :", fp["manufacturer"], fp["device_model"])
    print("  系统/浏览器:", extra.get("osVersion"), extra.get("browser"), extra.get("browserVersion"))
    print("  UA        :", nav["userAgent"][:100])
    print("  platform  :", nav.get("platform"), " touch:", nav.get("maxTouchPoints"),
          " hw:", nav.get("hardwareConcurrency"), " mem:", nav.get("deviceMemory"),
          # F-235：桌面模式身份的最强判据就是「桌面 platform + 触控 >1」
          " 桌面模式:", bool(extra.get("desktopMode")))
    print("  物理屏幕   :", screen.get("width"), "x", screen.get("height"), "@", dpr,
          " 色深:", screen.get("colorDepth"))
    print("  CSS 屏幕  :", f"{css_w}x{css_h}", " 首屏视口高:", vp_h)
    print("  GPU       :", vc.get("vendor"), "/", vc.get("renderer"))
    print("  UA-CH     :", "有" if ua_ch else "无", " Battery:", "有" if fpd.get("battery") else "无")
    print("  iOS 抹除属性:", extra.get("removeNavigatorProps"), " 空插件:", extra.get("emptyPlugins"))
    print("  体检      :", fp["health"])

    profile = {
        "id": f"verify-{target_os}",
        "name": f"verify-{target_os}",
        "kernel": "fp-chromium",
        "target_os": target_os,
        "fingerprint": fp,
        "launch": {
            "headless": True, "geoip": False, "humanize": False,
            "locale": "zh-CN", "timezone": "America/Los_Angeles",
            "start_url": "https://example.com",
        },
        "proxy": None,
    }

    manager = LaunchManager()
    res = await manager.start(profile)
    print("\n== 启动结果 ==")
    for key in ("kernel", "mobile_viewport", "mobile_dpr", "mobile_platform",
                "mobile_max_touch", "mobile_start_url"):
        print(f"  {key}: {res.get(key)}")

    await asyncio.sleep(6)  # 等仿真会话建立 + start_url 导航完成

    # ---- 新标签页竞态测试（原始 CDP；Playwright 尚未连接，仅本会话门控）----
    print("\n== 竞态测试：新标签页首个文档（原始 CDP，文档起点抓取）==")
    # 竞态/自愈测的是仿真会话本身，走内核直连端点（绕过输入代理）
    direct = res.get("ws_endpoint_direct") or res["ws_endpoint"]
    probe = await race_test(direct)
    print(json.dumps(probe, ensure_ascii=False))

    frame_state: dict = {}
    worker_state: dict = {}
    # F-228：Service Worker 全局的探针结果（原型序 + 全局差集）。注册/回传
    # 失败时保持空，断言按「拿不到就不判假」处理。
    sw_protos: dict = {}
    sw_globals: dict = {}
    sw_nav: dict = {}
    accept_ch_state: dict = {}
    webgpu_state: dict = {}
    media_state: dict = {}
    event_state: dict = {}
    sensor_state: dict = {}
    autoplay_state: dict = {}
    safe_area_state: dict = {}
    vp_overflow_state: dict = {}
    post_state: dict = {}
    heal_state: dict = {}

    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(res["ws_endpoint"])
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else await context.new_page()
        # start_url 是外网地址，本机网络不通时会停在 chrome-error://chromewebdata/
        # ——那是非安全上下文，[SecureContext] 面（传感器构造器、WebGPU）在真机
        # WebKit 上同样缺席（/tmp/f608/wk_secure.py 实测），在那里取状态会把
        # 「网络问题」误读成「仿真缺陷」。这里先记下 start_url 的落点用于断言，
        # 再把页面导到**路由拦截的 https 假域**（安全上下文，且不碰真实网络）
        # 上取全部状态。
        start_url_href = await page.evaluate("() => location.href")

        # 请求头核对：拦截一个假域名，读取浏览器实际发出的请求头
        seen_headers: dict = {}

        async def on_route(route):
            for k, v in route.request.headers.items():
                lk = k.lower()
                if lk.startswith("sec-ch") or lk == "user-agent":
                    seen_headers[lk] = v
            await route.fulfill(status=200, content_type="text/html",
                                body=PROBE_HTML.replace(
                                    "__PROTO_NAMES__", _worker_probe_names()))

        await page.route("https://probe.test/**", on_route)
        await page.goto("https://probe.test/", wait_until="domcontentloaded")
        state = await page.evaluate(STATE_JS)
        # F-225：原型成员序全量核对。构造器名单取本轮下发的顺序表
        # （iPad 档案上 Element 那一行多出全屏族），按 derive_spec 的结果再
        # 剔一遍版本门控——removeGlobals 里的构造器在真机上整个不存在。
        try:
            _po_spec = derive_spec(fpd, target_os)
            _po_table = _po_spec.get("protoOrder") or {}
            _po_gone = set(_po_spec.get("removeGlobals") or [])
            _po_probe = sorted(k for k in _po_table if k not in _po_gone)
            state["protoNames"] = await page.evaluate(PROTO_ORDER_PROBE_JS, _po_probe)
        except Exception as exc:  # noqa: BLE001
            state["protoNames"] = {"__error__": str(exc)}
        # WebAuthn 平台认证器两个口径（同步采样点拿不到 Promise 值）
        try:
            state["uvpaa"] = await page.evaluate(
                "() => window.PublicKeyCredential"
                " ? PublicKeyCredential"
                "   .isUserVerifyingPlatformAuthenticatorAvailable() : null")
            state["uvpaaCaps"] = await page.evaluate(
                "(async () => { try {"
                " var c = await PublicKeyCredential.getClientCapabilities();"
                " return c.userVerifyingPlatformAuthenticator; }"
                " catch (e) { return String(e); } })()")
            state["condMediation"] = await page.evaluate(
                "() => window.PublicKeyCredential"
                " ? PublicKeyCredential.isConditionalMediationAvailable() : null")
        except Exception as exc:
            state["uvpaaError"] = f"{type(exc).__name__}: {exc}"[:120]

        print("\n== 页面实际状态（导航后）==")
        print(json.dumps(state, ensure_ascii=False, indent=1))
        print("\n== 实际请求头（ua-ch 相关）==")
        print(json.dumps(seen_headers, ensure_ascii=False, indent=1))

        # ---- 输入事件层：触摸派发（真机路径）/ 鼠标派发（应答守卫）----
        event_state = await input_event_probe(page)
        print("\n== 输入事件层（触摸派发 / 鼠标派发）==")
        print(json.dumps({k: v for k, v in event_state.items() if k != "drag"},
                         ensure_ascii=False))
        print("\n== 触摸拖拽剖面（速度 / 压力 / 松手惯性）==")
        print(json.dumps(event_state.get("drag") or {}, ensure_ascii=False))

        # ---- 跨域 iframe（OOPIF）+ Worker：与主文档同一套信号 ----
        # 本地服务器双栈监听：127.0.0.1（父页）与 localhost（子帧）分属不同
        # site；/oopif-probe 刻意延迟 0.25s —— 本地 iframe 的加载快于 CDP
        # 往返，延迟模拟真实跨域加载时序，使「文档起点注入」可以确定性验证。
        import socket as _socket
        import threading as _threading
        import time as _time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        oopif_state: dict = {"port": 0}

        class _OopifHandler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                extra_headers: dict = {}
                if self.path.startswith("/sw-probe.js"):
                    body = SW_PROBE_JS.replace(
                        "__PROTO_NAMES__", _worker_probe_names()).replace(
                        # 这张表只对 iOS 下发（Android 的 workerAdd 是空表），
                        # 所以探针名单也按平台收敛。
                        "__SW_NAMES__",
                        _sw_probe_globals() if target_os == "ios" else "[]")
                    data = body.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/javascript")
                    self.send_header("Service-Worker-Allowed", "/")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if self.path.startswith("/sw-probe"):
                    body = SW_PROBE_HTML
                elif self.path.startswith("/oopif-probe"):
                    _time.sleep(0.25)
                    body = OOPIF_PROBE_HTML.replace(
                        "__PROTO_NAMES__", _worker_probe_names())
                elif self.path.startswith("/accept-ch-second"):
                    oopif_state.setdefault("accept_ch", {})["second"] = {
                        k.lower(): v for k, v in self.headers.items()}
                    body = "<html>ok</html>"
                elif self.path.startswith("/accept-ch"):
                    oopif_state.setdefault("accept_ch", {})["first"] = {
                        k.lower(): v for k, v in self.headers.items()}
                    body = ACCEPT_CH_HTML
                    extra_headers["Accept-CH"] = ACCEPT_CH_VALUE
                elif self.path.startswith("/safe-area-cover"):
                    body = ('<!doctype html><html><head><meta name="viewport" '
                            'content="width=device-width,initial-scale=1,'
                            'viewport-fit=cover"></head><body>cover</body></html>')
                elif self.path.startswith("/safe-area-plain"):
                    body = ('<!doctype html><html><head><meta name="viewport" '
                            'content="width=device-width,initial-scale=1">'
                            '</head><body>plain</body></html>')
                elif self.path.startswith("/vp-overflow"):
                    # F-238：内容比任何机型的布局视口都宽，触发 shrink-to-fit
                    # 分歧。固定 2400px 覆盖全部手机/平板 CSS 宽度。
                    body = ('<!doctype html><html><head><meta name="viewport" '
                            'content="width=device-width,initial-scale=1">'
                            '</head><body style="margin:0">'
                            '<div style="width:2400px;height:10px"></div>'
                            '</body></html>')
                elif self.path.startswith("/post-form"):
                    body = POST_FORM_HTML
                else:
                    body = OOPIF_MAIN_HTML
                data = body.replace("__PORT__", str(oopif_state["port"])).replace(
                    "__WORKER_DROPS__",
                    _worker_global_drops() if target_os == "ios" else "[]",
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                for hname, hvalue in extra_headers.items():
                    self.send_header(hname, hvalue)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                # 标记 cookie 是浏览器侧种的，请求阶段的实收头里不该出现
                oopif_state.setdefault("post_cookies", []).append(
                    self.headers.get("Cookie") or "")
                data = (POST_TARGET_HTML if self.path.startswith("/post-target")
                        else "not found").encode("utf-8")
                self.send_response(200 if self.path.startswith("/post-target") else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):  # noqa: A003
                pass

        class _DualStackServer(ThreadingHTTPServer):
            address_family = _socket.AF_INET6

            def server_bind(self):
                self.socket.setsockopt(_socket.IPPROTO_IPV6, _socket.IPV6_V6ONLY, 0)
                super().server_bind()

        oopif_server = _DualStackServer(("::", 0), _OopifHandler)
        oopif_state["port"] = oopif_server.server_address[1]
        _threading.Thread(target=oopif_server.serve_forever, daemon=True).start()
        try:
            await page.goto(f"http://127.0.0.1:{oopif_state['port']}/oopif-main",
                            wait_until="domcontentloaded")
            bundle: dict = {}
            for _ in range(60):
                bundle = await page.evaluate(
                    "() => ({msgs: window.msgs || [],"
                    " worker: window.workerData || null,"
                    " workerErr: window.workerErr || null})")
                wk = bundle.get("worker") or {}
                if bundle.get("msgs") and "late" in wk and "wcCodecs" in wk:
                    break
                await asyncio.sleep(0.25)
            worker_state = bundle.get("worker") or {}
            msgs = bundle.get("msgs") or []
            if msgs:
                frame_state = msgs[0]
            # 二次客户端读取跨域 frame 即时值（Playwright 自建 OOPIF 会话）
            frame_live: dict = {}
            frames = [fr for fr in page.frames if "localhost" in (fr.url or "")]
            if frames:
                try:
                    frame_live = await frames[0].evaluate(FRAME_LIVE_JS)
                except Exception as exc:  # noqa: BLE001
                    frame_live = {"err": str(exc)[:100]}
            frame_state["live"] = frame_live

            print("\n== 跨域 iframe（OOPIF，文档起点取值）==")
            print(json.dumps({k: v for k, v in frame_state.items() if k != "worker"},
                             ensure_ascii=False))
            print("\n== 跨域 iframe 内 Worker ==")
            print(json.dumps(frame_state.get("worker") or {}, ensure_ascii=False))
            print("\n== 页面 Worker（文档起点）==")
            print(json.dumps(worker_state, ensure_ascii=False))

            # ---- F-228：Service Worker 作用域的原型成员序 ----
            # SW 走 build_worker_merged_patch 的 defer 安装器（暂停态只能发
            # 一条命令），顺序段与专用 Worker 同一张表。这里注册一个最小 SW，
            # 由它在 activate 里回传结果；注册失败或没等到消息都记进状态，
            # 断言按「拿不到就不判假」处理（与 Worker 探针同一口径）。
            sw_state: dict = {}
            try:
                await page.goto(
                    f"http://127.0.0.1:{oopif_state['port']}/sw-probe",
                    wait_until="domcontentloaded")
                for _ in range(60):
                    sw_state = await page.evaluate(
                        "() => ({got: window.__swGot || null,"
                        " err: window.__swErr || null})")
                    if sw_state.get("got"):
                        break
                    await asyncio.sleep(0.25)
            except Exception as exc:  # noqa: BLE001
                sw_state = {"err": str(exc)[:120]}
            sw_protos = ((sw_state.get("got") or {}).get("protoNames") or {})
            sw_globals = ((sw_state.get("got") or {}).get("swGlobals") or {})
            sw_nav = ((sw_state.get("got") or {}).get("swNav") or {})
            print("\n== Service Worker（原型成员序 + 全局差集）==")
            print(json.dumps({"err": sw_state.get("err"),
                              "ctors": len(sw_protos),
                              "hit": sum(1 for v in sw_protos.values()
                                         if isinstance(v, list)),
                              "absent": sorted(k for k, v in sw_protos.items()
                                               if v is None)[:60],
                              "globals": len(sw_globals),
                              "stillPresent": sorted(
                                  k for k, v in sw_globals.items() if v is True),
                              "nav": sw_nav}, ensure_ascii=False))

            # ---- Accept-CH 高熵头回送：声明后同源请求应带高熵头（真机行为）----
            await page.goto(f"http://127.0.0.1:{oopif_state['port']}/accept-ch",
                            wait_until="domcontentloaded")
            await asyncio.sleep(1.0)
            accept_ch_state = dict(oopif_state.get("accept_ch") or {})
            print("\n== Accept-CH 高熵头回送（两次请求实收头）==")
            print(json.dumps(accept_ch_state, ensure_ascii=False, indent=1))

            # ---- WebGPU 适配器信息（安全上下文；Android 按 Dawn 代际口径）----
            webgpu_state = await page.evaluate(WEBGPU_JS) or {}
            print("\n== WebGPU 适配器信息 ==")
            print(json.dumps(webgpu_state, ensure_ascii=False))

            # ---- 媒体设备枚举（真机 Android 前后双摄形态）----
            media_state = await page.evaluate(MEDIA_JS) or {}
            print("\n== 媒体设备枚举 ==")
            print(json.dumps(media_state, ensure_ascii=False))

            # ---- 传感器面：必须在信任来源（127.0.0.1/localhost）上测量。
            #      真机 Chrome 在非安全上下文同样不派发传感器事件（probe.test
            #      不可用），此处页面已在 127.0.0.1 的本地服务上。----
            sensor_state = await sensor_probe(page)
            print("\n== 传感器面（devicemotion / deviceorientation）==")
            print(json.dumps(sensor_state, ensure_ascii=False))

            # ---- 自动播放策略（F-28）：全新页面，无用户激活 ----
            autoplay_state = await autoplay_probe(direct)
            print("\n== 自动播放策略（无手势）==")
            print(json.dumps(autoplay_state, ensure_ascii=False))

            # ---- 安全区：报告当前仿真读数及已采真机参照 ----
            safe_area_state = await safe_area_probe(page, oopif_state["port"])
            if (target_os == "ios"
                    and fp.get("device_model") == 'iPad Pro 11" (M4)'):
                plain = safe_area_state.get("plain") or {}
                reference = {"top": "0px", "bottom": "25px"}
                simulated = {key: plain.get(key) for key in reference}
                safe_area_state["real_device_reference"] = {
                    "source": "two same-device no-cover captures, 2026-11-27",
                    "sample_count": 2,
                    "variant": "no-cover",
                    "observed": reference,
                    "simulated": simulated,
                    "matches": simulated == reference,
                }
            print("\n== 安全区（当前仿真读数 / 已采真机参照）==")
            print(json.dumps(safe_area_state, ensure_ascii=False))
            _safe_ref = safe_area_state.get("real_device_reference") or {}
            if _safe_ref and not _safe_ref.get("matches"):
                print("⚠️ 已知安全区兼容性差异：no-cover 仿真读数与两份 iPad "
                      "真机样本不同；该参照单独报告，不计入策略自检通过项。")

            # ---- F-238：横向溢出页的视口读数（shrink-to-fit 分歧）----
            vp_overflow_state = await viewport_overflow_probe(
                page, oopif_state["port"])
            print("\n== 横向溢出页的视口读数（F-238）==")
            print(json.dumps(vp_overflow_state, ensure_ascii=False))

            # ---- 表单 POST 导航（B1-7）：对比 GET / POST 文档的 CriOS 重放面 ----
            post_state: dict = {}
            post_url = f"http://127.0.0.1:{oopif_state['port']}/post-form"
            await page.goto(post_url, wait_until="domcontentloaded")
            post_state["get_before"] = await page.evaluate(CRIOS_POST_JS)
            async with page.expect_navigation(wait_until="domcontentloaded"):
                await page.evaluate("() => document.getElementById('pf').submit()")
            post_state["post"] = await page.evaluate(CRIOS_POST_JS)
            await page.goto(post_url, wait_until="domcontentloaded")
            post_state["get_after"] = await page.evaluate(CRIOS_POST_JS)
            post_state["cookie_leak"] = any(
                "__fpwb_pn_" in c for c in (oopif_state.get("post_cookies") or []))
            print("\n== 表单 POST 导航（CriOS 重放面，GET 对照）==")
            print(json.dumps(post_state, ensure_ascii=False))

            # ---- 断线自愈回归：仿真通道静默断开 → 看门狗自动重连 → 全页面重放 ----
            print("\n== 断线自愈回归（看门狗：断开 → 自动重连 → 重放）==")
            heal_state = await heal_test(manager, profile["id"],
                                    res.get("ws_endpoint_direct") or res["ws_endpoint"])
            print(json.dumps(heal_state, ensure_ascii=False))
        finally:
            oopif_server.shutdown()
    finally:
        await pw.stop()
        await manager.stop(profile["id"])

    gl = state.get("webgl") or {}
    is_android = target_os == "android"
    # Keep engine-gated checks resilient to missing/legacy fixture metadata.
    # ``browserVersion`` is normally a dotted Chromium version (e.g.
    # ``152.0.7977.82``); malformed or absent values conservatively map to 0
    # and therefore require the pre-152 surface.
    try:
        browser_major = int(str(extra.get("browserVersion") or "0").split(".", 1)[0])
    except (TypeError, ValueError):
        browser_major = 0
    runtime_spec = derive_spec(fpd, target_os)
    expected_launch_languages = ["zh-CN"] if target_os == "ios" \
        else ["zh-CN", "zh"]
    expected_p3 = runtime_spec.get("displayGamut") == "p3"
    ev_touch = [str(e) for e in (event_state.get("touch") or [])]
    ev_mouse = [str(e) for e in (event_state.get("mouse") or [])]
    ev_wheel = [str(e) for e in (event_state.get("wheel") or [])]
    drag = event_state.get("drag") or {}
    drag_ts = drag.get("tsDeltas") or []
    drag_dy = drag.get("dy") or []
    drag_force = drag.get("force") or []

    def _ua_guard_count() -> int:
        """F-86：读仿真会话的 UA 竞态兜底次数（环境已停止 → 取 0）。"""
        sess = (heal_state or {}).get("ua_guard_count")
        return int(sess or 0)

    def _proto_order_ok() -> bool:
        """F-225：顺序表逐构造器核对实测成员序。"""
        table = runtime_spec.get("protoOrder") or {}
        if not table:
            return True
        seen = state.get("protoNames") or {}
        drops = runtime_spec.get("dropMembers") or {}
        gone = set(runtime_spec.get("removeGlobals") or [])
        # 顺序表只重排既有成员、不补建，故「表里有、实现上刻意不定义」的
        # 成员必须从期望里剔掉，否则顺序对也会判假。目前只有一处：CriOS 是
        # WKWebView 壳，navigator.standalone 未定义（见注入器 D.iosChrome 分支，
        # 真机校准另案）。
        absent = {("Navigator", "standalone")} if runtime_spec.get("iosChrome") else set()
        # F-226：行级 `min` 与 _ios_handlers 的版本门控（headingOffset、
        # onpageswap、alpha/switch 等）落在补建表里，不在 dropMembers 里——
        # 用「无版本门控的补建表」减「当前版本的补建表」反推，避免在门禁里
        # 再抄一份版本常量。
        gated: dict = {}
        if target_os == "ios":
            raw_add = _add_members("ios", None)
            cur_add = runtime_spec.get("addMembers") or {}
            for key in ("protos", "handlers"):
                raw_names: dict = {}
                for r in raw_add.get(key) or []:
                    raw_names.setdefault(r.get("ctor"), set()).add(r.get("name"))
                cur_names: dict = {}
                for r in cur_add.get(key) or []:
                    cur_names.setdefault(r.get("ctor"), set()).add(r.get("name"))
                for ctor, names in raw_names.items():
                    gated.setdefault(ctor, set()).update(
                        names - (cur_names.get(ctor) or set()))
        # removeProps 只作用于 Navigator.prototype，同名的顺序表行成员随之缺席。
        nav_props = set(runtime_spec.get("removeProps") or [])
        for ctor, want in table.items():
            if ctor in gone:
                if seen.get(ctor) is not None:
                    return False
                continue
            got = seen.get(ctor)
            if not isinstance(got, list):
                return False
            drop = set(drops.get(ctor) or []) | gated.get(ctor, set()) | {
                m for (c, m) in absent if c == ctor}
            if ctor == "Navigator":
                drop |= nav_props
            if got != [n for n in str(want).split(",") if n not in drop]:
                return False
        return True

    def _worker_proto_order_ok() -> bool:
        """F-227：Worker 作用域的顺序表逐构造器核对。

        与页面侧同一套期望：表行按 dropMembers / removeProps / 版本门控
        剔掉「实现上刻意不定义」的成员。Worker 侧没有补建表，版本门控只
        来自 removeProps 与 removeGlobals（构造器整个缺席时探针回 null）。
        """
        table = runtime_spec.get("workerProtoOrder") or {}
        if not table:
            return True
        seen = worker_state.get("protoNames") or {}
        drops = runtime_spec.get("dropMembers") or {}
        gone = set(runtime_spec.get("removeGlobals") or [])
        nav_props = set(runtime_spec.get("removeProps") or [])
        for ctor, want in table.items():
            if ctor in gone:
                if seen.get(ctor) is not None:
                    return False
                continue
            got = seen.get(ctor)
            # 探针没回该名字：注入侧跳过了这一行（成员集合守卫），保持
            # Blink 序——不判假，但下面逐成员的断言会把差异暴露出来。
            if not isinstance(got, list):
                continue
            drop = set(drops.get(ctor) or [])
            if ctor in ("WorkerNavigator", "Navigator"):
                drop |= nav_props
            if got != [n for n in str(want).split(",") if n not in drop]:
                return False
        return True

    def _sw_proto_order_ok() -> bool:
        """F-228：Service Worker 作用域的顺序表逐构造器核对。

        SW 是第三个全局（页面 / 专用 Worker / 服务 Worker），走
        build_worker_merged_patch 的 defer 安装器，顺序段与专用 Worker
        同一张表（runtime_spec["workerProtoOrder"]），所以期望推导与
        _worker_proto_order_ok 完全一致。

        拿不到探针结果（SW 注册失败、浏览器不支持、未等到 activate 回传）
        时整条跳过：宁可漏判也不判假——这与 Worker 探针同一口径。
        """
        table = runtime_spec.get("workerProtoOrder") or {}
        if not table:
            return True
        seen = sw_protos or {}
        if not seen:
            return True
        drops = runtime_spec.get("dropMembers") or {}
        gone = set(runtime_spec.get("removeGlobals") or [])
        nav_props = set(runtime_spec.get("removeProps") or [])
        for ctor, want in table.items():
            if ctor in gone:
                if seen.get(ctor) is not None:
                    return False
                continue
            got = seen.get(ctor)
            # SW 全局里没有该构造器（页面/专用 Worker 独有）：探针回 null。
            if not isinstance(got, list):
                continue
            drop = set(drops.get(ctor) or [])
            if ctor in ("WorkerNavigator", "Navigator"):
                drop |= nav_props
            if got != [n for n in str(want).split(",") if n not in drop]:
                return False
        return True

    checks: dict[str, bool] = {
        "已按 start_url 导航": "example.com" in (start_url_href or ""),
        "UA 为指纹中的移动端 UA": state["userAgent"] == nav["userAgent"],
        # UA 缩减：真机 Chrome Android 110+ 的 UA 串把 OS 版本与机型冻结成
        # 字面量（chromium.org/updates/ua-reduction）；真值只走 UA-CH 高熵。
        # 出现真实版本号/机型即缩减前形态，与 Chrome/<major> 同现是硬特征。
        # iOS 不适用（WKWebView 的 UA 不在缩减范围）。
        "Android UA 为缩减形态（Android 10; K）": (
            target_os != "android"
            or ("Android 10; K)" in state["userAgent"]
                and "Android 10; K)" in nav["userAgent"])),
        "platform 一致": state["platform"] == nav.get("platform"),
        "maxTouchPoints 一致": state["maxTouchPoints"] == nav.get("maxTouchPoints"),
        "hardwareConcurrency 一致": state["hardwareConcurrency"] == nav.get("hardwareConcurrency"),
        "navigator.mobile 不存在（不伪造）": state["hasMobileProp"] is False,
        "DPR 一致": abs((state["dpr"] or 0) - dpr) < 0.02,
        "screen 为 CSS 尺寸": state["screenW"] == css_w and state["screenH"] == css_h,
        "innerWidth == CSS 宽度": state["innerW"] == css_w,
        "innerHeight == 首屏视口高（非屏幕全高）": state["innerH"] == vp_h,
        # F-235：outerWidth/outerHeight 是**窗口外沿**（含浏览器 chrome），
        # 真机 iPad 桌面模式实测 outerHeight 1210 == 屏幕 CSS 高，innerHeight
        # 1078。此前 outerHeight 被设成 viewportHeight，窗口外沿比可视区还矮，
        # `outerHeight - innerHeight <= 0` 一行判假。上界同时挡住「外沿比屏幕
        # 还高」——窗口不可能大于屏幕。
        "outerWidth == CSS 宽度": state["outerW"] == css_w,
        "outerHeight == 屏幕 CSS 高（窗口外沿，≥ innerHeight）": (
            state["outerH"] == css_h
            and isinstance(state["innerH"], (int, float))
            and state["outerH"] >= state["innerH"]),
        "触控事件可用": state["touchEvents"] is True,
        # ---- WebAuthn 平台认证器（同设备验证能力）----
        # 真机手机有屏幕锁（指纹/面容/PIN）即被视作「有用户验证的平台认证器」，
        # uvpaa 恒 true；内核无生物识别硬件时恒 false。Google 注册页的 Hcb()
        # 正是读这个值写进设备数据字段 14。该字段是随行信号之一，不是密码步
        # 去向的决定项（实测修成 true 后仍跳 crossflowverification/samedevice，
        # 决定项是 MjyMj 字段 1 的 GMS 能力检查）。
        # 由注入层的 CDP 虚拟平台认证器补齐，因此这里同时断言「值对」与
        # 「函数形态未被 JS 层改写」（toString 原生、own 属性仅 length/name）。
        "WebAuthn：平台认证器可用（uvpaa == true）": state.get("uvpaa") is True,
        "WebAuthn：getClientCapabilities 口径与 uvpaa 一致": (
            state.get("uvpaaCaps") is True and state.get("uvpaa") is True),
        "WebAuthn：条件中介可用（condMediation == true）": (
            state.get("condMediationFn") == "function"
            and state.get("condMediation") is True),
        "WebAuthn：uvpaa 保持原生形态（toString 原生、own 仅 length/name）": (
            # 原生 toString 的排版按引擎不同：Blink 单行
            # `{ [native code] }`，WebKit 多行 `{\n    [native code]\n}`，
            # 只认标记本身，不认排版。
            re.search(r"\[native code\]", str(state.get("uvpaaSrc") or "")) is not None
            and state.get("uvpaaOwn") == ["length", "name"]),
        # ---- 输入事件层（行为型风控）：触摸派发 = 移动端自动化的真机路径 ----
        "事件层：触摸派发 → touchstart/touchend": (
            "touchstart" in ev_touch and "touchend" in ev_touch),
        "事件层：触摸派发 → pointerdown:touch": "pointerdown:touch" in ev_touch,
        "事件层：触摸派发 → 兼容鼠标事件 + click:touch": (
            "mousedown" in ev_touch and "mouseup" in ev_touch
            and any(s.startswith("click") for s in ev_touch)),
        "事件层：鼠标点击应答正常（代理回包，未挂起）": (
            event_state.get("mouse_ok") is True
            and any(s.split(":", 1)[0] == "mousedown" for s in ev_mouse)),
        # ---- 输入代理（P2-3）：下游鼠标命令 → 触摸序列 ----
        "输入代理：鼠标点击 → touchstart/pointerdown:touch": (
            "touchstart" in ev_mouse and "pointerdown:touch" in ev_mouse),
        "输入代理：鼠标点击不产生 pointerdown:mouse": (
            "pointerdown:mouse" not in ev_mouse),
        "输入代理：滚轮 → 触摸拖拽（滚动量 ≥ 100px）": (
            (event_state.get("wheel_delta") or 0) >= 100
            and "touchstart" in ev_wheel and "touchmove" in ev_wheel),
        "输入代理：滚轮不产生 wheel 事件": "wheel" not in ev_wheel,
        # ---- 触摸拖拽剖面（P2-4）：速度曲线 / 压力曲线 / 原生 fling ----
        # 位移剖面：手指上滑时 clientY 递减，dy 为负；按绝对值比较。
        # 首帧位移必须明显小于匀速段（真机拖拽的起步加速段），且全程
        # 不是同一个值（等距拖拽是自动化痕迹）。视口高会改变可拖拽距离，
        # 所以阈值按「相对匀速段的比例」判定而不是绝对像素。
        "拖拽：起步加速段存在（速度剖面）": (
            len(drag_dy) >= 6
            and abs(drag_dy[0]) >= 4
            and abs(drag_dy[0]) <= 0.75 * max(abs(d) for d in drag_dy)
            and len(set(drag_dy)) >= 4),
        "拖拽：位移覆盖完整行程（首帧到末帧连续）": (
            drag.get("startY") is not None and drag.get("endY") is not None
            and abs((drag["endY"] - drag["startY"])) > 100),
        # 内核从第二次拖拽起会把 touchmove 合并到每两帧一条（33ms），
        # 首次是 60fps 一条（16.7ms）；两种都是真机采样档，只要不出现
        # 同帧连发（<8ms）即可。
        "拖拽：timeStamp 间隔落在真机采样档（8~40ms）": (
            len(drag_ts) >= 3 and all(8 <= d <= 40 for d in drag_ts)),
        "拖拽：force 随按压起伏（非恒定 1）": (
            len(set(drag_force)) >= 5 and 0 < min(drag_force) < max(drag_force) <= 1),
        "拖拽：松手后内核原生 fling（scrollY 继续增长）": (
            drag.get("fling", 0) >= 20),
        "navigator 无 own-property 泄漏": len(state["ownProps"]) == 0,
        "colorDepth/pixelDepth == 24": state["colorDepth"] == 24 and state["pixelDepth"] == 24,
        "navigator.vendor 一致": state["vendor"] == nav.get("vendor"),
        "WebGL 厂商 == 指纹": (gl.get("vendor") or "") == vc.get("vendor"),
        "WebGL 渲染器 == 指纹": (gl.get("renderer") or "") == vc.get("renderer"),
        "GPU 字符串格式正确": (
            str(gl.get("renderer") or "").startswith("ANGLE (") if is_android
            else gl.get("renderer") == "Apple GPU"
        ),
        "Navigator 语言与 launch.locale 同源": (
            state.get("language") == "zh-CN"
            and state.get("languages") == expected_launch_languages),
        "时区覆盖生效（launch.timezone）": state.get("timezone") == "America/Los_Angeles",
        # 内核 --lang/acceptLanguage 只改 navigator.language，改不动 ICU 默认
        # locale；Intl 必须由 Emulation.setLocaleOverride 对齐，否则宿主中文机器
        # 上恒为 zh-CN，与欧美出口时区并存即「属地与语言不符」的跨域特征。
        "Intl locale 覆盖生效（launch.locale）": state.get("intlLocale") == "zh-CN",
        # ---- 伪造接收者防护：Object.create(实例) 上调用补丁 getter 必须抛 ----
        # 文案按内核分流：Blink 的绑定层抛 `Illegal invocation`，WebKit 的
        # JSDOMWindow 走 `The <Iface>.<member> getter can only be used on
        # instances of <Iface>`（Playwright WebKit 27.2 实测，/tmp/f596）。
        # iOS 身份模仿的是 Safari，用 Blink 文案反而是一条现成的判假面。
        "伪造接收者：Navigator getter 抛原生 TypeError": (
            bool(state.get("brandGuard"))
            and all(
                v == "TypeError:Illegal invocation"
                or ("can only be used on instances of" in v)
                # 方法形态真机首字母大写：`Can only call Document.createEvent
                # on instances of Document`（/tmp/f600 实测），比对时降大小写。
                or ("can only call " in v.lower()
                    and " on instances of " in v.lower())
                for v in state["brandGuard"].values())),
        "伪造接收者：覆盖面齐全（含 Screen/Window）": (
            len(state.get("brandGuard") or {}) >= 12),
        # 反向保真：原生 enumerateDevices 不校验接收者，补丁不得画蛇添足
        "伪造接收者：enumerateDevices 保持原生宽松": (
            (state.get("brandLenient") or {}).get("enumerateDevices")
            in ("lenient", "absent")),
        # ---- 竞态：新标签页首个文档（含内联脚本）必须已是补丁值 ----
        "竞态：首文档 UA 为移动端": probe.get("ua") == nav["userAgent"],
        "竞态：首文档色深 24": probe.get("colorDepth") == 24,
        "竞态：首文档触控已启用": int(probe.get("touch") or 0) >= 5,
        "竞态：首文档时区已对齐": probe.get("tz") == "America/Los_Angeles",
        "竞态：首文档语言序列已对齐": (
            probe.get("lang") == "zh-CN"
            and probe.get("langs") == expected_launch_languages),
        "竞态：首文档 GPU 已替换": (probe.get("webgl") or "") == vc.get("renderer"),
        # ---- F-86：UA 竞态兜底 ----
        # 首文档 UA 一旦落成内核默认 iOS 形态（iPad 机型表现为 UA 与
        # platform 自相矛盾），页面脚本读到的那一刻就已经错了——兜底只能在
        # 提交后补发覆盖，因此这里断言的是「兜底通道在工作且没有反复触发」：
        # 计数 ≤ 1 说明最多只遇到一次竞态，且补发后没有再次漂移。
        "F-86：UA 竞态兜底未反复触发（≤1 次）": (
            _ua_guard_count() <= 1),
        "F-86：UA 与 platform 自洽（iPad 不得出现 iPhone 形态）": (
            not ("iPhone" in (state.get("userAgent") or "")
                 and state.get("platform") == "iPad")),
        # ---- F-235：iPadOS 桌面模式身份 ----
        # 真机 iPad 在「请求桌面网站」下的完整签名是**三个读数一起看**：
        # UA 是 Macintosh（无 Mobile/ 段）、platform 是 MacIntel、而
        # maxTouchPoints 仍 >1。真 Mac 的 maxTouchPoints 恒 0，所以单看
        # UA/platform 分不出「真 Mac」与「桌面模式 iPad」——触控位数才是区分项。
        # 缺一项都不是该形态，因此三项合并成一条断言（拆开会让「只对两项」
        # 的半成品悄悄通过）。Android 不适用，恒真。
        "F-235：桌面模式三项签名齐备（Macintosh UA + MacIntel + 触控 >1）": (
            True if not (target_os == "ios" and extra.get("desktopMode")) else (
                not re.search(r"Mobile/", state.get("userAgent") or "")
                and (state.get("platform") or "") == "MacIntel"
                and int(state.get("maxTouchPoints") or 0) > 1)),
        "F-235：桌面模式仍保持触控设备语义（pointer:coarse / hover:none）": (
            True if not (target_os == "ios" and extra.get("desktopMode")) else (
                (state.get("mediaQueries") or {}).get("pointerCoarse") is True
                and (state.get("mediaQueries") or {}).get("hoverNone") is True)),
        # 反向：移动身份下不得漏出 MacIntel。存量档案与显式 desktop_mode=False
        # 走这条，检出「桌面模式改动把移动身份一起带跑」。
        "F-235：移动身份 platform 为 iPhone/iPad（未被桌面模式带跑）": (
            True if not (target_os == "ios" and not extra.get("desktopMode")) else (
                (state.get("platform") or "") in ("iPhone", "iPad"))),
        # ---- 补丁函数原生性（BrowserScan「Canvas Tampering」的触发点）----
        "补丁函数 toString 呈原生": all([
            (state.get("integrity") or {}).get("webglGetParameterNative") is True,
            (state.get("integrity") or {}).get("webgl2GetParameterNative") is True,
            (state.get("integrity") or {}).get("fnToStringNative") is True,
            (state.get("integrity") or {}).get("canvasToDataUrlNative") is True,
            (state.get("integrity") or {}).get("canvasGetImageDataNative") is True,
        ]),
        "colorDepth getter 原生且 enumerable": (
            (state.get("integrity") or {}).get("colorDepthGetterNative") is True
            and (state.get("integrity") or {}).get("colorDepthEnumerable") is True),
        # ---- BrowserScan 服务端 OS 判定输入：语音列表口径 ----
        # iOS：真机 Safari 无手势时为空列表；Android：真机 Chrome Android 预装
        # Google TTS，返回数十条（F-45）——空列表本身就是 Android 身份的判据。
        "speechSynthesis 语音列表符合平台口径（iOS 空 / Android 数十条）": (
            state.get("voices") == 0 if target_os == "ios"
            else 20 <= (state.get("voices") or 0) <= 80),
        # ---- BrowserScan webglNoise：readPixels 纯净（内核 canvas 伪装已关闭）----
        "WebGL readPixels 无噪声（R==A）": state.get("webglNoise") == 0,
        # ---- BrowserScan E()：getParameter 耗时须与原生同量级（Z<=100）----
        "WebGL getParameter 吞吐原生量级（Z<=100）": (
            isinstance(state.get("glPerfZ"), int) and 0 <= state.get("glPerfZ") <= 100),
    }

    # ---- 跨域 iframe（OOPIF）：reCAPTCHA 等三方沙箱内与主文档同源 ----
    fr = frame_state if isinstance(frame_state, dict) else {}
    fr_live = fr.get("live") if isinstance(fr.get("live"), dict) else {}
    fr_worker = fr.get("worker") if isinstance(fr.get("worker"), dict) else {}
    # ---- 表单 POST 导航（B1-7）：GET / POST 文档的 CriOS 重放面对照 ----
    post = post_state.get("post") if isinstance(post_state, dict) else None
    post = post if isinstance(post, dict) else {}
    wk_main = worker_state if isinstance(worker_state, dict) else {}
    state["wkIcs"] = wk_main.get("wcIcs")
    state["wcCodecs"] = wk_main.get("wcCodecs")
    state["wkSw"] = wk_main.get("wkSw")
    if not is_android:
        # ---- F-237：iOS hardwareConcurrency 的两档钳位 ----
        # WebKit 不暴露真实核数，只报 4 或 8（NavigatorBase.cpp 自
        # wpewebkit-2.40 起：`numberOfProcessorCores() < 8 ? 4 : 8`，
        # Darwin 取 sysctl(HW_AVAILCPU) 的**在线逻辑核**）。任何其它取值
        # ——包括机型 SoC 的标称核数 6/9——都是真机不可能出现的读数。
        # **只对 iOS 生效**：Blink 直接返回 NumberOfProcessors()，Android
        # 的 9 核 Pixel 8 报 9 才是对的，不能套这条钳位。
        checks["F-237：hardwareConcurrency ∈ {4, 8}（WebKit 硬钳位，非 SoC 核数）"] = (
            state.get("hardwareConcurrency") in (4, 8))
        # 与机型标称核数交叉：档案 cpu_cores 是 SoC 规格（6/8/9），WebKit 读数
        # 必须是它压成两档后的值。这条能抓住「值域恰好落在 4/8 但分档搞反」
        # 的情形（例如 9 核 M4 报 4）。
        checks["F-237：hardwareConcurrency 与机型标称核数分档一致（<8→4，>=8→8）"] = (
            state.get("hardwareConcurrency")
            == (8 if int(_device_cores) >= 8 else 4))
        # Worker 作用域读的是同一个 NavigatorBase::hardwareConcurrency，
        # 必须与页面逐值相同。宿主内核若未覆盖 Worker 侧，会读回真实核数
        # （本机 8、仿真页面 4），同环境页面↔Worker 对拍立刻暴露。
        if wk_main:
            checks["F-237：Worker 侧 hardwareConcurrency 与页面一致"] = (
                wk_main.get("wkHw") == state.get("hardwareConcurrency"))
    # ---- Accept-CH：声明后同源请求实际收到的头（真机 Chrome 补高熵）----
    ac_first = (accept_ch_state or {}).get("first") or {}
    ac_second = (accept_ch_state or {}).get("second") or {}
    # ---- WebGPU：适配器信息（安全上下文实测；口径与注入规格同源，Dawn 代际级）----
    wg = webgpu_state if isinstance(webgpu_state, dict) else {}
    _wg_expect = (derive_spec(fpd, target_os).get("webgpu") or {}) if is_android else {}
    # ---- 媒体设备枚举（类型计数）----
    media_counts = (media_state or {}).get("counts") or {}
    checks.update({
        "跨域 iframe：platform 一致（文档起点）": fr.get("platform") == nav.get("platform"),
        "跨域 iframe：colorDepth == 24（文档起点）": fr.get("cd") == 24,
        "跨域 iframe：screen/avail == 主文档": (
            fr.get("sw") == state["screenW"] and fr.get("sh") == state["screenH"]
            and fr.get("availW") == state["screenW"] and fr.get("availH") == state["screenH"]),
        "跨域 iframe：DPR 一致（文档起点）": abs((fr.get("dpr") or 0) - dpr) < 0.02,
        "跨域 iframe：GPU == 指纹（文档起点）": (fr.get("gl") or "") == vc.get("renderer"),
        "跨域 iframe：maxTouchPoints 一致": fr.get("maxTouch") == nav.get("maxTouchPoints"),
        "跨域 iframe：粗指针（coarse）": fr.get("coarse") is True,
        "跨域 iframe：朝向 portrait-primary": fr.get("orientation") == "portrait-primary",
        "跨域 iframe：二次客户端读取一致": (
            fr_live.get("platform") == nav.get("platform")
            and fr_live.get("cd") == 24
            and fr_live.get("coarse") is True),
        # OOPIF 是独立 CDP target：虚拟平台认证器必须按 target 下发，
        # 只在主文档生效时三方 iframe（reCAPTCHA 等）里的 uvpaa 仍为 false。
        "跨域 iframe：WebAuthn 平台认证器可用（按 target 下发）": (
            fr_live.get("uvpaa") is True and fr_live.get("condMediation") is True),
        "Worker（页面）：platform 一致": wk_main.get("late") == nav.get("platform"),
        "Worker（页面）：语言与主文档一致": (
            wk_main.get("lang") == state.get("language")
            and wk_main.get("langs") == state.get("languages")),
        "Worker（跨域 iframe）：platform 一致": fr_worker.get("late") == nav.get("platform"),
        "Worker（跨域 iframe）：语言与主文档一致": (
            fr_worker.get("lang") == state.get("language")
            and fr_worker.get("langs") == state.get("languages")),
    })

    # ---- 传感器面：数值流 / 自洽性 / WebKit 权限面 ----
    sensor = sensor_state if isinstance(sensor_state, dict) else {}
    sensor_counts = sensor.get("counts") or {}
    last_motion = sensor.get("lastMotion") or {}
    last_do = sensor.get("lastOrientation") or {}
    last_doa = sensor.get("lastOrientationAbsolute") or {}
    rp = sensor.get("requestPermission") or {}
    rp_no_gesture = sensor.get("noGesture") or {}
    rp_gesture = sensor.get("gesture") or {}
    # ---- 安全区：当前运行策略和本次动态读数 ----
    sa = safe_area_state if isinstance(safe_area_state, dict) else {}
    sa_cover = sa.get("cover") or {}
    sa_plain = sa.get("plain") or {}
    sa_again = sa.get("coverAgain") or {}
    sa_spec = derive_spec(fpd, target_os).get("safeArea") or {}
    sa_plain_spec = derive_spec(fpd, target_os).get("safeAreaNoCover") or {}
    # ---- F-238：横向溢出页的视口读数 ----
    vpo = vp_overflow_state if isinstance(vp_overflow_state, dict) else {}
    # ---- 引擎面「一行判假」信号（iOS 批次）----
    eng = state.get("engine") or {}
    ns = eng.get("ns") or {}
    plat = eng.get("plat") or {}
    jsc = eng.get("jsc") or {}
    med = eng.get("media") or {}
    ntf = eng.get("notif") or {}
    tf = eng.get("touchFactory") or {}
    f98 = eng.get("cssF98") if isinstance(eng.get("cssF98"), dict) else {}
    f99 = eng.get("cssF99") if isinstance(eng.get("cssF99"), dict) else {}
    f184 = eng.get("cssF184") if isinstance(eng.get("cssF184"), dict) else {}
    mms = state.get("mms") if isinstance(state.get("mms"), dict) else {}
    aig_mag = _sensor_magnitude(last_motion.get("aig"))
    lin_mag = _sensor_magnitude(last_motion.get("acc"))
    gyro_mag = _sensor_magnitude(last_motion.get("rr"))
    gravity_delta = None
    if (isinstance(last_do.get("b"), (int, float))
            and isinstance(last_do.get("g"), (int, float))
            and isinstance(last_motion.get("aig"), list) and aig_mag is not None):
        expected = _aig_from_orientation(last_do["b"], last_do["g"])
        gravity_delta = max(abs(expected[i] - float(last_motion["aig"][i]))
                            for i in range(3))

    if is_android:
        eng_tf = eng.get("touchFactory") or {}
        ua_data = state.get("uaData") if isinstance(state.get("uaData"), dict) else None
        high = state.get("uaDataHigh") if isinstance(state.get("uaDataHigh"), dict) else None
        battery = state.get("battery") if isinstance(state.get("battery"), dict) else None
        mem_class = extra.get("memoryClass")
        checks.update({
            "UA-CH 存在": ua_data is not None,
            "UA-CH brands == 指纹": bool(ua_data) and ua_data.get("brands") == (ua_ch or {}).get("brands"),
            "UA-CH mobile/platform == 指纹": bool(ua_data) and (
                ua_data.get("mobile") == (ua_ch or {}).get("mobile")
                and ua_data.get("platform") == (ua_ch or {}).get("platform")),
            "UA-CH 高熵 model == 指纹": bool(high) and high.get("model") == (ua_ch or {}).get("model"),
            "UA-CH 高熵 platformVersion == 指纹": bool(high) and (
                high.get("platformVersion") == (ua_ch or {}).get("platformVersion")),
            "UA-CH 高熵 fullVersionList == 指纹": bool(high) and (
                high.get("fullVersionList") == (ua_ch or {}).get("fullVersionList")),
            "UA-CH 高熵 architecture/bitness 为空串（Android 手机端行为）": bool(high) and (
                high.get("architecture") == "" and high.get("bitness") == ""),
            "deviceMemory == 内存桶": state.get("deviceMemory") == mem_class,
            "Battery API 可用且数值一致": bool(battery)
                and abs(battery.get("level", -1) - fpd["battery"]["level"]) < 0.01
                and battery.get("charging") == fpd["battery"]["charging"],
            "BatteryManager 构造器/原型/事件面完整": bool(battery)
                and battery.get("ctor") == "function"
                and battery.get("ctorName") == "BatteryManager"
                and battery.get("ctorNative") is True
                and battery.get("tag") == "[object BatteryManager]"
                and battery.get("instanceof") is True
                and battery.get("proto") is True
                and battery.get("listenable") is True
                and battery.get("eventRoundTrip") is True
                and isinstance(battery.get("eventOwn"), list)
                and "onlevelchange" not in battery.get("eventOwn", [])
                and len(battery.get("events") or []) == 4
                and all(isinstance(pair, list) and isinstance(pair[1], dict)
                        and pair[1].get("get") == "function"
                        and pair[1].get("set") == "function"
                        for pair in (battery.get("events") or [])),
            "Sec-CH-UA 请求头存在": "sec-ch-ua" in seen_headers,
            "Sec-CH-UA 请求头 == 指纹": seen_headers.get("sec-ch-ua") == sec_ch_headers(ua_ch or {}).get("Sec-CH-UA"),
            "Sec-CH-UA-Mobile/Platform == 指纹": (
                seen_headers.get("sec-ch-ua-mobile") == sec_ch_headers(ua_ch or {}).get("Sec-CH-UA-Mobile")
                and seen_headers.get("sec-ch-ua-platform") == sec_ch_headers(ua_ch or {}).get("Sec-CH-UA-Platform")),
            "请求头 User-Agent == 指纹 UA": seen_headers.get("user-agent") == nav["userAgent"],
            "plugins/mimeTypes 为空（Android Chrome 无内置 PDF 插件）": (
                state["pluginsLen"] == 0 and state["mimeTypesLen"] == 0),
            "pdfViewerEnabled == false（Android 构建口径）": state["pdfViewerValue"] is False,
            # F-99：Android 的 color-gamut 必须跟显示面板档位走；Pixel 8
            # 系列默认 P3，未有面板证据的机型保守 sRGB。srgb 是「至少 sRGB」
            # 能力位，在两档上都应为 true。
            "色域：Android color-gamut 与机型面板档位一致": (
                (state.get("mediaQueries") or {}).get("p3") is expected_p3
                and (state.get("mediaQueries") or {}).get("srgb") is True),
            "WebHID 不存在（Android Chrome 未实现）": state["hasHid"] is False,
            # ---- F-95：Contact Picker（BCD chrome_android 80，真机有）----
            # 桌面 Chromium 的 ContactsManager runtime flag 是 test（默认关），
            "navigator.contacts 存在且 CM+ 方法为 function（仅 Android）": (
                is_android and isinstance(state.get("contacts"), dict)
                and state["contacts"].get("exists") is True
                and state["contacts"].get("CM") == "function"
                and state["contacts"].get("select") == "function"
                and state["contacts"].get("getProperties") == "function"),
            "WebUSB 存在（Chrome Android 148 支持）": state["hasUsb"] is True,
            "Web Serial 存在（Chrome Android 148 支持）": state["hasSerial"] is True,
            # ---- F-40 / F-49 / F-51：Android 侧同口径（BCD chrome_android）----
            "navigator.mediaDevices.getDisplayMedia 不存在（BCD chrome_android=false）": (
                state["mdGdm"] == "undefined"),
            "CSS.paintWorklet 存在（Chrome Android 65+）": (
                state["paintWorklet"] == "object"),
            "select/input showPicker 均存在（Chrome Android 137/122+）": (
                state["selectShowPicker"] == "function"
                and state["inputShowPicker"] == "function"),
            # ---- F-52 / F-55 / F-56：Android 侧保留 Blink 口径 ----
            "canvas webp 编码可用（Chrome Android 32+）": (
                str(state.get("canvasWebp") or "").startswith("data:image/webp")),
            # ---- F-104 / F-108 / F-109 / F-111 / F-112 / F-113：Android 保留面 ----
            "原型成员：Android 保留 Canvas 2D / HTMLMediaElement / iframe Blink 成员": (
                (state.get("protoDrop") or {}).get("canvas2d", {})
                    .get("fontKerning") is True
                and (state.get("protoDrop") or {}).get("mediaElement", {})
                    .get("controlsList") is True
                and (state.get("protoDrop") or {}).get("iframe", {})
                    .get("credentialless") is True
                and (state.get("protoDrop") or {}).get("image", {})
                    .get("sharedStorageWritable") is True),
            # ---- F-120 / F-121：Android 媒体面（BCD chrome_android）----
            # F-120 不是缺口：BCD 把 audioTracks/videoTracks 记在
            # #enable-experimental-web-platform-features 之后，真机 Chrome
            # Android 默认不暴露，仿真侧缺席才对。
            "原型成员：Android audioTracks/videoTracks 缺席（实验特性门控，非缺口）": (
                (state.get("protoDrop") or {}).get("mediaElement", {})
                    .get("audioTracks") is False
                and (state.get("protoDrop") or {}).get("mediaElement", {})
                    .get("videoTracks") is False),
            "原型成员：Android setSinkId/sinkId 缺席（桌面 Chrome 专有面）": (
                (state.get("protoDrop") or {}).get("mediaElement", {})
                    .get("setSinkId") is False
                and (state.get("protoDrop") or {}).get("mediaElement", {})
                    .get("sinkId") is False
                and (state.get("protoDrop") or {}).get("mediaElement", {})
                    .get("onsinkchange") is False),
            # ---- F-103：Capture Handle 是桌面 Chrome 专有面，Android 也缺席 ----
            "原型成员：Android Capture Handle 缺席（chrome_android=false）": (
                (state.get("protoDrop") or {}).get("mediaDevices", {})
                    .get("setCaptureHandleConfig") is False
                and (state.get("protoDrop") or {}).get("mediaTrack", {})
                    .get("getCaptureHandle") is False),
            "MediaRecorder webm 系可用（Blink 口径）": (
                state["mrWebm"] is True and state["mrWebmH264"] is True),
            "2D getContextAttributes 保留 Blink 键集（含 alpha）": (
                "alpha" in (state.get("ctx2dAttrs") or [])),
            # ---- F-43：Android 侧保持 Blink ICU 口径（真机 Chrome Android）----
            "Intl zh-CN full 无「日 星期」空格（Blink ICU）": (
                isinstance(state.get("intlZh"), dict)
                and "日星期" in state["intlZh"]["dateFull"]
                and state["intlZh"]["timeFull"] ==
                    "北美太平洋夏令时间 23:05:09"
                and state["intlZh"]["h12"].endswith("下午11:05:09")),
            # ---- F-58 / F-59：Android 侧与真机 Chrome Android 同引擎口径 ----
            "UIEvent.prototype 无 pageX/sourceCapabilities 在 Blink 位置": (
                "sourceCapabilities" in (state.get("uiEventProto") or [])
                and state.get("uiPageX") is False),
            # 实测：Chrome 152/156 与 fp-chromium 152 的 AnimationEvent/
            # TransitionEvent.prototype 均带 legacy `animation`（Blink 重新
            # 引入，与 iOS 补丁同形）——旧断言「Blink 已移除」已过时。
            "AnimationEvent/TransitionEvent 的 animation 与 Blink 一致": (
                state.get("animHasAnimation") is True
                and state.get("transHasAnimation") is True),
            # ---- F-48：Android 的 visualViewport 与 innerHeight 相等（正确形态）----
            "visualViewport.height == innerHeight（Chrome Android 行为）": (
                isinstance(state.get("vvH"), (int, float))
                and state.get("vvH") == state.get("innerH")),
            # ---- F-46：Android 控件字体为 Roboto（非宿主 Arial）----
            "控件字体族为 Roboto（真机 Chrome Android 口径）": (
                "Roboto" in (state.get("uaFormStyles") or {})
                    .get("select", {}).get("fontFamily", "")),
            # F-163：`document.fonts.check()` 不具备字体存在性判别力；
            # 以 FontFace(local()) 加载后实际 Latin 字形宽度为准。宿主
            # macOS 专有族即便返回 loaded，也只能落到无字形占位 face，
            # 不得改变 Android 泛型 monospace 基线。
            "字体：FontFace(local()) 不暴露宿主 Apple 字体（F-163）": (
                isinstance(state.get("fontLocal"), list)
                and len(state["fontLocal"]) >= 4
                and all(x.get("widthMatches") is True
                        for x in state["fontLocal"][:4])),
            # ---- F-54：无手势 AudioContext 为 suspended ----
            "AudioContext 无手势时为 suspended（Chrome Android 自动播放策略）": (
                state.get("acStateNoGesture") == "suspended"),
            "Web Bluetooth 存在（Chrome Android 支持）": state["hasBluetooth"] is True,
            "Web MIDI 存在（Chrome Android 支持）": state["hasMidiAccess"] is True,
            "performance.memory 存在（Chrome 非标准扩展，Android 亦有）": (
                state["hasPerfMemory"] is True),
            "无 GestureEvent/ongesturestart（Chromium 无 WebKit 手势面）": (
                state["hasGestureEvent"] is False and state["hasGestureHandler"] is False),
            "connection 存在（Chrome Android 特性）": state["hasConnection"] is True,
            "connection.type == 'wifi'（仅 Android 实现；桌面内核无该属性）": (
                state["connTypeIn"] is True and state["connType"] == "wifi"),
            "Worker（页面）：connection.type == 'wifi'": wk_main.get("connType") == "wifi",
            "Worker（跨域 iframe）：connection.type == 'wifi'": fr_worker.get("connType") == "wifi",
            # ---- P2-6：downlinkMax 值域 + ontypechange 空实现 ----
            "connection.downlinkMax == 1300（LTE 档，非 Infinity）": (
                state.get("connDownlinkMax") == 1300
                and state.get("connDownlinkMaxType") == "number"),
            "connection.ontypechange 存在且默认 null": (
                state.get("connOnTypeIn") is True and state.get("connOnTypeDefault") is None),
            "ontypechange 为 get/set 访问器（与 onchange 同形）": (
                isinstance(state.get("connOnTypeDesc"), dict)
                and state["connOnTypeDesc"].get("get") is True
                and state["connOnTypeDesc"].get("set") is True
                and state["connOnTypeDesc"].get("enum") is True
                and state["connOnTypeDesc"].get("cfg") is True),
            "ontypechange 赋值回环 + 置 null": state.get("connOnTypeRoundTrip") is True,
            "Worker（页面）：downlinkMax == 1300": wk_main.get("connDlMax") == 1300,
            "Worker（页面）：ontypechange 存在且为 null": wk_main.get("connOnType") == "null",
            # ---- P1-3：Android 只校准 HEVC（hvc1 有、hev1 无），ogg/webm 保持内核原生 ----
            "canPlayType：hvc1 == 'probably'": (state.get("canPlay") or {}).get("hvc1") == "probably",
            "canPlayType：hev1 == ''": (state.get("canPlay") or {}).get("hev1") == "",
            "canPlayType：原生外观 + 坏 receiver 抛 TypeError": (
                (state.get("canPlay") or {}).get("native") is True
                and (state.get("canPlay") or {}).get("length") == 1
                and (state.get("canPlay") or {}).get("illegal") == "TypeError"),
            # ---- P2-1：WebGL 扩展集剔除桌面专属项（Android 保留 disjoint_timer）----
            "WebGL：S3TC/BPTC/polygon_mode 缺席": (
                (state.get("webglSurface") or {}).get("getExtS3tc") is None
                and not any(re.search(r"s3tc|bptc|polygon_mode", x, re.I)
                            for x in ((state.get("webglSurface") or {}).get("exts") or []))),
            "WebGL：getExtension 大小写不敏感同样返回 null": (
                (state.get("webglSurface") or {}).get("getExtCaseInsensitive") is None),
            "WebGL：移动纹理扩展保留（ASTC/ETC）": (
                (state.get("webglSurface") or {}).get("getExtAstc") is True),
            "WebGL：Android 保留 EXT_disjoint_timer_query": any(
                re.search(r"disjoint_timer_query", x, re.I)
                for x in ((state.get("webglSurface") or {}).get("exts") or [])),
            "WebGL：扩展数 ≤ 30（桌面宿主 39）": (
                ((state.get("webglSurface") or {}).get("extCount") or 99) <= 30),
            "WebGL：MAX_* 为移动档且未知枚举仍为 null": (
                (state.get("webglSurface") or {}).get("limits", {}).get("MAX_TEXTURE_SIZE") == 16384
                and (state.get("webglSurface") or {}).get("limits", {}).get("MAX_VIEWPORT_DIMS") == [16384, 16384]
                and (state.get("webglSurface") or {}).get("unknownEnum") is None),
            "WebGL：getParameter 原生形态 + 坏 receiver 抛 TypeError": (
                (state.get("webglSurface") or {}).get("getParamLength") == 1
                and (state.get("webglSurface") or {}).get("getExtListLength") == 0
                and (state.get("webglSurface") or {}).get("badReceiver") == "TypeError"),
            "WebGL2：同样剔除 S3TC": (
                (state.get("webglSurface") or {}).get("gl2HasS3tc") is False),
            "Worker（页面）：WebGL 渲染器 == 主文档（OffscreenCanvas 同口径）": (
                isinstance(wk_main.get("glRenderer"), list)
                and wk_main["glRenderer"] == [gl.get("vendor"), gl.get("renderer")]),
            "Worker（跨域 iframe）：WebGL 渲染器 == 主文档": (
                isinstance(fr_worker.get("glRenderer"), list)
                and fr_worker["glRenderer"] == [gl.get("vendor"), gl.get("renderer")]),
            "Worker（页面）：WebGL 扩展集与主文档同口径（无 S3TC/BPTC）": (
                isinstance(wk_main.get("glExt"), dict)
                and wk_main["glExt"].get("s3tc") is False
                and wk_main["glExt"].get("bptc") is False
                and wk_main["glExt"].get("count") == (state.get("webglSurface") or {}).get("extCount")),
            "Worker（跨域 iframe）：WebGL 扩展集同口径": (
                isinstance(fr_worker.get("glExt"), dict)
                and fr_worker["glExt"].get("s3tc") is False
                and fr_worker["glExt"].get("bptc") is False),
            "standalone 不存在（iOS 专有属性）": state["hasStandalone"] is False,
            "竞态：首文档 UA-CH/内存已注入": bool(probe.get("hasUaData"))
                and probe.get("memory") == mem_class,
            "userAgentData 无 own property": (
                (state.get("integrity") or {}).get("uaDataOwnProps")) == [],
            "deviceMemory getter 原生": (
                (state.get("integrity") or {}).get("deviceMemoryGetterNative")) is True,
            "跨域 iframe：UA-CH platform/mobile == 指纹": (
                fr.get("uaP") == (ua_ch or {}).get("platform")
                and fr.get("uaMobile") is True),
            "Worker（页面）：UA-CH platform == Android": (
                wk_main.get("uaP") == (ua_ch or {}).get("platform")),
            "Worker（页面）：deviceMemory == 内存桶": (
                wk_main.get("devMem") == state.get("deviceMemory")),
            "Worker（跨域 iframe）：UA-CH platform == Android": (
                fr_worker.get("uaP") == (ua_ch or {}).get("platform")),
            # ---- Accept-CH：站点声明后回送高熵头（真机 Chrome 行为）----
            "Accept-CH：首个文档仅低熵三头（无高熵）": (
                "sec-ch-ua" in ac_first and "sec-ch-ua-model" not in ac_first),
            # ---- Accept-Language 与 navigator.languages 同构 ----
            # 内核的 setUserAgentOverride.acceptLanguage 只发裸单值（CDP 把
            # `en-US,en;q=0.9` 归一成 `en-US`），而真机 Chrome 发 q 权重列表、
            # 与 navigator.languages 逐段对应。HTTP 侧与 JS 侧在同一份语言
            # 列表上自相矛盾时，BrowserScan 的 isLanguageCorrect
            # （uaLang/headerLang/intlLang 三路对拍）直接判 -10%。
            "Accept-Language：与 navigator.languages 同构（非裸单值）": (
                _accept_language_matches(ac_first.get("accept-language"),
                                         nav.get("languages"))),
            "Accept-CH：声明后同源请求补齐高熵头": (
                ac_second.get("sec-ch-ua-model") == f'"{ua_ch.get("model") or ""}"'
                and ac_second.get("sec-ch-ua-platform-version") == f'"{ua_ch.get("platformVersion") or ""}"'
                and ac_second.get("sec-ch-ua-arch") == '""'
                and ac_second.get("sec-ch-ua-bitness") == '""'
                and ac_second.get("sec-ch-ua-wow64") == "?0"),
            "Accept-CH：fullVersion/全版本列表 == 指纹": (
                ac_second.get("sec-ch-ua-full-version") == f'"{ua_ch.get("fullVersion") or ""}"'
                and ac_second.get("sec-ch-ua-full-version-list") == ", ".join(
                    f'"{b["brand"]}";v="{b["version"]}"'
                    for b in (ua_ch.get("fullVersionList") or []))),
            # ---- Client Hints 的非 UA 高熵面：网络层宿主值必须与 JS/CDP
            #      移动规格一致（桌面默认常见 DPR=2、Device-Memory=16）。 ----
            "Accept-CH：DPR/内存/视口头与移动规格一致": (
                ac_second.get("dpr") == str(dpr).rstrip("0").rstrip(".")
                and ac_second.get("sec-ch-dpr") == str(dpr).rstrip("0").rstrip(".")
                and ac_second.get("device-memory") == str(mem_class)
                and ac_second.get("sec-ch-device-memory") == str(mem_class)
                and ac_second.get("viewport-width") == str(state.get("innerW"))
                and ac_second.get("sec-ch-viewport-width") == str(state.get("innerW"))
                and ac_second.get("viewport-height") == str(state.get("innerH"))
                and ac_second.get("sec-ch-viewport-height") == str(state.get("innerH"))),
            "Accept-CH：低熵三头与 UA 在回送中保持": (
                ac_second.get("sec-ch-ua") == sec_ch_headers(ua_ch or {}).get("Sec-CH-UA")
                and ac_second.get("sec-ch-ua-mobile") == "?1"
                and ac_second.get("sec-ch-ua-platform") == f'"{ua_ch.get("platform") or "Android"}"'
                and ac_second.get("user-agent") == nav["userAgent"]),
            # ---- WebGPU：适配器信息（口径与注入规格同源；非宿主 apple）----
            "WebGPU：适配器 vendor == 规格（非宿主 apple）": (
                wg.get("hasGpu") is True and wg.get("vendor") == _wg_expect.get("vendor")),
            "WebGPU：architecture == Dawn 代际口径（跨 API 一致）": (
                wg.get("architecture") == _wg_expect.get("architecture")),
            "WebGPU：GPUAdapterInfo 原型链/空 device/description 保持原生形态": (
                wg.get("protoOk") is True and wg.get("device") == ""
                and wg.get("description") == ""),
            # ---- 媒体设备枚举（真机 Android Chrome 前后双摄）----
            "媒体设备：videoinput == 2（前后摄）、audioinput/audiooutput 各 1": (
                media_counts.get("videoinput") == 2
                and media_counts.get("audioinput") == 1
                and media_counts.get("audiooutput") == 1),
            "媒体设备：未授权时 label/deviceId/groupId 全空 + instanceof 成立": (
                (media_state or {}).get("allMasked") is True
                and (media_state or {}).get("protoOk") is True),
            # ---- 传感器面：真机 Android 持续数值事件流（桌面内核只有 null 哨兵）----
            "传感器：devicemotion 连续数值流（60Hz 级）": (
                sensor_counts.get("motionNumeric", 0) >= 30),
            # P2-10：读数刷新率 60Hz。deviceorientation 按「读数变化」派发，
            # 1.5s 观测窗内 20Hz 约 30 条、60Hz 约 90 条；但事件循环偶发停顿
            # 与内核按帧合并会成片丢事件（实测同一实现 58~68 条），所以计数
            # 只做「明显高于 20Hz」的下限，采样周期由下一条断言按中位数锁。
            "传感器：读数刷新率明显高于 20Hz（orientation 1.5s ≥ 45 条）": (
                sensor_counts.get("orientationNumeric", 0) >= 45),
            # 事件条数会被内核按帧合并、也会被偶发的长停顿拉低，单看计数
            # 分辨不出「40Hz 稳定」和「60Hz 带停顿」。中位数直接量采样周期：
            # 20Hz 档 ≈ 50ms，60Hz 档 ≈ 16.7ms（抖动 ±20% 后 13~20ms）。
            "传感器：读数间隔中位数落在 60Hz 档（≤ 20ms）": (
                0 < (sensor_state.get("orientationGaps") or {}).get("median", 999) <= 20),
            "传感器：无全 null 哨兵事件（桌面内核无传感器特征）": (
                sensor_counts.get("motion", 0) == sensor_counts.get("motionNumeric", 0)),
            "传感器：事件可信（isTrusted）且 interval 合理": (
                last_motion.get("trusted") is True
                and 0 < (last_motion.get("interval") or 0) <= 100),
            "传感器：重力矢量量级 ≈ 9.8 m/s²（手持姿态）": (
                aig_mag is not None and 9.2 <= aig_mag <= 10.1),
            "传感器：线性加速度量级合理（去重力 |a| ≤ 2）": (
                lin_mag is not None and lin_mag <= 2.0),
            "传感器：角速度近似静止（|ω| ≤ 5 deg/s）": (
                gyro_mag is not None and gyro_mag <= 5.0),
            "传感器：重力矢量与 deviceorientation 自洽（交叉校验）": (
                gravity_delta is not None and gravity_delta <= 0.35),
            "传感器：deviceorientation 事件流且 absolute == false": (
                sensor_counts.get("orientationNumeric", 0) >= 10
                and last_do.get("abs") is False),
            "传感器：deviceorientationabsolute 事件流且 absolute == true": (
                sensor_counts.get("orientationAbsoluteNumeric", 0) >= 10
                and last_doa.get("abs") is True),
            # Chromium 152 added the static sensor permission methods on Android
            # (Chromium 148 did not). Keep this check engine-aware instead of
            # pinning the verifier to the legacy 148 behaviour: a profile can
            # legitimately run either kernel while the UA/feature set remains
            # self-consistent.
            "传感器：requestPermission 与 Chromium 版本一致": (
                (
                    (
                        browser_major >= 152
                        and rp.get("motion") == "function"
                        and rp.get("orientation") == "function"
                    )
                    or (
                        browser_major < 152
                        and rp.get("motion") == "undefined"
                        and rp.get("orientation") == "undefined"
                    )
                ) if is_android else True),
            "传感器：跨域 iframe（OOPIF，已委托 allow）内 devicemotion 同样有流": (
                int(fr.get("dm") or 0) >= 20),
            # ---- 引擎面锁定：Android 保持 Chromium 口径（防误删/防误补）----
            "引擎面：标准全屏 API 保留（Chrome Android 口径）": (
                eng.get("fsRequestType") == "function"
                and eng.get("fsEnabledType") == "boolean"
                and eng.get("fsElementInDoc") is True
                and eng.get("fsHandlerInDoc") is True),
            "引擎面：无 webkit 视频全屏家族（Chromium 口径）": (
                eng.get("videoEnterType") == "undefined"
                and eng.get("videoSupportsType") == "ABSENT"),
            "引擎面：无 WebKit 专属 CSS 面（touch-callout/overflow-scrolling 均 false）": (
                eng.get("cssTouchCalloutTwoArg") is False
                and eng.get("cssOscTwoArg") is False
                and eng.get("tcInStyle") is False
                and eng.get("oscInStyle") is False),
            "引擎面：传感器构造器可构造（Chromium 口径）": (
                eng.get("dmeCtorThrows") == "ok" and eng.get("doeCtorThrows") == "ok"),
            "引擎面：absolute 保留 + 无 webkitCompassHeading（Chromium 口径）": (
                eng.get("absoluteInProto") is True and eng.get("compassHeadingIn") is False),
            "引擎面：无 WebKit legacy 传感器链（createEvent → init 不可用）": (
                eng.get("legacyDOEChain") is None
                or str(eng.get("legacyDOEChain")).startswith("throw:")),
            # ---- Safari 全局面（item 13）在 Android 必须缺席（Blink 口径）----
            "引擎面：无 WebKitPoint / convertPoint / webkitCancelRequestAnimationFrame":
                (eng.get("wkp") is None
                 and eng.get("conv", {}).get("present") is False
                 and eng.get("conv", {}).get("crafType") == "undefined"),
            "引擎面：无 WebKitNamespace 家族接口对象": (
                ns.get("WN") is None and ns.get("UH") is None and ns.get("UM") is None
                and ns.get("wkType") == "undefined"),
            # ---- 平台 API 差集（桌面独有面收敛；BCD chrome_android=false）----
            "平台API：桌面独有面缺席（EyeDropper/queryLocalFonts/documentPiP/launchQueue/FileSystemObserver）": (
                all((plat.get("win") or {}).get(n) == ["undefined", False]
                    for n in ("EyeDropper", "FileSystemObserver", "queryLocalFonts",
                              "documentPictureInPicture", "launchQueue"))),
            "平台API：Android 真机存在面保持（传感器家族）": (
                all((plat.get("win") or {}).get(n) == ["function", True]
                    for n in ("Sensor", "SensorErrorEvent", "Accelerometer", "Gyroscope",
                              "LinearAccelerationSensor", "GravitySensor",
                              "AbsoluteOrientationSensor", "RelativeOrientationSensor"))),
            "平台API：Android 真机存在面保持（Chromium 专有族与 FSA 选择器）": (
                all((plat.get("win") or {}).get(n) == ["function", True]
                    for n in ("IdleDetector", "WebSocketStream", "ImageDecoder",
                              "OTPCredential", "Ink", "MediaStreamTrackGenerator",
                              "Fence", "HTMLFencedFrameElement",
                              "showSaveFilePicker", "showDirectoryPicker"))
                and (plat.get("win") or {}).get("sharedStorage") == ["object", True]
                and (plat.get("win") or {}).get("Scheduler") == ["function", True]
                and (plat.get("win") or {}).get("scheduler") == ["object", True]
                and (plat.get("doc") or {}).get("browsingTopics") == ["function", True]
                and all((plat.get("nav") or {}).get(n) == ["function", True]
                        for n in ("runAdAuction", "joinAdInterestGroup",
                                  "leaveAdInterestGroup", "deprecatedReplaceInURN",
                                  "updateAdInterestGroups"))
                and all((plat.get("nav") or {}).get(n) == ["object", True]
                        for n in ("xr", "virtualKeyboard", "ink"))
                and (plat.get("nav") or {}).get("protectedAudience") == ["object", True]),
            # F-50 反向项：真机 Chrome Android **确实有** Window Management 族。
            # 依据：WPT chrome_android 159（2026-11-08）"getScreenDetails() is
            # present" PASS；stable 153 的 /screen-details/ 三个文件全 PASS。
            # chromestatus 该 feature 的 android 字段为 null 不是反证——它只记
            # 「有没有开过 Android 专项发布」，不代表 Blink 没编译该模块：
            # modules/BUILD.gn:143 无条件收录 screen_details，两个 IDL 都只有
            # [SecureContext]、没有 RuntimeEnabled 门控。
            # 断言方向：仿真比真机**窄**是不可接受的（台账 §74 第 6 条：反过来
            # 才行）。真机有而仿真没有 = 我们凭空造出一次「真机不会失败的失败」，
            # 检测方一测就露。故这一族必须可用。
            "平台API：Android getScreenDetails 族可用（与真机 Chrome 同宽）": (
                all((plat.get("win") or {}).get(n) == ["function", True]
                    for n in ("getScreenDetails", "ScreenDetails", "ScreenDetailed"))),
            "平台API：Worker 侧同名差集（FileSystemObserver 缺席、其余保持）": (
                (wk_main.get("platW") or {}).get("FileSystemObserver") == "undefined"
                and all((wk_main.get("platW") or {}).get(n) == "function"
                        for n in ("IdleDetector", "WebSocketStream", "ImageDecoder",
                                  "Scheduler", "VideoDecoder", "BarcodeDetector",
                                  "URLPattern", "WebGL2RenderingContext"))
                and (wk_main.get("platW") or {}).get("scheduler") == "object"),
            "平台API：跨域 iframe Worker 同口径": (
                (fr_worker.get("platW") or {}).get("FileSystemObserver") == "undefined"
                and (fr_worker.get("platW") or {}).get("IdleDetector") == "function"),
            # WebKit 媒体面（AirPlay/EME 前缀面）是 Safari 专有，Android Chrome
            # 全无——不得因为 iOS 目标的补丁而误挂到 Android 上。
            "媒体面：WebKit 媒体面在 Android 上全缺席（未误伤）": (
                (med.get("picker") or [None, None, None])[0] == "undefined"
                and (med.get("picker") or [None, None, None])[2] is None
                and (med.get("setKeys") or [None, None, None])[0] == "undefined"
                and (med.get("wireless") or [None, None])[0] == "undefined"
                and (med.get("keys") or [None, None])[0] == "undefined"
                and med.get("presMode") is None
                and med.get("availCtor") is None and med.get("mk") is None
                and med.get("sessionProto") is None and med.get("errCodes") is None
                and all(v == "undefined"
                        for v in (wk_main.get("mediaW") or {}).values())),
            # document.createTouch 是 WebKit 专有工厂，Android Chrome 全无——
            # 且不得因为 iOS 目标的补丁把 Touch 表面改成 WebKit 口径。
            "触控工厂：Android 无 createTouch / createTouchList（未误伤）": (
                eng_tf.get("ct") == "undefined"
                and eng_tf.get("ctl") == "undefined"
                and "force" in (eng_tf.get("touchProto") or [])
                and "webkitForce" not in (eng_tf.get("touchProto") or [])),
            # Android Chrome 从不暴露安全区：显示开孔不换算成 env()，
            # cover 页面同样是 0——「声明 Android 却带安全区」反而穿帮
            "安全区：Android 恒为 0（cover 页面亦然，与真机 Chrome 一致）": (
                sa_cover.get("viewportFitCover") is True
                and sa_cover.get("top") == "0px"
                and sa_cover.get("bottom") == "0px"
                and sa_plain.get("top") == "0px"),
            # Worker 补建表只服务 iOS（WebKit Worker 面）；Android Chrome 的
            # Worker 里这些接口本就不存在，误挂会反向穿帮。WebCodecs 四件套 /
            # NavigationPreloadManager / CSSSkewX / FontFaceSet 是 Chromium
            # Worker 原生就有的（实测 fp-chromium 152 与 Chrome 156 的 Worker
            # 作用域均报 function），不在断言范围内。
            "Worker：iOS 补建面在 Android 上全缺席（未误伤）": (
                all((wk_main.get("wkAdd") or {}).get(n) == "undefined"
                    for n in ("CSSUnitValue", "CSSMathSum",
                              "CSSTransformValue", "CSSStyleValue",
                              "ManagedMediaSource", "MediaStreamTrack", "Report",
                              "StylePropertyMapReadOnly", "BufferedChangeEvent",
                              "VideoTrackGenerator", "CSSTransformComponent",
                              "ServiceWorker", "ServiceWorkerContainer"))
                and len(wk_main.get("wkAdd") or {}) == 21),
            "Worker：WorkerNavigator 未被裁剪（Chromium 面保留）": (
                isinstance(wk_main.get("wkNav"), list)
                and "connection" in wk_main["wkNav"]
                and "deviceMemory" in wk_main["wkNav"]
                and "globalPrivacyControl" not in wk_main["wkNav"]),
        })
    else:
        is_ios_chrome = extra.get("browser") == "chrome_ios"
        # F-73：版本门控后的保留面随 profile 的 iOS 版本变化——断言必须
        # 用同一份门控表推导期望，不能写死「真机存在」。
        _ios_ver = _parse_ios_version(extra.get("osVersion")) or (0,)
        _ios_at_least = lambda major, minor=0: _ios_ver >= (major, minor)
        # CSS.supports / CSSOM 的 WebKit 属性也随 iOS 版本落地。保持这些
        # 派生值与注入器的 ``_CSS_MIN_VERSIONS`` 同源，避免低版本档案
        # （尤其 iOS 15/16/17）被验证器误判成「实现缺陷」。
        _css_margin = _ios_at_least(16, 4)
        _css_backdrop = _ios_at_least(18)
        _css_autospace = _ios_at_least(18, 4)
        _audio_session = _ios_at_least(16, 4)
        _report_iface = _ios_at_least(16, 4)
        # ---- F-133 延伸：走 repair 的接口，构造文案的 WebKit 口径 ----
        # 内核把 WebCodecs 四个与 NavigationPreloadManager 留到 Worker 首脚本
        # 开始才装到全局上，暂停态补丁读不到（typeof 恒为 undefined），所以
        # Worker 侧的接管在插桩断点那一层（_WORKER_LATE_TEMPLATE 的 ctorMsg）。
        # 期望串按 /tmp/fb152s 的 WebKit 26.5 实测：args 档无参抛
        # `Not enough arguments`，illegal 档抛裸 `Illegal constructor`，
        # FontFaceSet 是混合体（不带 new 走 args 文案）。采集端把文案截到 24
        # 字符，Blink 的长句 `Failed to construct 'X': …` 因此一眼可辨。
        _CTOR_WANT = {
            "AudioDecoder": ("throw:TypeError:Not enough arguments",
                             "throw:TypeError:Constructor requires 'ne", 1),
            "AudioEncoder": ("throw:TypeError:Not enough arguments",
                             "throw:TypeError:Constructor requires 'ne", 1),
            "VideoDecoder": ("throw:TypeError:Not enough arguments",
                             "throw:TypeError:Constructor requires 'ne", 1),
            "VideoEncoder": ("throw:TypeError:Not enough arguments",
                             "throw:TypeError:Constructor requires 'ne", 1),
            "NavigationPreloadManager": ("throw:TypeError:Illegal constructor",
                                         "throw:TypeError:Illegal constructor", 0),
            "FontFaceSet": ("throw:TypeError:Illegal constructor",
                            "throw:TypeError:Constructor requires 'ne", 1),
        }
        _CTOR_GATE26 = ("AudioDecoder", "AudioEncoder")

        def _ctor_rows_ok(rows):
            """rows：某作用域采集到的 {name: {len, ctor, noNew[, ctorSame]}}。
            门控名在低版本档应整族缺席（删除段已生效），此时不查文案。"""
            if not isinstance(rows, dict):
                return False
            for name, want in _CTOR_WANT.items():
                got = rows.get(name)
                if name in _CTOR_GATE26 and not _ios_at_least(26):
                    if isinstance(got, dict):
                        return False
                    continue
                if not isinstance(got, dict):
                    return False
                if (got.get("ctor"), got.get("noNew"), got.get("len")) != want:
                    return False
                if got.get("ctorSame") is False:
                    return False
            return True

        # ---- 第六十一轮：WebCodecs 成员级异常文案（F-132 / F-147 同源）----
        # 期望串逐条来自 /tmp/fb152s 的 WebKit 26.5 实测（mcmat/mcmat2/mcmat3/
        # mcmat4 + wcmem 四张表），不是照着规格书写的：接收者优先于 arity，
        # arity 优先于字典转换；flush 不在覆盖名单内（两侧 `flush.call({})`
        # 都同步返回 Promise，包一层反而造出新差异）；重载别名键
        # （configure:1 / decode:1 / encode:1）在 WebKit 44 个原型上零命中。
        _WC_MEM_IFACES = {
            "VideoDecoder": ("decode", "chunk", "EncodedVideoChunk"),
            "AudioDecoder": ("decode", "chunk", "EncodedAudioChunk"),
            "VideoEncoder": ("encode", "frame", "VideoFrame"),
            "AudioEncoder": ("encode", "data", "AudioData"),
        }
        _WC_MEM_GATE26 = ("AudioDecoder", "AudioEncoder")

        def _wc_mem_want(name):
            take, arg, of = _WC_MEM_IFACES[name]
            return {
                "colon": False,
                "stateRecv": f"T|TypeError|The {name}.state getter can only "
                             f"be used on instances of {name}",
                "cfgRecv": f"T|TypeError|Can only call {name}.configure on "
                           f"instances of {name}",
                "cfgNoArgs": "T|TypeError|Not enough arguments",
                "cfgPrim": "T|TypeError|Type error",
                "cfgEmpty": f"T|TypeError|Member WebCodecs{name}Config.codec "
                            f"is required and must be an instance of DOMString",
                "takeRecv": f"T|TypeError|Can only call {name}.{take} on "
                            f"instances of {name}",
                "takeNoArgs": "T|TypeError|Not enough arguments",
                "takePrim": f"T|TypeError|Argument 1 ('{arg}') to {name}.{take} "
                            f"must be an instance of WebCodecs{of}",
                "closeRecv": f"T|TypeError|Can only call {name}.close on "
                             f"instances of {name}",
                "flushRecv": "ok",
                "okCfg": "ok",
            }

        def _wc_mem_rows_ok(rows):
            """rows：某作用域采集到的 {name: {...}|"absent"}，见 wcMem/wkMem。"""
            if not isinstance(rows, dict):
                return False
            for name in _WC_MEM_IFACES:
                got = rows.get(name)
                if name in _WC_MEM_GATE26 and not _ios_at_least(26):
                    if got != "absent":
                        return False
                    continue
                if got != _wc_mem_want(name):
                    return False
            return True

        # ---- 第六十二轮：构造器 init 字典（F-202）与闭合/未配置态（F-203）----
        # 期望串同样逐条来自 WebKit 26.5 实测（/tmp/fb152s/mcinit6.py，108 行
        # 全表 + 8 行 flush 异步拒绝）。三条最容易写错的规则都在这张表里：
        #   · 字典成员按声明**逆序**转换 → outBad（{output:1}）报的是 error 缺失；
        #   · null/undefined 是空字典，不是类型错误 → 与 {} 同一句；
        #   · decode/encode 在闭合态也报「未配置」，configure 才报「已闭合」。
        _WC_INIT_OUTCB = {
            "VideoDecoder": "WebCodecsVideoFrameOutputCallback",
            "AudioDecoder": "WebCodecsAudioDataOutputCallback",
            "VideoEncoder": "WebCodecsEncodedVideoChunkOutputCallback",
            "AudioEncoder": "WebCodecsEncodedAudioChunkOutputCallback",
        }

        def _wc_init_want(name):
            err_req = (f"T|TypeError|Member WebCodecs{name}Init.error is required "
                       f"and must be an instance of WebCodecsErrorCallback")
            out_req = (f"T|TypeError|Member WebCodecs{name}Init.output is required "
                       f"and must be an instance of {_WC_INIT_OUTCB[name]}")
            return {
                "noArgs": "T|TypeError|Not enough arguments",
                "prim": "T|TypeError|Type error",
                "nul": err_req,
                "empty": err_req,
                "outBad": err_req,
                "errBad": "T|TypeError|Type error",
                "outUndef": out_req,
                "getter": "T|Error|boom",
                "freshTake": f"T|InvalidStateError|{name} is not configured",
                "okCfg": "ok",
                "closedCfg": f"T|InvalidStateError|{name} is closed",
                "closedTake": f"T|InvalidStateError|{name} is not configured",
                "closedReset": f"T|InvalidStateError|{name} is closed",
                "closedClose": f"T|InvalidStateError|{name} is closed",
                "flushFresh": f"InvalidStateError|{name} is not configured",
                "flushClosed": f"InvalidStateError|{name} is not configured",
            }

        def _wc_init_rows_ok(rows, sync_only=False):
            """rows：某作用域采集到的 {name: {...}|"absent"}，见 wcInit/wkInit。
            sync_only：Worker 采集器同步，拿不到 flush 的异步拒绝，去掉那两行。"""
            if not isinstance(rows, dict):
                return False
            for name in _WC_MEM_IFACES:
                want = dict(_wc_init_want(name))
                if sync_only:
                    want.pop("flushFresh")
                    want.pop("flushClosed")
                got = rows.get(name)
                if name in _WC_MEM_GATE26 and not _ios_at_least(26):
                    if got != "absent":
                        return False
                    continue
                if got != want:
                    return False
            return True

        def _wc_flush_rows_ok(rows):
            """rows：wkFlush 平表 {"<iface>.fresh"|"<iface>.closed": "name|msg"}。
            flush 的两句只在 promise 拒绝里，走 __wcFlushP 通道回传。"""
            if not isinstance(rows, dict):
                return False
            for name in _WC_MEM_IFACES:
                if name in _WC_MEM_GATE26 and not _ios_at_least(26):
                    if rows.get(name) != "absent":
                        return False
                    continue
                want = f"InvalidStateError|{name} is not configured"
                for key in (f"{name}.fresh", f"{name}.closed"):
                    if rows.get(key) != want:
                        return False
            return True

        # 第六十三轮（F-202b）：四个数据类构造器的 init 字典文案。整表逐行来自
        # /tmp/fb152s/mcrows.py 在 WebKit 26.5 上的实测；补丁后的 152 与它只差
        # 一行——图像形 VideoFrame 的 format 是 BGRA 还是 RGBA，那是取值差异，
        # 不在文案门禁里（台账 §73 另记）。
        _WC_DATA_ROWS = {
            "EncodedVideoChunk": {
                "noArgs": "T|TypeError|Not enough arguments",
                "prim": "T|TypeError|Type error",
                "nul": "T|TypeError|Member WebCodecsEncodedVideoChunkInit.data "
                       "is required and must be an instance of "
                       "(ArrayBufferView or ArrayBuffer)",
                "empty": "T|TypeError|Member WebCodecsEncodedVideoChunkInit.data "
                         "is required and must be an instance of "
                         "(ArrayBufferView or ArrayBuffer)",
                "typeBad": "T|TypeError|Type error",
                "dataBad": "T|TypeError|Type error",
                # WebKit 的 chunk timestamp 可选、缺了取 0；Blink 必填。
                "tsMissing": "0",
                "durNeg": "T|TypeError|Value -1 is outside the range "
                          "[0, 9007199254740991]",
                "durNaN": "T|TypeError|Value NaN is outside the range "
                          "[0, 9007199254740991]",
                "tsInf": "T|TypeError|Value Infinity is outside the range "
                         "[-9007199254740991, 9007199254740991]",
                "getter": "T|Error|boom",
                "noNew": "T|TypeError|Constructor requires 'new' operator",
                "valid": "key,0,1,256",
            },
            "EncodedAudioChunk": {
                "noArgs": "T|TypeError|Not enough arguments",
                "prim": "T|TypeError|Type error",
                "nul": "T|TypeError|Member WebCodecsEncodedAudioChunkInit.data "
                       "is required and must be an instance of "
                       "(ArrayBufferView or ArrayBuffer)",
                "empty": "T|TypeError|Member WebCodecsEncodedAudioChunkInit.data "
                         "is required and must be an instance of "
                         "(ArrayBufferView or ArrayBuffer)",
                "typeBad": "T|TypeError|Type error",
                "dataBad": "T|TypeError|Type error",
                "tsMissing": "0",
                "durNeg": "T|TypeError|Value -1 is outside the range "
                          "[0, 9007199254740991]",
                "durNaN": "T|TypeError|Value NaN is outside the range "
                          "[0, 9007199254740991]",
                "tsInf": "T|TypeError|Value Infinity is outside the range "
                         "[-9007199254740991, 9007199254740991]",
                "getter": "T|Error|boom",
                "noNew": "T|TypeError|Constructor requires 'new' operator",
                "valid": "key,0,1,256",
            },
            # AudioData 的字典名没有 WebCodecs 前缀（实测），member 文案也按
            # WebKit 自己的类型名走：sampleRate 是 float，不是 [EnforceRange]。
            "AudioData": {
                "noArgs": "T|TypeError|Not enough arguments",
                "prim": "T|TypeError|Type error",
                "nul": "T|TypeError|Member AudioDataInit.data is required and "
                       "must be an instance of (ArrayBufferView or ArrayBuffer)",
                "empty": "T|TypeError|Member AudioDataInit.data is required and "
                         "must be an instance of (ArrayBufferView or ArrayBuffer)",
                "missFormat": "T|TypeError|Member AudioDataInit.format is required "
                              "and must be an instance of AudioSampleFormat",
                "missSr": "T|TypeError|Member AudioDataInit.sampleRate is required "
                          "and must be an instance of float",
                "missTs": "T|TypeError|Member AudioDataInit.timestamp is required "
                          "and must be an instance of long long",
                "formatBad": "T|TypeError|Type error",
                "dataBad": "T|TypeError|Type error",
                "srNaN": "T|TypeError|The provided value is non-finite",
                "tsInf": "T|TypeError|Value Infinity is outside the range "
                         "[-9007199254740991, 9007199254740991]",
                "ncNeg": "T|TypeError|Value -1 is outside the range "
                         "[0, 4294967295]",
                "nfBig": "T|TypeError|Value 4294967296 is outside the range "
                         "[0, 4294967295]",
                "getter": "T|Error|boom",
                "noNew": "T|TypeError|Constructor requires 'new' operator",
                "valid": "s16,48000,4,1,0,83",
            },
            "VideoFrame": {
                "noArgs": "T|TypeError|Not enough arguments",
                "prim": "T|TypeError|Type error",
                "nul": "T|TypeError|Type error",
                "emptyObj": "T|TypeError|Type error",
                "bufNoInit": "T|TypeError|Type error",
                "bufInitPrim": "T|TypeError|Type error",
                "imgInitPrim": "T|TypeError|Type error",
                "bufEmpty": "[object VideoFrame]",
                "missFormat": "T|TypeError|Member VideoFrameBufferInit.format "
                              "is required and must be an instance of "
                              "VideoPixelFormat",
                "missCw": "T|TypeError|Member VideoFrameBufferInit.codedWidth "
                          "is required and must be an instance of unsigned long",
                "missCh": "T|TypeError|Member VideoFrameBufferInit.codedHeight "
                          "is required and must be an instance of unsigned long",
                "missTs": "T|TypeError|Member VideoFrameBufferInit.timestamp "
                          "is required and must be an instance of long long",
                "formatBad": "T|TypeError|Type error",
                "cwNeg": "T|TypeError|Value -1 is outside the range "
                         "[0, 4294967295]",
                "durNeg": "T|TypeError|Value -1 is outside the range "
                          "[0, 9007199254740991]",
                "tsStr": "T|TypeError|Value NaN is outside the range "
                         "[-9007199254740991, 9007199254740991]",
                "imgNoTs": "T|TypeError|timestamp is not provided",
                "alphaBad": "T|TypeError|Type error",
                "rectBad": "T|TypeError|Type error",
                "getter": "T|Error|boom2",
                "noNew": "T|TypeError|Constructor requires 'new' operator",
                "validBuf": "I420,8,8,0,1000",
                "validImg": "5,10",
            },
        }
        _WC_DATA_GATE26 = ("AudioData", "EncodedAudioChunk")

        def _wc_data_rows_ok(rows):
            """rows：某作用域采集到的 {name: {...}|"absent"}，见 wcData/wkData。
            iOS 26 之前 AudioData / EncodedAudioChunk 整个接口都不存在，那两格
            必须是 absent，而不是「构造器在但文案不对」。"""
            if not isinstance(rows, dict):
                return False
            for name, want in _WC_DATA_ROWS.items():
                got = rows.get(name)
                if name in _WC_DATA_GATE26 and not _ios_at_least(26):
                    if got != "absent":
                        return False
                    continue
                if got != want:
                    return False
            return True

        # F-231①（第九十三轮）：configure 的能力判定跟 isConfigSupported 同表，
        # 但失败是异步的——同步返回时 state 已是 configured，下一个任务才报
        # NotSupportedError 并关实例。整表来自 /tmp/wcacc/js_gatecfg.js 在
        # WebKit 26.5 上的实测（/tmp/wcacc/gatecfg_wk.out）。`Not supported`
        # 那两句是 vp8.0 / vp80 legacy 拼写的真实文案，与 `Codec is not
        # supported` 不是同一句，别合并。
        _WC_CFG_ROWS = {
            "av01.0.04M.08":
                "st0=configured,st=closed,err=NotSupportedError|Codec is not supported",
            "vp8.0":
                "st0=configured,st=closed,err=NotSupportedError|Not supported",
            "vp80":
                "st0=configured,st=closed,err=NotSupportedError|Not supported",
            "VP8":
                "st0=configured,st=closed,err=NotSupportedError|Codec is not supported",
            "vp09.01":
                "st0=configured,st=closed,err=NotSupportedError|Codec is not supported",
            "vp09.00.10.08": "st0=configured,st=configured",
            "e_av01.0.04M.08":
                "st0=configured,st=closed,err=NotSupportedError|Codec is not supported",
            "e_vp8.0":
                "st0=configured,st=closed,err=NotSupportedError|Not supported",
            "e_vp80":
                "st0=configured,st=closed,err=NotSupportedError|Not supported",
            "e_VP8":
                "st0=configured,st=closed,err=NotSupportedError|Codec is not supported",
            "e_vp8": "st0=configured,st=configured",
            "vp8": "st0=configured,st=configured",
        }

        _WC_CFG_DEC_ROWS = (
            "av01.0.04M.08", "vp8.0", "vp80", "VP8", "vp09.01",
            "vp09.00.10.08", "vp8")

        # 合成成功支（AudioDecoder 带 description 的那批）。16.4 起 AudioDecoder
        # 就有，但 26.x 之外没实测，按「出现即比」处理（与 VideoEncoder 同口径）。
        _WC_CFG_SYNTH_ROWS = {
            "ad_aacD": "st0=configured,st=configured",
            "ad_aacD_dec":
                "st0=configured,st=closed,"
                "err=EncodingError|InternalAudioDecoderCocoa decoding failed",
            "ad_flacD": "st0=configured,st=configured",
            "ad_flacD_dec":
                "st0=configured,st=closed,"
                "err=EncodingError|InternalAudioDecoderCocoa decoding failed",
            "ad_vorbD": "st0=configured,st=configured",
            "ad_vorbD_dec": "st0=configured,st=configured",
            "ad_opusD": "st0=configured,st=configured",
            "ad_alawD_dec": "st0=configured,st=configured",
            "ad_pcmOdd": "st0=configured,st=configured",
            # 空 description 是同步 TypeError，走的是既有转换层（不是合成支）。
            "ad_pcmD": "sync:TypeError|Config is not valid",
        }

        def _wc_cfg_rows_ok(rows, worker=False):
            """rows：wcCfg / wk 侧 wcCfg 采集结果。VideoDecoder 六行 + vp8
            全版本都要比；其余两族（VideoEncoder 四行、AudioDecoder 合成支）
            在 26.x 之外没有实测口径，只要求「出现即与表一致」。"""
            if not isinstance(rows, dict):
                return False
            for name in _WC_CFG_DEC_ROWS:
                if rows.get(name) != _WC_CFG_ROWS[name]:
                    return False
            for name in _WC_CFG_ROWS:
                if name in _WC_CFG_DEC_ROWS or name not in rows:
                    continue
                if rows[name] != _WC_CFG_ROWS[name]:
                    return False
            for name, want in _WC_CFG_SYNTH_ROWS.items():
                if name in rows and rows[name] != want:
                    return False
            return True

        # 第六十四轮（F-205）：数据类构造器过了「转换层」之后的**有效性**文案。
        # 整表逐行来自套件里 wcVal 采集器本身——/tmp/fb152s/mcvalrows2.py 把那段
        # JS 原样抠出来在 WebKit 26.5 上量，74 行与打了补丁的 152 逐字一致。
        # 单边接受的行不进表（sampleRate 的 3000..768000 区间、NV12 的奇数尺寸
        # 是接受域差，翻了我们也造不出实例），台账 §74 记数。
        _WC_VAL_ROWS = {
            "Ad": {
                "dataF32_8": "TypeError|Invalid init data",
                "dataS16_1": "TypeError|Invalid init data",
                "dataS16_7": "TypeError|Invalid init data",
                "dataU8_0": "TypeError|Invalid init data",
                "durOvf": "TypeError|Invalid init data",
                "nc0": "TypeError|Invalid init data",
                "ncBig": "TypeError|Invalid init data",
                "nf0": "TypeError|Invalid init data",
                "nf1e9": "TypeError|Invalid init data",
                "nfMax": "TypeError|Invalid init data",
                "srEmpty": "TypeError|Invalid init data",
                "srFalse": "TypeError|Invalid init data",
                "srNeg1": "TypeError|Invalid init data",
                "srNegBig": "TypeError|Invalid init data",
                "srNegHalf": "TypeError|Invalid init data",
                "srNegTiny": "TypeError|Invalid init data",
                "srNegZero": "TypeError|Invalid init data",
                "srZero": "TypeError|Invalid init data",
                # F-206：WebKit 只要求 f32 > 0，内核还卡 3000..768000。
                # 落在缝里的由代造 + getter 回读补齐（台账 §95）。
                "srTiny": "ok:sr=0 du=9223372036854776000",
                "srHalf": "ok:sr=0 du=9223372036854776000",
                "srOne": "ok:sr=1 du=8000000",
                "srFrac2999": "ok:sr=2999 du=2334",
                "srFrac1_5": "ok:sr=1 du=7000000",
                "sr1e10": "ok:sr=10000000000 du=0",
                "sr1e12": "ok:sr=999999995904 du=0",
                "srHuge": "ok:sr=18446744073709552000 du=0",
                "sr33e38": "ok:sr=18446744073709552000 du=0",
                "srUnder": "TypeError|Invalid init data",
                "closeRd": "ok:sr=44100 du=158 | 0 null 0",
                "closeClone": "InvalidStateError|AudioData is detached",
            },
            "Vb": {
                "BGRA_16x9_one": "TypeError|Data is too small 1 / 576",
                "BGRA_16x9_short": "TypeError|Data is too small 575 / 576",
                "BGRA_8x8_one": "TypeError|Data is too small 1 / 256",
                "BGRA_8x8_short": "TypeError|Data is too small 255 / 256",
                "I420A_16x9_one": "TypeError|Data is too small 1 / 368",
                "I420A_16x9_short": "TypeError|Data is too small 367 / 368",
                "I420A_8x8_one": "TypeError|Data is too small 1 / 160",
                "I420A_8x8_short": "TypeError|Data is too small 159 / 160",
                "I420_16x9_one": "TypeError|Data is too small 1 / 224",
                "I420_16x9_short": "TypeError|Data is too small 223 / 224",
                "I420_8x8_one": "TypeError|Data is too small 1 / 96",
                "I420_8x8_short": "TypeError|Data is too small 95 / 96",
                "NV12_16x9_one": "TypeError|Data is too small 1 / 224",
                "NV12_16x9_short": "TypeError|Data is too small 223 / 224",
                "NV12_8x8_one": "TypeError|Data is too small 1 / 96",
                "NV12_8x8_short": "TypeError|Data is too small 95 / 96",
                "RGBA_16x9_one": "TypeError|Data is too small 1 / 576",
                "RGBA_16x9_short": "TypeError|Data is too small 575 / 576",
                "RGBA_8x8_one": "TypeError|Data is too small 1 / 256",
                "RGBA_8x8_short": "TypeError|Data is too small 255 / 256",
                "RGBX_16x9_one": "TypeError|Data is too small 1 / 576",
                "RGBX_16x9_short": "TypeError|Data is too small 575 / 576",
                "RGBX_8x8_one": "TypeError|Data is too small 1 / 256",
                "RGBX_8x8_short": "TypeError|Data is too small 255 / 256",
                # F-210：I422/I444 的字节门在 WebKit 里按 4:2:0 的平面表算，
                # 过了门才落到格式 switch 报 NotSupported。Blink 按自己的平面
                # 表算，需求更大。三行把这条缝的上下界都钉住：`_wkneed_1` 仍是
                # 字节门（差一字节），`_at_wkneed` / `_at_blneed` 都是格式门。
                "I422_8x8_wkneed_1": "TypeError|Data is too small 95 / 96",
                "I422_8x8_at_wkneed":
                    "NotSupportedError|VideoPixelFormat is not supported",
                "I422_8x8_at_blneed":
                    "NotSupportedError|VideoPixelFormat is not supported",
                "I422_16x9_wkneed_1": "TypeError|Data is too small 223 / 224",
                "I422_16x9_at_wkneed":
                    "NotSupportedError|VideoPixelFormat is not supported",
                "I422_16x9_at_blneed":
                    "NotSupportedError|VideoPixelFormat is not supported",
                "I444_8x8_wkneed_1": "TypeError|Data is too small 95 / 96",
                "I444_8x8_at_wkneed":
                    "NotSupportedError|VideoPixelFormat is not supported",
                "I444_8x8_at_blneed":
                    "NotSupportedError|VideoPixelFormat is not supported",
                "I444_16x9_wkneed_1": "TypeError|Data is too small 223 / 224",
                "I444_16x9_at_wkneed":
                    "NotSupportedError|VideoPixelFormat is not supported",
                "I444_16x9_at_blneed":
                    "NotSupportedError|VideoPixelFormat is not supported",
                "ch0": "TypeError|buffer init is not valid",
                "csBogus": "TypeError|Type error",
                "csBt709": "ok:bt709",
                "csNested": "TypeError|Type error",
                "csNum": "TypeError|Type error",
                "cw0": "TypeError|buffer init is not valid",
                "dispZero": "TypeError|buffer init is not valid",
                "rectNaN": "TypeError|buffer init is not valid",
                "rectNegW": "TypeError|buffer init is not valid",
                "rectNegX": "TypeError|buffer init is not valid",
                "rectNegY": "TypeError|buffer init is not valid",
                "rectOut": "TypeError|buffer init is not valid",
                "rectOutB": "TypeError|buffer init is not valid",
                "rectOutR": "TypeError|buffer init is not valid",
                "rectPartial": "TypeError|overrideRect is not valid",
                "rectPrim": "TypeError|Type error",
                "rectZero": "TypeError|overrideRect is not valid",
                "rectZeroH": "TypeError|overrideRect is not valid",
            },
            # 第八十七轮（F-229）：buffer 形 coded 尺寸 = trunc(visibleRect)、
            # 无偶对齐；rect 实例 identity；派生形上界；allocationSize 的 rect
            # 校验与关闭态文案。19 行逐字来自 WebKit 26.5 实测（js_gate_cd.js）。
            "Vc": {
                "cd_c9x7": "ok:9x7 cr=9x7 vr=9x7",
                "cd_vr53": "ok:5x3 cr=5x3 vr=5x3",
                "cd_vr_frac": "ok:5x3 cr=5x3 vr=5x3",
                "cd_rgba9x7": "ok:9x7 cr=9x7 vr=9x7",
                "cd_deriv": "ok:9x7 cr=9x7 vr=9x7",
                "cd_clone": "ok:9x7 cr=9x7 vr=9x7",
                "id_clone_cr": "ok:same",
                "id_clone_vr": "ok:same",
                "id_deriv_cr": "ok:diff",
                "db_w95": "TypeError|VideoFrameInit is not valid",
                "db_cv_w95": "TypeError|VideoFrameInit is not valid",
                "as_w10": "TypeError|overrideRect is not valid",
                "as_x1w8": "TypeError|offset alignment is invalid",
                "as_w0": "TypeError|overrideRect is not valid",
                "as_xneg": "TypeError|overrideRect is not valid",
                "as_wnan": "TypeError|overrideRect is not valid",
                "as_null": "TypeError|overrideRect is not valid",
                "as_def": "ok:103",
                "as_closed": "InvalidStateError|VideoFrame is detached",
            },
            # 第八十八轮（F-209）：图像形 VideoFrame 的 colorSpace 与 format
            # 按源类型分叉。HTML `<canvas>` 源 WebKit 四个成员全 null（显式
            # 传入的 colorSpace 也被忽略）、format 是 BGRA；OffscreenCanvas
            # 源色域与 Blink 一致但 format 也是 BGRA。10 行逐字来自 WebKit
            # 26.5 实测（js_gate_cs.js）。
            "Vd": {
                "html_cs": "ok:[null|null|null|null] BGRA",
                "html_cs_exp": "ok:[null|null|null|null]",
                "oc_cs": "ok:[bt709|iec61966-2-1|rgb|true] BGRA",
                "buf_cs": "ok:[bt709|bt709|bt709|false]",
                "buf_cs_exp": "ok:[bt470bg|smpte170m|bt470bg|true]",
                "html_chain": "ok:[null|null|null|null] BGRA",
                "oc_chain": "ok:[bt709|iec61966-2-1|rgb|true] BGRA",
                "html_clone": "ok:[null|null|null|null] BGRA",
                "oc_clone": "ok:[bt709|iec61966-2-1|rgb|true] BGRA",
                "html_9x7": "ok:BGRA 9x7",
            },
            # 第八十九轮（F-230）：`VideoColorSpace` 的枚举接受域（WebKit 三个
            # IDL 比 Blink 宽 24 个值，名字也不同：smpteSt4281 / gamma22curve /
            # yCgCo / unspecified）、构造器与 getter/toJSON 文案、字典读取序
            # （字典序）、`toJSON()` 的键序。28 行逐字来自 WebKit 26.5 实测
            # （js_gate_cs2.js）。
            "Ve": {
                "arity": "ok:0|VideoColorSpace",
                "noNew": "TypeError|Constructor requires 'new' operator",
                "new0": "ok:///",
                "newNum": "TypeError|Type error",
                "newSym": "TypeError|Type error",
                "badPrim": "TypeError|Type error",
                "badMat": "TypeError|Type error",
                "badCase": "TypeError|Type error",
                "symVal": "TypeError|Cannot convert a symbol to a string",
                "bigVal": "TypeError|Type error",
                "ok240": "ok:smpte240m",
                "okFilm": "ok:film",
                "ok470m": "TypeError|Type error",
                "okLog": "ok:logSqrt",
                "ok4281": "ok:smpteSt4281",
                "okYcc": "ok:yCgCo",
                "okFcc": "ok:fcc",
                "okCl": "ok:bt2020-cl",
                "okUnspec": "ok:unspecified",
                "frSym": "ok:true",
                "readOrder": "ok:fullRange,matrix,primaries,transfer",
                "getterBrand": "TypeError|The VideoColorSpace.primaries getter"
                               " can only be used on instances of"
                               " VideoColorSpace",
                "jsonOrder": 'ok:{"primaries":"bt709","transfer":null,'
                             '"matrix":null,"fullRange":false}',
                "jsonKeys": "ok:primaries,transfer,matrix,fullRange",
                "jsonBrand": "TypeError|Can only call VideoColorSpace.toJSON"
                             " on instances of VideoColorSpace",
                "jsonShadow": 'ok:{"primaries":"bt709","transfer":null,'
                              '"matrix":null,"fullRange":null}',
                "protoOwn": "ok:constructor,primaries,transfer,matrix,"
                            "fullRange,toJSON",
                "tag": "ok:[object VideoColorSpace]",
            },
            # 第九十轮（F-211）：NV12 的奇数可见尺寸造不出内部资源，以及
            # I422A 在创建路径里没有实现（裸 `Type error`，格式门早于字节门）。
            # 13 行逐字来自 WebKit 26.5 实测（js_gate_nv.js）。
            "Vf": {
                "i422a": "TypeError|Type error",
                "i422a_8B": "TypeError|Type error",
                "nv12_8x8": "ok:8x8",
                "nv12_9x7": "TypeError|Unable to create internal resource"
                            " from data",
                "nv12_8x9": "TypeError|Unable to create internal resource"
                            " from data",
                "nv12_9x8": "TypeError|Unable to create internal resource"
                            " from data",
                "nv12_2x3": "TypeError|Unable to create internal resource"
                            " from data",
                "nv12_3x5_novr": "TypeError|Unable to create internal"
                                 " resource from data",
                "nv12_vr_3x5": "TypeError|Unable to create internal"
                               " resource from data",
                "nv12_vr_4x4": "ok:4x4 vis=4x4",
                "nv12_vr_frac": "TypeError|Unable to create internal"
                                " resource from data",
                "nv12_disp_3x5": "ok:8x8 vis=8x8",
                "nv12_c0": "TypeError|buffer init is not valid",
            },
            # 第九十一轮（F-204②）：`new VideoFrame(<图像源>)` 的源状态门。
            # 19 行逐字来自 WebKit 26.5 实测（js_gate_src.js）。Worker 侧只
            # 有 OffscreenCanvas 的 5 行（见 _WC_VAL_WK_SUBSET）。
            "Vg": {
                "oc_zero": "InvalidStateError|Input canvas has a bad size",
                "oc_0x8": "InvalidStateError|Input canvas has a bad size",
                "oc_8x8": "ok:BGRA 8x8",
                "oc_1x1": "ok:BGRA 1x1",
                "oc_nots": "InvalidStateError|Input canvas has a bad size",
                "html_zero": "ok:BGRA 300x150",
                "html_0x8": "InvalidStateError|Input canvas has a bad size",
                "html_8x8": "ok:BGRA 8x8",
                "html_ok_nots": "TypeError|timestamp is not provided",
                "img_noSrc": "InvalidStateError|Image element has no data",
                "img_emptySrc": "InvalidStateError|Image element has no data",
                "img_hash": "InvalidStateError|Image element has a bad size",
                "img_data": "InvalidStateError|Image element has a bad size",
                "img_http": "SecurityError|Image element is tainted",
                "vid_noSrc": "InvalidStateError|Video element has no data",
                "vid_srcEmpty": "SecurityError|Video element is tainted",
                "svg_noHref": "InvalidStateError|Image element has no data",
                "vf_closed": "InvalidStateError|VideoFrame is detached",
                "vf_closed_nots": "InvalidStateError|VideoFrame is detached",
            },
            # 第九十二轮（F-204①）：`configure` / `flush` 之后的第一块必须是
            # `type: 'key'`。22 行逐字来自 WebKit 26.5 实测（js_f204a7/a8.js）。
            # Worker 侧同一份代码、同一张表（WebCodecs 在 Worker 里同样可见）。
            "Vh": {
                "k_desc": "ok",
                "d_desc": "DataError|Key frame is required",
                "d_nodesc": "DataError|Key frame is required",
                "k_nodesc": "ok",
                "k_then_badkey": "ok",
                "k_then_delta": "ok",
                "vp8_k": "ok",
                "vp8_d": "DataError|Key frame is required",
                "vp8_k_badk": "ok",
                "flush_d": "DataError|Key frame is required",
                "reset_d": "InvalidStateError|VideoDecoder is not configured",
                "recfg_d": "DataError|Key frame is required",
                "gate_vs_type": "TypeError|Argument 1 ('chunk') to "
                                "VideoDecoder.decode must be an instance of "
                                "WebCodecsEncodedVideoChunk",
                "gate_vs_noarg": "TypeError|Not enough arguments",
                "uncfg_vs_type": "TypeError|Argument 1 ('chunk') to "
                                 "VideoDecoder.decode must be an instance of "
                                 "WebCodecsEncodedVideoChunk",
                "closed_delta": "InvalidStateError|VideoDecoder is not "
                                "configured",
                "closed_vs_type": "TypeError|Argument 1 ('chunk') to "
                                  "VideoDecoder.decode must be an instance of "
                                  "WebCodecsEncodedVideoChunk",
                "flush_gate_sync": "DataError|Key frame is required",
                "k_close_d": "InvalidStateError|VideoDecoder is not configured",
                "ad_delta": "DataError|Key frame is required",
                "ad_key": "ok",
                "ad_flush_d": "DataError|Key frame is required",
            },
            "Vi": {
                "alphaBad": "TypeError|Type error",
                "dhOnly": "TypeError|VideoFrameInit is not valid",
                "dispZero": "TypeError|VideoFrameInit is not valid",
                "dwOnly": "TypeError|VideoFrameInit is not valid",
                "rectMissingW": "TypeError|VideoFrameInit is not valid",
                "rectNaN": "TypeError|VideoFrameInit is not valid",
                "rectNeg": "TypeError|VideoFrameInit is not valid",
                "rectNegW": "TypeError|VideoFrameInit is not valid",
                "rectOut": "TypeError|VideoFrameInit is not valid",
                "rectOutB": "TypeError|VideoFrameInit is not valid",
                "rectOutR": "TypeError|VideoFrameInit is not valid",
                "rectPartial": "TypeError|VideoFrameInit is not valid",
                "rectPrim": "TypeError|Type error",
                "rectZeroH": "TypeError|VideoFrameInit is not valid",
            },
            # 第八十二轮（F-208）：图像形 VideoFrameInit 的两个数值成员。WebKit
            # 不带 [EnforceRange]，且存进去的 timestamp 是 MediaTime 往返回读值。
            # 19 行逐字来自 WebKit 26.5 实测（cmp_sim 的 js_gate_vf.js）。
            "Vn": {
                # 'x' / Infinity 走 ToNumber 的 ±Inf→0；-1 按 int64 回绕。
                "tsStr": "ok:ts=0 dur=null",
                "tsNeg1": "ok:ts=-1 dur=null",
                "tsInf": "ok:ts=0 dur=null",
                "ts1e20": "ok:ts=7766279631452242000 dur=null",
                "ts2p53": "ok:ts=9007199254740992 dur=null",
                # duration 是 ToUint64：-1 回绕成 2^64，1e20 取模。
                "duNeg1": "ok:ts=0 dur=18446744073709552000",
                "duInf": "ok:ts=0 dur=0",
                "du1e20": "ok:ts=0 dur=7766279631452242000",
                "du0": "ok:ts=0 dur=0",
                "duMiss": "ok:ts=0 dur=null",
                # duration:0 是 has_value（std::optional 判的是有没有，不是真假），
                # 会盖掉来源的 5。
                "duSrc0": "ok:ts=-1 dur=0",
                # 派生：PT 从来源 double 重新往返一次（33231590 → 33231589），
                # 且这一步不幂等——再喂一遍会变成 33231588。
                "derRT": "ok:ts=33231589 dur=null",
                "derInh": "ok:ts=-2990270 dur=7",
                "derTs0": "ok:ts=0 dur=7",
                # clone 是整份 m_data 复制，不重新往返。
                "cloneB": "ok:ts=-2990270 dur=7",
                # buffer 形带 [EnforceRange]，-1 两侧都拒，且 WebKit 的句子带值。
                "bufNeg": "TypeError|Value -1 is outside the range [0, 9007199254740991]",
                "bigInt": "TypeError|Conversion from 'BigInt' to 'number' is not allowed.",
                "bigObj": "TypeError|Conversion from 'BigInt' to 'number' is not allowed.",
                # close 之后仍可读（WebKit 清 m_data 但 getter 照样返回）。
                "closeRd": "ok:ts=3 dur=18446744073709552000",
            },
            # 第八十二轮（F-207）：`AudioDataCopyToOptions`。两组差——WebKit 的
            # allocationSize 可省 options（planeIndex 有 IDL 默认值 0，arity 0），
            # Blink 必填（arity 1）；以及若干异常措辞。24 行逐字来自 WebKit 26.5
            # 实测（cmp_sim 的 js_gate_at.js）。
            "At": {
                # 省略 / null / undefined / 数组 / 函数对象都按空字典（planeIndex 0）。
                "asNone": "ok:32",
                "asEmpty": "ok:32",
                "asNull": "ok:32",
                "asUndef": "ok:32",
                "asArr": "ok:32",
                "asFn": "ok:32",
                # Symbol 与原始值不是字典，绑定层直接裸 Type error。
                "asSym": "TypeError|Type error",
                "asPrim": "TypeError|Type error",
                # planeIndex 越界时 WebKit 按目标格式分两句（Blink 只有一句）。
                "asPi1Inter": "RangeError|Invalid planeIndex for interleaved format",
                "asPi2Planar": "RangeError|Invalid planeIndex for planar format",
                "asFo8": "RangeError|frameOffset is too large",
                "asFc9": "RangeError|frameCount is too large",
                # format 枚举不认识在字典转换层就拒，早于 detach。
                "asFmtBogus": "TypeError|Type error",
                "asClosed": "InvalidStateError|AudioData is detached",
                "asClosedFmt": "TypeError|Type error",
                # copyTo 只看实参个数：给了 undefined 也算给了。
                "ctNone": "TypeError|Not enough arguments",
                "ctDestOnly": "TypeError|Not enough arguments",
                "ctDestUndef": "ok",
                "ctSmall": "RangeError|Buffer is too small",
                "ctPi1Inter": "RangeError|Invalid planeIndex for interleaved format",
                "ctClosed": "InvalidStateError|AudioData is detached",
                "ctDest5": "TypeError|Type error",
                "ctSym": "TypeError|Type error",
                # WebKit 的 allocationSize 声明为可省 ⇒ arity 0；copyTo 是 2。
                "arity": "ok:0,2",
            },
        }
        # Ad / At 都挂在 AudioData 上，iOS 26 之前整个接口不存在。
        _WC_VAL_GATE26 = ("Ad", "At")
        # Vh 组里的 ad_* 三行走 AudioDecoder，同样受 26 门控（组本身在更早
        # 版本就在：VideoDecoder 是 iOS 16.4+）。
        def _wc_val_vh_rows():
            """Vh 期望表按版本落值：26 前 AudioDecoder 整个接口不存在，
            探针那三行读到的是字面 "absent"。"""
            rows = dict(_WC_VAL_ROWS["Vh"])
            if not _ios_at_least(26):
                for k in ("ad_delta", "ad_key", "ad_flush_d"):
                    rows[k] = "absent"
            return rows
        # Worker 作用域没有 `document`，造不出 HTML `<canvas>` 源，Vd 组在
        # Worker 里只回这几个键；页面侧仍是全 10 行。
        _WC_VAL_WK_SUBSET = {
            "Vd": {k: v for k, v in _WC_VAL_ROWS["Vd"].items()
                   if not k.startswith("html_")},
            # Worker 里只有 OffscreenCanvas（没有 document）。
            "Vg": {k: v for k, v in _WC_VAL_ROWS["Vg"].items()
                   if k.startswith("oc_")},
        }

        def _wc_val_rows_ok(rows, worker=False):
            """rows：某作用域采集到的 {Ad|Vb|Vi: {...}|"absent"}，见 wcVal/wkVal。
            AudioData 在 iOS 26 之前整个接口都不存在（补建表也不造它），那一组
            必须是 absent；Vb/Vi 走 VideoFrame，各版本都在。worker=True 时
            Vd 组按 _WC_VAL_WK_SUBSET 比（Worker 没有 `document`）。"""
            if not isinstance(rows, dict):
                return False
            for name, want in _WC_VAL_ROWS.items():
                if worker and name in _WC_VAL_WK_SUBSET:
                    want = _WC_VAL_WK_SUBSET[name]
                got = rows.get(name)
                if name in _WC_VAL_GATE26 and not _ios_at_least(26):
                    if got != "absent":
                        return False
                    continue
                if name == "Vh":
                    want = _wc_val_vh_rows()
                if got != want:
                    return False
            return True

        # 第九十四轮（F-232）：RTCPeerConnection 的字典转换 / ICE URL 校验链 /
        # 反射面。整表逐行来自 WebKit 26.5 实测：构造参数、[EnforceRange]
        # octet 的向零截断、枚举的裸句、序列三档、ICE URL 的先过滤后校验、
        # 7 键反射与原始串回显。Blink 每一层都不同，注入器整层接管。
        _WC_RTC_ROWS = {
            "ctorNum": "TypeError|Type error",
            "ctorStr": "TypeError|Type error",
            "ctorBig": "TypeError|Type error",
            "ctorNull": "ok",
            "ctorArr": "ok",
            "ctorBare": "TypeError|Constructor requires 'new' operator",
            "poolBig": "TypeError|Conversion from 'BigInt' to 'number' is not allowed.",
            "poolSym": "TypeError|Cannot convert a symbol to a number",
            "poolNeg": "TypeError|Value -1 is outside the range [0, 255]",
            "poolOver": "TypeError|Value 256 is outside the range [0, 255]",
            "poolNaN": "TypeError|Value NaN is outside the range [0, 255]",
            "poolNegHalf": "ok:0",
            "poolRound": "ok:255",
            "tlStandard": "TypeError|Type error",
            "tlNone": "ok:none",
            "tlNum": "TypeError|Type error",
            "bpBad": "TypeError|Type error",
            "vpBig": "TypeError|Type error",
            "seqSym": "TypeError|Value is not a sequence",
            "seqStr": "TypeError|Value is not a sequence",
            "iterNoncall": "TypeError|Symbol.iterator property should be callable",
            "iterUndef": "SyntaxError|STUN/TURN URL should be opaque-path",
            "elNull": "TypeError|Member RTCIceServer.urls is required and must be "
                      "an instance of (DOMString or sequence)",
            "elNum": "TypeError|Type error",
            "elNoUrls": "TypeError|Member RTCIceServer.urls is required and must be "
                        "an instance of (DOMString or sequence)",
            "urlsSym": "TypeError|Cannot convert a symbol to a string",
            "uRel": "SyntaxError|STUN/TURN URL should be opaque-path",
            "uEmpty": "SyntaxError|STUN/TURN URL should be opaque-path",
            "uMailto": "SyntaxError|ICE server protocol not supported",
            "uHttp": "SyntaxError|STUN/TURN URL should be opaque-path",
            "uSlash": "InvalidAccessError|Bad Configuration Parameters",
            "uLocal": "SyntaxError|Empty ICE servers list",
            "uLocalPort": 'ok:[{"urls":["stun:x.local:3478"]}]',
            "uZero": "SyntaxError|Empty ICE servers list",
            "uPort6000": 'ok:[{"urls":["stun:x:6000"]}]',
            "uPortBig": "InvalidAccessError|Bad Configuration Parameters",
            "uStunQ": "SyntaxError|Invalid STUN URL",
            "uTurnQ": "SyntaxError|Invalid TURN URL query string",
            "uTurnNoCred": ("InvalidAccessError|TURN/TURNS server requires both "
                            "username and credential"),
            "uTurnOk": 'ok:[{"credential":"c","urls":["turn:x"],"username":"u"}]',
            "uArr0": "SyntaxError|Empty ICE servers list",
            "uArr": 'ok:[{"urls":[" stun:a ","stun:c"]}]',
            "reflKeys": ("ok:bundlePolicy,certificates,iceCandidatePoolSize,"
                         "iceServers,iceTransportPolicy,rtcpMuxPolicy,"
                         "targetLatency"),
            "reflFresh": "ok:false|false|true",
            "reflRaw": ('ok:{"bundlePolicy":"balanced","certificates":[],'
                        '"iceCandidatePoolSize":0,"iceServers":[{"urls":'
                        '[" STUN:b "]}],"iceTransportPolicy":"all",'
                        '"rtcpMuxPolicy":"require","targetLatency":"lowest"}'),
            "reflOmit": 'ok:{"urls":["stun:a"]}',
            "closedGet": "ok:7",
            "closedSet": "InvalidStateError|The object is in an invalid state.",
            "closedClose": "ok:ok",
            "brandGet": ("TypeError|Can only call RTCPeerConnection.getConfiguration "
                         "on instances of RTCPeerConnection"),
            "brandSet": ("TypeError|Can only call RTCPeerConnection.setConfiguration "
                         "on instances of RTCPeerConnection"),
        }
        # 第九十五轮（F-233）：RTCSessionDescription / RTCIceCandidate /
        # createDataChannel。JSC 的字典按字母序读、报错裸句、只读成员无
        # setter；Blink 按声明序读且每句带 `Failed to ...` 前缀。
        _WC_RTC2_ROWS = {
            "sdLen": "ok:1",
            "icLen": "ok:0",
            "dcLen": "ok:1",
            "sdNoArg": "TypeError|Not enough arguments",
            "sdNum": "TypeError|Type error",
            "sdMissingType": ("TypeError|Member RTCSessionDescriptionInit.type "
                              "is required and must be an instance of RTCSdpType"),
            "sdBadType": "TypeError|Type error",
            "sdSdpSym": "TypeError|Cannot convert a symbol to a string",
            "sdReadOrder": "RangeError|b",
            "sdNoSet": "ok:undefined,true,true",
            "sdJson": "ok:type,sdp",
            "sdBrand": ("TypeError|The RTCSessionDescription.type getter can "
                        "only be used on instances of RTCSessionDescription"),
            "sdToJsonBrand": ("TypeError|Can only call RTCSessionDescription.toJSON "
                              "on instances of RTCSessionDescription"),
            "sdProto": "ok:constructor,type,sdp,toJSON",
            "icProto": ("ok:constructor,candidate,sdpMid,sdpMLineIndex,foundation,"
                        "component,priority,address,protocol,port,type,tcpType,"
                        "relatedAddress,relatedPort,usernameFragment,toJSON"),
            "icWrap": "ok:0",
            "icBothNull": ("TypeError|Candidate must not have both null sdpMid "
                           "and sdpMLineIndex"),
            "icReadOrder": "ok:candidate,sdpMLineIndex,sdpMid,usernameFragment",
            "icJson": "ok:candidate,sdpMLineIndex,sdpMid,usernameFragment",
            "icComp": "ok:1|rtcp",
            "icCompBad": "ok:null|null",
            "dcNoArg": "TypeError|Not enough arguments",
            "dcClosed": "InvalidStateError|The object is in an invalid state.",
            "dcLabelLong": "InvalidStateError|The object is in an invalid state.",
            "dcProtoLong": "InvalidStateError|The object is in an invalid state.",
            "dcNegNoId": "TypeError|negotiated is true but id is null or undefined",
            "dcBoth": "TypeError|Cannot set both maxPacketLifeTime and maxRetransmits",
            "dcIdBig": "TypeError|id is too big",
            "dcBrand": ("TypeError|Can only call RTCPeerConnection.createDataChannel "
                        "on instances of RTCPeerConnection"),
            "dcReadOrder": "ok:id,maxPacketLifeTime,maxRetransmits,negotiated,"
                           "ordered,protocol",
        }
        _f98_items = (['color']
                      + (['-webkit-backdrop-filter'] if _css_backdrop else [])
                      + (['margin-trim'] if _css_margin else [])
                      + ['hyphens', '-apple-pay-button-style'])
        _f98_item_at = _f98_items[1] if len(_f98_items) > 1 else None
        _f184_expected = ({
            "split": "margin: 1px 2px 3px 4px; margin-trim: block;",
            "privLong4": "margin-trim: block; margin: 1px 2px 3px 4px;",
            "anchorRemoved": "margin-trim: block; background: blue;",
            "resetPriv": "margin-trim: inline; color: red;",
            "rmReadd": "color: red; margin-trim: inline;",
            "rawSpacing": ["  color:red ;; margin-trim:block  ",
                           "color: red; margin-trim: block;"],
            "rawThenCsom": ["color: blue; margin-trim: block;",
                            "color: blue; margin-trim: block;"],
            "privOnly": ["margin-trim: block;", "margin-trim: block;"],
            "parsedRaw": "  color : red  ",
            "attrShText": ["margin: 1px; margin-trim: block",
                           "margin: 1px; margin-trim: block;"],
            "splitNames": ["margin-top", "margin-right", "margin-bottom",
                           "margin-left", "margin-trim"],
        } if _css_margin else {
            "split": "margin: 1px 2px 3px 4px;",
            "privLong4": "margin: 1px 2px 3px 4px;",
            "anchorRemoved": "background: blue;",
            "resetPriv": "color: red;",
            "rmReadd": "color: red;",
            "rawSpacing": ["  color:red ;; margin-trim:block  ",
                           "color: red;"],
            "rawThenCsom": ["color: blue;", "color: blue;"],
            "privOnly": [None, ""],
            "parsedRaw": "  color : red  ",
            "attrShText": ["margin: 1px; margin-trim: block",
                           "margin: 1px;"],
            "splitNames": ["margin-top", "margin-right", "margin-bottom",
                           "margin-left"],
        })
        # F-235：桌面模式下 UA/platform 都不再含 iPad 字样，只能由档案的
        # deviceType 判设备类别——这里若靠 UA 推断，iPad 桌面模式会被当成
        # iPhone，元素级全屏断言就会对着真机 iPad 期望「整块缺席」。
        _is_ipad = (str((extra or {}).get("deviceType") or "") == "tablet"
                    or nav.get("platform") == "iPad"
                    or "iPad" in (nav.get("userAgent") or ""))
        _av1 = _ios_av1_capable(str((extra or {}).get("model") or ""),
                                str((extra or {}).get("marketName") or ""))
        checks.update({
            # ---- Worker 作用域补建面（F-37 / F-38）----
            # Worker 不继承页面 init 脚本：检测方在 Worker 里一行
            # `'FontFaceSet' in self` 即可判假，所以补建必须发生在 Worker 全局。
            # F-85：AudioDecoder / AudioEncoder 是 Safari 26 才有的 WebCodecs
            # 音频侧，Worker 补建表同样按版本门控（低版本 profile 上必须缺席）。
            "Worker：补建接口在页面 Worker 里全部存在": (
                all(v == "function" for k, v in (wk_main.get("wkAdd") or {}).items()
                    if k not in ("AudioDecoder", "AudioEncoder", "Report"))
                and all((wk_main.get("wkAdd") or {}).get(n)
                        == ("function" if _ios_at_least(26) else "undefined")
                        for n in ("AudioDecoder", "AudioEncoder"))
                and (wk_main.get("wkAdd") or {}).get("Report")
                    == ("function" if _report_iface else "undefined")
                and len(wk_main.get("wkAdd") or {}) == 21),
            "Worker：跨域 iframe Worker 同口径补建": (
                all(v == "function" for k, v in (fr_worker.get("wkAdd") or {}).items()
                    if k not in ("AudioDecoder", "AudioEncoder", "Report"))
                and all((fr_worker.get("wkAdd") or {}).get(n)
                        == ("function" if _ios_at_least(26) else "undefined")
                        for n in ("AudioDecoder", "AudioEncoder"))
                and (fr_worker.get("wkAdd") or {}).get("Report")
                    == ("function" if _report_iface else "undefined")
                and len(fr_worker.get("wkAdd") or {}) == 21),
            "Worker：WorkerNavigator 只留真机 16 个成员（serviceWorker 在、GPC 不在）": (
                isinstance(wk_main.get("wkNav"), list)
                and wk_main["wkNav"][:1] == ["constructor"]
                # `gpu` 是 Safari 26 才有的成员（_IOS_MIN_VERSIONS["gpu"]=(26,)），
                # 低版本档真机同样没有——期望值按 profile 版本过滤，不能写死全表。
                and wk_main["wkNav"][1:] == [
                    n for n in _IOS_WORKER_NAV_PROTO
                    if n != "gpu" or _ios_at_least(26)]
                and wk_main.get("wkGpc") is False),
            # F-77 D3：真机 Worker 的 navigator.serviceWorker 是原型上的只读
            # getter（enumerable true、无 setter、get.length 0），每次读同一个
            # 实例；实例零自有属性、controller 为 null。
            "Worker：navigator.serviceWorker 为 SameObject 的 ServiceWorkerContainer": (
                (wk_main.get("wkSw") or {}).get("tag")
                    == "[object ServiceWorkerContainer]"
                and (wk_main.get("wkSw") or {}).get("own") == []
                and (wk_main.get("wkSw") or {}).get("same") is True
                and (wk_main.get("wkSw") or {}).get("ctrl") is None
                and (wk_main.get("wkSw") or {}).get("d") == [True, True, "function", "undefined", 0]),
            "Worker：CSS Typed OM 字符串化/iterator/原生外观与真机一致": (
                wk_main.get("wkCss") == ["5px", 1, "calc(5px + 2px)", True, True]),
            # F-92：Worker 作用域 TextMetrics 度量与页面同口径（真机 32px
            # sans-serif：29.640625 / 7.359375；hanging 同 emA、ideographic 为负）。
            "Worker：TextMetrics em/baseline 与真机逐值一致": (
                isinstance(wk_main.get("wkEm"), dict)
                and abs(wk_main["wkEm"].get("asc", 0) - 29.640625) < 1e-9
                and abs(wk_main["wkEm"].get("desc", 0) - 7.359375) < 1e-9
                and abs(wk_main["wkEm"].get("hang", 0) - 29.640625) < 1e-9
                and abs(wk_main["wkEm"].get("ideo", 0) + 7.359375) < 1e-9
                and wk_main["wkEm"].get("fba") == 30
                and wk_main["wkEm"].get("fbd") == 7
                and wk_main["wkEm"].get("own") == []),
            # F-92：真机原型上 constructor 在首位、emHeight 两名紧跟
            # actualBoundingBoxDescent；Chromium 的顺序与此不同。
            "Worker：TextMetrics 原型成员顺序与真机一致": (
                (wk_main.get("wkEm") or {}).get("proto") == [
                    "constructor", "width", "actualBoundingBoxLeft",
                    "actualBoundingBoxRight", "fontBoundingBoxAscent",
                    "fontBoundingBoxDescent", "actualBoundingBoxAscent",
                    "actualBoundingBoxDescent", "emHeightAscent",
                    "emHeightDescent", "hangingBaseline", "alphabeticBaseline",
                    "ideographicBaseline"]),
            # F-92：measureText 的接收者/缺参文案翻成 WebKit 口径；
            # FontFace.width 可写且取值同 stretch。
            "Worker：measureText 品牌/缺参文案为 WebKit 口径": (
                (wk_main.get("wkEm") or {}).get("bad")
                == "TypeError: Can only call OffscreenCanvasRenderingContext2D"
                   ".measureText on instances of OffscreenCanvasRenderingContext2D"
                and (wk_main.get("wkEm") or {}).get("na")
                == "TypeError: Not enough arguments"),
            "Worker：FontFace.width 可写（初值 normal，赋值归一化）": (
                (wk_main.get("wkEm") or {}).get("ff") == ["normal", "75%"]),
            "Worker：品牌校验为 WebKit 文案": (
                wk_main.get("wkBrand")
                == "TypeError:The CSSMathSum.values getter can only be used on"
                   " instances of CSSMathSum"),
            "Worker：无调试残留（__wkStage/__wkErr 不挂在全局）": (
                wk_main.get("wkLeak") == ["undefined", "undefined"]),
            # ---- F-130 / F-134 / F-142：ManagedMediaSource 静态 isTypeSupported ----
            # 真机（Playwright WebKit 27.2）：静态方法自有的数据属性
            # {writable:true, enumerable:true, configurable:true}、length 1，
            # 无参抛 'Not enough arguments'；判定走 F-142 的 MSE 独立真值表
            # （WebM 解析器优先、否则 AVFoundation），与 canPlayType 不同源：
            # webm 容器 true、其中 vp9 false（iOS 无 SW VP9）、vp8 true；
            # ogg 容器按版本门控（iOS 18.4 起 AVFoundation 动态项含 audio/ogg）；
            # essence 大小写敏感。
            # F-123：av01 与 WebM 的 av1HardwareDecoderAvailable() 同受
            # VideoToolbox 硬解门控 → 跟随机型能力位，非恒 false。
            "ManagedMediaSource.isTypeSupported：存在且为真机形态": (
                isinstance(mms, dict) and mms.get("absent") is False
                and mms.get("type") == "function"
                and mms.get("own") is True
                and mms.get("desc") == [True, True, True, "function"]
                and mms.get("length") == 1
                and mms.get("native") is True
                and mms.get("inheritsMS") is True),
            "ManagedMediaSource.isTypeSupported：mp4/webm 容器 true、vp9/mkv false": (
                isinstance(mms, dict)
                and mms.get("cases") == {
                    "mp4": True, "mp4Codecs": True, "audioMp4": True,
                    "mp2t": True, "webm": True, "webmVp9": False,
                    "audioWebm": True, "ogg": _ios_at_least(18, 4), "mkv": False,
                    "upper": False, "spaces": True,
                    "webmVp8": True, "webmVp9NoQ": False, "webmVp9Full": False,
                    "webmOpus": True, "mp4Dovi": True, "mp4Opus": False,
                    "mp4Flac": False, "mp4Av1": _av1}),
            # F-142 验收串（清单 §46 点名的取值，两条 MSE 面同表）：
            # vp9 false / vp8 true / opus-in-webm true / dvh1 true /
            # mp4 内 opus false（AVFoundation 不认小写 opus，只认 'Opus'）/
            # flac-in-mp4 false（MSE 与 canPlayType 不同源的关键反例）。
            "ManagedMediaSource.isTypeSupported：ledger 验收串逐条命中（F-142）": (
                isinstance(mms, dict)
                and (mms.get("cases") or {}).get("webmVp8") is True
                and (mms.get("cases") or {}).get("webmVp9NoQ") is False
                and (mms.get("cases") or {}).get("webmVp9Full") is False
                and (mms.get("cases") or {}).get("webmOpus") is True
                and (mms.get("cases") or {}).get("mp4Dovi") is True
                and (mms.get("cases") or {}).get("mp4Opus") is False
                and (mms.get("cases") or {}).get("mp4Flac") is False),
            "MediaSource.isTypeSupported：自有静态、与 ManagedMediaSource 同表（F-142）": (
                (mms.get("msLen") == 1)
                and (mms.get("msNative") is True)
                and (mms.get("msCases") == {
                    "webmVp9": False, "webmVp8": True, "webmOpus": True,
                    "ogg": _ios_at_least(18, 4), "mp4Av1": _av1,
                    "noArg": "TypeError:Not enough arguments"})),
            # 不与原生 MediaSource.isTypeSupported 对拍：fp-chromium 内核
            # 未编入 MSE 解码器，原生面一律 false（video/mp4 也 false），
            # 在本环境里当不了真机口径的参照物。msMp4/msWebm 仅作读数保留。
            "ManagedMediaSource.isTypeSupported：无参抛 WebKit 文案、非字符串参数不抛": (
                isinstance(mms, dict)
                and mms.get("noArg") == "TypeError:Not enough arguments"
                and mms.get("undef") is False
                and mms.get("nul") is False),
            "Worker：ManagedMediaSource.isTypeSupported 与页面同口径（F-134/F-142）": (
                isinstance(wk_main.get("wkMms"), dict)
                and wk_main["wkMms"].get("type") == "function"
                and wk_main["wkMms"].get("length") == 1
                and wk_main["wkMms"].get("desc") == [True, True, True]
                and wk_main["wkMms"].get("cases") == {
                    "mp4": True, "mp4Codecs": True, "webm": True,
                    "webmVp9": False, "audioWebm": True,
                    "ogg": _ios_at_least(18, 4), "upper": False}),
            # F-142：Worker 的 MediaSource 是原生 Blink 全局，不经过补建路径，
            # 必须单独包装；否则 Worker 面 webm 家族 true、无参文案为 Blink 版。
            "Worker：MediaSource.isTypeSupported 走同一张 MSE 真值表（F-142）": (
                isinstance(wk_main.get("wkMms"), dict)
                and wk_main["wkMms"].get("msOwn") is True
                and wk_main["wkMms"].get("msLen") == 1
                and wk_main["wkMms"].get("msNoArg")
                    == "TypeError:Not enough arguments"
                and wk_main["wkMms"].get("msMp4") is True
                and wk_main["wkMms"].get("msVp9") is False),
            # F-133：Worker 的 WebCodecs 静态面。fp-chromium 的 Worker 原生
            # 就带这四个类，补建链路（existing && !repair）整条跳过，因此
            # isConfigSupported 必须单独包一层——否则异常文案与 codec 表都是
            # Blink 口径。av01 由 WebCodecsAV1Enabled（COCOA 默认 false，
            # status: preview）门控，与机型有无 AV1 硬解无关。
            "Worker：VideoDecoder.isConfigSupported 走 WebKit 口径（F-133）": (
                isinstance(wk_main.get("wcIcs"), dict)
                and wk_main["wcIcs"].get("type") == "function"
                and wk_main["wcIcs"].get("own") is True
                and wk_main["wcIcs"].get("desc") == [True, True, True]
                and wk_main["wcIcs"].get("length") == 1
                and wk_main["wcIcs"].get("noArg")
                    == "TypeError:Not enough arguments"
                and wk_main["wcIcs"].get("emptyCfg")
                    == "TypeError:Member WebCodecsVideoDecoderConfig.codec is"
                       " required and must be an instance of DOMString"),
            "Worker：AudioEncoder.isConfigSupported 校验顺序 codec→ch→rate（F-133）": (
                isinstance(wk_main.get("wcIcs"), dict)
                and wk_main["wcIcs"].get("aeNoRate")
                    == ("TypeError:Member WebCodecsAudioEncoderConfig.sampleRate is"
                        " required and must be an instance of unsigned long"
                        if _ios_at_least(26) else "absent")),
            # F-133 表：WebKit main 的 isSupported*Codec 谓词。av01 由
            # WebCodecsAV1Enabled（COCOA 默认 false）门控——与机型 AV1 硬解
            # 无关，所以这里不按 _ios_av1_capable 分叉。
            "Worker：VideoDecoder/Encoder 的 codec 矩阵 == WebKit 谓词（F-133/F-146）": (
                isinstance(wk_main.get("wcCodecs"), dict)
                and wk_main["wcCodecs"] == {
                    "vp8": True, "avc1": True, "hvc1": True, "hev1": True,
                    "vp09": True, "vp09p2": True, "av01": False,
                    "h264": False, "vp9": False,
                    "eAvc1": True, "eHevc": True, "eAv01": False,
                    "adOpus": True if _ios_at_least(26) else "absent",
                    "adPcm": True if _ios_at_least(26) else "absent",
                    "adPcmBad": False if _ios_at_least(26) else "absent",
                    # F-146 背离项（与页面同口径）
                    "vp8Legacy": False, "vp09Single": False,
                    "adFlac": False if _ios_at_least(26) else "absent",
                    "adVorbis": False if _ios_at_least(26) else "absent",
                    "adMp4a67": False if _ios_at_least(26) else "absent",
                    "adMp4a4023": False if _ios_at_least(26) else "absent",
                    "aeMp3": False if _ios_at_least(26) else "absent",
                    "aeFlac": False if _ios_at_least(26) else "absent",
                    "aeVorbis": False if _ios_at_least(26) else "absent"}),
            "Worker：AudioDecoder 认 opus / pcm-s16，不认 pcm-s20（F-133）": (
                isinstance(wk_main.get("wcCodecs"), dict)
                and (wk_main["wcCodecs"].get("adOpus") is True
                     and wk_main["wcCodecs"].get("adPcm") is True
                     and wk_main["wcCodecs"].get("adPcmBad") is False)
                if _ios_at_least(26) else
                all(wk_main["wcCodecs"].get(k) == "absent"
                    for k in ("adOpus", "adPcm", "adPcmBad"))),
            # F-133 延伸：构造文案本身（不只静态方法）。页面走 repair 规格，
            # Worker 走晚层 ctorMsg——两处都必须把 Blink 长句换成 WebKit 短文案。
            "页面：repair 面接口的构造文案 == WebKit（F-133 延伸）": (
                _ctor_rows_ok((state.get("addMembers") or {}).get("iface", {}))),
            "Worker：repair 接口的构造文案 == WebKit（F-133 延伸）": (
                _ctor_rows_ok(wk_main.get("wkCtor"))),
            "Worker：AudioDecoder 仍是真原生实例（repair 没换实例形态）": (
                isinstance(wk_main.get("wkCtor"), dict)
                and ((_ios_at_least(26)
                      and wk_main["wkCtor"].get("__ad") == {
                          "state": "unconfigured", "dq": 0, "realProto": True})
                     or (not _ios_at_least(26)
                         and str(wk_main["wkCtor"].get("__ad")).startswith("ERR:")))),
            # 第九十三轮（F-231①）：实例口与静态口必须用同一张能力表——
            # configure 收下不支持的 codec、state 变 configured、下一个任务再
            # 报 NotSupportedError 并关实例。此前只测静态口，实例口整族漏网。
            "页面：VideoDecoder/Encoder 的 configure 判死态 == WebKit（F-231①）": (
                _wc_cfg_rows_ok((state.get("addMembers") or {}).get("wcCfg"))),
            "Worker：VideoDecoder/Encoder 的 configure 判死态 == WebKit（F-231①）": (
                _wc_cfg_rows_ok(wk_main.get("wcCfg"), worker=True)),
            # 第六十一轮：成员级文案（configure/decode/encode/close/state getter）
            # 与重载别名键。构造文案已经接管，成员这一层此前整族漏网——检测站
            # 用 `Proto.method.call({})` 一句就能分辨 Blink/WebKit。
            "页面：WebCodecs 成员级异常文案 == WebKit（F-132/F-147）": (
                _wc_mem_rows_ok((state.get("addMembers") or {}).get("wcMem"))),
            "Worker：WebCodecs 成员级异常文案 == WebKit（F-132/F-147）": (
                _wc_mem_rows_ok(wk_main.get("wkMem"))),
            # 第六十二轮：成员这一层之外，构造器的 init 字典与闭合态也各自成族。
            # Blink 把 null/undefined 当类型错误、按正序报必填成员、把字典 getter
            # 的异常包成 TypeError，闭合态那句还带内核自己的动词（configure 报
            # 'decode'）——四条都是单独一行判据，改错任何一条这里就红。
            "页面：WebCodecs 构造器 init 字典与闭合态文案 == WebKit（F-202/F-203）": (
                _wc_init_rows_ok((state.get("addMembers") or {}).get("wcInit"))),
            "Worker：WebCodecs 构造器 init 字典与闭合态文案 == WebKit（F-202/F-203）": (
                _wc_init_rows_ok(wk_main.get("wkInit"), sync_only=True)),
            "Worker：WebCodecs flush 的拒绝文案 == WebKit（F-203）": (
                _wc_flush_rows_ok(wk_main.get("wcFlush"))),
            # 第六十三轮：codec 四类之外，数据四类（两个 chunk + AudioData +
            # VideoFrame）的 init 字典也各有一族文案；Worker 走同一层接管，
            # 所以两边都要单独立一行。
            "页面：数据类构造器 init 字典文案 == WebKit（F-202b）": (
                _wc_data_rows_ok((state.get("addMembers") or {}).get("wcData"))),
            "Worker：数据类构造器 init 字典文案 == WebKit（F-202b）": (
                _wc_data_rows_ok(wk_main.get("wkData"))),
            # 第六十四轮：同一批构造器再往下一层——转换过了才轮到有效性检查，
            # Blink 在这里的句式与 WebKit 完全不同（五句 vs 十几句）。页面与
            # Worker 各一行，字节数那族还顺带锁住平面字节公式。
            "页面：数据类构造器有效性层文案 == WebKit（F-205）": (
                _wc_val_rows_ok((state.get("addMembers") or {}).get("wcVal"))),
            "Worker：数据类构造器有效性层文案 == WebKit（F-205）": (
                _wc_val_rows_ok(wk_main.get("wkVal"), worker=True)),
            # 第八十二轮：图像形 VideoFrame 的两个数值成员（接受域 + MediaTime
            # 往返回读 + 沿袭 + clone）。Vn 组随 Vb/Vi 一起过，见 _WC_VAL_ROWS。
            "页面：图像形 VideoFrame 数值成员 == WebKit（F-208）": (
                isinstance((state.get("addMembers") or {}).get("wcVal"), dict)
                and (state.get("addMembers") or {})["wcVal"].get("Vn")
                == _WC_VAL_ROWS["Vn"]),
            # 第八十七轮（F-229）：buffer 形 coded 尺寸、rect identity、派生形
            # 上界、allocationSize 的 rect 校验。Vc 组随 Vb/Vi 一起过。
            "页面：VideoFrame coded 尺寸与 rect 面 == WebKit（F-229）": (
                isinstance((state.get("addMembers") or {}).get("wcVal"), dict)
                and (state.get("addMembers") or {})["wcVal"].get("Vc")
                == _WC_VAL_ROWS["Vc"]),
            "Worker：VideoFrame coded 尺寸与 rect 面 == WebKit（F-229）": (
                isinstance(wk_main.get("wkVal"), dict)
                and wk_main["wkVal"].get("Vc") == _WC_VAL_ROWS["Vc"]),
            # 第八十八轮（F-209）：canvas 源的 colorSpace（全 null）与 format
            # （BGRA）。Vd 组随 Vb/Vi 一起过，见 _WC_VAL_ROWS。
            "页面：VideoFrame colorSpace 与 canvas 源 format == WebKit（F-209）": (
                isinstance((state.get("addMembers") or {}).get("wcVal"), dict)
                and (state.get("addMembers") or {})["wcVal"].get("Vd")
                == _WC_VAL_ROWS["Vd"]),
            "Worker：VideoFrame colorSpace 与 canvas 源 format == WebKit（F-209）": (
                isinstance(wk_main.get("wkVal"), dict)
                and wk_main["wkVal"].get("Vd") == _WC_VAL_WK_SUBSET["Vd"]),
            # 第八十九轮（F-230）：`VideoColorSpace` 的枚举接受域与文案。
            "页面：VideoColorSpace 枚举接受域与文案 == WebKit（F-230）": (
                isinstance((state.get("addMembers") or {}).get("wcVal"), dict)
                and (state.get("addMembers") or {})["wcVal"].get("Ve")
                == _WC_VAL_ROWS["Ve"]),
            "Worker：VideoColorSpace 枚举接受域与文案 == WebKit（F-230）": (
                isinstance(wk_main.get("wkVal"), dict)
                and wk_main["wkVal"].get("Ve") == _WC_VAL_ROWS["Ve"]),
            # 第九十轮（F-211）：NV12 奇数可见尺寸与 I422A 的格式门。
            "页面：NV12 奇数尺寸与 I422A 格式门 == WebKit（F-211）": (
                isinstance((state.get("addMembers") or {}).get("wcVal"), dict)
                and (state.get("addMembers") or {})["wcVal"].get("Vf")
                == _WC_VAL_ROWS["Vf"]),
            "Worker：NV12 奇数尺寸与 I422A 格式门 == WebKit（F-211）": (
                isinstance(wk_main.get("wkVal"), dict)
                and wk_main["wkVal"].get("Vf") == _WC_VAL_ROWS["Vf"]),
            # 第九十一轮（F-204②）：图像源的三种状态句，且这门早于
            # `timestamp is not provided`。Worker 侧只有 OffscreenCanvas 5 行。
            "页面：VideoFrame 图像源状态门 == WebKit（F-204②）": (
                isinstance((state.get("addMembers") or {}).get("wcVal"), dict)
                and (state.get("addMembers") or {})["wcVal"].get("Vg")
                == _WC_VAL_ROWS["Vg"]),
            "Worker：VideoFrame 图像源状态门 == WebKit（F-204②）": (
                isinstance(wk_main.get("wkVal"), dict)
                and wk_main["wkVal"].get("Vg") == _WC_VAL_WK_SUBSET["Vg"]),
            # 第九十二轮（F-204①）：configure/flush 之后的第一块必须是 key。
            # WebKit 只有 m_isKeyChunkRequired 一个标志；Blink 多两道同步门
            # （AVC/HEVC 缺 description、key 标记但载荷不是关键帧），都是
            # 「仿真比真机严」，必须放行。ad_* 三行走 AudioDecoder（26 前缺席）。
            "页面：VideoDecoder key 块门 == WebKit（F-204①）": (
                isinstance((state.get("addMembers") or {}).get("wcVal"), dict)
                and (state.get("addMembers") or {})["wcVal"].get("Vh")
                == _wc_val_vh_rows()),
            "Worker：VideoDecoder key 块门 == WebKit（F-204①）": (
                isinstance(wk_main.get("wkVal"), dict)
                and wk_main["wkVal"].get("Vh") == _wc_val_vh_rows()),
            # 第八十二轮：`AudioDataCopyToOptions`（allocationSize 可省 +
            # 四类异常措辞 + arity）。At 组同样随 Vb/Vi 一起过，见 _WC_VAL_ROWS。
            # AudioData 在 iOS 26 之前整个接口不存在，低版本档必须读到 absent
            # ——与 _wc_val_rows_ok 的版本门同口径。
            "页面：AudioDataCopyToOptions == WebKit（F-207）": (
                isinstance((state.get("addMembers") or {}).get("wcVal"), dict)
                and (state.get("addMembers") or {})["wcVal"].get("At")
                == (_WC_VAL_ROWS["At"] if _ios_at_least(26) else "absent")),
            "Worker：AudioDataCopyToOptions == WebKit（F-207）": (
                isinstance(wk_main.get("wkVal"), dict)
                and wk_main["wkVal"].get("At")
                == (_WC_VAL_ROWS["At"] if _ios_at_least(26) else "absent")),
            # 第九十四轮（F-232）：RTCPeerConnection 的字典转换、ICE URL 校验
            # 链与 getConfiguration 反射。Worker 里 RTCPeerConnection 整个不
            # 存在（页面专属接口），故只有页面一行。
            "页面：RTCPeerConnection 字典/URL/反射 == WebKit（F-232）": (
                (state.get("addMembers") or {}).get("wcRtc") == _WC_RTC_ROWS),
            # 第九十五轮（F-233）：RTCSessionDescription / RTCIceCandidate /
            # createDataChannel 的字典转换、只读成员与校验链。同 F-232，页面
            # 专属接口，Worker 里不存在。
            "页面：RTC 描述/候选/数据通道 == WebKit（F-233）": (
                (state.get("addMembers") or {}).get("wcRtc2") == _WC_RTC2_ROWS),
            # 成员表里 `name:arity` 是「方法的 length」，不是成员名。页面补建
            # 过去没解析这段后缀，把 configure:1 / decode:1 / encode:1 /
            # setHeaderValue:1 当成字面键装上了原型——WebKit 44 个原型普查 0
            # 命中，Blink 原生也 0（Android 档实测无这些键），所以纯漏网。
            "页面：补建原型上没有 `name:arity` 字面键（后缀已解析）": all(
                not re.fullmatch(r"[A-Za-z]+:\d+", k)
                for v in ((state.get("addMembers") or {}).get("iface") or {}).values()
                if isinstance(v, dict) for k in (v.get("proto") or [])),
            "UA-CH 不存在（Safari/CriOS 均无该 API）": state["uaData"] == "ABSENT",
            "getBattery 不存在（WKWebView 无该 API）": state["hasGetBattery"] is False,
            "deviceMemory 不暴露（WKWebView 无该 API）": state["deviceMemory"] is None,
            "connection 不存在（Safari/CriOS 均无该 API）": state["hasConnection"] is False,
            "Worker（页面）：无 connection.type（WKWebView 行为）": wk_main.get("connType") == "<none>",
            "Worker（页面）：无 downlinkMax/ontypechange（整块缺席）": (
                wk_main.get("connDlMax") == "<absent>"
                and wk_main.get("connOnType") == "<absent>"),
            # ---- P2-5 后半：env(safe-area-inset-*) 计算值 ----
            "安全区：cover 页面 env() == 机型口径（top/bottom）": (
                sa_cover.get("viewportFitCover") is True
                and sa_cover.get("top") == f"{int(sa_spec.get('top', 0))}px"
                and sa_cover.get("bottom") == f"{int(sa_spec.get('bottom', 0))}px"),
            "安全区：no-cover 按机型校准值（缺省仍为 0）": (
                sa_plain.get("viewportFitCover") is False
                and sa_plain.get("top") == f"{int(sa_plain_spec.get('top', 0))}px"
                and sa_plain.get("bottom") == f"{int(sa_plain_spec.get('bottom', 0))}px"),
            "安全区：跨导航不残留（二次 cover 与首次一致）": (
                sa_again.get("top") == sa_cover.get("top")
                and sa_again.get("bottom") == sa_cover.get("bottom")),
            "安全区：max-inset 同步下发（与 inset 同值）": (
                sa_cover.get("topMax") == sa_cover.get("top")),
            # ---- F-238：横向溢出页的视口读数 ----
            # 溢出页**本身**要真的溢出，否则这一组断言空转（页面没加载成功时
            # scrollW 会是上一页的值，断言也会在这里先失败）。
            "横向溢出页：内容确实溢出（scrollW > clientW）": (
                isinstance(vpo.get("scrollW"), int)
                and isinstance(vpo.get("clientW"), int)
                and vpo["scrollW"] > vpo["clientW"]),
            # 真机 WebKit 在 `width=device-width` 页面上不 shrink-to-fit：
            # innerWidth 恒等于布局视口宽（= documentElement.clientWidth）。
            # 裸 Blink 会撑到内容宽度并缩到 0.62，三个读数一起错。
            "横向溢出页：innerWidth == clientWidth（WebKit 不 shrink-to-fit）": (
                vpo.get("innerW") == vpo.get("clientW")),
            "横向溢出页：visualViewport.width == clientWidth": (
                vpo.get("vvW") == vpo.get("clientW")),
            "横向溢出页：visualViewport.scale == 1（不施加补偿缩放）": (
                vpo.get("vvS") == 1),
            "横向溢出页：innerHeight == 首屏视口高（与不溢出页一致）": (
                vpo.get("innerH") == vp_h),
            # F-48 的工具栏 inset 在溢出页上同样成立（scale=1，故与普通页同值）。
            "横向溢出页：工具栏 inset 仍在（innerH - vvH ≥ 40）": (
                isinstance(vpo.get("vvH"), (int, float))
                and vpo.get("innerH") - vpo.get("vvH") >= 40),
            # ---- P1-3：iOS 真机口径（HEVC 仅 hvc1）----
            # F-199 / 18.4：WebM 是 iOS 17.4 起（AVFoundation 带 WebM 解码器），
            # Ogg 容器是 iOS 18.4 起（WebKit 自家 Safari 18.4 发布说明逐字点名
            # iOS 18.4，caniuse ogg-vorbis 的 ios_saf 同版转 y）。两者阈值不同，
            # 断言必须按 profile 版本推导，不能写死整族 ''。
            # video/ogg 在所有版本都是 ''——Ogg 支持只覆盖音频容器（AVFoundation
            # 无 theora 解码器）。
            "canPlayType：webm 按版本门控（≥17.4 可播、否则整族 ''）": (
                (state.get("canPlay") or {}).get("webm")
                == ("maybe" if _ios_at_least(17, 4) else "")
                and (state.get("canPlay") or {}).get("webmVp8")
                == ("probably" if _ios_at_least(17, 4) else "")
                and (state.get("canPlay") or {}).get("webmVp9")
                == ("probably" if _ios_at_least(17, 4) else "")),
            "canPlayType：ogg 按版本门控（≥18.4 可播、否则整族 ''）": (
                (state.get("canPlay") or {}).get("ogg")
                == ("maybe" if _ios_at_least(18, 4) else "")
                and (state.get("canPlay") or {}).get("oggVorbis")
                == ("probably" if _ios_at_least(18, 4) else "")
                and (state.get("canPlay") or {}).get("oggOpus")
                == ("probably" if _ios_at_least(18, 4) else "")),
            "canPlayType：video/ogg 全版本 == ''（Ogg 只覆盖音频容器）": (
                (state.get("canPlay") or {}).get("videoOgg") == ""),
            "canPlayType：hvc1 两档 == 'probably'，hev1 == ''": (
                (state.get("canPlay") or {}).get("hvc1") == "probably"
                and (state.get("canPlay") or {}).get("hvc1Full") == "probably"
                and (state.get("canPlay") or {}).get("hev1") == ""),
            "canPlayType：MP4/AVC 仍可播（未误伤原生面）": (
                (state.get("canPlay") or {}).get("mp4Avc") == "probably"),
            # 大小写语义分两套：静态容器走 ComparableLettersLiteral（忽略
            # 大小写），动态项（ogg/flac/caf/mp2t）走 HashSet<String> 精确匹配。
            # 'AUDIO/OGG' 属动态项 → 全版本 ''，与 codec 名大小写无关。
            "canPlayType：ogg 容器名大小写敏感（'AUDIO/OGG' == ''）": (
                (state.get("canPlay") or {}).get("upperCase") == ""),
            "canPlayType：原生外观 + 坏 receiver 抛 TypeError": (
                (state.get("canPlay") or {}).get("native") is True
                and (state.get("canPlay") or {}).get("length") == 1
                and (state.get("canPlay") or {}).get("illegal") == "TypeError"),
            # ---- F-132：主世界 WebCodecs 静态面（原生 Blink 类只包静态）----
            "WebCodecs：VideoDecoder.isConfigSupported 走 WebKit 文案（F-132）": (
                isinstance(state.get("wcIcs"), dict)
                and state["wcIcs"].get("type") == "function"
                and state["wcIcs"].get("own") is True
                and state["wcIcs"].get("desc") == [True, True, True]
                and state["wcIcs"].get("length") == 1
                and state["wcIcs"].get("native") is True
                and state["wcIcs"].get("noArg")
                    == "TypeError:Not enough arguments"
                and state["wcIcs"].get("emptyCfg")
                    == "TypeError:Member WebCodecsVideoDecoderConfig.codec is"
                       " required and must be an instance of DOMString"),
            # F-85：AudioEncoder/AudioDecoder 是 Safari 26 的面（BCD
            # safari_ios 26），低版本 profile 上必须缺席——期望值按版本推导。
            "WebCodecs：AudioEncoder 校验顺序 codec→ch→rate（F-132）": (
                isinstance(state.get("wcIcs"), dict)
                and state["wcIcs"].get("aeNoRate")
                    == ("TypeError:Member WebCodecsAudioEncoderConfig.sampleRate is"
                        " required and must be an instance of unsigned long"
                        if _ios_at_least(26) else "absent")),
            "WebCodecs：codec 矩阵 == WebKit 谓词（F-132/F-146）": (
                isinstance(state.get("wcIcs"), dict)
                and {k: v for k, v in state["wcIcs"].items()
                     if k in ("vp8", "avc1", "hvc1", "hev1", "vp09", "vp09p2",
                              "av01", "h264", "vp9", "eAvc1", "eHevc",
                              "eAv01", "adOpus", "adPcm", "adPcmBad",
                              "vp8Legacy", "vp09Single", "adFlac", "adVorbis",
                              "adMp4a67", "adMp4a4023", "aeMp3", "aeFlac",
                              "aeVorbis")} == {
                    "vp8": True, "avc1": True, "hvc1": True, "hev1": True,
                    "vp09": True, "vp09p2": True, "av01": False,
                    "h264": False, "vp9": False,
                    "eAvc1": True, "eHevc": True, "eAv01": False,
                    # 26 以下 AudioDecoder/AudioEncoder 缺席，qa()/qae() 返回 'absent'
                    "adOpus": True if _ios_at_least(26) else "absent",
                    "adPcm": True if _ios_at_least(26) else "absent",
                    "adPcmBad": False if _ios_at_least(26) else "absent",
                    # F-146 背离项：legacy 拼写与单位数字段按基线收紧，
                    # flac/vorbis/mp4a 非表内 OTI/ae:mp3 按基线锚点全 no
                    "vp8Legacy": False, "vp09Single": False,
                    "adFlac": False if _ios_at_least(26) else "absent",
                    "adVorbis": False if _ios_at_least(26) else "absent",
                    "adMp4a67": False if _ios_at_least(26) else "absent",
                    "adMp4a4023": False if _ios_at_least(26) else "absent",
                    "aeMp3": False if _ios_at_least(26) else "absent",
                    "aeFlac": False if _ios_at_least(26) else "absent",
                    "aeVorbis": False if _ios_at_least(26) else "absent"}),
            "WebCodecs：VideoFrame 构造器保持原生（品牌校验未破坏）": (
                isinstance(state.get("wcIcs"), dict)
                and state["wcIcs"].get("vfNative") is True),
            # ---- F-135：mediaCapabilities 收口（只包原型两方法，构造器/实例留原生）----
            # 期望值锚定 Playwright WebKit 27.2 实测；AV1 两行按机型硬解门控分叉。
            "mediaCapabilities：构造器/实例原生，两方法可写可枚举可配置": (
                isinstance(state.get("mcCap"), dict)
                and state["mcCap"].get("ctor") == "function"
                and state["mcCap"].get("inst") is True
                and state["mcCap"].get("decDesc") == [True, True, True]
                and state["mcCap"].get("encDesc") == [True, True, True]
                and state["mcCap"].get("decLen") == 1
                and state["mcCap"].get("encLen") == 1
                and state["mcCap"].get("ctorNative") is True),
            # oggOpus 按版本门控：Ogg 容器 iOS 18.4 起才有（与 canPlayType、
            # MSE 两处同源），低版本 profile 上 AVFoundation 没有该解码器，
            # 走 __mcZero() 的 '---'。
            "mediaCapabilities：decodingInfo 文件面 == WebKit 27.2": (
                isinstance(state.get("mcDec"), dict)
                and {k: v for k, v in state["mcDec"].items()
                     if k in ("avc1", "hvc1", "hev1", "vp9mp4", "vp9webm",
                              "mp4v", "mp4a", "aacBare", "flac", "opusMp4",
                              "oggOpus", "alac", "unqAvc1", "unqTrail")} == {
                    "avc1": "Smp", "hvc1": "Smp", "hev1": "---",
                    "vp9mp4": "Smp", "vp9webm": "---",
                    "mp4v": "Sm-", "mp4a": "S--", "aacBare": "---",
                    "flac": "S--", "opusMp4": "---",
                    "oggOpus": ("S--" if _ios_at_least(18, 4) else "---"),
                    "alac": "S--", "unqAvc1": "Smp", "unqTrail": "Smp"}),
            "mediaCapabilities：AV1 解码按机型硬解门控（F-135）": (
                isinstance(state.get("mcDec"), dict)
                and state["mcDec"].get("av01") == ("Smp" if _av1 else "---")
                and state["mcDec"].get("rtcAv1")
                    == ("Smp" if _av1 else "S--")),
            # iOS 的 WebRTC VP9 硬件解码位恒 false（LibWebRTCProvider 默认实现），
            # 与 macOS 的 Smp 分叉，走软件解码表；flexfec-03 在接收表里。
            "mediaCapabilities：decodingInfo WebRTC 面（VP9 走 iOS 软件口径）": (
                isinstance(state.get("mcDec"), dict)
                and {k: v for k, v in state["mcDec"].items()
                     if k in ("rtcVp8", "rtcVp9", "rtcH264", "rtcH265",
                              "rtcFlexfec")} == {
                    "rtcVp8": "Sm-", "rtcVp9": "Sm-", "rtcH264": "Smp",
                    "rtcH265": "Smp", "rtcFlexfec": "S--"}),
            "mediaCapabilities：异常文案与坏 receiver 校验 == WebKit": (
                isinstance(state.get("mcDec"), dict)
                and state["mcDec"].get("mp4Bare")
                    == "REJ:TypeError:Type error"
                and state["mcDec"].get("noArg")
                    == "REJ:TypeError:Not enough arguments"
                and state["mcDec"].get("badRecv")
                    == "REJ:TypeError:Can only call MediaCapabilities.decodingInfo"
                       " on instances of MediaCapabilities"),
            # 发送能力表取自 GetRtpSenderCapabilities：没有 flexfec-03（只收不发）
            "mediaCapabilities：encodingInfo 全表 == WebKit 27.2（flexfec 只收不发）": (
                isinstance(state.get("mcEnc"), dict)
                and {k: v for k, v in state["mcEnc"].items()
                     if k in ("h264", "h265", "vp8", "vp9", "av1", "rtx",
                              "red", "ulpfec", "flexfec", "opus",
                              "record")} == {
                    "h264": "Smp", "h265": "Smp", "vp8": "S--", "vp9": "S--",
                    "av1": "S--", "rtx": "S--", "red": "S--", "ulpfec": "S--",
                    "flexfec": "---", "opus": "S--", "record": "---"}
                and state["mcEnc"].get("noArg")
                    == "REJ:TypeError:Not enough arguments"),
            # ---- F-23：iOS 走 ANGLE-Metal，扩展集与 macOS WebKit 同源 ----
            # 真机**有** S3TC/BPTC/polygon_mode（此前误按「移动 GPU 不导出」
            # 剔除，属反向判据），只有 Spectre 侧信道计时扩展被 Apple 封禁。
            "WebGL：S3TC/BPTC 等在位（iOS ANGLE-Metal 真机口径）": (
                bool((state.get("webglSurface") or {}).get("getExtS3tcBool")) is True
                and ((state.get("webglSurface") or {}).get("gl2HasS3tc") is True)),
            "WebGL：EXT_disjoint_timer_query 缺席（iOS）": (
                (state.get("webglSurface") or {}).get("hasTimerQuery") is False
                and (state.get("webglSurface") or {}).get("gl2HasTimer") is False),
            "WebGL：WEBKIT_WEBGL_compressed_texture_pvrtc 补入（iOS 家族特征）": (
                (state.get("webglSurface") or {}).get("getExtPvrtc") is True
                and (state.get("webglSurface") or {}).get("pvrtcConst") == 0x8C02
                and any("pvrtc" in x.lower()
                        for x in ((state.get("webglSurface") or {}).get("exts") or []))),
            "WebGL：移动纹理扩展保留（ASTC/ETC）": (
                (state.get("webglSurface") or {}).get("getExtAstc") is True),
            # F-16 / F-91：版本串按枚举映射为 WebKit 真值。WebGL1 的
            # SHADING_LANGUAGE_VERSION 自带 `(1.0)` 版本后缀，不是 Chromium
            # 后缀，不能被「剥尾部括号」的通用正则吃掉。
            "WebGL：VERSION / SHADING_LANGUAGE_VERSION 为 WebKit 口径": (
                (state.get("webglSurface") or {}).get("glVersion") == "WebGL 1.0"
                and (state.get("webglSurface") or {}).get("glSL")
                == "WebGL GLSL ES 1.0 (1.0)"
                and (state.get("webglSurface") or {}).get("gl2Version") == "WebGL 2.0"
                and (state.get("webglSurface") or {}).get("gl2SL") == "WebGL GLSL ES 3.00"),
            # F-22：真机 WebGLContextAttributes 只有 8 个字段
            "WebGL：getContextAttributes 仅 8 字段（无 desynchronized/xrCompatible）": (
                (state.get("webglSurface") or {}).get("ctxAttrs") == [
                    "alpha", "antialias", "depth", "failIfMajorPerformanceCaveat",
                    "powerPreference", "premultipliedAlpha", "preserveDrawingBuffer",
                    "stencil"]),
            "WebGL：MAX_* 为移动档且未知枚举仍为 null": (
                (state.get("webglSurface") or {}).get("limits", {}).get("MAX_TEXTURE_SIZE") == 16384
                and (state.get("webglSurface") or {}).get("limits", {}).get("MAX_VIEWPORT_DIMS") == [16384, 16384]
                and (state.get("webglSurface") or {}).get("unknownEnum") is None),
            "WebGL：getParameter 原生形态 + 坏 receiver 抛 TypeError": (
                (state.get("webglSurface") or {}).get("getParamLength") == 1
                and (state.get("webglSurface") or {}).get("getExtListLength") == 0
                and (state.get("webglSurface") or {}).get("badReceiver") == "TypeError"),
            "WebGL2：S3TC 同样在位（ANGLE-Metal 同源）": (
                (state.get("webglSurface") or {}).get("gl2HasS3tc") is True),
            "Worker（页面）：WebGL 渲染器 == 主文档（OffscreenCanvas 同口径）": (
                isinstance(wk_main.get("glRenderer"), list)
                and wk_main["glRenderer"] == [gl.get("vendor"), gl.get("renderer")]),
            "Worker（跨域 iframe）：WebGL 渲染器 == 主文档": (
                isinstance(fr_worker.get("glRenderer"), list)
                and fr_worker["glRenderer"] == [gl.get("vendor"), gl.get("renderer")]),
            "Worker（页面）：WebGL 扩展集与主文档同口径（S3TC 在位 / 计时缺席）": (
                isinstance(wk_main.get("glExt"), dict)
                and wk_main["glExt"].get("s3tc") is True
                and wk_main["glExt"].get("pvrtc") is True
                and wk_main["glExt"].get("timer") is False
                and wk_main["glExt"].get("count") == (state.get("webglSurface") or {}).get("extCount")),
            "Worker（跨域 iframe）：WebGL 扩展集同口径": (
                isinstance(fr_worker.get("glExt"), dict)
                and fr_worker["glExt"].get("s3tc") is True
                and fr_worker["glExt"].get("timer") is False),
            # ---- F-06：PerformanceObserver.supportedEntryTypes 静态面 ----
            "supportedEntryTypes == WebKit 8 项定序": (
                state.get("poTypes") == [
                    "event", "first-input", "largest-contentful-paint",
                    "mark", "measure", "navigation", "paint", "resource"]),
            "supportedEntryTypes：FrozenArray 语义（冻结 + 数据属性 + 写入被拒）": (
                state.get("poFrozen") is True
                and (state.get("poDesc") or {}).get("get") == "undefined"
                and (state.get("poDesc") or {}).get("writable") is False
                and (state.get("poDesc") or {}).get("enumerable") is True
                and (state.get("poDesc") or {}).get("configurable") is True
                and (isinstance(state.get("poWriteBlocked"), str)
                     and state["poWriteBlocked"].startswith('["event"'))),
            # ---- F-17：AudioContext 状态机与成员面 ----
            "AudioContext.state：无手势时为 suspended": (
                (state.get("audioState") or {}).get("state") == "suspended"),
            "AudioContext：playbackStats/sinkId/onsinkchange 缺席（Safari 未实现）": (
                (state.get("audioMembers") or {}).get("sinkId") is False
                and (state.get("audioMembers") or {}).get("setSinkId") is False
                and (state.get("audioMembers") or {}).get("onsinkchange") is False
                and (state.get("audioMembers") or {}).get("playbackStats") is False
                and (state.get("audioMembers") or {}).get("basePlaybackStats") is False),
            # ---- F-96：baseLatency 按平台常量（WebKit 128 样本） ----
            # 真机 = framesPerBuffer(128) / sampleRate，与采样率无关的
            # **样本数**恒定；Blink 除的是自己的缓冲深度（48k 256 /
            # 44.1k 236 / 96k 512）。断言样本数而非浮点值，避免 1/44100
            # 这类除法的末位抖动。
            "AudioContext.baseLatency = 128 样本 / sampleRate（WebKit 口径）": (
                abs(((state.get("audioLatency") or {}).get("samples") or 0) - 128) < 1e-6
                and abs(((state.get("audioLatency") or {}).get("s44Samples") or 0) - 128) < 1e-6),
            "AudioContext.baseLatency：关闭后归 0、state 读 closed": (
                (state.get("audioLatency") or {}).get("closedBase") == 0
                and (state.get("audioLatency") or {}).get("closedState") == "closed"),
            # ---- F-44（修正 F-18）：iPhone 自然方向是竖屏 ----
            # WebKit naturalScreenOrientationType()：iPad → landscape-primary，
            # 其余 iOS → portrait-primary；angle 按该表查，所以 iPhone 竖屏
            # 恒 0、iPad 竖持恒 90。旧口径写死 90 会造出
            # 「portrait-primary × angle=90」这种真机不存在的组合（自洽性即
            # 一行判据）；反过来对 iPad 断言 0 也会误报——自然方向是横屏。
            "screen.orientation.angle 与设备自然方向一致（iPhone 0 / iPad 90）": (
                state.get("orientAngle")
                == (90 if extra.get("deviceType") == "tablet" else 0)
                and (state.get("orientType") or "").startswith("portrait")),
            # ---- F-19：container-only 查询为 maybe，codecs 查询走扩展判定 ----
            "canPlayType：容器名查询 == 'maybe'（无 codecs 不判死）": all(
                (state.get("canPlayIos") or {}).get(k) == "maybe"
                for k in ("mpeg", "aac", "mp3", "flac", "quicktime", "hls")),
            "canPlayType：codecs 查询 == 'probably'（AVFoundation 可解码）": all(
                (state.get("canPlayIos") or {}).get(k) == "probably"
                for k in ("mp3Codec", "flacMp4", "mp4a405", "dvh1", "avc1Codec")),
            "canPlayType：audio/flac 带 codecs 反而不可播（WebKit 实测 ''）": (
                (state.get("canPlayIos") or {}).get("flacCodec") == ""),
            "canPlayType：AV1 按机型能力位 / video-h264 == ''": (
                (state.get("canPlayIos") or {}).get("av01") == (
                    "probably" if _ios_av1_capable(
                        str((extra or {}).get("model") or ""),
                        str((extra or {}).get("marketName") or "")) else "")
                and (state.get("canPlayIos") or {}).get("unknownH264") == ""
                and (state.get("canPlayIos") or {}).get("emptyStr") == ""),
            # ---- F-143：兜底改白名单语义（表外不再透传宿主 Blink）----
            # 旧实现这几条全部继承 Blink：opus/mp3-in-mp4 → probably、
            # x-matroska → maybe、hev1 版本化串 → probably（F-124）。
            # 真机口径来自 WebKit MIMETypeCache::canDecodeType：
            # opus-in-mp4 走 canDecodeExtendedType 的免责分支；mp3 只被
            # audio/mpeg 的 shouldOverrideExtendedType 特例放行；x-matroska
            # 不在 30 项容器白名单内；hev1 版本化串不被 AVFoundation 接受。
            "canPlayType（F-143）：表外串一律 ''（opus/mp3-in-mp4、mkv、hev1 版本化）": all(
                (state.get("canPlayIos") or {}).get(k) == ""
                for k in ("opusMp4", "mp3Mp4", "mkv", "mkvCodec", "hev1Full", "avi")),
            "canPlayType（F-143）：白名单容器族裸查询 == 'maybe'（F-125 整族）": all(
                (state.get("canPlayIos") or {}).get(k) == "maybe"
                for k in ("gpp2", "aiff", "basic", "xm4a", "mp2t", "caf", "aacp")),
            "canPlayType（F-143）：白名单容器 + codecs 走扩展判定": (
                (state.get("canPlayIos") or {}).get("wavePcm") == "probably"
                # audio/ogg 不在 30 项静态白名单内，而是 AVFoundation 的动态项：
                # iOS 18.4 起才进表（裸查询 'maybe'），此前为 ''。
                and (state.get("canPlayIos") or {}).get("oggContainer")
                == ("maybe" if _ios_at_least(18, 4) else "")
                # video/webm 同理由版本门控（17.4 起）。
                and (state.get("canPlayIos") or {}).get("webmCodec")
                == ("probably" if _ios_at_least(17, 4) else "")),
            "canPlayType（F-143）：无参抛 Not enough arguments（WebKit 文案）": (
                (state.get("canPlayIos") or {}).get("noArg")
                == "TypeError:Not enough arguments"),
            # ---- F-20：Permissions.query 分州口径 ----
            "Permissions：加速度计/陀螺仪/midi/display-capture 抛 NotSupportedError": all(
                (state.get("perms") or {}).get(k) == "throw:NotSupportedError"
                for k in ("accelerometer", "gyroscope", "midi", "display-capture")),
            "Permissions：background-sync/clipboard/persistent-storage 抛 TypeError": all(
                (state.get("perms") or {}).get(k) == "throw:TypeError"
                for k in ("background-sync", "clipboard-read", "clipboard-write",
                          "persistent-storage", "local-fonts")),
            "Permissions：screen-wake-lock/storage-access/push == prompt（反向项）": all(
                (state.get("perms") or {}).get(k) == "prompt"
                for k in ("screen-wake-lock", "storage-access", "push")),
            # ---- F-26 / F-27：Chromium 专属原型成员缺席 ----
            "原型成员：RTCPeerConnection addStream 家族缺席": (
                (state.get("protoDrop") or {}).get("rtc", {}).get("addStream") is False
                and (state.get("protoDrop") or {}).get("rtc", {}).get("getLocalStreams") is False
                and (state.get("protoDrop") or {}).get("rtc", {}).get("createDTMFSender") is False
                and (state.get("protoDrop") or {}).get("rtc", {}).get("onaddstream") is False),
            "原型成员：FontFace 度量覆写 / HTMLInputElement.incremental 缺席": (
                (state.get("protoDrop") or {}).get("fontFace", {}).get("ascentOverride") is False
                and (state.get("protoDrop") or {}).get("fontFace", {}).get("variant") is False
                and (state.get("protoDrop") or {}).get("inputIncremental", {}).get("incremental") is False),
            "原型成员：Element.moveBefore/setHTML、Document.wasDiscarded 缺席": (
                (state.get("protoDrop") or {}).get("element", {}).get("moveBefore") is False
                and (state.get("protoDrop") or {}).get("element", {}).get("setHTML") is False
                and (state.get("protoDrop") or {}).get("document", {}).get("wasDiscarded") is False),
            "原型成员：EventTarget.when、File.lastModifiedDate、ImageData.pixelFormat 缺席": (
                (state.get("protoDrop") or {}).get("eventTarget", {}).get("when") is False
                and (state.get("protoDrop") or {}).get("file", {}).get("lastModifiedDate") is False
                and (state.get("protoDrop") or {}).get("imageData", {}).get("pixelFormat") is False),
            "原型成员：WebGL makeXRCompatible / Screen.isExtended 缺席": (
                (state.get("protoDrop") or {}).get("webgl", {}).get("makeXRCompatible") is False
                and (state.get("protoDrop") or {}).get("screen", {}).get("isExtended") is False),
            # ---- F-106：删除表挂在 WebGL2（真实宿主），WebGL1 保持缺席 ----
            "原型成员：WebGL2RenderingContext 四项缺席（F-106 落点）": (
                all((state.get("protoDrop") or {}).get("webgl2", {}).get(m) is False
                    for m in ("makeXRCompatible", "drawingBufferStorage",
                              "drawingBufferFormat", "unpackColorSpace"))),
            # ---- F-103：Capture Handle 双端缺席（Android 也是 false） ----
            "原型成员：Capture Handle（setCaptureHandleConfig / getCaptureHandle）缺席": (
                (state.get("protoDrop") or {}).get("mediaDevices", {})
                    .get("setCaptureHandleConfig") is False
                and (state.get("protoDrop") or {}).get("mediaTrack", {})
                    .get("getCaptureHandle") is False
                and (state.get("protoDrop") or {}).get("mediaTrack", {})
                    .get("oncapturehandlechange") is False),
            # ---- F-104：Canvas 2D 六项缺席，filter 保留（iOS 18+） ----
            "原型成员：CanvasRenderingContext2D 七项 Blink 专有属性缺席": (
                all((state.get("protoDrop") or {}).get("canvas2d", {}).get(m) is False
                    for m in ("fontKerning", "fontStretch", "fontVariantCaps",
                              "isContextLost", "lang", "textRendering"))
                and (state.get("protoDrop") or {}).get("canvas2dKeep", {})
                    .get("filter") is False),
            # ---- F-105 / F-108 / F-111 / F-112 / F-113 ----
            "原型成员：零散 Blink 成员（MediaMetadata/Recorder/Keys/Request）缺席": (
                (state.get("protoDrop") or {}).get("mediaMetadata", {}).get("chapterInfo") is False
                and (state.get("protoDrop") or {}).get("mediaRecorder", {})
                    .get("audioBitrateMode") is False
                and (state.get("protoDrop") or {}).get("mediaKeys", {})
                    .get("getStatusForPolicy") is False
                and (state.get("protoDrop") or {}).get("request", {})
                    .get("isHistoryNavigation") is False
                and (state.get("protoDrop") or {}).get("request", {})
                    .get("targetAddressSpace") is False),
            "原型成员：HTMLElement 六项事件处理器与 editContext 缺席": (
                all((state.get("protoDrop") or {}).get("htmlElement", {}).get(m) is False
                    for m in ("onbeforexrselect", "oncontextlost", "oncontextrestored",
                              "onpointerrawupdate", "onscrollsnapchange",
                              "onscrollsnapchanging", "editContext",
                              "virtualKeyboardPolicy"))),
            "原型成员：HTMLMediaElement captureStream/controlsList/loading 缺席": (
                all((state.get("protoDrop") or {}).get("mediaElement", {}).get(m) is False
                    for m in ("captureStream", "controlsList", "loading"))),
            # ---- F-122：setSinkId/sinkId 按 safari_ios=18.4 门控 ----
            "原型成员：HTMLMediaElement setSinkId/sinkId 按 18.4 门控": (
                (lambda v, m: (v >= (18, 4)
                               and m.get("setSinkId") is True
                               and m.get("sinkId") is True
                               and m.get("onsinkchange") is False)
                 or (v < (18, 4)
                     and m.get("setSinkId") is False
                     and m.get("sinkId") is False))(
                    _ios_ver, (state.get("protoDrop") or {}).get("mediaElement") or {})),
            "原型成员：HTMLIFrameElement 八项 Blink/Privacy Sandbox 属性缺席": (
                all((state.get("protoDrop") or {}).get("iframe", {}).get(m) is False
                    for m in ("adAuctionHeaders", "allowPaymentRequest", "browsingTopics",
                              "credentialless", "csp", "featurePolicy", "privateToken",
                              "sharedStorageWritable"))),
            "原型成员：HTMLAreaElement / HTMLImageElement 归因族缺席": (
                (state.get("protoDrop") or {}).get("area", {})
                    .get("interestForElement") is False
                and (state.get("protoDrop") or {}).get("area", {})
                    .get("attributionSrc") is False
                and (state.get("protoDrop") or {}).get("image", {})
                    .get("sharedStorageWritable") is False),
            "原型成员：Element.startViewTransition / onbefore* / onsearch 缺席（Document 级保留）": (
                all((state.get("protoDrop") or {}).get("elementExtra", {}).get(m) is False
                    for m in ("startViewTransition", "onbeforecopy", "onbeforecut",
                              "onbeforepaste", "onsearch"))
                and ((state.get("protoDrop") or {}).get("handlerKeep") or {})
                    .get("docSVT") is True
                # F-141：ariaNotify 是 `EnabledBySetting=IsARIANotifyEnabled`
                # 的 Element 方法，出货版 Safari 的该 pref 恒 false——真机
                # 26.5 上 Element/Document 两端都缺席（/tmp/f603/probe2.py），
                # 与版本无关，故这里必须为 False。
                and ((state.get("protoDrop") or {}).get("handlerKeep") or {})
                    .get("ariaNotify") is False),
            "事件处理器：onfocusin/onbeforecopy 落点在 Element/HTMLElement": (
                # WebKit 26.5/27.2（has_touch+is_mobile 上下文）实测：五名都在
                # Element/HTMLElement 上，document.documentElement（HTMLHtmlElement
                # → HTMLElement）与 body 一样命中，Document 侧 onbefore* 也保留。
                ((state.get("protoDrop") or {}).get("handlerKeep") or {})
                    .get("focusin") is True
                and ((state.get("protoDrop") or {}).get("handlerKeep") or {})
                    .get("beforecopyBody") is True
                and ((state.get("protoDrop") or {}).get("handlerKeep") or {})
                    .get("beforecopyRoot") is True
                and ((state.get("protoDrop") or {}).get("handlerKeep") or {})
                    .get("beforecopyDoc") is True),
            # ---- F-118 / F-119：WebKit 独有事件处理器 ----
            "事件处理器：Element 上的 5 名 WebKit 专有处理器（不可枚举，root/body 继承命中）": (
                (lambda h: bool(h)
                    and all(h.get("root", {}).get(n) is True
                            and h.get("body", {}).get(n) is True
                            and h.get("own", {}).get(n) is True
                            and h.get("enum", {}).get(n) is False
                            for n in ("onbeforeload", "onwebkitneedkey",
                                      "onwebkitpresentationmodechanged",
                                      "onwebkitcurrentplaybacktargetiswirelesschanged",
                                      "onwebkitplaybacktargetavailabilitychanged")))(
                    (state.get("protoDrop") or {}).get("webkitHandlers"))),
            "事件处理器：onpageswap/onpagereveal 只落 body/frameset（root 仍 false，可枚举）": (
                # BCD/WindowEventHandlers：Safari iOS 18.2 起才把这两个
                # handler 转发到 body/frameset；更早版本应当整族缺席。
                (lambda h: bool(h)
                    and h.get("pageswapBody") is True
                    and h.get("pagerevealBody") is True
                    and h.get("pageswapRoot") is False
                    and h.get("pagerevealRoot") is False
                    and h.get("pageswapWindow") is True
                    and h.get("bodyOwn") is True
                    and h.get("frameOwn") is True
                    and h.get("bodyEnum") is True
                    and h.get("bodyNull") is None)(
                    (state.get("protoDrop") or {}).get("webkitHandlers"))
                if _ios_at_least(18, 2) else
                (lambda h: bool(h)
                    and h.get("pageswapBody") is False
                    and h.get("pagerevealBody") is False
                    and h.get("pageswapRoot") is False
                    and h.get("pagerevealRoot") is False
                    and h.get("pageswapWindow") is True
                    and h.get("bodyOwn") is False
                    and h.get("frameOwn") is False)(
                    (state.get("protoDrop") or {}).get("webkitHandlers"))),
            # ---- F-31：storage.estimate 按设备 profile 配额且无 usageDetails ----
            "storage.estimate：quota == profile 配额且仅 {quota, usage}": (
                isinstance(state.get("storageEstimate"), dict)
                and state["storageEstimate"].get("quota")
                    == int(runtime_spec.get("storageQuotaBytes") or 1048576000)
                and state["storageEstimate"].get("keys") == ["quota", "usage"]
                and state["storageEstimate"].get("usageDetails") is False),
            # ---- F-32：enumerateDevices 无 audiooutput ----
            "enumerateDevices：无 audiooutput 项（iOS 不暴露输出设备）": (
                isinstance(state.get("deviceKinds"), list)
                and "audiooutput" not in state["deviceKinds"]),
            # ---- F-94：getSupportedConstraints 走 WebKit 白名单 ----
            # 真机是 MediaDevices.cpp 逐项回填的 15/17 项（字母序），
            # 桌面 Blink 是 36 项引擎全集。voiceIsolation 一行即判。
            # 键集随 iOS 版本变（WebKit 619/Safari 18.0 起多 backgroundBlur
            # /powerEfficient），期望值按 profile 版本推导，不写死。
            "getSupportedConstraints：无 Blink 专有键（voiceIsolation 等）": (
                isinstance(state.get("supportedConstraints"), dict)
                and state["supportedConstraints"].get("voiceIsolation") is False
                and state["supportedConstraints"].get("torch") is True
                and state["supportedConstraints"].get("zoom") is True
                and state["supportedConstraints"].get("allTrue") is True),
            "getSupportedConstraints：键集 == WebKit 白名单（按 iOS 版本）": (
                isinstance(state.get("supportedConstraints"), dict)
                and state["supportedConstraints"].get("keys")
                == sorted(
                    ["aspectRatio", "deviceId", "displaySurface",
                     "echoCancellation", "facingMode", "frameRate", "groupId",
                     "height", "sampleRate", "sampleSize", "torch", "volume",
                     "whiteBalanceMode", "width", "zoom"]
                    + (["backgroundBlur", "powerEfficient"]
                       if _ios_at_least(18) else []))),
            # ---- F-95：Android navigator.contacts 存在面 + 行为层（合并检查）----
            # Blink 桌面内核缺这个腿，Android 真机有 ContactsManager；这里补存在性 +
            # 一个最小化的行为：getProperties(['id']) 应该返回一个字段数组（≥1）。
            "navigator.contacts 存在且 CM+ 方法为 function（仅 Android）": (
                (not is_android)  # 非 Android 直接 pass
                or (isinstance(state.get("contacts"), dict)
                    and state["contacts"].get("exists") is True
                    and state["contacts"].get("CM") == "function"
                    and state["contacts"].get("select") == "function"
                    and state["contacts"].get("getProperties") == "function")),
            "navigator.contacts 缺失（非 Android）": (
                not is_android and (state.get("contacts") is None)),
            # ---- F-90：iOS 普通浏览上下文 Notification 整族缺席 ----
            # NotificationsEnabled 的 defaultValue 在 PLATFORM(IOS_FAMILY)
            # 为 false，Notification.idl / PushManager.idl / SWR+PushAPI.idl
            # 全部 EnabledBySetting 门控——普通页连名字都不存在，F-33 的
            # permission 读值断言随之作废（仅在 standalone PWA 里才有意义）。
            "Notification 整族缺席（真机普通页 typeof === 'undefined'）": (
                (state.get("notifAbsent") or {}).get("type") == "undefined"
                and (state.get("notifAbsent") or {}).get("inWin") is False
                and (state.get("notifAbsent") or {}).get("eventType") == "undefined"),
            "Push 族缺席（PushManager/PushSubscription/PushSubscriptionOptions/PushEvent/PushMessageData）": (
                all((state.get("notifAbsent") or {}).get(k) == "undefined"
                    for k in ("pushManager", "pushSub", "pushOpts",
                              "pushEvent", "pushMsg"))),
            "window.pushManager 缺席（BCD 18.4，同 PushAPIEnabled 门控）": (
                (state.get("notifAbsent") or {}).get("winPushManager") == "undefined"),
            "ServiceWorkerRegistration.prototype.pushManager 缺席": (
                (state.get("notifAbsent") or {}).get("swrPush") is False),
            # F-102：Blink 专有 / pref 门控的五项成员同删；
            # navigationPreload 默认开，真机存在，必须保留。
            "ServiceWorkerRegistration：sync/periodicSync/backgroundFetch/paymentManager/cookies 缺席，navigationPreload 保留": (
                (state.get("notifAbsent") or {}).get("swrDrops") not in (None, "absent", "ERR")
                and not any((state.get("notifAbsent") or {}).get("swrDrops", {}).get(n)
                            for n in ("sync", "periodicSync", "backgroundFetch",
                                      "paymentManager", "cookies", "pushManager"))
                and (state.get("notifAbsent") or {}).get("swrDrops", {})
                .get("navigationPreload") is True),
            # ---- F-28：无用户手势时未静音媒体 play() 必拒（iOS 口径）----
            "自动播放：无手势未静音 play() reject NotAllowedError，静音放行": (
                autoplay_state.get("active") is False
                and (autoplay_state.get("plain") or "").startswith(
                    "rejected:NotAllowedError:")
                and autoplay_state.get("muted") == "resolved"
                and autoplay_state.get("volumeZero") == "resolved"),
            # ---- F-34：console 侧 Chromium 专有方法缺席 ----
            "console：context/createTask/memory 缺席": (
                state.get("consoleHasContext") is False
                and state.get("consoleHasCreateTask") is False
                and state.get("consoleHasMemory") is False),
            # ---- F-25：真机有、Chromium 缺的 WebKit 面（补成员机制）----
            "补成员：Canvas 遗留方法族在位且改画布状态": (
                all((state.get("addMembers") or {}).get("c2d", {}).get(k, {}).get("inn") is True
                    for k in ("setLineWidth", "setStrokeColor", "setFillColor",
                              "setLineCap", "setLineJoin", "setMiterLimit",
                              "setShadow", "clearShadow", "webkitLineDash",
                              "webkitLineDashOffset"))
                and (state.get("addMembers") or {}).get("c2dLive", {}).get("fillAfterSet")
                    == "#123456"
                and (state.get("addMembers") or {}).get("c2dLive", {}).get("dash") == []
                and (state.get("addMembers") or {}).get("c2dLive", {}).get("dashOffset") == 0
                and (state.get("addMembers") or {}).get("c2dLive", {}).get("clearShadow")
                    == [0, 0]),
            "补成员：Force Touch 常量与 webkitForce / Wheel 方向位在位": (
                (state.get("addMembers") or {}).get("mouseConst") == {
                    "own": 1, "force": 2, "proto": 1}
                and (state.get("addMembers") or {}).get("mouseLive") == 0
                and (state.get("addMembers") or {}).get("wheel", {}).get("inn") is True
                and (state.get("addMembers") or {}).get("wheel", {}).get("val") is False),
            # F-77 D4：12 个事件属性 × 4 个宿主；可枚举性只有 copy/cut/paste
            # 为 true（真机 /tmp/f77p/hosts.py）。
            "补成员：12 个事件属性在 Window/Document/HTMLElement/SVGElement 全在位": (
                all(
                    isinstance((state.get("addMembers") or {}).get("handlers", {})
                               .get("hosts", {}).get(h), dict)
                    and all(v in ("e", "ne")
                            for v in (state.get("addMembers") or {}).get("handlers", {})
                                    .get("hosts", {}).get(h, {}).values())
                    and len((state.get("addMembers") or {}).get("handlers", {})
                            .get("hosts", {}).get(h, {})) == 12
                    for h in ("win", "doc", "el", "svg"))
                and (state.get("addMembers") or {}).get("handlers", {}).get("before") == "null"
                and (state.get("addMembers") or {}).get("handlers", {}).get("assign") is True
                and (state.get("addMembers") or {}).get("handlers", {}).get("reset") is True),
            "补成员：事件属性可枚举性（copy/cut/paste 真，其余九个假）": (
                all(
                    (state.get("addMembers") or {}).get("handlers", {})
                        .get("hosts", {}).get(h, {}).get(n)
                    == ("e" if n in ("oncopy", "oncut", "onpaste") else "ne")
                    for h in ("win", "doc", "el", "svg")
                    for n in ("oncopy", "oncut", "onpaste",
                              "onwebkitmouseforcechanged", "onwebkitmouseforcedown",
                              "onwebkitmouseforceup", "onwebkitmouseforcewillbegin",
                              "ontouchforcechange", "ontouchstart", "ontouchmove",
                              "ontouchend", "ontouchcancel"))),
            # F-224：HTMLElement.prototype 的自有成员顺序。真机 151 名 +
            # autocapitalize（§60 保留），顺序取自 HTMLElement.idl 与各 mixin
            # 的 include 序。/tmp/htkeys2 实测过三种回归：重排表缺行（成员被
            # 当白名单外删掉）、处理器安装晚于重排（onbeforecopy/cut/paste
            # 落到表尾而非 23–25）、constructor 排尾（Blink 自有序）。
            # headingOffset/headingReset 走 HeadingOffsetEnabled（iOS 26 起，
            # 注入器按行级 min 门控），低版本档案上必须缺席。
            "补成员：HTMLElement.prototype 成员顺序为 WebKit 序（F-224）": (
                (state.get("addMembers") or {}).get("htOrder")
                == [n for n in _HTM_PROTO_ORDER
                    if _ios_at_least(26) or n not in ("headingOffset", "headingReset")]),
            # F-225：顺序表全量核对。期望直接取自运行时下发的 protoOrder
            # （唯一真源；Android 是 {}，断言恒真），按 dropMembers 剔掉该
            # 版本上被删除的成员（只有 MediaDevices/getDisplayMedia 在 <27 分叉），
            # removeGlobals 里的构造器整个不存在、探针必须回 null。
            # 顺序表同时是成员白名单，所以「少一个成员」和「顺序错一位」都在
            # 这里显形。
            "补成员：原型成员序为 WebKit 序（F-225，%d 个构造器）"
            % len(runtime_spec.get("protoOrder") or {}): _proto_order_ok(),
            # F-227：Worker 是独立全局，页面那套顺序表跑不到，另有一份。
            "补成员：Worker 原型成员序为 WebKit 序（F-227，%d 个构造器）"
            % len(runtime_spec.get("workerProtoOrder") or {}):
                _worker_proto_order_ok(),
            # F-228：SW 是第三个全局，走 defer 安装器（暂停态只能发一条
            # 命令），顺序段与专用 Worker 同一张表。探针没拿到结果时跳过。
            "补成员：Service Worker 原型成员序为 WebKit 序（F-228，%d 个构造器）"
            % len(sw_protos or {}): _sw_proto_order_ok(),
            # F-228：SW 独占的反向差集（34 名）。这张表只在 SW 合并补丁那
            # 条通道应用——名字在专用 Worker 里多数是真机本来就有的接口，
            # 不能混进 removeWorkerGlobals。探针没回结果时跳过。
            "补成员：Service Worker 全局差集已抹除（F-228，%d 名）"
            % len(sw_globals or {}): (
                (not sw_globals)
                or all(v is False for v in sw_globals.values())),
            # navigator 上的 partial 成员不在这张表里：WebKit 的 WorkerNavigator
            # `+Permissions` / `+MediaCapabilities` 只门控 PermissionsAPIEnabled /
            # MediaCapabilitiesEnabled（Cocoa 都开），删掉接口对象不等于删成员。
            "补成员：Service Worker 的 navigator 仍保留 permissions/mediaCapabilities（F-228）": (
                (not sw_nav)
                or (sw_nav.get("permissions") is True
                    and sw_nav.get("mediaCapabilities") is True)),
            "补成员：媒体面 fastSeek / audioTracks / getStartDate / 播放质量": (
                (state.get("addMembers") or {}).get("media", {}).get("fastSeek") is True
                and (state.get("addMembers") or {}).get("media", {}).get("audioTracks")
                    == "[object AudioTrackList]"
                and (state.get("addMembers") or {}).get("media", {}).get("videoTracks")
                    == "[object VideoTrackList]"
                and (state.get("addMembers") or {}).get("media", {}).get("getStartDate")
                    == "Invalid Date"
                and (state.get("addMembers") or {}).get("media", {}).get("vpqKeys") == []
                and (state.get("addMembers") or {}).get("media", {}).get("mediaGroup") == ""
                and (state.get("addMembers") or {}).get("media", {}).get("controller")
                    == "null"
                and (state.get("addMembers") or {}).get("media", {}).get("wirelessDisabled")
                    is True
                and (state.get("addMembers") or {}).get("media", {}).get("presMode") is True),
            "补成员：SourceBuffer 轨道面 / Range.compareNode 与常量": (
                all((state.get("addMembers") or {}).get("srcBuf", {}).get(k, {}).get("inn")
                    is True for k in ("audioTracks", "textTracks", "videoTracks"))
                and (state.get("addMembers") or {}).get("range", {}).get("inn") is True
                and (state.get("addMembers") or {}).get("range", {}).get("consts")
                    == [0, 1, 2, 3]
                and (state.get("addMembers") or {}).get("range", {}).get("protoConst") == 0),
            "补成员：TextMetrics em* / FontFace.width / CSSStyleDeclaration legacy": (
                # F-92：默认 2d 上下文的 font 是 10px sans-serif，真机
                # emHeight 是 9.7001953125 / 2.2998046875（未归一化，和 ≈ 1.2em），
                # 不是 0、也不是 undefined。
                abs((state.get("addMembers") or {}).get("metrics", {}).get("asc", 0)
                    - 9.7001953125) < 1e-6
                and abs((state.get("addMembers") or {}).get("metrics", {}).get("desc", 0)
                        - 2.2998046875) < 1e-6
                and (state.get("addMembers") or {}).get("fontFace") == {
                    "inn": True, "val": "normal"}
                and all((state.get("addMembers") or {}).get("cssDecl", {}).get(k, {}).get("inn")
                        is True for k in ("cssRules", "getPropertyCSSValue"))),
            # F-93②：canvas 通用族度量按 WebKit 的字体映射。真机 26.5 基线
            # 逐值见 /tmp/f606/wk.py；仿真靠 Page.setFontFamilies 把通用族
            # 指到 macOS 上与 WebKit 同源的字体（Times/Helvetica/Courier/
            # Apple Chancery/Papyrus）。留 0.1 的容差吸收亚像素取整差异。
            "字体：通用族 canvas 度量 == WebKit 映射（F-93②）": (
                (lambda ff: bool(ff) and all(
                    abs(ff.get(k, [0, 0])[0] - w[0]) < 0.1
                    and abs(ff.get(k, [0, 0])[1] - w[1]) < 0.1
                    for k, w in {
                        "monospace": (240.04, 240.04),
                        "serif": (111.13, 311.13),
                        "sans-serif": (88.87, 333.2),
                        "cursive": (118.36, 315.63),
                        "fantasy": (83.59, 283.2),
                    }.items())
                    and ff.get("monoEq") is True)
                ((state.get("addMembers") or {}).get("fontFam"))),
            # F-77 D3：三个全局项按真机形态补——webkitIndexedDB 是只读 getter
            # （同一对象）；openDatabase 是 get/set 访问器、未赋值读作
            # "undefined"（真机是 JSC 内部函数对象，typeof 相同，V8 造不出，
            # 退化为真 undefined）；safari 是数据属性。
            "补成员：webkitIndexedDB / openDatabase / safari / onmessageerror 等在位": (
                (state.get("addMembers") or {}).get("globals", {}).get("webkitIndexedDB")
                    == "object"
                and (state.get("addMembers") or {}).get("globals", {}).get("sameIDB") is True
                and (state.get("addMembers") or {}).get("globals", {}).get("gDesc", {})
                    .get("webkitIndexedDB") == [True, True, "function", "undefined", "undefined"]
                and (state.get("addMembers") or {}).get("globals", {}).get("openDatabase")
                    == "undefined"
                and (state.get("addMembers") or {}).get("globals", {}).get("gDesc", {})
                    .get("openDatabase") == [False, True, "function", "function", "undefined"]
                and (state.get("addMembers") or {}).get("globals", {}).get("odbNull") is True
                and (state.get("addMembers") or {}).get("globals", {}).get("odbUndef") is True
                and (state.get("addMembers") or {}).get("globals", {}).get("gDesc", {})
                    .get("safari") == [True, True, "undefined", "undefined", "object"]
                and (state.get("addMembers") or {}).get("globals", {}).get("safariTag")
                    == "[object SafariRemoteNotification]"
                and (state.get("addMembers") or {}).get("workerErr", {}).get("inn") is True),
            # F-77 / F-14：页面侧 GPC 由补丁装在 Navigator 原型上（真机是只读
            # getter、可枚举），Worker 侧不装（见 Worker 断言）。
            "补成员：navigator.globalPrivacyControl 为原生外观的只读 false": (
                (state.get("addMembers") or {}).get("globals", {}).get("gpcVal") is False
                and (state.get("addMembers") or {}).get("globals", {}).get("gpcDesc")
                    == [True, True, "function", "undefined"]
                and (state.get("addMembers") or {}).get("globals", {}).get("gpcNative")
                    is True),
            # F-84：navigator.audioSession 与 window.AudioSession 同实例。
            "补成员：navigator.audioSession 为 AudioSession 单例（与接口同源）": (
                (not _audio_session
                 and (
                     (state.get("addMembers") or {}).get("globals", {})
                         .get("audio") in (None, "absent")
                     or (
                         isinstance((state.get("addMembers") or {}).get("globals", {})
                                   .get("audio"), dict)
                         and (state.get("addMembers") or {}).get("globals", {})
                             .get("audio", {}).get("desc") is None
                         and (state.get("addMembers") or {}).get("globals", {})
                             .get("audio", {}).get("tag") is None
                     )
                 ))
                or (
                    (state.get("addMembers") or {}).get("globals", {}).get("audio", {})
                        .get("desc") == [True, True, "function", "undefined", 0]
                    and (state.get("addMembers") or {}).get("globals", {}).get("audio", {})
                        .get("tag") == "[object AudioSession]"
                    and (state.get("addMembers") or {}).get("globals", {}).get("audio", {})
                        .get("same") is True
                    and (state.get("addMembers") or {}).get("globals", {}).get("audio", {})
                        .get("own") == []
                    and (state.get("addMembers") or {}).get("globals", {}).get("audio", {})
                        .get("type") == "auto"
                    and (state.get("addMembers") or {}).get("globals", {}).get("audio", {})
                        .get("inst") is True)),
            # ---- F-29 / F-30：表单控件默认字体与高度（真机 WebKit 口径）----
            "补成员：表单控件默认 system-ui 字体 + 真机控件高度": (
                all(
                    (state.get("addMembers") or {}).get("globals", {})
                        .get("form", {}).get(k, {}).get("ff") == "system-ui"
                    for k in ("button", "input", "select", "textarea"))
                and (state.get("addMembers") or {}).get("globals", {})
                    .get("form", {}).get("button", {}).get("h") == 18
                and (state.get("addMembers") or {}).get("globals", {})
                    .get("form", {}).get("input", {}).get("h") == 21
                and (state.get("addMembers") or {}).get("globals", {})
                    .get("form", {}).get("textarea", {}).get("h") == 32),
            "补成员：接口对象族齐全（Media/FileSystem/CSS Typed OM/Text 轨道）": (
                all(isinstance((state.get("addMembers") or {}).get("iface", {}).get(k), dict)
                    for k in ("MediaController", "CSSValue",
                              "CSSPrimitiveValue", "RGBColor", "Rect", "Counter",
                              "SVGPathSeg", "SVGViewSpec", "VTTRegion",
                              "ManagedMediaSource", "ManagedSourceBuffer",
                              "BufferedChangeEvent", "VideoTrack", "AudioTrack",
                              "VideoTrackList", "AudioTrackList",
                              "AudioTrackConfiguration", "FileSystemEntry",
                              "FileSystemDirectoryEntry", "FileSystemFileEntry",
                              "FileSystemDirectoryReader", "FontFaceSet",
                              "StylePropertyMapReadOnly", "CSSMathValue",
                              "CSSNumericValue", "CSSUnitValue", "CSSKeywordValue",
                              "CSSImageValue", "CSSTransformComponent",
                              "CSSStyleValue", "SpeechRecognitionResultList",
                              "SpeechRecognitionResult", "SpeechRecognitionAlternative",
                              "ApplePayError", "FileSystem",
                              "TextTrack", "TextTrackCue",
                              "XMLHttpRequestProgressEvent", "MathMLMathElement",
                              "DataCue", "MediaRecorderErrorEvent",
                              "OverconstrainedErrorEvent"))
                # AudioSession and Report were introduced in iOS 16.4; the
                # injector deliberately leaves an ``absent`` marker on older
                # profiles instead of leaking a future interface.
                and (
                    (
                        isinstance((state.get("addMembers") or {}).get("iface", {})
                                  .get("AudioSession"), dict)
                        and isinstance((state.get("addMembers") or {}).get("iface", {})
                                       .get("Report"), dict)
                    ) if _report_iface else (
                        (state.get("addMembers") or {}).get("iface", {})
                            .get("AudioSession") == "absent"
                        and (state.get("addMembers") or {}).get("iface", {})
                            .get("Report") == "absent"
                    )
                )),
            "补成员：接口对象形态（不可枚举 / 可写 / toStringTag / 构造语义）": (
                (not _audio_session
                 and (state.get("addMembers") or {}).get("iface", {}).get("AudioSession")
                     == "absent")
                or (
                    (state.get("addMembers") or {}).get("iface", {}).get("AudioSession")
                        == {"len": 0, "ctor": "throw:TypeError:Illegal constructor",
                            "noNew": "throw:TypeError:Illegal constructor",
                            "en": False, "wr": True,
                            "tag": "[object AudioSession]",
                            "proto": ["constructor", "type"]}
                and (state.get("addMembers") or {}).get("iface", {}).get("MediaController", {})
                    .get("ctor") == "ok"
                and (state.get("addMembers") or {}).get("iface", {}).get("MediaController", {})
                    .get("noNew") == "throw:TypeError:Constructor requires 'ne"
                and (state.get("addMembers") or {}).get("iface", {}).get("FontFaceSet", {})
                    .get("len") == 1
                # 混合体：不带 new 走 args 文案，带 new 是裸 Illegal constructor
                and (state.get("addMembers") or {}).get("iface", {}).get("FontFaceSet", {})
                    .get("noNew") == "throw:TypeError:Constructor requires 'ne"
                and (state.get("addMembers") or {}).get("iface", {}).get("FontFaceSet", {})
                    .get("ctor") == "throw:TypeError:Illegal constructor"
                and (state.get("addMembers") or {}).get("iface", {}).get("CSSUnitValue", {})
                    .get("ctor") == "throw:TypeError:Not enough arguments"
                and (state.get("addMembers") or {}).get("iface", {}).get("CSSUnitValue", {})
                    .get("noNew") == "throw:TypeError:Constructor requires 'ne"
                    and (state.get("addMembers") or {}).get("iface", {}).get("DataCue", {})
                        .get("ctor") == "throw:TypeError:Not enough arguments")),
            # ---- F-36：静态量（DataView.BYTES_PER_ELEMENT / RegExp legacy）----
            "静态量：DataView.BYTES_PER_ELEMENT 与 RegExp legacy 属性在位": (
                (state.get("addMembers") or {}).get("staticAdd", {}).get("dvbpe") is True
                and (state.get("addMembers") or {}).get("staticAdd", {}).get("regMultiline")
                    is True
                and (state.get("addMembers") or {}).get("staticAdd", {}).get("regDollar1")
                    is True),
            "pdfViewerEnabled == true（Safari 16.4+ 真实能力位）": (
                state["hasPdfViewer"] is True and state["pdfViewerValue"] is True),
            # WHATWG system-state §PDF viewing support：pdfViewerSupported 为真
            # 时，每个 Window 的插件列表**必须**是这 5 个 Plugin（该节为兼容
            # 历史站点而强制），MimeType 必须是这 2 个。名录与顺序都固定，
            # 所以这里全等断言，而不是只数个数。
            "plugins == WHATWG 规定的 5 个 PDF 插件（顺序固定）": (
                state.get("pluginNames") == [
                    "PDF Viewer", "Chrome PDF Viewer", "Chromium PDF Viewer",
                    "Microsoft Edge PDF Viewer", "WebKit built-in PDF"]),
            "mimeTypes == application/pdf, text/pdf": (
                state.get("mimeTypeList") == ["application/pdf", "text/pdf"]),
            "插件与能力位一致（有插件 ⇔ pdfViewerEnabled 为真）": (
                (state["pluginsLen"] > 0) is state["pdfViewerValue"]),
            # 插件对象的**形状**：WebKit 的 PluginArray 只在原型上放
            # length/item/namedItem/refresh，实例自有键是数字索引 + 每个
            # 插件的名字；Plugin 实例自有的是 MIME 索引 + MIME 类型名，
            # name/filename/description 都在原型上。这是与「用一个普通数组
            # 冒充」区分开的判据（那种伪造自有键会多出 name/filename）。
            "PluginArray 自有键 == 索引 + 插件名（length 在原型上）": (
                state.get("pluginOwnKeys") == [
                    "0", "1", "2", "3", "4",
                    "PDF Viewer", "Chrome PDF Viewer", "Chromium PDF Viewer",
                    "Microsoft Edge PDF Viewer", "WebKit built-in PDF"]),
            "Plugin 实例自有键 == MIME 索引 + 类型名（name 在原型上）": (
                state.get("plugin0OwnKeys") == [
                    "0", "1", "application/pdf", "text/pdf"]),
            "插件对象的品牌标记为原生（[object PluginArray] / [object Plugin]）": (
                state.get("pluginArrayTag") == "[object PluginArray]"
                and state.get("plugin0Tag") == "[object Plugin]"),
            "mimeTypes.enabledPlugin 指回对应 Plugin 实例": (
                state.get("mimeEnabledIsPlugin") is True),
            # ---- 桌面 Chromium 独有 API 的抹除（一条 `'serial' in navigator` 即可判假）----
            "Web Serial/USB/WebHID 均不存在（Safari 未实现）": (
                state["hasSerial"] is False and state["hasUsb"] is False
                and state["hasHid"] is False),
            "Web Bluetooth 不存在（Safari 未实现）": state["hasBluetooth"] is False,
            "Keyboard 不存在（Safari 未实现）": state["hasKeyboard"] is False,
            "Web MIDI 不存在（Safari 未实现）": state["hasMidiAccess"] is False,
            "Presentation 不存在（Safari 未实现）": state["hasPresentation"] is False,
            "getInstalledRelatedApps 不存在（Safari 未实现）": state["hasRelatedApps"] is False,
            "navigator.vibrate 不存在（Safari 未实现）": state["hasVibrate"] is False,
            "showOpenFilePicker 不存在（Safari 未实现）": state["hasOpenFilePicker"] is False,
            "performance.memory 不存在（WebKit 未实现 MemoryInfo）": state["hasPerfMemory"] is False,
            # ---- F-04：navigator 残留的 Chromium 专有成员 ----
            "navigator：doNotTrack/scheduling/storageBuckets/windowControlsOverlay 均不存在": (
                state["hasDoNotTrack"] is False and state["hasScheduling"] is False
                and state["hasStorageBuckets"] is False and state["hasWco"] is False),
            # F-90：徽标 API 与 Notification/Push 同属 iOS 普通上下文缺席面
            # （AppBadgeEnabled 默认 false，BCD 的 16.4 是主屏 web app 口径）。
            # F-139：devicePosture 同属「偏好默认关」面（WebKit
            # DevicePostureAPIEnabled status: testable / defaultValue: false），
            # 出货版 Safari 全版本缺席——不是 27 门控。
            "navigator：setAppBadge / clearAppBadge / devicePosture 缺席": (
                state["hasSetAppBadge"] is False
                and state["hasClearAppBadge"] is False
                and state["hasDevicePosture"] is False),
            # F-87：真机 WebKit 无手柄返回空数组；Blink 固定 4 槽位 null。
            "navigator.getGamepads() 无手柄返回空数组（真机 WebKit 口径）": (
                state["gamepads"] == [True, 0, None, 0]),
            # ---- F-05 / F-09 / F-21：窗口侧入口接口对象与 Blink 遗留别名 ----
            "窗口：External/external/crashReport/viewport/credentialless 不存在": (
                state["gExternal"] == "undefined" and state["gCrashReport"] == "undefined"
                and state["gViewport"] == "undefined"
                and state["gCredentialless"] == "undefined"),
            "窗口：InputDeviceCapabilities / screen.isExtended 不存在": (
                state["gInputDeviceCaps"] == "undefined"
                and state["screenIsExtended"] is False),
            "窗口：自相矛盾接口对象（NavigatorUAData/NetworkInformation）不存在": (
                state["gUAData"] == "undefined" and state["gNetworkInfo"] == "undefined"),
            "窗口：BackgroundFetch/SyncManager/BeforeInstallPrompt/WCO 不存在": (
                state["gBackgroundFetch"] == "undefined"
                and state["gSyncManager"] == "undefined"
                and state["gBeforeInstall"] == "undefined"
                and state["gWco"] == "undefined"),
            "窗口：requestIdleCallback / EditContext / Sanitizer / LaunchQueue 不存在": (
                state["gIdleCb"] == "undefined" and state["gEditContext"] == "undefined"
                and state["gSanitizer"] == "undefined"
                and state["gLaunchQueue"] == "undefined"),
            "窗口：SuppressedError / DisposableStack / WebSocketError 不存在": (
                state["gSuppressedError"] == "undefined"
                and state["gDisposableStack"] == "undefined"
                and state["gWebSocketError"] == "undefined"),
            "窗口：webkit* 遗留别名族不存在（比裸名更刺眼）": (
                state["gWebkitMediaStream"] == "undefined"
                and state["gWebkitRTCPeer"] == "undefined"
                and state["gWebkitSpeechGrammar"] == "undefined"),
            "窗口：BarcodeDetector/PaymentRequest/SpeechRecognition 等按 iOS 版本门控": (
                state["gBarcodeDetector"]
                == ("function" if _ios_at_least(17) else "undefined")
                and state["gPaymentRequest"]
                == ("function" if _ios_at_least(11, 1) else "undefined")
                and state["gSpeechRecognition"]
                == ("function" if _ios_at_least(14, 1) else "undefined")
                and state["gTrackProcessor"]
                == ("function" if _ios_at_least(18) else "undefined")
                and state["gDigitalCredential"]
                == ("function" if _ios_at_least(26) else "undefined")
                # F-139：DevicePosture 由 DevicePostureAPIEnabled 偏好门控
                # （testable / 默认 false）→ 全版本缺席
                and state["gDevicePostureCtor"] == "undefined"),
            # F-82：WebGPU 整族（40 名窗口接口 + navigator.gpu）BCD safari_ios=26。
            # 低版本必须整族缺席，26+ 必须整族在册（含 navigator.gpu）。
            "窗口：WebGPU 整族按 iOS 版本门控（41 名，26+ 才有）": (
                (state["gpuFamilyCount"] == (40 if _ios_at_least(26) else 0))
                and state["hasNavigatorGpu"] is _ios_at_least(26)
                and state["gGPU"]
                == ("function" if _ios_at_least(26) else "undefined")
                and state["gGPUAdapter"]
                == ("function" if _ios_at_least(26) else "undefined")
                and state["gGPUCanvasContext"]
                == ("function" if _ios_at_least(26) else "undefined")
                and state["gGPUBufferUsage"]
                == ("object" if _ios_at_least(26) else "undefined")),
            # F-85：余量 44 名（WebTransport / Trusted Types / Navigation /
            # WebCodecs 音频侧 / CSS Position-Try / Streams BYOB / CSS descriptor
            # globals / 单丁）。
            # 逐个按 BCD 精确版本判定，不按 26 一刀切——Origin 是 26.5、
            # Navigation 族是 26.2、WebTransport/BYOB 是 26.4。
            "窗口：F-85 余量族按 iOS 精确版本门控（44 名）": (
                all(
                    state["gated26"].get(n) == (want if _ios_at_least(*ver) else "undefined")
                    for n, ver, want in (
                        ("WebTransport", (26, 4), "function"),
                        ("WebTransportBidirectionalStream", (26, 4), "function"),
                        ("WebTransportDatagramDuplexStream", (26, 4), "function"),
                        ("WebTransportError", (26, 4), "function"),
                        ("WebTransportDatagramsWritable", (26, 4), "function"),
                        ("WebTransportReceiveStream", (26, 4), "function"),
                        ("WebTransportSendStream", (26, 4), "function"),
                        ("WebTransportSendGroup", (26, 4), "function"),
                        ("ReadableByteStreamController", (26, 4), "function"),
                        ("ReadableStreamBYOBReader", (26, 4), "function"),
                        ("ReadableStreamBYOBRequest", (26, 4), "function"),
                        ("Navigation", (26, 2), "function"),
                        ("NavigateEvent", (26, 2), "function"),
                        ("NavigationActivation", (26, 2), "function"),
                        ("NavigationCurrentEntryChangeEvent", (26, 2), "function"),
                        ("NavigationDestination", (26, 2), "function"),
                        ("NavigationHistoryEntry", (26, 2), "function"),
                        ("NavigationTransition", (26, 2), "function"),
                        ("navigation", (26, 2), "object"),
                        ("CaretPosition", (26, 2), "function"),
                        ("CommandEvent", (26, 2), "function"),
                        ("EventCounts", (26, 2), "function"),
                        ("LargestContentfulPaint", (26, 2), "function"),
                        ("PerformanceEventTiming", (26, 2), "function"),
                        ("Origin", (26, 5), "function"),
                        ("TrustedHTML", (26, 0), "function"),
                        ("TrustedScript", (26, 0), "function"),
                        ("TrustedScriptURL", (26, 0), "function"),
                        ("TrustedTypePolicy", (26, 0), "function"),
                        ("TrustedTypePolicyFactory", (26, 0), "function"),
                        ("trustedTypes", (26, 0), "object"),
                        ("AudioData", (26, 0), "function"),
                        ("AudioDecoder", (26, 0), "function"),
                        ("AudioEncoder", (26, 0), "function"),
                        ("EncodedAudioChunk", (26, 0), "function"),
                        ("CSSPositionTryDescriptors", (26, 0), "function"),
                        ("CSSPositionTryRule", (26, 0), "function"),
                        ("FileSystemWritableFileStream", (26, 0), "function"),
                        ("ScrollTimeline", (26, 0), "function"),
                        ("ViewTimeline", (26, 0), "function"),
                        ("URLPattern", (26, 0), "function"),
                        ("CSSFontFaceDescriptors", (26, 0), "function"),
                        ("CSSPageDescriptors", (26, 0), "function"),
                        ("CSSStyleProperties", (26, 0), "function"),
                    ))
                and len(state["gated26"]) == 44),
            # ---- F-40 / F-49 / F-51：对象子属性与原型方法缺口 ----
            "navigator.mediaDevices.getDisplayMedia 按 iOS 版本门控（27+ 才有）": (
                state["mdGdm"] == ("function" if _ios_at_least(27) else "undefined")),
            "CSS.paintWorklet 不存在（Safari 从未实现 Paint API）": (
                state["paintWorklet"] == "undefined"),
            "select.showPicker 不存在 / input.showPicker 保留": (
                state["selectShowPicker"] == "undefined"
                and state["inputShowPicker"] == "function"),
            # ---- F-52 / F-55 / F-56：编码与上下文属性面 ----
            "canvas webp 编码回退 PNG（真机 iOS 无 webp 编码器）": (
                str(state.get("canvasWebp") or "").startswith("data:image/png")),
            # F-94：空 8×8 画布的 AVIF 能力探针。包装器只返回内嵌的真实
            # AVIF 容器，任意绘制内容仍保持 Blink 的 PNG 回退。
            "canvas AVIF：iOS 17+ 透明 8×8 返回合法 AVIF 容器": (
                (str(state.get("canvasAvif") or "").startswith("data:image/avif")
                 if _ios_at_least(17)
                 else str(state.get("canvasAvif") or "").startswith("data:image/png"))),
            # 清单 §46：webm 容器 true、vp8 / vp9,opus true、
            # x-matroska;codecs=avc1 false（容器不在白名单）。h264-in-webm
            # 同样 false（WebM 分支只认 vp8/vp9/opus/vorbis）。
            "MediaRecorder 矩阵为 WebKit 口径（webm true / h264-in-webm false）": (
                state["mrWebm"] is True and state["mrWebmH264"] is False
                and state["mrVp8"] is True and state["mrVp9Opus"] is True
                and state["mrMp4"] is True),
            "2D getContextAttributes 为真机 3 键": (
                state.get("ctx2dAttrs") == ["colorSpace", "desynchronized",
                                            "willReadFrequently"]),
            # ---- F-58 / F-59：事件原型 legacy 面 ----
            "UIEvent.prototype 含 pageX/pageY/layerX/layerY、无 sourceCapabilities": (
                all(k in (state.get("uiEventProto") or [])
                    for k in ("pageX", "pageY", "layerX", "layerY"))
                and "sourceCapabilities" not in (state.get("uiEventProto") or [])
                and state.get("uiPageX") is True),
            "AnimationEvent/TransitionEvent 带 legacy animation 属性": (
                state.get("animHasAnimation") is True
                and state.get("transHasAnimation") is True),
            # ---- F-43：zh/ja 排版口径（WebKit libicucore）----
            "Intl zh-CN full 日期段为「日 星期X」、24 小时制时区名后无空格": (
                isinstance(state.get("intlZh"), dict)
                and state["intlZh"]["dateFull"] == "2026年10月19日 星期一"
                and state["intlZh"]["full"] ==
                    "2026年10月19日 星期一 北美太平洋夏令时间23:05:09"
                and state["intlZh"]["timeFull"] == "北美太平洋夏令时间23:05:09"),
            "Intl 各 locale 星期空格口径与真机一致": (
                isinstance(state.get("intlZh"), dict)
                and _intl_locale_ok(state["intlZh"].get("locales") or {})),
            "Intl 各 locale 时区名位置与真机一致（显式/dateStyle 两路）": (
                isinstance(state.get("intlZh"), dict)
                and _intl_tz_ok(state["intlZh"].get("locales") or {})),
            "Intl ja 带分钟时星期前置、12 时制 12 时写作 0 时": (
                isinstance(state.get("intlZh"), dict)
                and (state["intlZh"].get("ja") or {}).get("reorder")
                    == "月曜日 23:05"
                and (state["intlZh"].get("ja") or {}).get("zero")
                    == "午後0時"),
            "Intl zh-SG 默认 12 小时制、时区名后无空格": (
                isinstance(state.get("intlZh"), dict)
                and (state["intlZh"].get("sg") or {}).get("full")
                    == "2026年10月19日 星期一 "
                       "北美太平洋夏令时间晚上11:05:09"
                and (state["intlZh"].get("sg") or {}).get("week")
                    == "星期一 晚上11:05"),
            "Intl 12 小时制 dayPeriod 按本地小时分区（逐时表）": (
                isinstance(state.get("intlZh"), dict)
                and _intl_dp_ok(state["intlZh"].get("dpHours") or {})),
            "Intl formatRange 两端各自取 dayPeriod 且与 parts 自洽": (
                isinstance(state.get("intlZh"), dict)
                and state["intlZh"]["range"] ==
                    "2026/10/19 晚上11:05 – 2026/10/20 上午11:05"
                and state["intlZh"]["rangeJoin"] is True),
            "Date#toLocaleString 与 format 同口径": (
                isinstance(state.get("intlZh"), dict)
                and state["intlZh"]["tls"] == state["intlZh"]["full"]),
            "Intl 非 zh/ja 不受影响、非法组合仍抛 TypeError": (
                isinstance(state.get("intlZh"), dict)
                and state["intlZh"]["en"] ==
                    "Monday, October 19, 2026 at 11:05:09 PM Pacific "
                    "Daylight Time"
                and state["intlZh"]["tldErr"] is True),
            "Intl formatToParts 与 format 自洽": (
                isinstance(state.get("intlZh"), dict)
                and state["intlZh"]["join"] is True),
            "Intl format 仍是原型取值器返回的函数（形态不变）": (
                isinstance(state.get("intlZh"), dict)
                and state["intlZh"]["fmtGetter"] == "function"
                and state["intlZh"]["fmtIsFn"] == "function"
                and state["intlZh"]["fmtLen"] == 1),
            # ---- F-60 / F-61：命令面手势与平台口径 ----
            "无手势无选区 execCommand('copy') 返回 false": (
                state.get("execCopyNoSel") is False),
            "queryCommandSupported('paste') 为 true（WebKit 口径）": (
                state.get("qcsPaste") is True),
            # ---- F-48：真机 iOS visualViewport 与 innerHeight 不等 ----
            "visualViewport.height < innerHeight（真机 iOS 工具栏 inset）": (
                isinstance(state.get("vvH"), (int, float))
                and isinstance(state.get("innerH"), (int, float))
                and state["innerH"] - state["vvH"] >= 40),
            # ---- F-46 / F-47：控件 UA 样式表计算值 ----
            "控件 UA 样式表：textarea/select 为 system-ui、input overflow=visible": (
                "monospace" not in (state.get("uaFormStyles") or {})
                    .get("textarea", {}).get("fontFamily", "")
                and (state.get("uaFormStyles") or {}).get("input", {}).get("overflow")
                == "visible"
                and "Arial" not in (state.get("uaFormStyles") or {})
                    .get("select", {}).get("fontFamily", "")),
            "正文 -webkit-user-select 为 none（真机 iOS 正文不可选）": (
                (state.get("uaFormStyles") or {}).get("bodyUserSelect") == "none"),
            # ---- F-08：Blink 专有事件处理器属性 ----
            "窗口：onsearch/oncontextlost/oncontextrestored/onbeforeinstallprompt/onappinstalled 不存在": (
                state["evSearch"] is False and state["evContextLost"] is False
                and state["evContextRestored"] is False
                and state["evBeforeInstall"] is False
                and state["evAppInstalled"] is False),
            # ---- F-10：Blink 前缀可见性别名 ----
            "document：webkitHidden / webkitVisibilityState 不存在": (
                state["docWebkitHidden"] is False
                and state["docWebkitVisibility"] is False),
            # ---- iOS WebKit 专有手势事件家族（Chromium 装 iOS 的最快反证）----
            "GestureEvent 构造器存在（iOS WebKit 专有）": state["hasGestureEvent"] is True,
            "ongesturestart 处理属性存在": state["hasGestureHandler"] is True,
            "GestureEvent 原型链 == UIEvent": state["gestureProtoOk"] is True,
            "无 Sec-CH-UA 请求头（WKWebView 不发）": not any(k.startswith("sec-ch") for k in seen_headers),
            "请求头 User-Agent == 指纹 UA": seen_headers.get("user-agent") == nav["userAgent"],
            "竞态：首文档无 UA-CH（WKWebView 行为）": probe.get("hasUaData") is False,
            "跨域 iframe：UA-CH 不存在（WKWebView 行为）": fr.get("uaP") is None,
            "Worker（页面）：UA-CH 不存在（WKWebView 行为）": wk_main.get("uaP") is None,
            "Worker（页面）：deviceMemory 不暴露（WKWebView 行为）": wk_main.get("devMem") is None,
            "Worker（跨域 iframe）：UA-CH 不存在（WKWebView 行为）": fr_worker.get("uaP") is None,
            # ---- Accept-CH：无 UA-CH，声明后也没有任何 Sec-CH-UA* 头 ----
            "Accept-CH：声明前后均无 UA-CH 头": (
                not any(k.startswith("sec-ch") for k in ac_first)
                and not any(k.startswith("sec-ch") for k in ac_second)),
            # ---- Accept-Language 与 navigator.languages 同构 ----
            # 内核的 setUserAgentOverride.acceptLanguage 只发裸单值（CDP 把
            # `en-US,en;q=0.9` 归一成 `en-US`），而真机 Chrome/WebKit 都发
            # q 权重列表，且与 navigator.languages 逐段对应。浏览器侧与 HTTP
            # 侧在同一份语言列表上自相矛盾时，BrowserScan 的
            # isLanguageCorrect（uaLang/headerLang/intlLang 三路对拍）会直接
            # 判 -10%；该站文案是 "Language mismatch"。
            "Accept-Language：与 navigator.languages 同构（非裸单值）": (
                _accept_language_matches(ac_first.get("accept-language"),
                                         nav.get("languages"))),
            # ---- WebGPU：iOS 保持宿主 Apple 适配器（真机 iPhone 同为 Apple GPU）----
            # navigator.gpu 自 Safari 26 起才有（_IOS_MIN_VERSIONS["gpu"]=(26,)）；
            # 低版本档真机整块缺席，这里断言「缺席」而不是「vendor==apple」。
            "WebGPU：iOS 适配器 vendor == apple（真机一致）": (
                (wg.get("hasGpu") is True and wg.get("vendor") == "apple")
                if _ios_at_least(26) else wg.get("hasGpu") is False),
            # ---- F-185：适配器 limits/features 取 WebKit 源码常量（iOS 26+ 才有 GPU）----
            # HardwareCapabilities.mm：iPad Air 13" (M3) = defaultLimits() 与
            # apple6/apple7 逐项 mergeLimits()（取更宽松者），35 项全是编译期常量；
            # 三项 buffer 上限在 rawHardwareCapabilities 末尾统一按 maxBufferSize(device)
            # 覆盖，iOS 分支 = multipleOf4(max(256MiB, min(GB, maxBufferLength/3)))
            # → 1 GiB。宿主 Blink/Dawn 报的是保守默认值（maxBindGroups 4、
            # alignment 256），creepjs 把整张表 hashMini 入指纹，可直接命中。
            "WebGPU：适配器 limits 取 apple6/7 表（bg 11 / tex2D 16384 / attr 30 / align 32）": (
                wg.get("lim") == {"maxBindGroups": 11, "maxTextureDimension2D": 16384,
                                  "maxUniformBufferBindingSize": 1073741824,
                                  "maxStorageBufferBindingSize": 1073741824,
                                  "maxBufferSize": 1073741824,
                                  "minUniformBufferOffsetAlignment": 32,
                                  "maxVertexAttributes": 30}
                if _ios_at_least(26) else True),
            # apple6/7 固定追加 float16/float32-renderable；宿主 Dawn 独有的
            # dual-source-blending / texture-component-swizzle 必须不在表里。
            "WebGPU：适配器 features 含 float16-renderable、无 dual-source-blending": (
                (wg.get("featHas16") is True and wg.get("featDrop") is False)
                if _ios_at_least(26) else True),
            # Adapter.cpp:85-89：m_deviceRequested 已置位时回调
            # Device::createInvalid(*this) —— 设备**非空**，GPUAdapter.cpp:130-138
            # 走 resolve 分支，页面拿到一台 features 空集、limits 为规范默认值、
            # lost 恒 {unknown, ""} 的真 GPUDevice（不是 reject）。
            "WebGPU：重复 requestDevice 解析为无效设备（features 空 / lost unknown）": (
                (wg.get("third") or {}).get("isDev") is True
                and (wg.get("third") or {}).get("featSize") == 0
                and (wg.get("third") or {}).get("limBG") == 4
                and (wg.get("third") or {}).get("lost") == {"reason": "unknown", "msg": ""}
                and (wg.get("third") or {}).get("lostSame") is True
                if _ios_at_least(26) else True),
            # GPUDevice.cpp:156 是全仓唯一构造 DeviceLostInfo 的地方，message
            # 硬编码 ""——用户 destroy 有效设备也报空文案，Blink 报
            # "Device was destroyed."。
            "WebGPU：有效设备 destroy 后 lost == {destroyed, \"\"}": (
                (wg.get("validLost") or {}).get("reason") == "destroyed"
                and (wg.get("validLost") or {}).get("msg") == ""
                if _ios_at_least(26) else True),
            # ---- iOS 两口径通用：普通页面整条无 window.chrome（报告 §4.4 / B1-5）----
            # 真机 Safari 连对象都没有；内核 152 的 window.chrome 是
            # configurable:true，文档起点 delete 即彻底移除（creepjs 的
            # hasBadChromeRuntime 守卫在第一支短路，不会抛 TypeError）。
            "window.chrome 整条缺席（iOS 普通页面无该面）": (
                state.get("hasChromeObj") is False),
            # ---- 平台 API 差集（Chromium 专有面收敛；BCD safari_ios=false）----
            # 通用传感器 API：WebKit 从未实现（真机一行判假面）
            "平台API：传感器家族整块缺席（WebKit 无通用传感器 API）": (
                all((plat.get("win") or {}).get(n) == ["undefined", False]
                    for n in ("Sensor", "SensorErrorEvent", "Accelerometer", "Gyroscope",
                              "LinearAccelerationSensor", "GravitySensor",
                              "AbsoluteOrientationSensor", "RelativeOrientationSensor"))),
            "平台API：Chromium 专有族缺席（EyeDropper/IdleDetector/WebSocketStream/ImageDecoder/…）": (
                all((plat.get("win") or {}).get(n) == ["undefined", False]
                    for n in ("EyeDropper", "IdleDetector", "WebSocketStream", "ImageDecoder",
                              "FileSystemObserver", "queryLocalFonts",
                              "documentPictureInPicture", "launchQueue", "Scheduler",
                              "scheduler", "OTPCredential", "Ink",
                              "MediaStreamTrackGenerator"))),
            "平台API：隐私沙盒与 FSA 选择器缺席（sharedStorage/fence/Topics/PA 面）": (
                all((plat.get("win") or {}).get(n) == ["undefined", False]
                    for n in ("sharedStorage", "SharedStorage", "fence", "Fence",
                              "HTMLFencedFrameElement", "showSaveFilePicker",
                              "showDirectoryPicker"))),
            "平台API：F-92 存储分桶 / 呈现可用性类名缺席（入口已删，类名同删）": (
                all((plat.get("win") or {}).get(n) == ["undefined", False]
                    for n in ("PresentationAvailability", "StorageBucket"))),
            "平台API：F-92 Gamepad 震动面缺席（iOS 开关默认 false，类名 + 原型成员同删）": (
                (plat.get("win") or {}).get("GamepadHapticActuator") == ["undefined", False]
                and state.get("gamepadVibActuator") is False),
            # F-50 / F-109 反向面：Window Management 在 WebKit 侧是**整族缺席**，
            # 不是「入口删了类名还在」。三相证据：
            #   ① BCD api/Window.getScreenDetails: safari=false、safari_ios=mirror；
            #      api/Screen.isExtended: safari=false。
            #   ② WebKit 源码无 Window Management 实现（LayoutTests 无
            #      window-management 目录；Source/WebCore 无 ScreenDetails）。
            #   ③ 本机 WebKit 26.5 实测 `typeof window.getScreenDetails ===
            #      "undefined"`，Screen.isExtended / Screen.onchange 均缺席。
            # CookieStoreManager 一并锁：它在同一行删除表里，但也是独立的
            # Chromium 专有面（BCD safari=false）。
            "平台API：Window Management 族在 iOS 整族缺席（BCD+源码+实测三相）": (
                all((plat.get("win") or {}).get(n) == ["undefined", False]
                    for n in ("getScreenDetails", "ScreenDetails", "ScreenDetailed",
                              "CookieStoreManager"))),
            "平台API：document.browsingTopics 与 navigator 广告/XR/VirtualKeyboard 面缺席": (
                (plat.get("doc") or {}).get("browsingTopics") == ["undefined", False]
                and all((plat.get("nav") or {}).get(n) == ["undefined", False]
                        for n in ("xr", "virtualKeyboard", "ink", "runAdAuction",
                                  "joinAdInterestGroup", "leaveAdInterestGroup",
                                  "deprecatedReplaceInURN", "updateAdInterestGroups",
                                  "deprecatedRunAdAuctionEnforcesKAnonymity",
                                  "protectedAudience"))),
            "平台API：真机存在面保持（WebCodecs/URLPattern/BarcodeDetector/全屏外引擎面）": (
                all((plat.get("kept") or {}).get(n) == ["function", True]
                    for n in ("VideoDecoder", "VideoFrame", "Highlight",
                              "ImageCapture",
                              "FileSystemHandle", "FileSystemFileHandle",
                              "FileSystemDirectoryHandle"))
                and (plat.get("kept") or {}).get("BarcodeDetector")
                == (["function", True] if _ios_at_least(17)
                    else ["undefined", False])
                # F-85：这批按 BCD 接口自身版本门控，低版本 profile 必须缺席
                and all((plat.get("kept") or {}).get(n)
                        == (["function", True] if _ios_at_least(26) else ["undefined", False])
                        for n in ("AudioDecoder", "EncodedAudioChunk", "URLPattern",
                                  "GPU", "FileSystemWritableFileStream"))
                # MediaStreamTrackProcessor 是 iOS 18+，低版本 profile 必须缺席
                and (plat.get("kept") or {}).get("MediaStreamTrackProcessor")
                == (["function", True] if _ios_at_least(18) else ["undefined", False])
                # F-85：Navigation API 是 26.2，低版本 profile 必须缺席
                and (plat.get("kept") or {}).get("navigation")
                == (["object", True] if _ios_at_least(26, 2) else ["undefined", False])
                and all((plat.get("keptDoc") or {}).get(n) == ["function", True]
                        for n in ("startViewTransition", "hasStorageAccess",
                                  "requestStorageAccess"))
                and all((plat.get("keptNav") or {}).get(n) == ["function", True]
                        for n in ("share", "canShare"))
                and (plat.get("keptNav") or {}).get("wakeLock") == ["object", True]
                and (plat.get("keptNav") or {}).get("gpu")
                == (["object", True] if _ios_at_least(26) else ["undefined", False])),
            "平台API：Worker 侧差集（IdleDetector/WebSocketStream/ImageDecoder/Scheduler 缺席）": (
                all((wk_main.get("platW") or {}).get(n) == "undefined"
                    for n in ("IdleDetector", "WebSocketStream", "ImageDecoder",
                              "FileSystemObserver", "Scheduler", "scheduler"))
                and all((wk_main.get("platW") or {}).get(n) == "function"
                        for n in ("VideoDecoder", "WebGL2RenderingContext"))
                and (wk_main.get("platW") or {}).get("BarcodeDetector")
                == ("function" if _ios_at_least(17) else "undefined")
                # F-85：URLPattern 在 Worker 全局同样按版本门控
                and (wk_main.get("platW") or {}).get("URLPattern")
                == ("function" if _ios_at_least(26) else "undefined")),
            # F-90：Notification / Push 族在 iOS Worker 全局同样缺席
            # （页面侧由 notifAbsent 断言，Worker 是独立全局，须单独收口）。
            # F-239：PressureObserver / PressureRecord 一并锁。它们与
            # IdleDetector 那批一样是「首脚本首行执行前才安装」的接口，暂停态
            # 删除落空；只靠主补丁会在 Worker 里留下 `typeof === 'function'`
            # 而页面是 undefined 的跨上下文矛盾。断言放这里，靠的正是
            # _attach_worker_body 把 workerAdd.globalDrops 并入插桩断点清单。
            "平台API：Worker 侧 Notification / Push / Pressure 族缺席": (
                all((wk_main.get("platW") or {}).get(n) == "undefined"
                    for n in ("Notification", "PushManager", "PushSubscription",
                              "PushSubscriptionOptions", "PressureObserver",
                              "PressureRecord"))),
            # F-239：workerAdd.globalDrops 全表（32 名）在 Worker 全局缺席。
            # 名单由 _worker_global_drops() 从表本身生成，表里加名字探针自动
            # 跟着测——上一轮泄漏就是「表 32 名、探针 6 名」的盲区造成的。
            "平台API：Worker 侧 globalDrops 全表缺席（32 名）": (
                isinstance(wk_main.get("wkDrop"), dict)
                and len(wk_main["wkDrop"]) >= 32
                and all(v == "undefined" for v in wk_main["wkDrop"].values())),
            "平台API：跨域 iframe Worker 同口径": (
                (fr_worker.get("platW") or {}).get("IdleDetector") == "undefined"
                and (fr_worker.get("platW") or {}).get("Scheduler") == "undefined"
                and (fr_worker.get("platW") or {}).get("VideoDecoder") == "function"
                and (fr_worker.get("platW") or {}).get("Notification") == "undefined"
                # F-239：压力观测族在跨域 frame 的 Worker 里同样要删净
                and all((fr_worker.get("platW") or {}).get(n) == "undefined"
                        for n in ("PressureObserver", "PressureRecord"))
                # F-239：globalDrops 全表在跨域 frame 的 Worker 里同口径
                and isinstance(fr_worker.get("wkDrop"), dict)
                and len(fr_worker["wkDrop"]) >= 32
                and all(v == "undefined" for v in fr_worker["wkDrop"].values())),
            # ---- JavaScriptCore 引擎面（iOS 目标）----
            # 声明 iOS 而引擎是 V8 有四条独立判据，逐条对齐 WebKit；取证见
            # app/mobile_cdp_injector.py 的「JavaScriptCore 引擎面」注释块。
            "引擎面：Error 栈为 JSC 格式（`fn@url:line:col`，非 V8 的 `at fn`）": (
                jsc.get("stackEngine") == "jsc"
                and jsc.get("hasV8StackTrace") is False),
            "引擎面：原生函数 toString 为 JSC 多行缩进形态": (
                jsc.get("nativeEvalMultiLine") is True
                and jsc.get("nativeAlertMultiLine") is True),
            "引擎面：用户函数 toString 不被改写（无补丁痕迹）": (
                isinstance(jsc.get("userFn"), str)
                and "myFn" in jsc["userFn"]
                and "[native code]" not in jsc["userFn"]),
            "引擎面：Error.prepareStackTrace 缺席（V8 专有钩子，JSC 无）": (
                jsc.get("hasPrepareStackTrace") is False),
            "引擎面：Error.prototype.message/name 为数据属性（JSC 口径）": (
                jsc.get("errProtoMessageIsData") is True
                and jsc.get("errProtoNameIsData") is True),
            "引擎面：显式构造的 Error 具备 own line/column 数据属性": (
                jsc.get("ownNames") == ["stack", "message", "line", "column"]
                and jsc.get("lineDesc") == [True, False, True]
                and jsc.get("colDesc") == [True, False, True]
                and isinstance(jsc.get("line"), int)
                and isinstance(jsc.get("column"), int)),
            "引擎面：栈首帧为 `fn@loc` 形态（无 Proxy 陷阱合成帧）": (
                isinstance(jsc.get("stackHead"), str)
                and "@" in jsc["stackHead"]
                and "Object.construct@" not in jsc["stackHead"]
                and "Object.apply@" not in jsc["stackHead"]),
            "引擎面：Proxy 透明（instanceof / 子类化 / name / length 不变）": (
                jsc.get("instanceofOk") is True
                and jsc.get("subclassOk") == [True, True, "Error"]
                and jsc.get("errName") == "Error"
                and jsc.get("errLen") == 1
                # WebKit 实测：Error.name / Error.length 均为
                # [writable:false, enumerable:false, configurable:true]
                and jsc.get("errNameDesc") == [False, False, True]
                and jsc.get("errLenDesc") == [False, False, True]),
            # Error.captureStackTrace 是 WebKit/JSC 自有成员（ErrorConstructor.cpp:52），
            # 检测站「V8 专有」文案已过时——必须保留，不得抹除。
            "引擎面：Error.captureStackTrace 保留（JSC 自有，非 V8 专有）": (
                jsc.get("captureStackTraceType") == "function"
                and "captureStackTrace" in (jsc.get("statics") or [])),
            "引擎面：Intl.v8BreakIterator 缺席（V8 专有，WebKit Intl 无此成员）": (
                jsc.get("v8BI") is False),
            "引擎面：navigator.webkitTemporaryStorage/PersistentStorage 缺席": (
                jsc.get("wkTemp") is False and jsc.get("wkPersist") is False),
            # Intl.v8BreakIterator 在 Worker 里与页面同源存在（实测），不补删
            # 即构成「页面 false、Worker true」的跨上下文矛盾。
            "引擎面：Worker 内 Intl.v8BreakIterator 同样缺席（页面/Worker 同口径）": (
                wk_main.get("intlV8") is False
                and wk_main.get("intlOwn") is False
                and fr_worker.get("intlV8") is False),
            # ---- WebKit 媒体面（AirPlay / EME 前缀面）----
            # 桌面内核六项全缺席；真机 Safari/CriOS 全存在（Playwright WebKit
            # 27.2 实测）。取证见 app/mobile_cdp_injector.py 同名注释块。
            "媒体面：HTMLMediaElement 四项 WebKit 成员（函数为 data、属性为 accessor）": (
                (med.get("picker") or [None, None, None])[0] == "function"
                and (med.get("picker") or [None, None, None])[2]
                == ["data", True, True, True]
                and med.get("pickerLen") == 0
                and (med.get("setKeys") or [None, None, None])[0] == "function"
                and (med.get("setKeys") or [None, None, None])[2]
                == ["data", True, True, True]
                and med.get("setKeysLen") == 1
                and (med.get("wireless") or [None, None])[1]
                == ["accessor", None, True, True]
                and med.get("wirelessVal") is False
                and (med.get("keys") or [None, None])[1]
                == ["accessor", None, True, True]
                and med.get("keysVal") is None),
            "媒体面：webkitPresentationMode 只挂 HTMLVideoElement（默认 'inline'）": (
                med.get("presMode") == ["accessor", None, True, True]
                and med.get("presVal") == "inline"
                # 挂错层级（挂到 HTMLMediaElement）是常见实现错误
                and med.get("presOnMedia") is None),
            "媒体面：webkitKeys 取用者为非媒体元素时抛 TypeError": (
                med.get("badRecv") == "throw:TypeError"),
            "媒体面：WebKitPlaybackTargetAvailabilityEvent 可构造且语义正确": (
                (med.get("availCtor") or {}).get("len") == 1
                and (med.get("availCtor") or {}).get("name")
                == "WebKitPlaybackTargetAvailabilityEvent"
                and (med.get("availCtor") or {}).get("own")
                == ["length", "name", "prototype"]
                and (med.get("availCtor") or {}).get("protoOwn")
                == ["constructor", "availability"]
                and (med.get("availCtor") or {}).get("availDesc")
                == ["accessor", None, True, True]
                and (med.get("availCtor") or {}).get("noArg") == ""
                and (med.get("availCtor") or {}).get("withArg") == "available"
                and (med.get("availCtor") or {}).get("tag")
                == "[object WebKitPlaybackTargetAvailabilityEvent]"
                and (med.get("availCtor") or {}).get("instOf") == [True, True]
                and (med.get("availCtor") or {}).get("noNew") == "throw:TypeError"
                and (med.get("availCtor") or {}).get("native") is True),
            "媒体面：WebKitMediaKeys 静态面/原型面/构造语义": (
                (med.get("mk") or {}).get("len") == 1
                and (med.get("mk") or {}).get("name") == "WebKitMediaKeys"
                and (med.get("mk") or {}).get("own")
                == ["length", "name", "prototype", "isTypeSupported"]
                and (med.get("mk") or {}).get("protoOwn")
                == ["constructor", "keySystem", "createSession"]
                and (med.get("mk") or {}).get("isTypeSupported") == "function"
                and (med.get("mk") or {}).get("supported") is False
                # 真机 new WebKitMediaKeys() 抛 NotSupportedError（无 CDM 实现）
                and (med.get("mk") or {}).get("noNew") == "throw:NotSupportedError"),
            "媒体面：WebKitMediaKeySession/MessageEvent/NeededEvent 原型成员齐全": (
                med.get("sessionProto") == ["constructor", "error", "keySystem",
                                            "sessionId", "onwebkitkeyadded",
                                            "onwebkitkeyerror", "onwebkitkeymessage",
                                            "update", "close"]
                and med.get("msgProto") == ["constructor", "message", "destinationURL"]
                and med.get("neededProto") == ["constructor", "initData"]),
            "媒体面：WebKitMediaKeyError 六个常量（静态 + 原型，值 1..6，不可写不可配置）": (
                med.get("errCodes") == [
                    ["MEDIA_KEYERR_UNKNOWN", 1], ["MEDIA_KEYERR_CLIENT", 2],
                    ["MEDIA_KEYERR_SERVICE", 3], ["MEDIA_KEYERR_OUTPUT", 4],
                    ["MEDIA_KEYERR_HARDWARECHANGE", 5], ["MEDIA_KEYERR_DOMAIN", 6]]
                and med.get("errDesc") == ["data", False, True, False]
                and sorted(med.get("errProtoCodes") or [])
                == sorted(k for k, _ in (med.get("errCodes") or []))),
            # 真机 WebKit Worker 里媒体面全部缺席（实测），内核不得漏出，
            # 否则「页面有、Worker 无」的跨上下文矛盾会变成反方向的破绽。
            "媒体面：Worker 内媒体面全缺席（与 WebKit Worker 同口径）": (
                all(v == "undefined" for v in (wk_main.get("mediaW") or {}).values())
                and all(v == "undefined"
                        for v in (fr_worker.get("mediaW") or {}).values())
                and bool(wk_main.get("mediaW")) and bool(fr_worker.get("mediaW"))),
            # ---- Notification 面 ----
            # F-90：iOS 普通浏览上下文里 NotificationsEnabled 默认为 false，
            # Notification 连同 Push 族整体缺席——这里只断言「没有」，
            # 原来的静态成员 / 原型成员 / 缺省值九项断言随假面一起作废
            # （WebKit Notification.idl 口径的仿真只在 Android 侧有意义）。
            "Notification：iOS 页面全局缺席（typeof undefined 且不在 window 上）": (
                ntf.get("type") == "undefined"),
            # ---- WebKit 原生触控工厂（document.createTouch / createTouchList）----
            # 取证：Playwright WebKit 27.2 实测 + WebKit main Source/WebCore/
            # dom/Document.idl（createTouch / createTouchList）与 Touch.idl。
            "触控工厂：createTouch / createTouchList 存在且为 Document.prototype 数据属性": (
                tf.get("ct") == "function" and tf.get("ctl") == "function"
                and tf.get("ctDesc") == ["data", True, True, True]
                and tf.get("ctlDesc") == ["data", True, True, True]
                and tf.get("ctLen") == 0 and tf.get("ctlLen") == 0
                and tf.get("ctName") == "createTouch"
                and tf.get("native") is True),
            "触控工厂：Touch / TouchList 均不可构造（Illegal constructor）": (
                tf.get("newTouch") == "throw:TypeError"
                and tf.get("newTouchList") == "throw:TypeError"),
            # 真机 Touch 原型只有 webkit* 前缀成员；无前缀 radiusX/force/
            # rotationAngle 整个不存在（不是 null）——这是「Chromium 内核装 iOS」
            # 的独立判据，与有没有 createTouch 无关。
            "触控工厂：Touch 原型为 WebKit 口径（webkit* 前缀、无无前缀成员）": (
                tf.get("touchProto") == [
                    "constructor", "clientX", "clientY", "screenX", "screenY",
                    "pageX", "pageY", "target", "identifier",
                    "webkitRadiusX", "webkitRadiusY", "webkitRotationAngle",
                    "webkitForce"]
                and tf.get("touchListProto") == ["constructor", "length", "item"]
                and tf.get("touchEventProto") == [
                    "constructor", "touches", "targetTouches", "changedTouches",
                    "ctrlKey", "shiftKey", "altKey", "metaKey"]
                # Touch.length 在 V8 上是 [writable:false, configurable:false]，
                # 改不动（WebKit 为 0）——该项为已知残余，见方案 §2.14
                and tf.get("touchDesc") == [True, False, True]),
            "触控工厂：createTouch 全参回读（九项取值 + 无前缀成员缺席）": (
                (tf.get("full") or {}).get("identifier") == 7
                and (tf.get("full") or {}).get("target") is True
                and (tf.get("full") or {}).get("pageX") == 100
                and (tf.get("full") or {}).get("pageY") == 200
                # clientX/clientY 镜像 pageX/pageY
                and (tf.get("full") or {}).get("clientX") == 100
                and (tf.get("full") or {}).get("clientY") == 200
                and (tf.get("full") or {}).get("screenX") == 300
                and (tf.get("full") or {}).get("screenY") == 400
                # 扩展四参全部生效（不是 null/0）
                and (tf.get("full") or {}).get("wkRX") == 5
                and (tf.get("full") or {}).get("wkRY") == 6
                and (tf.get("full") or {}).get("wkRot") == 45
                and (tf.get("full") or {}).get("wkForce") == 0.75
                and (tf.get("full") or {}).get("hasForce") is False
                and (tf.get("full") or {}).get("hasRadiusX") is False
                and (tf.get("full") or {}).get("force") == "undefined"
                and (tf.get("full") or {}).get("radiusX") == "undefined"
                and (tf.get("full") or {}).get("rotationAngle") == "undefined"),
            "触控工厂：返回真 Touch 实例（无 own 属性、instanceof、[object Touch]）": (
                (tf.get("full") or {}).get("own") == []
                and (tf.get("full") or {}).get("instOf") is True
                and (tf.get("full") or {}).get("protoOk") is True
                and (tf.get("full") or {}).get("tag") == "[object Touch]"),
            "触控工厂：无参调用 target 为 null、数值项为 0": (
                (tf.get("minimal") or {}).get("target") == "null"
                and (tf.get("minimal") or {}).get("identifier") == 0
                and (tf.get("minimal") or {}).get("pageX") == 0
                and (tf.get("minimal") or {}).get("pageY") == 0
                and (tf.get("minimal") or {}).get("wkForce") == 0),
            "触控工厂：字符串参数按 WebKit 语义强制转换": (
                tf.get("coerce") == [7, 100, 5, 0, 0.5]),
            "触控工厂：createTouchList 返回真 TouchList（索引与 item() 同源、越界为 null）": (
                (tf.get("list") or {}).get("len") == 2
                and (tf.get("list") or {}).get("isTL") is True
                and (tf.get("list") or {}).get("same0") is True
                and (tf.get("list") or {}).get("same1") is True
                and (tf.get("list") or {}).get("item0") is True
                and (tf.get("list") or {}).get("itemNeg") == "null"
                and (tf.get("list") or {}).get("itemOOR") == "null"
                and (tf.get("list") or {}).get("own") == ["0", "1"]
                and (tf.get("list") or {}).get("protoOk") is True
                and (tf.get("list") or {}).get("len0") == 0
                and (tf.get("list") or {}).get("isTL0") is True),
            "触控工厂：坏 receiver 抛 TypeError（两个工厂方法）": (
                tf.get("badRecv") == "throw:TypeError"
                and tf.get("badRecvList") == "throw:TypeError"),
            # ---- 色域：Display P3（iPhone 7 及以后全系硬件判据）----
            "色域：(color-gamut: p3) 为真且 srgb 亦为真（iPhone 屏口径）": (
                (state.get("mediaQueries") or {}).get("p3") is True
                and (state.get("mediaQueries") or {}).get("srgb") is True),
            # ---- 传感器权限面（WebKit 专有）：requestPermission 与授权语义 ----
            "传感器：requestPermission 存在（iOS 14.5+ 专有静态方法）": (
                rp.get("motion") == "function" and rp.get("orientation") == "function"),
            "传感器：无手势调用 → NotAllowedError（WebKit 语义）": (
                rp_no_gesture.get("state") == "rejected:NotAllowedError"
                and (rp_no_gesture.get("activation") or {}).get("active") is False),
            "传感器：手势内调用保持 pending（不伪造授权结果）": (
                rp_gesture.get("state") == "pending"
                and (rp_gesture.get("activation") or {}).get("active") is True),
            "传感器：DeviceOrientationEvent 无 absolute（iOS Safari 口径）": (
                sensor.get("orientationAbsoluteInProto") is False),
            "传感器：无 ondeviceorientationabsolute（WebKit 无该事件）": (
                sensor.get("onDeviceOrientationAbsolute") is False),
            "传感器：未授权不派发数值事件（真机零事件口径）": (
                sensor_counts.get("motionNumeric", 0) == 0
                and sensor_counts.get("orientationNumeric", 0) == 0
                and sensor_counts.get("orientationAbsoluteNumeric", 0) == 0),
            # 桌面内核在注册监听时会派发一次全 null 的 devicemotion /
            # deviceorientation / deviceorientationabsolute 哨兵事件；真机 iOS
            # 未授权时事件总数为 0（且 WebKit 根本没有 deviceorientationabsolute）。
            "传感器：未授权时事件总数为 0（三类哨兵事件全抑制）": (
                sensor_counts.get("motion", 0) == 0
                and sensor_counts.get("orientation", 0) == 0
                and sensor_counts.get("orientationAbsolute", 0) == 0),
            # ---- 引擎面「一行判假」信号（iOS 批次；BCD / WebKit 源码口径）----
            # 元素级全屏按设备分口径：iPhone 整块缺席；iPad Safari 16.4+ 有
            # （模板按 platform/UA 的 iPad 判断保留原生实现）。
            "全屏：元素级全屏成员按设备口径（iPhone 清空 / iPad 保留）": (
                ("requestFullscreen" in (eng.get("fsElementOwn") or [])
                 and "exitFullscreen" in (eng.get("fsDocumentOwn") or []))
                if _is_ipad else
                (eng.get("fsElementOwn") == [] and eng.get("fsDocumentOwn") == []
                 and eng.get("fsShadowOwn") in ([], None))),
            "全屏：requestFullscreen/fullscreenEnabled/exitFullscreen 按设备口径": (
                (eng.get("fsRequestType") == "function"
                 and eng.get("fsEnabledType") == "boolean"
                 and eng.get("fsExitType") == "function"
                 and eng.get("fsElementInDoc") is True)
                if _is_ipad else
                (eng.get("fsRequestType") == "undefined"
                 and eng.get("fsEnabledType") == "undefined"
                 and eng.get("fsExitType") == "undefined"
                 and eng.get("fsElementInDoc") is False
                 and eng.get("fsHandlerInDoc") is False)),
            "视频：webkit 全屏家族齐全（含 FullScreen 大写拼写别名）": (
                eng.get("videoEnterType") == "function"
                and eng.get("videoEnterCapType") == "function"
                and eng.get("videoExitType") == "function"),
            "视频：webkitSupportsFullscreen 无源 false / 有源 true": (
                eng.get("videoSupportsType") == "boolean"
                and eng.get("videoSupportsNoSrc") is False
                and eng.get("videoSupportsWithSrc") is True),
            "视频：webkitDisplayingFullscreen 随 enter/exit 切换": (
                eng.get("videoDisplayingAfterEnter") is True
                and eng.get("videoDisplayingAfterExit") is False),
            "CSS：CSS.supports 白名单（两参/单参/条件式/复合式）": (
                eng.get("cssTouchCalloutTwoArg") is True
                and eng.get("cssTouchCalloutOneArg") is True
                and eng.get("cssTouchCalloutParen") is True
                and eng.get("cssTouchCalloutCompound") is True
                and eng.get("cssOscTwoArg") is True
                and eng.get("cssOscOneArg") is True),
            "CSS：值合法性（非法值 false、否定式语义正确）": (
                eng.get("cssTouchCalloutBadValue") is False
                and eng.get("cssTouchCalloutNegInvalid") is True),
            # F-88：allow 表里 5 个「任意值」项改为真值域校验
            "CSS：allow 面非法值一律 false（F-88）": (
                eng.get("cssBadMarginTrim") is False
                and eng.get("cssBadTextAutospace") is False
                and eng.get("cssBadBackdrop") is False
                and eng.get("cssBadHyphens") is False
                and eng.get("cssBadApplePay") is False
                and eng.get("cssBadMarginTrimCond") is False
                and eng.get("cssBadBackdropCond") is False),
            "CSS：值域边界（margin-trim: inline / blur 无单位 → 前者 true 后者 false；多函数与 || 组合 → true）": (
                eng.get("cssMarginTrimInline") is _css_margin
                and eng.get("cssBackdropUnitless") is False
                and eng.get("cssBackdropMulti") is _css_backdrop
                and eng.get("cssMarginTrimCombo") is _css_margin
                and eng.get("cssTextAutospaceCombo") is _css_autospace),
            "CSS：原生判定不受影响（display: grid 真 / 非法值假）": (
                eng.get("cssNativeTrue") is True and eng.get("cssNativeFalse") is False),
            # F-101：复合条件（and/or/not）里的 allow 项同样走改写
            "CSS：复合条件里的非前缀 allow 项（margin-trim/text-autospace）": (
                eng.get("cssComboMarginTrim") is _css_margin
                and eng.get("cssComboMarginTrimBad") is False
                # The probe intentionally uses ``or (color: red)`` for
                # text-autospace; even on versions where the first branch is
                # gated off, the valid color branch keeps the whole condition
                # true (CSS.supports evaluates the boolean expression).
                and eng.get("cssComboTextAutospace") is True
                and eng.get("cssComboHyphens") is True),
            # F-171：font-variant-emoji 真机为预览期关闭（三态一律 false）
            "CSS：font-variant-emoji 两参/单参/复合条件一律 false（F-171）": (
                eng.get("cssDenyFontVariantEmoji") is False
                and eng.get("cssDenyFontVariantEmojiCond") is False
                and eng.get("cssDenyFontVariantEmojiCombo") is False),
            # F-171：hanging-punctuation 真机有、Blink 无
            "CSS：hanging-punctuation 两参/单参/复合条件均 true（F-171）": (
                eng.get("cssAllowHanging") is True
                and eng.get("cssAllowHangingCond") is True
                and eng.get("cssAllowHangingCombo") is True),
            "CSS：hanging-punctuation 的 || 语法（三项任意序 true；force-end|allow-end 互斥、重复、与 none 混用、非法值一律 false）": (
                eng.get("cssHangingTriple") is True
                and eng.get("cssHangingReordered") is True
                and eng.get("cssBadHangingExclusive") is False
                and eng.get("cssBadHangingDup") is False
                and eng.get("cssBadHangingNone") is False
                and eng.get("cssBadHangingValue") is False),
            "CSS：hanging-punctuation 的 `in` 面（kebab 与驼峰均为 true）与 CSS.x 缺席": (
                eng.get("cssHangingKebabIn") is True
                and eng.get("cssHangingCamel") is True
                and eng.get("cssXAbsent") is False),
            "CSS：hanging-punctuation 三条写入路径（setProperty/cssText/style 属性）+ 序列化 + 优先级（F-171）": (
                eng.get("cssHangingCssom", {}).get("ser") == "last first"
                and eng.get("cssHangingCssom", {}).get("text")
                    == "hanging-punctuation: last first;"
                and eng.get("cssHangingCssom", {}).get("len") == 1
                and eng.get("cssHangingCssom", {}).get("prio") == "important"
                and eng.get("cssHangingCssom", {}).get("camel") == "last first"
                and eng.get("cssHangingCssom", {}).get("viaText") == "first last"
                and eng.get("cssHangingCssom", {}).get("textLen") == 2
                and eng.get("cssHangingCssom", {}).get("viaAttr") == "last first"),
            # F-98：inline 存储 + 枚举 + computed 回读
            "CSS：WebKit 专有属性的 inline 读写 / 索引枚举 / computed 回读": (
                f98.get("len") == len(_f98_items)
                and f98.get("items") == _f98_items
                and f98.get("itemAt") == _f98_item_at
                and f98.get("inlineMT") == ("block" if _css_margin else "")
                and f98.get("inlinePay") == "black"
                and f98.get("inlineHyphens") == "auto"
                and f98.get("compMT") == ("block" if _css_margin else "")
                and f98.get("compPay") == "black"
                and f98.get("compHyphens") == "auto"
                and f98.get("stickyInline") == "-webkit-sticky"
                and f98.get("stickyComp") == "sticky"
                and f98.get("removed") == ("blur(4px)" if _css_backdrop else "")
                and f98.get("lenAfter") == len(_f98_items) - (1 if _css_backdrop else 0)
                and f98.get("emptyIn") is False),
            # F-184：源码声明序插回 + 锚点 + 属性文本两期
            "CSS：私有项在 cssText 里按源码声明序插回原位（F-184）": (
                all(f184.get(k) == v for k, v in _f184_expected.items()
                    if k in ("split", "privLong4", "anchorRemoved",
                             "resetPriv", "rmReadd", "splitNames"))),
            "CSS：style 属性文本两期——原文 verbatim / 重生成含尾分号（F-184）": (
                all(f184.get(k) == v for k, v in _f184_expected.items()
                    if k in ("rawSpacing", "rawThenCsom", "privOnly",
                             "parsedRaw", "attrShText"))),
            # F-99：computed 数值序列化（LayoutUnit 1/64 / float32 / 整数档）
            "CSS：computed 长度按 WebKit 三档口径序列化": (
                f99.get("width") == "21.4375px"
                and f99.get("height") == "33.296875px"
                and f99.get("margin") == "21.4375px 21.440001px 21.4375px 21.4375px"
                and f99.get("marginRight") == "21.440001px"
                and f99.get("padding") == "21.440001px"
                and f99.get("lineHeight") == "27.200001px"
                and f99.get("fontSize") == "16px"
                and f99.get("borderWidth") == "1px"
                and f99.get("outlineWidth") == "2px"
                and f99.get("outlineOffset") == "1px"),
            "CSS：物理右侧外边距是量化例外（rtl / vertical-rl 同样）": (
                f99.get("rtlInlineStart") == "21.440001px"
                and f99.get("rtlInlineEnd") == "21.4375px"
                and f99.get("rtlBlockStart") == "21.4375px"
                and f99.get("vertBlockStart") == "21.440001px"
                and f99.get("vertBlockEnd") == "21.4375px"),
            "CSS：未参与布局的元素不做量化（display:none）": (
                f99.get("hiddenWidth") == "33.299999px"
                and f99.get("hiddenMargin") == "21.440001px"),
            "CSS：简写折叠与 -webkit-locale 去引号": (
                f99.get("radiusSlash") == "10px / 20px"
                and f99.get("locale") == "en"
                and f99.get("localeCamel") == "en"),
            "CSS：inline 声明保留作者原文，仅 computed 归一": (
                f99.get("inlineWidth") == "33.3px"
                and f99.get("inlineLineHeight") == "1.7"
                and f99.get("compWidth") == "33.296875px"
                and f99.get("compLineHeight") == "27.200001px"),
            "CSS：camel / getPropertyValue 两条旁路口径一致": (
                f99.get("marginVP") == "21.4375px"
                and f99.get("marginCamel") == "21.4375px"),
            # F-100：表单控件 UA 默认值
            "CSS：表单控件 computed line-height 为 normal": (
                f99.get("btnLH") == "normal"
                and f99.get("taLH") == "normal"
                and f99.get("selLH") == "normal"
                and all(f99.get("lh_" + t) == "normal" for t in (
                    "checkbox", "radio", "range", "color", "file", "date"))),
            "CSS：表单控件 computed cursor（文本类 auto / 按钮类 default）": (
                f99.get("btnCursor") == "default"
                and f99.get("selCursor") == "default"
                and f99.get("taCursor") == "auto"
                and all(f99.get("cur_" + t) == "auto" for t in (
                    "checkbox", "radio", "range", "color", "file", "date"))),
            # F-07 / F-24：deny（桌面独有）与 allow（WebKit 独有）双向差集
            "CSS：deny 面 5 项为 false（interpolate-size/overflow-clip-margin/corner-shape/reading-flow/:host-context）": (
                eng.get("cssDenyInterpolate") is False
                and eng.get("cssDenyOverflowClip") is False
                and eng.get("cssDenyCornerShape") is False
                and eng.get("cssDenyReadingFlow") is False
                and eng.get("cssDenyHostContext") is False),
            "CSS：allow 面 6 项为 true（margin-trim/text-autospace/-webkit-backdrop-filter/-webkit-sticky/-webkit-hyphens/-apple-pay-button-style）": (
                eng.get("cssAllowMarginTrim") is _css_margin
                and eng.get("cssAllowTextAutospace") is _css_autospace
                and eng.get("cssAllowBackdrop") is _css_backdrop
                and eng.get("cssAllowSticky") is True
                and eng.get("cssAllowHyphens") is True
                and eng.get("cssAllowApplePay") is True),
            "CSS：单参条件文本同样走双向差集": (
                eng.get("cssAllowMarginTrimCond") is _css_margin
                and eng.get("cssDenyInterpolateCond") is False),
            "CSS：webkitTouchCallout/webkitOverflowScrolling 属性面 + 读写回环": (
                eng.get("tcInStyle") is True and eng.get("oscInStyle") is True
                and eng.get("tcDefault") == ""
                and eng.get("tcRoundtrip") == ["", "none", "", "touch"]),
            "CSS：非法值静默忽略（不覆盖旧值）": (
                eng.get("tcSetterInvalidIgnored") == "none"),
            # F-223：三族的形状面（存在性在 gated26「44 名」里）。低版本
            # profile 上三族缺席，探针只回 {P,F,G: false}，这里整条不作判据。
            "CSS 描述符三族：实例重指 + 字符串层 + CSSValue 形状（F-223）": (
                (lambda d: (not d.get("P") and not d.get("F")
                            and not d.get("G"))
                           or (
                    d.get("ins") == 3
                    and d.get("ruleNames") == ["CSSFontFaceRule", "CSSPageRule",
                                               "CSSStyleRule"]
                    and d.get("proto") == [True, True, True]
                    and d.get("names") == ["CSSStyleProperties",
                                           "CSSFontFaceDescriptors",
                                           "CSSPageDescriptors"]
                    and d.get("ff") == ["Arial Black", "Arial Black",
                                        'url("a.woff")', "U+0-ff", "U+0-ff", 3,
                                        "font-family: Arial Black; "
                                        'src: url("a.woff"); '
                                        "unicode-range: U+0-ff;"]
                    and d.get("pg") == ["a4", "a4", "1cm",
                                        "size: a4; margin: 1cm;"]
                    and d.get("vals") == [[2, 1, 3], [1, 19], [2, 1, 3],
                                          [1, 21], None]
                    # 别处一次 WebKit 专有写入后，描述符声明的原型与内容
                    # 都必须原样（F-98 索引层与三族重指的同链冲突回归）。
                    and d.get("after") == [True, True, "700",
                                           "Arial Black", 4, "1cm"]))
                (eng.get("cspDesc") or {})),
            "传感器：new DeviceMotionEvent/DeviceOrientationEvent 抛 TypeError": (
                eng.get("dmeCtorThrows") == "TypeError"
                and eng.get("doeCtorThrows") == "TypeError"),
            "传感器：构造器保持原生形态（prototype.constructor 指回 + native 外观）": (
                eng.get("dmeProtoCtorSelf") is True and eng.get("dmeNativeStr") is True),
            "传感器：webkitCompassHeading/Accuracy 存在，无数据为 null": (
                eng.get("compassHeadingIn") is True
                and eng.get("compassAccuracyIn") is True
                and eng.get("compassHeadingValue") is None),
            "传感器：legacy 初始化器齐全（initDeviceMotionEvent/…OrientationEvent，length 0）": (
                eng.get("initDOELen") == 0 and eng.get("initDMELen") == 0),
            "传感器：createEvent 两条链可用（WebKit 口径）": (
                str(eng.get("createEventDOE", "")).startswith("ok:function:")
                and str(eng.get("createEventDME", "")).startswith("ok:function:")),
            "传感器：createEvent → init → 回读一致（orientation 链，含罗盘值）": (
                eng.get("legacyDOEChain") == ["deviceorientation", 10, 20, 30, 45, 5]),
            "传感器：createEvent → init → 回读一致（motion 链，含字典与 interval）": (
                eng.get("legacyDMEChain") == ["devicemotion", 1, 5, 9, 16]),
            # ---- Safari 全局面（item 13：WebKit main / iOS 口径）----
            "引擎面：WebKitPoint 形状（原型访问器 / 不可无 new / 原生外观）": (
                eng.get("wkp") is not None
                and eng["wkp"].get("len") == 0
                and eng["wkp"].get("name") == "WebKitPoint"
                and eng["wkp"].get("native") is True
                and eng["wkp"].get("ownNames") == ["length", "name", "prototype"]
                and eng["wkp"].get("protoNames") == ["constructor", "x", "y"]
                and eng["wkp"].get("protoWritable") is False
                and eng["wkp"].get("protoCtorSelf") is True
                and eng["wkp"].get("winDesc") == [True, False, True, "data"]
                and eng["wkp"].get("xDesc") == [True, True, "function", "function"]),
            "引擎面：WebKitPoint 取值（float32 / 默认值 / NaN+Inf / toStringTag）": (
                eng.get("wkp", {}).get("vals") == [1.5, 2.5]
                and eng["wkp"].get("defaults") == [0, 0]
                and eng["wkp"].get("one") == [0.10000000149011612, 0]
                and eng["wkp"].get("fround") is True
                and eng["wkp"].get("setFround") is True
                and eng["wkp"].get("nanInf") == [True, True]
                and eng["wkp"].get("tag") == "[object WebKitPoint]"
                and eng["wkp"].get("instProto") is True
                and eng["wkp"].get("instOwn") == []
                and eng["wkp"].get("callNoNew") == "TypeError"
                and eng["wkp"].get("badRecv") == "TypeError"),
            "引擎面：webkitConvertPoint 形状 + 坐标语义（原点/往返/嵌套/滚动不变）": (
                eng.get("conv", {}).get("present") is True
                and eng["conv"].get("len1") == 0 and eng["conv"].get("len2") == 0
                and eng["conv"].get("name1") == "webkitConvertPointFromNodeToPage"
                and eng["conv"].get("native1") is True
                and eng["conv"].get("desc1") == [True, True, True]
                and eng["conv"].get("zeroOk") is True
                and eng["conv"].get("fiveOk") is True
                and eng["conv"].get("roundtripOk") is True
                and eng["conv"].get("innerOk") is True
                and eng["conv"].get("hiddenOk") is True
                and eng["conv"].get("detachedOk") is True
                and eng["conv"].get("docOk") is True
                and eng["conv"].get("scrolledStable") is True
                and eng["conv"].get("retType") == "WebKitPoint"),
            "引擎面：webkitConvertPoint 边界（null → null；非 Node/非 WebKitPoint 抛 TypeError）": (
                eng["conv"].get("nullArgs") == [True, True, True]
                and eng["conv"].get("undefNode") is True
                and eng["conv"].get("errNode") == "TypeError"
                and eng["conv"].get("errPoint") == "TypeError"
                and eng["conv"].get("errOneArg") == "TypeError"),
            "引擎面：webkitCancelRequestAnimationFrame 别名（length 1 / 原生外观）": (
                eng.get("conv", {}).get("craf")
                == [1, "webkitCancelRequestAnimationFrame", True]),
            "引擎面：WebKitNamespace 家族接口对象（不可构造 / 页面世界原型成员）": (
                ns.get("WN") is not None and ns.get("UH") is not None
                and ns.get("UM") is not None
                and ns["WN"].get("ownNames") == ["length", "name", "prototype"]
                and ns["WN"].get("protoNames")
                    == ["constructor", "messageHandlers", "buffers"]
                and ns["WN"].get("protoWritable") is False
                and ns["WN"].get("protoCtorSelf") is True
                and ns["WN"].get("native") is True
                and ns["WN"].get("callThrows") == "TypeError:Illegal constructor"
                and ns["WN"].get("newThrows") == "TypeError:Illegal constructor"
                and ns["UH"].get("protoNames") == ["constructor"]
                and ns["UM"].get("protoNames") == ["constructor", "postMessage"]
                and ns.get("evalScriptProto") is False
                and ns.get("jsHandleProto") is False
                and ns.get("pmLegacyProto") is False
                and ns.get("jsHandleGlobal") == "undefined"
                and ns.get("nodeSnapshotGlobal") == "undefined"),
        })
        if is_ios_chrome:
            checks.update({
                # ---- CriOS 检测面（补丁方案 §2.3 断言组）----
                "CriOS：UA 含 CriOS/<version>": state["isCriOS"] is True,
                "CriOS：UA 版本 == 指纹 browserVersion": (
                    f"CriOS/{str(extra.get('browserVersion') or '').split('.')[0]}.0.0.0"
                    in nav["userAgent"]),
                "CriOS：window.__gCrWeb 存在": state["hasGCrWeb"] is True,
                "CriOS：__gCrWeb.windowId 非空": bool(state["gCrWebWindowId"]),
                "CriOS：__gCrWeb 成员族齐全": (
                    {"message", "autofill", "suggestion", "contextualSearch",
                     "languageDetection", "translate", "findInPage", "plugin",
                     "findPasswordForms", "dispatchPopstateEvent", "replaceWebViewURL"}
                    <= set(state["gCrWebKeys"] or [])),
                "CriOS：window.webkit.messageHandlers 存在": state["hasWK"] is True,
                "CriOS：messageHandlers 通道可读但不可枚举（只具名 getter 语义）": (
                    state["wkHandlerIn"] is True
                    and state["wkHandlers"] == []
                    and state["wkHandlerOwn"] == []
                    and state["wkHandlerUnknown"] == "undefined"
                    and state["wkHandlerDesc"] == [True, True, True]),
                # ---- window.webkit 按 WebKit 机制装配（item 13）----
                "CriOS：window.webkit 为 WebKitNamespace 实例（ReadOnly+DontDelete / 无自有属性）": (
                    ns.get("wkType") == "object"
                    and ns.get("wkDesc") == [False, True, False]
                    and ns.get("wkProtoOk") is True
                    and ns.get("wkOwn") == []),
                "CriOS：messageHandlers 为 UserMessageHandlersNamespace 实例": (
                    ns.get("mhProtoOk") is True
                    and ns.get("mhKeys") == []),
                "CriOS：crwebinvoke.postMessage 原生外观且返回 pending Promise": (
                    (ns.get("crweb") or {}).get("protoOk") is True
                    and (ns.get("crweb") or {}).get("pmLen") == 1
                    and (ns.get("crweb") or {}).get("pmNative") is True
                    and (ns.get("crweb") or {}).get("pmRet") == "promise"),
                "CriOS：buffers 为空 WebKitBufferNamespace（LegacyNoInterfaceObject）": (
                    ns.get("buffersType") == "object"
                    and ns.get("buffersKeys") == []
                    and state["wkBuffersTag"] == "[object WebKitBufferNamespace]"
                    and state["wkBuffersCtorName"] == "WebKitBufferNamespace"
                    and state["wkBuffersGlobal"] == "undefined"),
                "CriOS：history.pushState toString 含 invokeOnHost": state["historyPatched"] is True,
                "CriOS：print toString 含 invokeOnHost": state["printPatched"] is True,
                "CriOS：scrollTo toString 含 setWebViewScrollViewIsDragging": (
                    state["scrollPatched"] is True),
                "CriOS：vendor == Apple Computer, Inc.": (
                    state["vendor"] == "Apple Computer, Inc."),
                # 文档起点：init 脚本先于页面脚本，竞态下也必须已补齐
                "竞态：首文档 __gCrWeb 已存在": probe.get("gcr") is True,
                "竞态：首文档 __gCrWeb.windowId 非空": bool(probe.get("gcrWindowId")),
                "竞态：首文档 webkit.messageHandlers 已存在": probe.get("wk") is True,
                "竞态：首文档 history 改写已生效": probe.get("hist") is True,
                "竞态：首文档 scrollTo 改写已生效": probe.get("scroll") is True,
                "竞态：首文档无 window.chrome": probe.get("chromeType") == "undefined",
                # 子帧（OOPIF）随 init 脚本同一份补丁：检测面不应只在顶层成立
                "跨域 iframe：CriOS 检测面一致": (
                    fr.get("gcr") is True and fr.get("wk") is True
                    and fr.get("hist") is True and fr.get("chromeType") == "undefined"),
                # 二次客户端（Playwright 自建 OOPIF 会话）实时读取同一补丁
                "跨域 iframe：二次客户端 CriOS 检测面一致": (
                    fr_live.get("gcr") is True and fr_live.get("wk") is True
                    and fr_live.get("hist") is True
                    and fr_live.get("chromeType") == "undefined"),
                # ---- POST 重放面（B1-7）：只在 POST 文档出现 ----
                # 真机源码：post_request.js 把 __crPostRequestWorkaround 定义为
                # 命名空间对象（不是函数），两个回执通道由路由在重放期间临时注册。
                "CriOS POST：__crPostRequestWorkaround 为命名空间对象": (
                    post.get("present") is True
                    and post.get("type") == "object"
                    and post.get("keys") == ["runPostRequest"]),
                "CriOS POST：runPostRequest 四参且非 native": (
                    post.get("runLen") == 4 and post.get("runNative") is False),
                "CriOS POST：函数源文本为 Chrome 61 原文（同步 XHR + document.write）": (
                    isinstance(post.get("runSrc"), str)
                    and "function(\n    url, headers, body, contentType) {"
                    in post["runSrc"]
                    and "new XMLHttpRequest()" in post["runSrc"]
                    and "document.open();" in post["runSrc"]
                    and "window.webkit.messageHandlers['POSTSuccessHandler']"
                    in post["runSrc"]),
                "CriOS POST：两个回执通道存在且不可枚举": (
                    post.get("chanSuccess") is True
                    and post.get("chanError") is True
                    and post.get("chanInvoke") is True
                    and post.get("chanOwn") == []
                    and post.get("mhProtoOwn") == ["constructor"]),
                "CriOS POST：标记 cookie / 交接标记均已清": (
                    post.get("cookie") == ""
                    and post.get("flagLeak") is False
                    and post_state.get("cookie_leak") is False),
                "反证：GET 文档无重放面（导航前/后）": (
                    (post_state.get("get_before") or {}).get("present") is False
                    and (post_state.get("get_after") or {}).get("present") is False
                    and (post_state.get("get_after") or {}).get("chanSuccess")
                    is False),
            })
        else:
            checks.update({
                "Safari：UA 不含 CriOS": state["isCriOS"] is False,
                "Safari：无 __gCrWeb（真机 Safari 无该对象）": state["hasGCrWeb"] is False,
                "Safari：无 window.webkit.messageHandlers": state["hasWK"] is False,
                "Safari：无 window.webkit（页面世界未注册消息处理器，JSDOMWindowCustom 门控）": (
                    ns.get("wkType") == "undefined"),
                "Safari：history/print/scrollTo 保持原生外观": (
                    state["historyPatched"] is False
                    and state["printPatched"] is False
                    and state["scrollPatched"] is False),
                # POST 重放面是 CriOS 宿主行为，Safari 的 POST 文档上不存在
                "Safari POST：无重放面": (
                    post.get("present") is False
                    and not post.get("chanSuccess")),
                "Safari：standalone 存在且为 false（iOS 专有属性）": (
                    state["hasStandalone"] is True and state["standalone"] is False),
                "跨域 iframe：无 CriOS 检测面（Safari 口径）": (
                    fr.get("gcr") is False and fr.get("wk") is False
                    and fr.get("hist") is False and fr.get("chromeType") == "undefined"),
                "跨域 iframe：二次客户端无 CriOS 检测面": (
                    fr_live.get("gcr") is False and fr_live.get("wk") is False
                    and fr_live.get("hist") is False
                    and fr_live.get("chromeType") == "undefined"),
            })

    # ---- 媒体查询面（全平台）：CDP 触控仿真的语义断言 ----
    # 声明同步：app/mobile_cdp_injector.py::_apply_device_emulation 的
    # setDeviceMetricsOverride(mobile=True)；仿真通道断开时这些查询回落宿主
    # 桌面值（pointer:fine / hover:hover）——检测报告 12 项的共同根因。
    mq = state.get("mediaQueries") or {}
    asr = state.get("audioSampleRate") or {}
    hs = heal_state or {}
    h_new = hs.get("outage_healed") or {}
    h_main = hs.get("main_healed") or {}
    checks.update({
        "媒体查询：pointer:coarse 且无 fine（触控设备语义）": (
            mq.get("pointerCoarse") is True and mq.get("pointerFine") is False),
        "媒体查询：hover:none 且无 hover（无悬停设备语义）": (
            mq.get("hoverNone") is True and mq.get("hoverHover") is False),
        "媒体查询：any-pointer:coarse / any-hover:none 一致": (
            mq.get("anyPointerCoarse") is True and mq.get("anyHoverNone") is True),
        # F-12：HDR 屏机型 (dynamic-range: high) 为 true（CDP 无法仿真，
        # 由 matchMedia 补丁按机型给值）；SE 系列为 false。Android 侧不补
        # 该特性（真机 Chrome Android 的取值随设备屏而变，未做机型表），
        # 只断言查询串原样透出、不被补丁改写。
        "媒体查询：dynamic-range 查询串原样（Android 未启用该补丁）": (
            mq.get("dynamicRangeMedia") == "(dynamic-range: high)"),
        # 真机口径：内核 --disable-spoofing=audio 已关闭「按种子微扰采样率」的
        # 伪装（实测宿主 44100 → 伪装 44100.01171875），采样率必须精确整数。
        "音频：OfflineAudioContext 采样率为精确整数（44100/48000）": (
            isinstance(asr.get("s44100"), (int, float))
            and abs(asr["s44100"] - 44100) < 1e-6
            and isinstance(asr.get("s48000"), (int, float))
            and abs(asr["s48000"] - 48000) < 1e-6),
        # ---- 断线自愈（看门狗）：事故形态复现 + 自动恢复 ----
        "自愈：通道断开即标记重连中（面板状态可见）": (
            hs.get("state_down") == "reconnecting"),
        # F-01：连接成功 ≠ 仿真生效——注入后主动读一次真实读数
        "注入后读数校验：maxTouchPoints/pointer 已生效（state=ok）": (
            hs.get("verified_before") is True
            and hs.get("state_before") == "ok"),
        "自愈：看门狗自动重连（计数递增，状态回 ok）": (
            hs.get("healthy") is True
            and hs.get("state_after") == "ok"
            and int(hs.get("reconnects") or 0) >= 1),
        "自愈：断线期间新标签页已重放（触控/媒体查询/移动 UA）": (
            int(h_new.get("touch") or 0) >= 5
            and h_new.get("coarse") is True
            and h_new.get("uaMobile") is True),
        "自愈：断线前已存在页面已重放（触控/媒体查询）": (
            int(h_main.get("touch") or 0) >= 5 and h_main.get("coarse") is True),
    })

    # F-12：iOS 的 HDR 屏口径（CDP 无法仿真，由 matchMedia 补丁按机型给值）。
    if target_os == "ios":
        checks["媒体查询：dynamic-range 与机型口径一致（HDR 屏 true / SE false）"] = (
            mq.get("dynamicRangeHigh") is (
                "SE" not in (extra.get("marketName") or ""))
            and mq.get("dynamicRangeStandard") is True)
        checks["ScreenOrientation.lock/unlock：iOS WebKit 不暴露 Chromium 方法"] = (
            state.get("orientLock") == "undefined"
            and state.get("orientUnlock") == "undefined"
            and state.get("orientLockIn") is False
            and state.get("orientUnlockIn") is False)

    # ---- F-15：孤儿实例回收 ----
    # 探针自己拉起的浏览器在 finally 里已被关掉；此刻 profile 目录下不应
    # 再有「父进程已消失」的浏览器进程。回收器先跑一遍，再把结果与
    # 「跑完后仍剩多少」对上——只断言不残留，不断言回收了谁（并发跑别的
    # 用例时可能有别的实例在场，断言数量会误报）。
    try:
        from app.config import PROFILE_ROOT as _profile_root
        from app.kernels import fp_chromium_kernel as _fpk
        _fpk.reclaim_orphans(_profile_root)
        _root_text = str(_profile_root)
        _left = [p for p in _fpk._iter_browser_processes()
                 if p[2].startswith(_root_text + os.sep)]
        _live_left = []
        for _pid, _ppid, _ in _left:
            if _ppid != 1 and _fpk._alive(_ppid):
                continue
            _live_left.append(_pid)
        checks["F-15：profile 目录下无孤儿浏览器残留（父进程已消失）"] = (
            not _live_left)
    except Exception as e:  # noqa: BLE001
        checks["F-15：profile 目录下无孤儿浏览器残留（父进程已消失）"] = False
        print("      F-15 检查异常:", e)

    print("\n== 检查项 ==")
    ok_all = True
    for name, passed in checks.items():
        print(("  ✅ " if passed else "  ❌ ") + name)
        # start_url 是外网地址：失败时区分「内核没按 start_url 导航」和
        # 「本机网络/系统代理不通」。内核继承 macOS 系统代理（真机 Chrome
        # 同样如此，不额外注入 --no-proxy-server），代理端口挂掉时导航必然
        # 落在 chrome-error://chromewebdata/——这是环境问题，不是仿真缺陷。
        if not passed and "start_url" in name:
            print("      start_url 落点:", start_url_href)
            if str(start_url_href).startswith("chrome-error:"):
                print("      ↑ 落在 chrome-error://：本机到 start_url 的导航失败"
                      "（常见于 macOS 系统代理端口未监听）。可用 "
                      "--no-proxy-server 起内核复验，与仿真本身无关。")
        if not passed and os.environ.get("VERIFY_DEBUG"):
            keys = (("wcCodecs",) if "codec 矩阵" in name
                    else ("wkIcs",) if "F-133" in name
                    else ("wkSw",) if "serviceWorker" in name else ("intlZh",))
            print("      state:", json.dumps(
                {k: v for k, v in state.items() if k in keys}, ensure_ascii=False))
        ok_all = ok_all and passed
    print("\n" + (f"✅ 全部通过（{len(checks)} 项）" if ok_all
                  else f"❌ 存在失败项（{len(checks)} 项）"))
    return 0 if ok_all else 1


if __name__ == "__main__":
    try:
        code = asyncio.run(main())
    finally:
        import shutil
        shutil.rmtree(os.environ.get("FPWB_HOME", ""), ignore_errors=True)
    sys.exit(code)
