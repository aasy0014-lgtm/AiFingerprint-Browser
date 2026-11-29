"""WebKit 内核（Playwright WebKit）——iPad / iOS 指纹仿真的原生引擎路线。

## 为什么需要它

仓库原先的 iOS 仿真跑在 fp-chromium（Blink）上，再靠
`app/mobile_cdp_injector.py` 三万行 JS 补丁把 Blink 改造成 WebKit 的形状：
删 Blink 独有成员、补 WebKit 独有成员、重排原型成员顺序、翻译异常文案……
每条差异都要单独取证（台账 `docs/移动端仿真问题清单.md` 里上百条 F-xxx）。

Playwright WebKit 是**真的 WebKit 引擎**，这些面天然同源。实测（2026-11-28，
WebKit 26.5，iPad Pro 11 (M4) 桌面模式身份，`scripts/mobile_probe_js.py` 同一份
探针，与 `/tmp/ipad_probe_20261127-2.json` 真机读数对拍）：

    281 个读数字段中 243 个零注入即与真机完全一致

一致的部分包括此前最费力的几块：`platform` 平台 API 差集（28 个 Blink 独有
全局 / 9 个 navigator 成员 / 15 个 kept 成员，逐项全等）、`engine.safari`
整个 WebKit 命名空间族、全屏家族（Element 7 名 / Document 15 名）、媒体
`canPlayType` 矩阵、插件表 5 名、WebGL 39 个扩展、触控媒体查询、
`window.webkit === undefined`。

## 剩下的 34 项差异全部是「Playwright 宿主痕迹」

| 类 | 读数 | 真机 | WebKit 原生 | 修法 |
| --- | --- | --- | --- | --- |
| 自动化标志 | `navigator.webdriver` | `false` | `true` | init script 覆盖 getter |
| 触控点 | `maxTouchPoints` | `5` | `0` | init script 覆盖 getter |
| 窗口原点 | `screenX/Y`、`screenLeft/Top` | `0` | `-10000` / `-10358` | init script 覆盖 |
| 窗口外沿 | `outerHeight` | `1210`（== 屏幕高） | `1078`（== 视口高） | init script 覆盖 |
| 方向 | `screen.orientation` | `portrait-primary` / `90` | `landscape-primary` / `0` | init script 覆盖 |
| 安全区 | `env(safe-area-inset-bottom)` | `25px` | `0px` | 拦截 `getComputedStyle` 的 padding* |
| 存储配额 | `storage.estimate().quota` | `41.2e9` | `20.6e9`（宿主磁盘 60%） | 包装 `estimate` |
| 传感器 | `DeviceMotionEvent.requestPermission` | `function` | `undefined` | init script 补静态方法 |
| CSS | `-webkit-touch-callout` 支持 | 真 | 假（macOS 构建未编译该属性） | 补 `CSS.supports` + style 访问器 |
| 触控事件 | `'ongesturestart' in window` | 真 | 假 | 补窗口访问器 |
| 传感器流 | devicemotion 60Hz | 136 事件/2s | 0 | 合成事件流（见下「传感器」） |
| 请求头 | `Accept-Language` | `zh-CN,zh-Hans;q=0.9` | `zh-CN` | 上下文 extra headers |

## 架构边界

- **不挂 `MobileEmulationSession`。** 那个类整个建立在 CDP 之上
  （`Emulation.setUserAgentOverride` / `setDeviceMetricsOverride` /
  `setSafeAreaInsetsOverride` / `setSensorOverrideEnabled`），而 Playwright
  WebKit 没有 CDP 端点。本内核用 Playwright 自己的 `launch_persistent_context`
  参数完成同一批设置，再用 init script 做宿主修正。
- **不加载 `mobile_cdp_injector` 的页面补丁。** 那些补丁是「把 Blink 改成
  WebKit」的翻译层，在真 WebKit 上执行只会把已经正确的面改坏（例如按
  `_IOS_PROTO_ORDER` 重排成员会把 WebKit 原生顺序打乱）。
- 下游自动化走 Playwright Server（与 camoufox 同型，`pw_server.py` 的
  node `launchServer` 通路），而不是 CDP ws_endpoint。

## 已知边界（不伪装）

- `main.css.touchCallout` 之外的 `-webkit-overflow-scrolling` 在真机 iPadOS
  27 已是 `false`（滚动改由 `scroll-behavior` 接管），原生 `false` 正确，
  不做修正。
- `engine.css.styleRoundtrip` 的首项（`''` vs `null`）是探针取空值的形态差，
  真机返回空串、WebKit 返回 null；影响面仅限「直接读 `style.webkitTouchCallout`
  且区分 `''`/`null`」的检测，本层不伪造。
- macOS Playwright WebKit 与真机 iOS 在**媒体解码能力**上不同（宿主
  AVFoundation 自带 ogg/webm 解码器）。真机 iPadOS 27.2 实测 ogg/opus-webm
  均 `probably`，与本机 WebKit 一致，故本次不引入偏差；换宿主需重测。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import random
import time
from pathlib import Path
from typing import Any, Optional

from ..models import LaunchConfig, ProxyConfig

log = logging.getLogger(__name__)

KERNEL_NAME = "webkit"


# ---------------------------------------------------------------- 可用性

def is_available() -> tuple[bool, str]:
    """检查 Playwright WebKit 浏览器二进制是否已下载。"""
    try:
        from playwright.async_api import async_playwright  # noqa: F401
        from playwright._impl._driver import compute_driver_executable  # noqa: F401
    except Exception as e:  # noqa: BLE001
        return False, f"Playwright 未安装：{e}"
    try:
        import playwright
        root = Path(playwright.__file__).parent.parent.parent.parent
        # Playwright 把浏览器装在 ~/Library/Caches/ms-playwright/webkit-<rev>
        cache = Path.home() / "Library/Caches" / "ms-playwright"
        if not cache.is_dir():
            cache = Path.home() / ".cache" / "ms-playwright"
        found = sorted(cache.glob("webkit-*"))
        if not found:
            return False, (f"未找到 Playwright WebKit 浏览器（{cache}）。"
                           "请运行：.venv/bin/python -m playwright install webkit")
        return True, str(found[-1])
    except Exception as e:  # noqa: BLE001
        return False, f"WebKit 探测失败：{e}"


def _webkit_executable() -> str:
    """返回 WebKit 可执行文件路径（供 pw_server 的 node launchServer 使用）。"""
    from playwright.async_api import async_playwright  # noqa: F401

    cache = Path.home() / "Library/Caches" / "ms-playwright"
    if not cache.is_dir():
        cache = Path.home() / ".cache" / "ms-playwright"
    found = sorted(cache.glob("webkit-*"))
    if not found:
        raise RuntimeError("未找到 Playwright WebKit 浏览器")
    # pw_run.sh 是 Playwright 官方包装脚本，launchServer 也接受它
    for name in ("pw_run.sh", "MiniBrowser"):
        candidate = found[-1] / name
        if candidate.exists():
            return str(candidate)
    raise RuntimeError(f"WebKit 目录缺少可执行入口：{found[-1]}")


# ---------------------------------------------------------------- 宿主修正脚本
#
# 这些覆盖都发生在文档起点（add_init_script），早于页面任何脚本。每个覆盖都
# 保留原生 toString 形态——检测库会拿 `Function.prototype.toString` 核对
# 「是不是被改过」，裸的箭头函数 / 普通 function 一眼假。

_NATIVE_TOSTRING = r"""
  // ---- 原生外观遮罩（F-240） --------------------------------------------
  //
  // 旧实现给每个补丁函数挂一个**自有** `toString`，值是一个箭头函数。三处
  // 破绽，任一都是一行判据：
  //
  //   1. `Function.prototype.toString.call(fn)` 绕过自有 `toString`，直接读
  //      出包装器的真实源码（`function getComputedStyle(el, pseudo) {...}`）。
  //      检测站用它核对「是不是被改过」，不是用 `String(fn)`。
  //   2. 原生函数只有 length/name 两个自有属性；带自有 `toString` 的
  //      `Object.getOwnPropertyNames(fn)` 一眼不同。
  //   3. 源码模板是 V8 单行形态 `function f() { [native code] }`；JSC 是
  //      多行 `function f() {\n    [native code]\n}`（实测 WebKit 26.5）。
  //
  // 改法照搬 fp-chromium 已跑通的 `__maskNative`（`mobile_cdp_injector.py`）：
  // 接管 `Function.prototype.toString`，用 WeakMap 登记「伪装函数 → 源码」。
  // 载体是**方法简写**（无 prototype、不可构造、自有属性恰是 length/name）。
  // 跨 realm 回退走 `window.top.Function.prototype.toString`——子 frame 读
  // 主 realm 的函数时命中顶层那份 faked，不需要额外挂任何全局
  // （实测 `/tmp/wksym/probe2.py`：两级 realm 双向都读作 JSC 多行形态）。
  // 构造器类走 `asCtor` 保原函数。
  //
  // 实测（`/tmp/wkts/probe_mask2.py`，两级 realm）：同 realm / 跨 realm 的
  // `Function.prototype.toString.call` 与 `String(fn)` 都返回 JSC 多行形态，
  // `Object.create(fn).toString()` 仍抛 TypeError，`new` 仍不可构造。
  const __wkMask = (() => {
    const origFts = Function.prototype.toString;
    const registry = new WeakMap();
    // JSC 的访问器源码不带 get/set 前缀（`function webdriver()`），与 V8 的
    // `function get webdriver()` 不同；Function#name 两侧都是 'get webdriver'。
    const jscSrc = (n) => 'function ' + String(n).replace(/^(?:get|set)\s+/, '')
                       + '() {\n    [native code]\n}';
    const setMeta = (fn, name, len) => {
      try { Object.defineProperty(fn, 'name', { value: name, configurable: true }); }
      catch (e) {}
      if (typeof len === 'number') {
        try { Object.defineProperty(fn, 'length', { value: len, configurable: true }); }
        catch (e) {}
      }
    };
    const mask = function (fn, name, opts) {
      if (typeof fn !== 'function') return fn;
      opts = opts || {};
      const src = jscSrc(name);
      // 原函数也登记：调用方直接持有它（如代理的 construct 目标）时，
      // `Function.prototype.toString.call` 同样读到原生形态。
      try { registry.set(fn, src); } catch (e) {}
      if (opts.asCtor) {
        setMeta(fn, name, opts.length);
        return fn;
      }
      // 方法简写载体：无 prototype、不可构造，自有属性恰是 length/name。
      const carrier = ({ m() { return fn.apply(this, arguments); } }).m;
      setMeta(carrier, name,
              (typeof opts.length === 'number') ? opts.length : fn.length);
      try { registry.set(carrier, src); } catch (e) {}
      return carrier;
    };
    const faked = ({ toString() {
      const v = registry.get(this);
      if (v !== undefined) return v;
      // 跨 realm：creepjs 用 phantom iframe（二级）的 Function#toString 读
      // 主 realm 的函数。两个 realm 各有一份 registry，本 realm 查不到就回退
      // 顶层 realm 的 faked；顶层对陌生对象同样落回原生实现。
      try {
        const tw = window.top;
        if (tw && tw !== window && tw.Function && tw.Function.prototype) {
          const t = tw.Function.prototype.toString;
          if (t !== faked) {
            const r = t.call(this);
            if (typeof r === 'string') return r;
          }
        }
      } catch (e) {}
      return origFts.call(this);
    } }).toString;
    setMeta(faked, 'toString', 0);
    try { registry.set(faked, jscSrc('toString')); } catch (e) {}
    try {
      Object.defineProperty(Function.prototype, 'toString', {
        value: faked, writable: true, configurable: true, enumerable: false });
    } catch (e) {}
    return mask;
  })();
  // 旧调用点的兼容名。语义变了：返回值才是要安装的载体，`fn` 本身保持
  // 原样（不再被挂自有 toString）。调用方必须使用返回值。
  const __nativeSrc = (fn, name, opts) => __wkMask(fn, name, opts);
"""


def _build_host_patch(spec: dict[str, Any]) -> str:
    """生成宿主修正 init script（页面与 Worker 共用同一份口径）。

    spec 来自 `derive_spec()`，与 fp-chromium 内核共用同一个仿真规格来源——
    这样两内核读的是同一份设备档案，差异只可能来自引擎本身。
    """
    ua = str(spec.get("ua") or "")
    platform = str(spec.get("platform") or "")
    max_touch = int(spec.get("maxTouchPoints") or 5)
    css_w = int(spec.get("cssWidth") or 0)
    css_h = int(spec.get("cssHeight") or 0)
    viewport_h = int(spec.get("viewportHeight") or 0)
    dpr = float(spec.get("dpr") or 0)
    safe_area = spec.get("safeArea") or {}
    safe_area_no_cover = spec.get("safeAreaNoCover") or {}
    quota = int(spec.get("storageQuotaBytes") or 1048576000)
    device_type = str(spec.get("deviceType") or "")
    natural_landscape = bool(spec.get("naturalLandscape"))
    ios = bool(spec.get("ios"))
    # iPadOS 桌面模式：屏幕 CSS 尺寸就是 834×1210，innerHeight 少掉浏览器 chrome
    outer_h = css_h or viewport_h
    # F-44：type 是「当前朝向」，与设备自然方向无关——仿真是竖持，恒
    # portrait-primary（与 fp-chromium 内核的 __soType 同口径）。自然方向
    # 只决定 angle：自然横屏（iPad/平板）竖持转 90°，自然竖屏转 0°。
    # 把自然方向当成当前方向会得到 landscape-primary / 90 这个真机不存在
    # 的组合，检测站一行自洽性即可判假。
    orient_type = "portrait-primary"
    orient_angle = 90 if natural_landscape else 0

    import json as _json
    payload = {
        "ua": ua, "platform": platform, "maxTouchPoints": max_touch,
        "cssWidth": css_w, "cssHeight": css_h, "viewportHeight": viewport_h,
        "outerHeight": outer_h, "dpr": dpr,
        "safeArea": safe_area or None,
        "safeAreaNoCover": safe_area_no_cover or None,
        "quota": quota, "deviceType": device_type,
        "orientType": orient_type, "orientAngle": orient_angle, "ios": ios,
        "isTablet": device_type == "tablet",
        # 真机上不存在的全局。fp-chromium 内核靠 Blink 侧删除实现，WebKit
        # 内核没有 CDP，只能在这里逐个 delete。桌面 WebKit 实际命中的很少
        # （iPad 档案实测 6/323，且全是 iOS 上被 NotificationsEnabled 等
        # pref 关掉的 Notification/Push 族），但名单必须整份带上——漏删的
        # 那个就是「仿真有、真机无」的注入面。
        "removeGlobals": list(spec.get("removeGlobals") or []),
    }
    return ("(() => {\n"
            "  const S = " + _json.dumps(payload, ensure_ascii=False) + ";\n"
            "  // 幂等哨兵不新增任何全局（旧实现挂了一个可枚举的字符串全局，\n"
            "  // getOwnPropertyNames(window) 一眼可见，F-240）。改为读两个已\n"
            "  // 被本脚本改写的读数：两者同时命中说明装过了。未装时 webdriver\n"
            "  // 为 true、maxTouchPoints 为 0。\n"
            "  if (navigator.webdriver === false\n"
            "      && navigator.maxTouchPoints === S.maxTouchPoints) return;\n"
            + _NATIVE_TOSTRING +
            _HOST_PATCH_BODY + "\n"
            + (_WORKER_WRAP_BODY % _json.dumps(_worker_boot_source(spec))) +
            "})();\n")


_HOST_PATCH_BODY = r"""
  const defineGet = (obj, name, getter) => {
    try {
      Object.defineProperty(obj, name, {
        get: __nativeSrc(getter, 'get ' + name),
        configurable: true, enumerable: true,
      });
    } catch (e) {}
  };

  // ---- 1) 自动化标志 ----------------------------------------------------
  // Playwright 的 webkit 驱动会把 navigator.webdriver 置 true（自动化检测的
  // 一号判据）。真机 Safari 恒 false。
  defineGet(Navigator.prototype, 'webdriver', function () { return false; });

  // ---- 1b) 真机上不存在的全局 ------------------------------------------
  // fp-chromium 内核在 Blink 侧按 removeGlobals 删除，WebKit 内核没有 CDP，
  // 只能在这里逐个 delete。桌面 WebKit 实际命中的很少（iPad 档案实测
  // 6/323：Notification / PushManager / PushSubscription /
  // PushSubscriptionOptions / GamepadHapticActuator /
  // HTMLSelectedContentElement），但它们是「仿真有、真机无」的注入面，
  // 而且 Notification 是最直接的一行判据（真机 iOS 上裸引用直接
  // ReferenceError）。先删全局，后面的段落若需要再补自己的面。
  try {
    for (var __i = 0; __i < S.removeGlobals.length; __i++) {
      var __n = S.removeGlobals[__i];
      try {
        if (__n in window) delete window[__n];
      } catch (e) {}
      // 原型上同名成员（如 Notification 的 permission）一并清掉
      try {
        var __o = window[__n];
        if (__o === undefined) {
          delete Object.getPrototypeOf(window)[__n];
        }
      } catch (e) {}
    }
  } catch (e) {}

  // ---- 2) 触控点 --------------------------------------------------------
  // Playwright 的 hasTouch 只影响事件派发，不改 maxTouchPoints（实测 0）。
  // 真机 iPad 恒 5；这是 isMobile / is-ios 三个检测库共用的判据。
  if (S.maxTouchPoints > 0) {
    defineGet(Navigator.prototype, 'maxTouchPoints',
              function () { return S.maxTouchPoints; });
  }

  // ---- 2b) navigator.platform -------------------------------------------
  // 宿主 macOS 的 WebKit 恒报 MacIntel。真机 iPad 的移动形态（iPad UA）
  // 报 "iPad"，只有 iPadOS 桌面模式才是 MacIntel（F-235）——spec 里
  // platform 一直带着，但此前从未落到 Navigator 上，移动形态于是出现
  // 「UA 是 iPad、platform 是 MacIntel」的自相矛盾读数，一行判据即穿帮。
  //
  // 值相同时（桌面模式）不安装 getter：原生读数本来就是 MacIntel，
  // 多一层补丁只是多一个可被检测的面。
  if (S.platform && navigator.platform !== S.platform) {
    defineGet(Navigator.prototype, 'platform',
              function () { return S.platform; });
  }

  // ---- 2c) 语音列表 ------------------------------------------------------
  // 桌面 WebKit 在文档后约 200ms 把宿主 macOS 的 69 条语音灌进
  // speechSynthesis（`getVoices()` 一开始是 0，随后 voiceschanged 触发）。
  // 那 69 条（Tingting / Meijia / Alice / Alva…）是 macOS 系统语音，在 iOS
  // 身份上是泄漏面：项目对 iOS 的口径是**空列表**（F-45、§14 排除表、
  // `docs/移动端真实指纹库.md`「语音列表为空」），fp-chromium 内核也按这个
  // 口径改写，两内核必须同值。
  //
  // 只改 getVoices 的返回值，不动 voiceschanged 的派发：事件本身是引擎
  // 原生行为，且「事件派发 + 列表为空」与真机检测场景的读数一致。
  // 返回新数组（原生每次也返回副本），避免调用方改到共享实例。
  //
  // 按 S.ios 收口：空列表是 **iOS** 的口径，Android 真机 Chrome 有 TTS
  // 语音表（F-45），若将来 WebKit 内核支持 Android，这条不能跟着过去。
  try {
    const SSP = (typeof SpeechSynthesis !== 'undefined')
      ? SpeechSynthesis.prototype : null;
    if (S.ios && SSP && SSP.getVoices) {
      Object.defineProperty(SSP, 'getVoices', {
        value: __nativeSrc(function getVoices() { return []; },
                           'getVoices', { length: 0 }),
        writable: true, enumerable: true, configurable: true,
      });
    }
  } catch (e) {}

  // ---- 3) 窗口几何 ------------------------------------------------------
  // Playwright 的 persistent context 把窗口摆在屏幕外（screenX=-10000），
  // 且 outerHeight == innerHeight（无浏览器 chrome）。真机 Safari：
  // screenX/Y == 0，outerHeight == 屏幕 CSS 高（标签栏+地址栏在 innerHeight
  // 之外），outerWidth == 屏幕 CSS 宽。
  if (S.cssWidth > 0) {
    defineGet(window, 'screenX', function () { return 0; });
    defineGet(window, 'screenY', function () { return 0; });
    defineGet(window, 'screenLeft', function () { return 0; });
    defineGet(window, 'screenTop', function () { return 0; });
    defineGet(window, 'outerWidth', function () { return S.cssWidth; });
    defineGet(window, 'outerHeight', function () { return S.outerHeight; });
  }

  // ---- 4) 屏幕方向 ------------------------------------------------------
  // 宿主把设备自然方向当成横屏（landscape-primary / 0）。真机 iPad 竖持：
  // 平板自然横屏 → portrait-primary / 90（F-44）。
  try {
    defineGet(ScreenOrientation.prototype, 'type',
              function () { return S.orientType; });
    defineGet(ScreenOrientation.prototype, 'angle',
              function () { return S.orientAngle; });
    // legacy window.orientation：真机竖持 0（iPad 竖持与自然方向转 90°
    // 后的 orientation 读数；桌面 WebKit 没有该属性）
    defineGet(window, 'orientation', function () { return 0; });
  } catch (e) {}

  // ---- 5) 安全区 --------------------------------------------------------
  // Playwright WebKit 没有 CDP 的 setSafeAreaInsetsOverride，env() 恒 0。
  // 真机 iPad Pro 11 (M4)：cover 与 no-cover 页面的 bottom 都是 25px。
  //
  // 做法：不伪造 env() 求值（引擎级不可改），而是在 getComputedStyle 的
  // 返回值上按「该元素确实写了 env(safe-area-inset-*)」改写 padding*。
  // 探针与检测站的读数路径都是 getComputedStyle(el).paddingBottom，覆盖这
  // 一层即可；未写 env() 的元素原样返回，不影响普通布局读数。
  if (S.safeArea || S.safeAreaNoCover) {
    const pickInsets = () => {
      // cover/no-cover 校准相同时不区分（与 fp-chromium 内核同口径）
      const a = S.safeArea, b = S.safeAreaNoCover;
      if (a && b && JSON.stringify(a) === JSON.stringify(b)) return a;
      // 不同校准时按 viewport meta 判定
      const m = document.querySelector('meta[name=viewport]');
      const c = m ? String(m.getAttribute('content') || '').toLowerCase()
                        .replace(/\s+/g, '') : '';
      return (c.indexOf('viewport-fit=cover') >= 0 ? a : b) || a || b;
    };
    const origGCS = window.getComputedStyle;
    const wrapped = function getComputedStyle(el, pseudo) {
      const cs = origGCS.call(this, el, pseudo);
      if (!el || !el.getAttribute) return cs;
      let attr = el.getAttribute('style') || '';
      if (!attr && el.style) {
        try { attr = el.style.cssText || ''; } catch (e) { attr = ''; }
      }
      if (attr.indexOf('env(safe-area-inset') < 0) return cs;
      const ins = pickInsets() || {};
      const px = (v) => (typeof v === 'number' ? v + 'px' : String(v || '0px'));
      // camelCase 与 CSS 名两种读法必须同值：只改 paddingBottom 而
      // getPropertyValue('padding-bottom') 仍返回引擎的 0px，是一行自洽性
      // 检查就能判假的矛盾（F-240）。
      const padOf = (k) => {
        switch (String(k).toLowerCase().replace(/-/g, '')) {
          case 'paddingtop': return px(ins.top);
          case 'paddingbottom': return px(ins.bottom);
          case 'paddingleft': return px(ins.left);
          case 'paddingright': return px(ins.right);
        }
        return undefined;
      };
      const gpv = __nativeSrc(function getPropertyValue(n) {
        const q = padOf(n);
        return q !== undefined ? q : cs.getPropertyValue(n);
      }, 'getPropertyValue', { length: 1 });
      return new Proxy(cs, {
        get(t, k) {
          if (k === 'getPropertyValue') return gpv;
          const p = (typeof k === 'string') ? padOf(k) : undefined;
          if (p !== undefined) return p;
          const v = t[k];
          return typeof v === 'function' ? v.bind(t) : v;
        },
      });
    };
    // 真机 getComputedStyle 是 window 上的自有数据属性，length 1。
    window.getComputedStyle = __nativeSrc(wrapped, 'getComputedStyle',
                                          { length: 1 });
  }

  // ---- 6) 存储配额 ------------------------------------------------------
  // WebKit 的 quota 取宿主磁盘的 60%（实测 20.6 GB），真机 iPad Pro 11 (M4)
  // 实测 41.2 GB。这是按机型校准值，不是所有 iOS 的常量。
  try {
    const SM = StorageManager && StorageManager.prototype;
    if (SM && SM.estimate) {
      const orig = SM.estimate;
      const wrapped = function estimate() {
        return orig.apply(this, arguments).then(function (r) {
          const usage = (r && typeof r.usage === 'number') ? r.usage : 0;
          return { quota: S.quota, usage: usage };
        });
      };
      Object.defineProperty(SM, 'estimate', {
        value: __nativeSrc(wrapped, 'estimate', { length: 0 }),
        writable: true, enumerable: true, configurable: true,
      });
    }
  } catch (e) {}

  // ---- 7) 传感器面 ------------------------------------------------------
  // 桌面 WebKit 构建把 `DeviceMotionEvent` / `DeviceOrientationEvent` 从
  // window 上藏了起来（`typeof window.DeviceMotionEvent === 'undefined'`），
  // 但 `document.createEvent('DeviceOrientationEvent')` 仍然返回一个带
  // 完整内部原型的实例。真机 iPad 两个构造器都在 window 上。
  //
  // 做法：从 createEvent 的实例取出**引擎自己的原型与构造器**挂回 window，
  // 不做 JS 重实现——这样 `instanceof`、`prototype.constructor`、原生
  // toString、描述符形态全部是引擎原生的。随后只补两处真机与桌面构建的
  // 实质差异：
  //   a. 真机 iOS 的 DeviceOrientationEvent.prototype 没有 `absolute`，
  //      且 legacy init 的第 7/8 参是 webkitCompassHeading/Accuracy；
  //   b. 真机有静态 requestPermission（iOS 14.5+），桌面构建没有。
  try {
    const expose = (kind) => {
      const P = Object.getPrototypeOf(document.createEvent(kind));
      const C = P.constructor;
      Object.defineProperty(window, kind, {
        value: C, writable: true, enumerable: false, configurable: true,
      });
      return P;
    };
    const doP = expose('DeviceOrientationEvent');
    expose('DeviceMotionEvent');

    // iOS Safari 原型上没有 absolute（桌面构建有）
    try { delete doP.absolute; } catch (e) {}
    if ('absolute' in doP) {
      Object.defineProperty(doP, 'absolute', {
        value: undefined, writable: true, enumerable: false,
        configurable: true,
      });
    }

    // webkitCompassHeading / webkitCompassAccuracy：真机有、桌面构建无。
    // 值存在 WeakMap 里，不能写成实例自有属性——真机实例的自有属性只有
    // isTrusted，多两个 `__webkitCompass*` 是一行判据（F-240）。
    const compass = new WeakMap();
    const compassSlot = (el) => {
      let s = compass.get(el);
      if (!s) { s = {}; compass.set(el, s); }
      return s;
    };
    const addCompass = (name) => {
      if (name in doP) return;
      Object.defineProperty(doP, name, {
        get: __nativeSrc(function () {
          const v = compassSlot(this)[name];
          return v === undefined ? null : v;
        }, 'get ' + name, { length: 0 }),
        set: __nativeSrc(function (v) { compassSlot(this)[name] = v; },
                         'set ' + name, { length: 1 }),
        configurable: true, enumerable: true,
      });
    };
    addCompass('webkitCompassHeading');
    addCompass('webkitCompassAccuracy');

    // legacy 初始化器：真机签名为
    //   initDeviceOrientationEvent(type, bubbles, cancelable,
    //                              alpha, beta, gamma, heading, accuracy)
    // （没有 absolute 槽）。桌面构建的第 7 参是 absolute，必须改写。
    const origInit = doP.initDeviceOrientationEvent;
    if (typeof origInit === 'function') {
      const patched = function initDeviceOrientationEvent(
          type, bubbles, cancelable, alpha, beta, gamma, heading, accuracy) {
        const r = origInit.call(this, type, bubbles, cancelable,
                                alpha, beta, gamma, false);
        const s = compassSlot(this);
        s.webkitCompassHeading = heading === undefined ? null : heading;
        s.webkitCompassAccuracy = accuracy === undefined ? null : accuracy;
        return r;
      };
      // 真机的 init 不带形参（length 0），覆写后必须还原
      Object.defineProperty(doP, 'initDeviceOrientationEvent', {
        value: __nativeSrc(patched, 'initDeviceOrientationEvent', { length: 0 }),
        writable: true, enumerable: true, configurable: true,
      });
    }

    // requestPermission：语义照真机
    //   无用户激活 → reject NotAllowedError（WebKit 原文案）
    //   手势内 → 真机弹系统框、Promise 保持 pending；仿真无框可弹，
    //            保持 pending 是唯一不撒谎的形态（既不伪造 granted 也不
    //            伪造 denied）。
    const rpImpl = function requestPermission() {
      const ua = navigator.userActivation;
      if (!(ua && ua.isActive)) {
        return Promise.reject(new DOMException(
          'The request is not allowed by the user agent or the platform in ' +
          'the current context, possibly because the user denied permission.',
          'NotAllowedError'));
      }
      return new Promise(function () {});
    };
    ['DeviceMotionEvent', 'DeviceOrientationEvent'].forEach(function (name) {
      const C = window[name];
      if (typeof C !== 'function' || typeof C.requestPermission === 'function') {
        return;
      }
      const rp = function requestPermission() { return rpImpl.call(this); };
      Object.defineProperty(C, 'requestPermission', {
        value: __nativeSrc(rp, 'requestPermission', { length: 0 }),
        writable: true, enumerable: false, configurable: true,
      });
    });

    // 事件处理属性 ondeviceorientation / ondevicemotion
    ['ondeviceorientation', 'ondevicemotion'].forEach(function (n) {
      if (n in window) return;
      Object.defineProperty(window, n, {
        get: __nativeSrc(function () { return this['__' + n] || null; },
                         'get ' + n),
        set: __nativeSrc(function (v) { this['__' + n] = v; }, 'set ' + n),
        configurable: true, enumerable: true,
      });
    });
  } catch (e) {}

  // 未授权 = 零事件流。真机 iPad 在 requestPermission 得到 granted 之前
  // devicemotion / deviceorientation 一个事件都不派发；桌面 WebKit 同样
  // 没有传感器，行为天然一致，不需要（也不应该）合成事件——合成事件
  // 的 isTrusted 恒 false，是最直接的「这不是真机」判据。

  // ---- 8) CSS -webkit-touch-callout -------------------------------------
  // macOS WebKit 构建未编译该属性（CSS.supports 两项都 false、style 上无
  // 访问器），真机 iPad 两项都 true。补齐 supports 与 style 访问器。
  //
  // 只补一个 getter/setter 不够：真机上它是一条**真正的 CSS 声明**，
  // 所以 `style.removeProperty('-webkit-touch-callout')` 会清掉它、
  // `style.cssText` 里能看到它。只挂属性的话 removeProperty 清不掉
  // （set→remove→get 仍是 'none'），cssText 又是空的——与
  // CSS.supports('-webkit-touch-callout') === true 自相矛盾，
  // 一行自洽性检查就能判假。这里做一条影子声明，让
  // get/set/removeProperty/getPropertyValue/setProperty/cssText 六处一致。
  try {
    const TC = '-webkit-touch-callout';
    // supports() 也要按同一口径回答：声明既然能走 cssText，就「支持」
    const origSupports = CSS.supports.bind(CSS);
    const supports = __nativeSrc(function supports() {
      const s = Array.prototype.map.call(arguments, String).join(' ')
        .toLowerCase();
      if (s.indexOf(TC) >= 0) return true;
      if (s.indexOf('-webkit-overflow-scrolling') >= 0) return false;
      return origSupports.apply(null, arguments);
    }, 'supports', { length: 1 });
    CSS.supports = supports;
    const tcProto = CSSStyleDeclaration.prototype;
    const tcKey = (n) => String(n).toLowerCase() === TC;
    if (!Object.getOwnPropertyDescriptor(tcProto, 'webkitTouchCallout')) {
      const d = Object.getOwnPropertyDescriptor;
      const origGPV = tcProto.getPropertyValue;
      const origSP = tcProto.setProperty;
      const origRP = tcProto.removeProperty;
      const cssTextDesc = d(tcProto, 'cssText');
      const origCssTextGet = cssTextDesc.get;
      const origCssTextSet = cssTextDesc.set;
      const tcStore = (el) => el.__fpwbTc;
      const tcGet = __nativeSrc(function () {
        const v = tcStore(this);
        return v == null ? '' : v;
      }, 'get webkitTouchCallout');
      const tcSet = __nativeSrc(function (v) {
        this.__fpwbTc = String(v);
      }, 'set webkitTouchCallout');
      Object.defineProperty(tcProto, 'webkitTouchCallout', {
        get: tcGet, set: tcSet, configurable: true, enumerable: true,
      });
      const gpv = __nativeSrc(function getPropertyValue(n) {
        if (tcKey(n)) { const v = tcStore(this); return v == null ? '' : v; }
        return origGPV.apply(this, arguments);
      }, 'getPropertyValue');
      const sp = __nativeSrc(function setProperty(n, v) {
        if (tcKey(n)) { tcSet.call(this, v); return; }
        return origSP.apply(this, arguments);
      }, 'setProperty');
      const rp = __nativeSrc(function removeProperty(n) {
        if (tcKey(n)) {
          const prev = tcStore(this);
          delete this.__fpwbTc;
          return prev == null ? '' : prev;
        }
        return origRP.apply(this, arguments);
      }, 'removeProperty');
      Object.defineProperty(tcProto, 'getPropertyValue',
                            { value: gpv, configurable: true, writable: true });
      Object.defineProperty(tcProto, 'setProperty',
                            { value: sp, configurable: true, writable: true });
      Object.defineProperty(tcProto, 'removeProperty',
                            { value: rp, configurable: true, writable: true });
      Object.defineProperty(tcProto, 'cssText', {
        get: __nativeSrc(function () {
          const base = origCssTextGet.call(this);
          const v = tcStore(this);
          if (v == null) return base;
          const decl = TC + ': ' + v + ';';
          return base ? (base.replace(/\s*$/, '') + ' ' + decl) : decl;
        }, 'get cssText'),
        set: __nativeSrc(function (v) {
          delete this.__fpwbTc;
          origCssTextSet.call(this, v);
        }, 'set cssText'),
        configurable: true, enumerable: true,
      });
    }
  } catch (e) {}

  // ---- 9) 手势事件处理属性 ----------------------------------------------
  // 真机 Safari 的 window 上有 ongesturestart（'ongesturestart' in window
  // 为 true），桌面 WebKit 构建没有。
  try {
    if (!('ongesturestart' in window)) {
      ['ongesturestart', 'ongesturechange', 'ongestureend'].forEach(function (n) {
        Object.defineProperty(window, n, {
          get: __nativeSrc(function () { return this['__' + n] || null; },
                           'get ' + n),
          set: __nativeSrc(function (v) { this['__' + n] = v; },
                           'set ' + n),
          configurable: true, enumerable: true,
        });
      });
    }
  } catch (e) {}

  // ---- 10) 传感器事件流：不合成 -----------------------------------------
  // 真机 iPad 授权后 devicemotion / deviceorientation 持续 60Hz 派发
  // （实测 2s 窗口 136 个事件、interval≈0.01667）。但本内核**不合成**这
  // 条流，原因有两条：
  //
  // 1. 合成事件的 isTrusted 恒 false，且 Event 实例上的 isTrusted 是不可
  //    配置的自有访问器，JS 层面伪造不了。检测站只要读一次 isTrusted 就
  //    能分辨「真机 60Hz 可信流」与「合成的不可信流」——合成反而制造新
  //    破绽，不如保持零事件。
  // 2. 真机未授权时同样零事件（`scripts/mobile_launch_verify.py` 的 iOS
  //    门禁就是这么断言的），所以「未授权 → 零事件」本身就是合法读数。
  //
  // 需要可信传感器流的场景请走真机或 CDP 级传感器注入（fp-chromium 内核
  // 的 `Emulation.setSensorOverrideEnabled`，那条通路的 isTrusted 为 true）。
"""


def _worker_boot_source(spec: dict[str, Any]) -> str:
    """Worker 作用域的宿主修正（拼在 Worker 源码前面）。

    Playwright 的 init script **不进** Worker 作用域（实测
    `self.__initRan` 在 Worker 里为 0），而 Worker 是独立全局，页面上的
    覆盖一个都继承不到。真机 iPad 的 Worker 读数与页面一致，所以这里把
    补丁拼到 Worker 源码前面。

    两处真差异要补：
    - **storage.estimate().quota**：WebKit 按宿主磁盘算配额（实测 20.6 GB），
      真机 iPad Pro 11 (M4) 是 41.2 GB；页面上已按档案校准，Worker 里不补就
      会出现「页面 41.2 / Worker 20.6」的自相矛盾读数。
    - **Worker 全局差集**：Notification / PushManager / PushSubscription /
      PushSubscriptionOptions 在桌面 WebKit 的 Worker 里存在，真机 iPad 因
      `NotificationsEnabled` 在 `PLATFORM(IOS_FAMILY)` 默认 false 而全部缺席。

    这里**不动 maxTouchPoints**：WebKit 的 `WorkerNavigator.idl` 只 includes
    `NavigatorID / Language / Locks / OnLine / ServiceWorker / Storage /
    GPU / UA / GlobalPrivacyControl`，`maxTouchPoints` 根本不在 WorkerNavigator
    上（真机 iPad 的 Worker 里同样是 absent）。给它补一个属性不是修正，
    而是制造一个真机不存在的新面——检测站 `'maxTouchPoints' in navigator`
    一行就能分辨。

    Worker 作用域里没有 window，跨 realm 回退无从谈起，所以这里放一份
    **本 realm 自足**的遮罩：接管 Worker 全局的 Function#toString，用
    WeakMap 登记 estimate 的载体（F-240；旧实现给 wrapped 挂自有 toString，
    `Function.prototype.toString.call` 一行就读出真实源码）。
    """
    import json as _json
    # Worker 全局差集：removeGlobals 整份下放没有意义（323 项里桌面 WebKit
    # 的 Worker 只命中 4 项），但也不能只带页面表——页面表在 Worker 里跑不到，
    # 而 Notification / PushManager / PushSubscription / PushSubscriptionOptions
    # 这 4 个**在桌面 WebKit 的 Worker 里确实存在**（实测），真机 iPad 因
    # NotificationsEnabled 在 PLATFORM(IOS_FAMILY) 默认 false 而全部缺席。
    # 这 4 项就是 derive_spec 里 workerAdd.globalDrops 与 removeWorkerGlobals
    # 的差集，直接从 spec 取，别在这里硬编码一份会漂移的名单。
    worker_drops = list(spec.get("removeWorkerGlobals") or [])
    for _n in ((spec.get("workerAdd") or {}).get("globalDrops") or []):
        if _n not in worker_drops:
            worker_drops.append(_n)
    payload = {
        "quota": int(spec.get("storageQuotaBytes") or 1048576000),
        "drops": worker_drops,
        # WorkerNavigator.platform 与页面同源（真机 Worker 读数与页面一致）。
        # 桌面 WebKit 的 Worker 同样报 MacIntel，移动形态下与 iPad UA 矛盾。
        "platform": str(spec.get("platform") or ""),
    }
    return (
        "(() => {\n"
        "  const S = " + _json.dumps(payload) + ";\n"
        "  // 真机 Worker 里不存在的全局：先删，再补配额\n"
        "  try {\n"
        "    for (let i = 0; i < S.drops.length; i++) {\n"
        "      const n = S.drops[i];\n"
        "      try { delete self[n]; } catch (e) {}\n"
        "      try {\n"
        "        if (n in self) {\n"
        "          Object.defineProperty(self, n, {\n"
        "            value: undefined, writable: true,\n"
        "            enumerable: false, configurable: true,\n"
        "          });\n"
        "        }\n"
        "      } catch (e) {}\n"
        "    }\n"
        "  } catch (e) {}\n"
        "  const wkMask = (() => {\n"
        "    const origFts = Function.prototype.toString;\n"
        "    if (typeof WeakMap === 'undefined') { return (fn) => fn; }\n"
        "    const registry = new WeakMap();\n"
        "    const jscSrc = (n) => 'function '\n"
        "      + String(n).replace(/^(?:get|set)\\s+/, '')\n"
        "      + '() {\\n    [native code]\\n}';\n"
        "    const setMeta = (fn, name, len) => {\n"
        "      try { Object.defineProperty(fn, 'name',\n"
        "            { value: name, configurable: true }); } catch (e) {}\n"
        "      if (typeof len === 'number') {\n"
        "        try { Object.defineProperty(fn, 'length',\n"
        "              { value: len, configurable: true }); } catch (e) {}\n"
        "      }\n"
        "    };\n"
        "    const mask = (fn, name, opts) => {\n"
        "      if (typeof fn !== 'function') return fn;\n"
        "      opts = opts || {};\n"
        "      const src = jscSrc(name);\n"
        "      try { registry.set(fn, src); } catch (e) {}\n"
        "      if (opts.asCtor) { setMeta(fn, name, opts.length); return fn; }\n"
        "      const carrier = ({ m() { return fn.apply(this, arguments); } }).m;\n"
        "      setMeta(carrier, name,\n"
        "              (typeof opts.length === 'number') ? opts.length : fn.length);\n"
        "      try { registry.set(carrier, src); } catch (e) {}\n"
        "      return carrier;\n"
        "    };\n"
        "    const faked = ({ toString() {\n"
        "      const v = registry.get(this);\n"
        "      return v !== undefined ? v : origFts.call(this);\n"
        "    } }).toString;\n"
        "    setMeta(faked, 'toString', 0);\n"
        "    try { registry.set(faked, jscSrc('toString')); } catch (e) {}\n"
        "    try {\n"
        "      Object.defineProperty(Function.prototype, 'toString', {\n"
        "        value: faked, writable: true, configurable: true,\n"
        "        enumerable: false });\n"
        "    } catch (e) {}\n"
        "    return mask;\n"
        "  })();\n"
        "  // WorkerNavigator.platform：与页面同值（真机 Worker 读数与页面一致）。\n"
        "  // 值相同时不装 getter，理由同页面侧。\n"
        "  try {\n"
        "    const WN = (typeof WorkerNavigator !== 'undefined')\n"
        "      ? WorkerNavigator.prototype : null;\n"
        "    if (WN && S.platform && self.navigator.platform !== S.platform) {\n"
        "      Object.defineProperty(WN, 'platform', {\n"
        "        get: wkMask(function platform() { return S.platform; },\n"
        "                    'get platform', { length: 0 }),\n"
        "        configurable: true, enumerable: true,\n"
        "      });\n"
        "    }\n"
        "  } catch (e) {}\n"
        "  try {\n"
        "    const P = self.StorageManager && StorageManager.prototype;\n"
        "    if (!P || !P.estimate) return;\n"
        "    const orig = P.estimate;\n"
        "    const wrapped = function estimate() {\n"
        "      return orig.apply(this, arguments).then(function (r) {\n"
        "        return { quota: S.quota,\n"
        "                 usage: (r && typeof r.usage === 'number') ? r.usage : 0 };\n"
        "      });\n"
        "    };\n"
        "    Object.defineProperty(P, 'estimate', {\n"
        "      value: wkMask(wrapped, 'estimate', { length: 0 }),\n"
        "      writable: true, enumerable: true, configurable: true,\n"
        "    });\n"
        "  } catch (e) {}\n"
        "})();\n"
    )


_WORKER_WRAP_BODY = r"""
  // ---- 11) Worker 构造器包装 --------------------------------------------
  // 包装方式：blob: worker 的源码**同步 XHR 读出来内联**，不靠
  // importScripts。WebKit 对没有 MIME type 的 blob 拒绝 importScripts
  // （实测 `new Blob([src])` → NetworkError: Load failed，而带
  // `{type:'text/javascript'}` 才通过），而仓库探针恰恰是不带 type 的那种；
  // 内联后无论调用方怎么造 blob 都不受影响。http(s) worker 没有这个问题，
  // 走 importScripts 即可。
  //
  // F-241：BOOT 必须排在**源码首行之前**。旧实现把 BOOT 追加在末尾，
  // Worker 首行同步读 navigator.platform / storage.estimate 拿到的仍是
  // 宿主值——实测移动形态下 Worker 报 MacIntel、页面报 iPad，一处自相
  // 矛盾就足够判假。
  //
  // 唯一的例外是指令序言：'use strict' 只有作为**首条语句**才生效，把
  // BOOT 插到它前面会让整个 Worker 从严格模式变回宽松模式（未声明变量
  // 赋值不再抛错），那是行为改变而不是修正。所以先吃掉开头的
  // 'use strict' / 'use asm'（含前导注释与空白），再插 BOOT。
  // 只认这两个字面量且必须带分号：别的开头字符串语句（许可证横幅之类）
  // 挪到 BOOT 之后没有语义影响，而 ASI 无分号的序言在打包产物里不存在，
  // 保守到「认不出就 BOOT 在前」即可。
  try {
    const BOOT = %s;
    const OrigWorker = window.Worker;
    if (OrigWorker) {
      const inlineBlobSource = (abs) => {
        try {
          const x = new XMLHttpRequest();
          x.open('GET', abs, false);
          x.send();
          return (typeof x.responseText === 'string' && x.responseText.length)
            ? x.responseText : null;
        } catch (e) { return null; }
      };
      // 返回序言结束位置（0 表示没有序言）。只匹配紧跟在开头的注释 /
      // 空白之后的 'use strict'; / "use strict"; / 'use asm'; / "use asm";
      const prologueEnd = (text) => {
        const re = /^(?:\s|\/\/[^\n]*(?:\n|$)|\/\*[\s\S]*?\*\/)*((?:['"]use (?:strict|asm)['"]\s*;\s*)*)/;
        const m = re.exec(text);
        return m ? m[0].length : 0;
      };
      const bootedSource = (abs) => {
        if (abs.slice(0, 5) === 'blob:') {
          const text = inlineBlobSource(abs);
          if (text === null) return null;
          const cut = prologueEnd(text);
          return text.slice(0, cut) + BOOT + '\n;\n' + text.slice(cut);
        }
        return BOOT + '\n;\nimportScripts(' + JSON.stringify(abs) + ');';
      };
      // 形状必须与原生一致（F-240）：`new` 出来的实例要 instanceof Worker /
      // EventTarget，Worker.length 要是 1，Worker.prototype 的成员表与
      // constructor 回指都要对。普通 function 包装做不到（旧实现 length 2、
      // prototype 为空对象、instanceof 为 false），改用 Proxy 转发到原生
      // 构造器，形状全部继承自目标；只有 construct 陷阱里改源码。
      const proxy = new Proxy(OrigWorker, {
        construct(target, args, newTarget) {
          let abs;
          try { abs = new URL(String(args[0]), location.href).href; }
          catch (e) { return Reflect.construct(target, args, newTarget); }
          const src = bootedSource(abs);
          if (src === null) return Reflect.construct(target, args, newTarget);
          try {
            const blobUrl = URL.createObjectURL(
              new Blob([src], { type: 'text/javascript' }));
            return Reflect.construct(target, [blobUrl, args[1]], newTarget);
          } catch (e) {
            return Reflect.construct(target, args, newTarget);
          }
        },
      });
      // 原型上的 constructor 回指也要指向代理，否则
      // `Worker.prototype.constructor === Worker` 为 false——一行判据。
      try {
        Object.defineProperty(OrigWorker.prototype, 'constructor', {
          value: proxy, writable: true, enumerable: false, configurable: true,
        });
      } catch (e) {}
      Object.defineProperty(window, 'Worker', {
        value: __nativeSrc(proxy, 'Worker', { asCtor: true, length: 1 }),
        writable: true, enumerable: false, configurable: true,
      });
    }
  } catch (e) {}
"""



# ---------------------------------------------------------------- 启动

def _free_port() -> int:
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def start(
    *,
    profile_id: str,
    user_data_dir: Path,
    fingerprint_data: dict,
    target_os: str,
    proxy: Optional[ProxyConfig],
    launch: LaunchConfig,
    headless: Optional[bool] = None,
    start_url: Optional[str] = None,
) -> dict[str, Any]:
    """启动 WebKit 持久化上下文，返回与其它内核同形的结果字典。

    返回结构对齐 fp_chromium_kernel.start()：`info` 里的键是 launcher /
    面板 / readiness 消费的公共面。
    """
    from playwright.async_api import async_playwright

    from ..mobile_cdp_injector import accept_language_header, derive_spec

    fp_section = (fingerprint_data.get("fingerprint") or {})
    if not fp_section:
        raise RuntimeError("环境指纹数据缺少 fingerprint 段，请重新生成指纹")

    spec = derive_spec(fp_section, target_os,
                       locale=launch.locale or "")
    ua = str(spec.get("ua") or "")
    if not ua:
        raise RuntimeError("指纹缺少 UA，无法启动 WebKit 内核")

    css_w = int(spec.get("cssWidth") or 0)
    css_h = int(spec.get("cssHeight") or 0)
    viewport_h = int(spec.get("viewportHeight") or 0)
    dpr = float(spec.get("dpr") or 1.0)
    if not css_w or not css_h:
        raise ValueError(f"WebKit 内核需要明确屏幕尺寸，档案给出 {css_w}x{css_h}")

    effective_headless = launch.headless if headless is None else headless

    pw = await async_playwright().start()
    ctx_kwargs: dict[str, Any] = dict(
        user_data_dir=str(user_data_dir),
        headless=effective_headless,
        user_agent=ua,
        # 视口是 innerHeight（Safari chrome 之外的可视区），screen 是物理
        # CSS 尺寸。两者分开才能同时复现 innerH=1078 / screen.h=1210。
        viewport={"width": css_w, "height": viewport_h or css_h},
        screen={"width": css_w, "height": css_h},
        device_scale_factor=dpr,
        has_touch=True,
        # 移动身份不启 is_mobile：它会触发 WebKit 的 viewport 缩放
        # （实测 dpr 被改成 1.70、innerWidth 变 980），与真机 iPad 桌面模式
        # 的读数相反。触控语义靠 has_touch + maxTouchPoints 覆盖来给。
        is_mobile=False,
        locale=launch.locale or "zh-CN",
        ignore_https_errors=True,
    )
    if launch.timezone:
        ctx_kwargs["timezone_id"] = launch.timezone
    if proxy is not None:
        ctx_kwargs["proxy"] = proxy.to_playwright()

    # 请求头：WebKit 默认只发裸单值 Accept-Language（`zh-CN`），真机 Safari
    # 发 `zh-CN,zh-Hans;q=0.9`。extra_http_headers 能覆盖该头。
    if launch.locale:
        ctx_kwargs["extra_http_headers"] = {
            "Accept-Language": accept_language_header(launch.locale,
                                                      ios=target_os == "ios"),
        }

    try:
        context = await pw.webkit.launch_persistent_context(**ctx_kwargs)
    except Exception:
        with contextlib.suppress(Exception):
            await pw.stop()
        raise

    host_patch = _build_host_patch(spec)
    with contextlib.suppress(Exception):
        await context.add_init_script(host_patch)

    page = context.pages[0] if context.pages else await context.new_page()
    url = start_url or launch.start_url
    if url and url != "about:blank":
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        except Exception as e:  # noqa: BLE001
            log.warning("WebKit 环境 %s 打开起始页失败: %s", profile_id, e)

    # 与 camoufox 同型：实例由本内核持有 page 引用，不暴露 CDP。
    # 也不提供 Playwright Server——Server 只收启动期选项，UA/视口/触控这些
    # context 级仿真带不出去，连上去会是裸 WebKit，因此自动化走本服务的页面接口。
    info = {
        "kernel": KERNEL_NAME,
        "note": "WebKit 内核（Playwright WebKit）：真 WebKit 引擎 + 宿主修正。"
                "无 CDP 端点，也不提供 Playwright Server；自动化请用本服务的"
                "页面接口（/browser/{id}/navigate|evaluate|click|…）。",
        "mobile_viewport": {"width": css_w, "height": viewport_h or css_h},
        "mobile_dpr": dpr,
        "mobile_ua": ua,
        "mobile_platform": str(spec.get("platform") or ""),
        "mobile_max_touch": int(spec.get("maxTouchPoints") or 5),
        "mobile_start_url": url or "",
        "engine": "webkit",
    }
    return {
        "context": context,
        "page": page,
        "playwright": pw,
        "info": info,
    }


async def stop(instance: dict[str, Any]) -> None:
    context = instance.get("context")
    playwright = instance.get("playwright")
    try:
        if context is not None:
            await context.close()
    finally:
        if playwright is not None:
            with contextlib.suppress(Exception):
                await playwright.stop()
