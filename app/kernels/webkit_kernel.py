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

  // ---- 事件处理属性（ondeviceorientation / ongesturestart …）------------
  // 真机上这些名是 **window 自有访问器**，空槽读回 null，可配置。可枚举性
  // 按 IDL 分开：`ondeviceorientation` / `ondevicemotion` 是可枚举的
  // （`DOMWindow+DeviceOrientation.idl`），`ongesture{start,change,end}` 带
  // `[NotEnumerable]`（`DOMWindow.idl:113-115`）——后者若写成可枚举，
  // `Object.keys(window)` 一行就比真机多三项（F-244）。
  //
  // 旧实现把值存进 `this['__' + n]`——赋值后 window 上多一个 `__onresize`，
  // `Object.getOwnPropertyNames(window)` 一行就露（F-244）。
  //
  // 赋值语义按 WebKit 实测（s44/s46/s51/g2）：
  //   · 非「对象 / 可调用」值（null / undefined / 数字 / 字符串 / 布尔 /
  //     bigint / symbol）一律读回 null；**对象会被留存**（含 handleEvent
  //     对象），但派发时不会被调用（源码里 `if (m_isAttribute)` 对非可调用
  //     值直接放弃，不取 handleEvent）；
  //   · 派发时 `this` 是 window，事件对象原样传入；
  //   · 返回 false 才 preventDefault，且只对可取消事件生效；
  //   · **顺序**：属性处理器在监听表里的位置锚在「第一次赋对象/可调用值」
  //     的时刻，之后重赋（含对象↔函数互换）都不换位；置空摘掉后再赋则排
  //     到末尾；
  //   · **接收者**：原生访问器带 Window 品牌检查（`The Window.X getter can
  //     only be used on instances of Window`），`this` 为 null / undefined 时
  //     当作当前 window 放行（g31 实测）。
  // 顺序那条用一条**稳定的真 listener** 就能精确还原，所以下面按
  // 「首次赋值挂上 / 重赋沿用 / 置空摘掉」管理，而不是用派发后转调。
  //
  // 品牌判据不自己复刻。真机上 window 自有访问器一大票（onresize /
  // onhashchange / status / location / length / name …），对同一批接收者的
  // 判定 16/16 完全一致（g51/g52/g54）——包括真 iframe window 放行、
  // `Object.create(Window.prototype)` 与自指 window 拒绝、Proxy 拒绝。手写
  // 原型链规则做不到这条，g49 一版就把跨 realm 的真 window 判成陌生接收者
  // （门禁三条红）。所以这里**借一个原生访问器当判据**：捕获它（init script
  // 阶段这些名已在 window 上，g54 实测），调用它的 getter，抛 TypeError 即
  // 陌生接收者。
  //
  // 判据的选取：排除我们会改名/改写的（`ondeviceorientation` 等在真机上原生
  // 存在、本函数会短路，但其它分支可能碰），取一个引擎自带的稳定访问器。
  // `onresize` 在所有文档类型上都在（about:blank / data: / http 三态实测），
  // 内核各处也从不写它，取它最安全。
  const __wkBrand = (() => {
    try {
      const d = Object.getOwnPropertyDescriptor(self, 'onresize');
      if (d && typeof d.get === 'function') {
        // 只认真正原生：Function#toString 里带 [native code]（此时遮罩已装，
        // 原生 getter 走遮罩的兜底分支仍返回原生串）。
        let src = '';
        try { src = Function.prototype.toString.call(d.get); } catch (e) {}
        if (/\{\s*\[native code\]\s*\}/.test(src)) return d.get;
      }
    } catch (e) {}
    return null;
  })();
  const __wkBindHandler = (target, name, type, enumerable) => {
    if (name in target) return false;
    // `v` 是「引擎会留存的值」（可调用值或任意对象，实测对象也留存，只是
    // 派发时不调），`fn` 是真正要调的。锚点只由 attached 管，两者分开是
    // 因为读回语义（对象留存）与调用语义（只调函数）本来就不是一回事。
    let v = null;
    let fn = null;
    let attached = false;
    const listener = function (e) {
      const h = fn;
      if (typeof h !== 'function') return;
      let r;
      try { r = h.call(target, e); }
      catch (err) { setTimeout(function () { throw err; }, 0); return; }
      if (r === false && e.cancelable && !e.defaultPrevented) {
        try { e.preventDefault(); } catch (err) {}
      }
    };
    // 品牌检查。原生访问器（含 WebKit 自己的 onhashchange）对陌生接收者抛
    // TypeError，`this` 为 null / undefined 时当作当前 window；照抄这条，
    // 否则 `Object.getOwnPropertyDescriptor(window,'ongesturestart').get.call({})`
    // 读回 null 而原生抛错——一行判据（g31 / g41 实测）。
    // 判据见上面的 __wkBrand：拿不到原生判据时退回原样放行（宁可少抛，
    // 不要在无法判定时误抛——真机上的判据是有的，这里只是兜底）。
    const badRecv = (self) => {
      if (!__wkBrand) return false;
      if (self === null || self === undefined) return false;
      try { __wkBrand.call(self); return false; } catch (e) { return true; }
    };
    const throwBrand = (kind) => {
      throw new TypeError('The Window.' + name + ' ' + kind
                          + ' can only be used on instances of Window');
    };
    try {
      Object.defineProperty(target, name, {
        get: __nativeSrc(function () {
          if (badRecv(this)) throwBrand('getter');
          return v;
        }, 'get ' + name, { length: 0 }),
        set: __nativeSrc(function (x) {
          if (badRecv(this)) throwBrand('setter');
          const isFn = typeof x === 'function';
          // 浏览器只认「对象或可调用」：null / undefined / 数字 / 字符串 /
          // 布尔 / bigint / symbol 一律留空（实测 true、0、10n 都读回 null）。
          const keep = isFn || (x !== null && typeof x === 'object');
          v = keep ? x : null;
          fn = isFn ? x : null;
          // 位置语义（在原生真有的 onresize / onhashchange 上实测，s46/g2）：
          //   空 → 函数：新挂，排在当前末尾（A,handler,B）；
          //   函数 → 函数：沿用原位置（A,h2,B）；
          //   对象 → 函数：**不换位**（A,h,B）——对象赋值那一刻就已占了锚点；
          //   任何 → 空 → 函数：换到末尾（A,h3）。
          // 所以锚点只由「是否为空」决定：可调用值与对象都占位（对象不派发，
          // 但位置是真的），非对象值一律视为空。
          if (keep) {
            if (!attached) {
              attached = true;
              target.addEventListener(type, listener);
            }
          } else if (attached) {
            attached = false;
            target.removeEventListener(type, listener);
          }
        }, 'set ' + name, { length: 1 }),
        configurable: true,
        // `[NotEnumerable]` 的 IDL 属性在 WebKit 里映射成 DontEnum
        // （`CodeGeneratorJS.pm:2345`），真机读数即 `enumerable: false`。
        // 调用方必须按各自 IDL 传准，不能一律 true。
        enumerable: enumerable !== false,
      });
      return true;
    } catch (e4) { return false; }
  };
"""


# CSS 通用族 / 系统别名：它们不是「字体族」，给名字加 U+2060 会让整条声明
# 作废（`font-family: system-ui` 直接失效），所以不能进封堵表。
_FONT_GENERIC_NAMES = frozenset({
    "serif", "sans-serif", "monospace", "cursive", "fantasy", "system-ui",
    "ui-serif", "ui-sans-serif", "ui-monospace", "ui-rounded", "math", "emoji",
    "fangsong", "-apple-system", "blinkmacsystemfont",
    "inherit", "initial", "unset", "revert", "revert-layer",
})


def _font_block_payload(spec: dict[str, Any]) -> list[str]:
    """页面侧字体封堵表：spec.fontBlock 去掉通用族、别名与声明子集。

    `derive_spec` 的 fontBlock 是「宿主有、设备没有」的差集（4254 项保留），
    其中混着 `system-ui` / `BlinkMacSystemFont` 两个通用别名——它们在真机
    上同样可用，封堵只会改变行为而不是修正读数。声明子集（spec.fonts）
    同样必须放行：这些族真机确实有。
    """
    allow = {str(f).strip().lower() for f in (spec.get("fonts") or []) if str(f).strip()}
    out: list[str] = []
    seen: set[str] = set()
    for raw in (spec.get("fontBlock") or []):
        name = str(raw).strip()
        key = name.lower()
        if not key or key in seen or key in _FONT_GENERIC_NAMES or key in allow:
            continue
        seen.add(key)
        out.append(name)
    return out


# 封锁表随补丁下发两次（页面 S.fontBlock 一份，Worker BOOT 里再一份），
# 明文紧凑 JSON 是 88,925 B ×2。macOS 的族名高度同前缀（`.Aqua …`、
# `Apple SD … Gothic Neo …`、`… Bold Italic`），排序后做前缀差分能把
# 四万多字节的公共前缀全部省掉。
#
# 编码：按序排列后每条记 `<2 位 base36 公共前缀长度><剩余部分>`，`\n` 分隔；
# 剩余部分里的反斜杠与换行转义成 `\\` / `\n`（4254 条里有 3 条的族名本身
# 带 `|`、0 条带换行，但换行必须防——它是记录分隔符）。2 位 base36 能表示
# 0–1295，实测最长公共前缀 37，够用；超界时生成期直接抛错（下发一张
# 解码后会错位的表，比构建时炸掉危险得多）。
#
# 为什么不用 zlib：JS 端要凭空造一个解压器，几百行代码换 18 KB，
# 而差分解码是十来行。实测：表 88,925 → 41,700，页面补丁 344,379 →
# 211,829，Worker BOOT 159,396 → 63,605。
_FONT_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _font_block_encoded(spec: dict[str, Any]) -> str:
    names = sorted(_font_block_payload(spec))
    out: list[str] = []
    prev = ""
    for n in names:
        k = 0
        m = min(len(prev), len(n))
        while k < m and prev[k] == n[k]:
            k += 1
        if k > 1295:  # 2 位 base36 的上界，退到 3 位
            raise ValueError("font block 公共前缀超出 2 位 base36")
        suf = n[k:].replace("\\", "\\\\").replace("\n", "\\n")
        out.append(_font_block_b36(k) + suf)
        prev = n
    return "\n".join(out)


def _font_block_b36(k: int) -> str:
    if k == 0:
        return "00"
    r = ""
    while k:
        r = _FONT_B36[k % 36] + r
        k //= 36
    return r.rjust(2, "0")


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
        # F-241：真机上不存在的字体族（与 fp-chromium 的 fontBlock 同源）。
        # 通用族关键字不能进表——`system-ui` / `BlinkMacSystemFont` 是别名，
        # 给它们加 U+2060 等于让 `font-family: system-ui` 整条作废。
        # 前缀差分编码（见 _font_block_encoded），页面里由核心段解码。
        "fontBlock": _font_block_encoded(spec),
        # 设备声明的字体子集：这些族真机确实有，必须放行。
        "fonts": [str(f) for f in (spec.get("fonts") or []) if str(f)],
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


# 字体封堵的核心逻辑（族名映射 / 简写解析 / local() 裁剪）。页面与 Worker
# 两个作用域共用同一份：两边都是独立全局，各自装自己的访问器，但「哪些族
# 要封、封成什么形状」必须逐字一致，否则 Worker 与页面会互相矛盾。
_FONT_CORE_JS = r"""
// ---- 12) 字体封堵 ----
// iOS 没有宿主上那一大堆桌面字体，WebKit 内核又不像 fp-chromium 那样吃
// fontBlock，所以页面的字体探测会直接读到宿主字体。做法：给被封锁的族名
// 尾接一个不可见字符 U+2060（WORD JOINER），引擎就找不到该族、回退到
// 后备字体，与真机一致；所有读出口再把 U+2060 连同为了合法而加的引号一起
// 摘掉，读回值与原生写法逐字相同。
//
// 为什么不用 @font-face 抢占：实测在 WebKit 里给同名族注册一个坏 face，
// 只会让该族回退到后备字体，原生同名字体照样被选中（probe33/36/57/63），
// 所以只有改「族名」这一条路。
//
// 已知残余：HTML 解析器直接解析出来的 style 属性要等 MutationObserver
// 的微任务才能改写，页面若在同一次任务里同步测量就能读到宿主宽度。
// innerHTML / outerHTML / document.write 走的是我们包过的入口，无此窗口。
const WJ = '⁠';
// 封锁表是前缀差分编码（见 Python 侧 _font_block_encoded）：每条是
// `<2 位 base36 公共前缀长度><剩余部分>`，换行分隔，剩余部分里 `\\` 与
// `\n` 已转义。解码出来是**排序后**的族名列表，正好也省掉一次 sort。
// 解码器必须容错：编码坏掉时宁可一张空表（字体不封）也不能让整个补丁段
// 抛错——外层 try/catch 会把异常吞掉，后面的安装会静默失效。
const decodeBlock = (enc) => {
  const out = [];
  if (typeof enc !== 'string' || !enc) return out;
  const lines = enc.split('\n');
  let prev = '';
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.length < 3) continue;
    const k = parseInt(line.slice(0, 2), 36);
    if (!(k >= 0) || k > prev.length) return [];
    const raw = line.slice(2);
    let suf = '';
    for (let j = 0; j < raw.length; j++) {
      const ch = raw.charAt(j);
      if (ch === '\\' && j + 1 < raw.length) {
        const nx = raw.charAt(++j);
        suf += (nx === 'n') ? '\n' : nx;
      } else suf += ch;
    }
    prev = prev.slice(0, k) + suf;
    out.push(prev);
  }
  return out;
};
const blockMap = Object.create(null);
const blockList = typeof S.fontBlock === 'string' ? decodeBlock(S.fontBlock) : (S.fontBlock || []);
for (let i = 0; i < blockList.length; i++) {
  blockMap[String(blockList[i]).replace(/^\s+|\s+$/g, '').toLowerCase()] = 1;
}
const allowMap = Object.create(null);
const allowList = S.fonts || [];
for (let i = 0; i < allowList.length; i++) {
  allowMap[String(allowList[i]).replace(/^\s+|\s+$/g, '').toLowerCase()] = 1;
}
const hasWj = (s) => typeof s === 'string' && s.indexOf(WJ) >= 0;
const stripWj = (s) => hasWj(s) ? s.split(WJ).join('') : s;
const trim = (s) => String(s).replace(/^\s+|\s+$/g, '');
// 写入口包装之后 getPropertyValue 会摘掉 U+2060，规则扫描要判「这条是不是
// 已经改过」只能看原生值，先在这里占位（_build_host_patch 里赋真身）。
let rawDeclValue = null;

// 顶层切分：引号内、括号内的分隔符不算
const splitTop = (s, sep) => {
  const parts = [];
  let cur = '', depth = 0, q = null;
  for (let i = 0; i < s.length; i++) {
    const ch = s.charAt(i);
    if (q) {
      cur += ch;
      if (ch === '\\') { i++; if (i < s.length) cur += s.charAt(i); }
      else if (ch === q) q = null;
      continue;
    }
    if (ch === '"' || ch === "'") { q = ch; cur += ch; continue; }
    if (ch === '(') { depth++; cur += ch; continue; }
    if (ch === ')') { if (depth > 0) depth--; cur += ch; continue; }
    if (ch === sep && depth === 0) { parts.push(cur); cur = ''; continue; }
    cur += ch;
  }
  parts.push(cur);
  return parts;
};

// 族列表：按顶层逗号切开逐个改写。只动**语法上合法**的族名——
// 裸写的多词族名（`Bodoni 72`）在 WebKit 里整条声明作废（probe62），
// 原生就选不到宿主字体，改了反而把非法写法变成合法写法。合法的两种
// 写法原样保留引号，只把 U+2060 插在收尾处，读回时再摘掉，逐字一致。
const splitPad = (val) => {
  const lead = /^\s*/.exec(val)[0];
  const tail = /\s*$/.exec(val)[0];
  return [lead, val.slice(lead.length, val.length - tail.length), tail];
};
const mapFamilies = (val) => {
  if (typeof val !== 'string' || !val || hasWj(val)) return val;
  const pad = splitPad(val);
  let changed = false;
  const out = splitTop(pad[1], ',').map((raw) => {
    const t = trim(raw);
    if (!t) return raw;
    const m = /^(["'])([\s\S]*)\1$/.exec(t);
    let name = m ? m[2] : t;
    const key = trim(name).toLowerCase();
    if (!key || allowMap[key] || !blockMap[key]) return raw;
    // 裸写的名字必须是合法 ident（不含空白、不以数字/连字符/点开头），
    // 否则原生解析本来就作废，改写只会改变行为。
    if (!m && !/^-?[A-Za-z_\u00A0-\uFFFF][\w\u00A0-\uFFFF-]*$/.test(t)) return raw;
    changed = true;
    return m ? m[1] + name + WJ + m[1] : name + WJ;
  }).join(',');
  return changed ? pad[0] + out + pad[2] : val;
};
// 只摘本脚本加的那一个 U+2060：族名（去 WJ 后）在封锁表里才摘，页面自己
// 写的 U+2060 原样保留。
const unmapFamilies = (val) => {
  if (typeof val !== 'string' || !hasWj(val)) return val;
  const pad = splitPad(val);
  let changed = false;
  const out = splitTop(pad[1], ',').map((raw) => {
    const t = trim(raw);
    if (!t) return raw;
    let lead = '', body = t, tail = '';
    const m = /^(["'])([\s\S]*)\1$/.exec(t);
    if (m) { lead = m[1]; body = m[2]; tail = m[1]; }
    else {
      const e = /^(&quot;|&#0*34;|&#x0*22;)([\s\S]*)(&quot;|&#0*34;|&#x0*22;)$/i.exec(t);
      if (e) { lead = e[1]; body = e[2]; tail = e[3]; }
    }
    if (body.charAt(body.length - 1) !== WJ) return raw;
    const base = trim(body.slice(0, -1)).toLowerCase();
    if (!blockMap[base]) return raw;
    changed = true;
    return lead + body.slice(0, -1) + tail;
  }).join(',');
  return changed ? pad[0] + out + pad[2] : val;
};

// `font` 简写的字号（可带 /行高）位置；族名在其后，前面原样保留
const LEN = '\\d*\\.?\\d+(?:px|pt|pc|em|rem|%|vh|vw|vmin|vmax|ex|ch|cm|mm|in|q)?';
const SIZE_TOKEN = new RegExp('^(?:' + LEN + '(?:\\/' + LEN + '|\\/)?' +
  '|\\/' + LEN + '|xx-small|x-small|small|medium|large|x-large|xx-large' +
  '|xxx-large|smaller|larger)$', 'i');
const famStart = (toks) => {
  let i = -1;
  for (let k = 0; k < toks.length; k++) if (SIZE_TOKEN.test(toks[k])) i = k;
  if (i < 0) return -1;
  const j = i + 1;
  return j < toks.length ? j : -1;
};
const mapShorthand = (val) => {
  if (typeof val !== 'string' || !val || hasWj(val)) return val;
  const toks = splitTop(val, ' ').filter((t) => t.length);
  const j = famStart(toks);
  if (j < 0) return val;
  const fam = toks.slice(j).join(' ');
  const mapped = mapFamilies(fam);
  return mapped === fam ? val : toks.slice(0, j).join(' ') + ' ' + mapped;
};
const unmapShorthand = (val) => {
  if (!hasWj(val)) return val;
  const toks = splitTop(val, ' ').filter((t) => t.length);
  const j = famStart(toks);
  if (j < 0) return val;
  const fam = toks.slice(j).join(' ');
  const fixed = unmapFamilies(fam);
  return fixed === fam ? val : toks.slice(0, j).join(' ') + ' ' + fixed;
};

const isFontShorthand = (n) => trim(n).toLowerCase() === 'font';
const isFamProp = (n) => {
  const k = trim(n).toLowerCase();
  return k === 'font' || /^(?:-[a-z]+-)?font-family$/.test(k);
};

// @font-face 的 local() 源：按设备声明表改写。真机上 local("Menlo") 能解析、
// local("Tahoma") 不能；宿主上两者都能。声明里没有的族**既不删也不换成占位
// 名**，而是在族名尾部插一个 U+2060——带 U+2060 的族名在任何引擎上都解析
// 不到（probe_saved：单独一条 → face error；跟在后面的源照常往后走，
// probe_src3），语义与真机「该字体不存在」逐项一致，而文本里仍是页面自己写
// 的族名（读出口摘掉 U+2060 后与原生逐字相同）。换成 __fp_absent__ 占位名会
// 让 textContent / CSSOM 读出页面从没写过的字符串，本身就是一处判据。
// 页面自带的 url() 源原样保留——那是页面自己的字体，不是宿主泄漏。
const famOfLocal = (part) => {
  const m = /^\s*local\s*\(\s*(?:"([^"]*)"|'([^']*)'|([^)]*?))\s*\)\s*$/i.exec(part);
  if (!m) return null;
  return trim(m[1] !== undefined ? m[1] : (m[2] !== undefined ? m[2] : m[3]));
};
// 在 local() 的族名尾部插 U+2060；三种引号写法统一成带引号（CSSOM 读回
// 本来就一律带引号）。
const wjLocal = (part, fam) => {
  const m = /^(\s*local\s*\(\s*)(?:"([^"]*)"|'([^']*)'|([^)]*?))(\s*\)\s*)$/i.exec(part);
  if (!m) return part;
  const q = m[3] !== undefined ? "'" : '"';
  return m[1] + q + fam + WJ + q + m[5];
};
const fixSrc = (src) => {
  if (typeof src !== 'string' || src.indexOf('local(') < 0) return src;
  let changed = false;
  const out = splitTop(src, ',').map((part) => {
    const fam = famOfLocal(part);
    if (fam === null || !fam) return part;
    // 已带 U+2060 的（上一轮改写过的）原样保留，重复扫描不会叠加
    if (fam.charAt(fam.length - 1) === WJ) return part;
    if (allowMap[fam.toLowerCase()]) return part;
    changed = true;
    return wjLocal(part, fam);
  }).join(',');
  return changed ? out : src;
};
// fixSrc 的逆：只摘「不是设备声明的族名」尾部那一个 U+2060
const unmapSrc = (src) => {
  if (typeof src !== 'string' || src.indexOf(WJ) < 0) return src;
  let changed = false;
  const out = splitTop(src, ',').map((part) => {
    const fam = famOfLocal(part);
    if (!fam || fam.charAt(fam.length - 1) !== WJ) return part;
    if (allowMap[trim(fam.slice(0, -1)).toLowerCase()]) return part;
    changed = true;
    const i = part.lastIndexOf(WJ);
    return part.slice(0, i) + part.slice(i + 1);
  }).join(',');
  return changed ? out : src;
};

// 声明块（style 属性的值、cssText、addRule 的 body）
const mapDecls = (s) => {
  if (typeof s !== 'string' || !s || hasWj(s)) return s;
  if (s.indexOf('font') < 0 && s.indexOf('src') < 0) return s;
  let changed = false;
  const out = splitTop(s, ';').map((decl) => {
    const c = decl.indexOf(':');
    if (c < 0) return decl;
    const p = trim(decl.slice(0, c)).toLowerCase();
    const val = decl.slice(c + 1);
    const fixed = isFontShorthand(p) ? mapShorthand(val)
      : (isFamProp(p) ? mapFamilies(val) : (p === 'src' ? fixSrc(val) : val));
    if (fixed === val) return decl;
    changed = true;
    return decl.slice(0, c + 1) + fixed;
  }).join(';');
  return changed ? out : s;
};
const unmapDecls = (s) => {
  if (!hasWj(s)) return s;
  return splitTop(s, ';').map((decl) => {
    const c = decl.indexOf(':');
    if (c < 0) return decl;
    const p = trim(decl.slice(0, c)).toLowerCase();
    const val = decl.slice(c + 1);
    const fixed = isFontShorthand(p) ? unmapShorthand(val)
      : (isFamProp(p) ? unmapFamilies(val) : (p === 'src' ? unmapSrc(val) : val));
    return fixed === val ? decl : decl.slice(0, c + 1) + fixed;
  }).join(';');
};

// <style> 的样式表正文：只改 font-family / font / src 三条的值。
// font-family 先改，再把 `font:` 简写里剩下的命中族名补上（mapShorthand
// 对已带 WJ 的值直接返回，不会重复插入）。
const CSS_DECL_RE = /([a-zA-Z-]+\s*:\s*)([^;}]*)/g;
const mapCssText = (css) => {
  if (typeof css !== 'string' || !css || hasWj(css)) return css;
  return css
    .replace(/(font-family\s*:\s*)([^;}]*)/gi, (m, pre, v) => pre + mapFamilies(v))
    .replace(/(\bfont\s*:\s*)([^;}]*)/gi, (m, pre, v) => pre + mapShorthand(v))
    .replace(/(\bsrc\s*:\s*)([^;}]*)/gi, (m, pre, v) => pre + fixSrc(v));
};
const unmapCssText = (css) => {
  if (!hasWj(css)) return css;
  return css
    .replace(/(font-family\s*:\s*)([^;}]*)/gi, (m, pre, v) => pre + unmapFamilies(v))
    .replace(/(\bfont\s*:\s*)([^;}]*)/gi, (m, pre, v) => pre + unmapShorthand(v))
    .replace(/(\bsrc\s*:\s*)([^;}]*)/gi, (m, pre, v) => pre + unmapSrc(v));
};

// HTML 字符串（innerHTML / outerHTML / document.write）里的 style 属性与
// <style> 正文。属性值里可能带 `>`（例如 content:'a>b'），所以按标签
// 位置扫，而不是用正则吞属性。
const rewriteHtml = (html, tagMap, attrFn, cssFn) => {
  if (typeof html !== 'string' || !html) return html;
  if (html.indexOf('font') < 0 && html.indexOf('src') < 0) return html;
  let out = '', i = 0, last = 0;
  const n = html.length;
  while (i < n) {
    const lt = html.indexOf('<', i);
    if (lt < 0) break;
    if (html.startsWith('<!--', lt)) {
      const e = html.indexOf('-->', lt + 4);
      i = e < 0 ? n : e + 3; continue;
    }
    if (!/[a-zA-Z]/.test(html.charAt(lt + 1))) { i = lt + 1; continue; }
    let j = lt + 1;
    let q = null, gt = -1;
    for (; j < n; j++) {
      const ch = html.charAt(j);
      if (q) { if (ch === q) q = null; continue; }
      if (ch === '"' || ch === "'") { q = ch; continue; }
      if (ch === '>') { gt = j; break; }
    }
    if (gt < 0) break;
    const tag = html.slice(lt, gt + 1);
    const nm = /^<([a-zA-Z][^\s\/>]*)/.exec(tag);
    const name = nm ? nm[1].toLowerCase() : '';
    let rep = tagMap ? tagMap(name, tag) : tag;
    if (rep === tag && attrFn) rep = attrFn(tag);
    if (rep !== tag) { out += html.slice(last, lt) + rep; last = gt + 1; }
    if (name === 'style' && cssFn) {
      const close = html.toLowerCase().indexOf('</style', gt + 1);
      if (close >= 0) {
        const body = html.slice(gt + 1, close);
        const fixed = cssFn(body);
        if (fixed !== body) { out += html.slice(last, gt + 1) + fixed; last = close; }
        i = close;
        continue;
      }
    }
    i = gt + 1;
  }
  if (last === 0) return html;
  return out + html.slice(last);
};
const STYLE_ATTR_RE = /(\sstyle\s*=\s*)(?:"([^"]*)"|'([^']*)'|([^\s>]+))/gi;
const mapHtml = (html) => rewriteHtml(html, null, (tag) =>
  tag.replace(STYLE_ATTR_RE, (m, pre, dq, sq, bare) => {
    const val = dq !== undefined ? dq : (sq !== undefined ? sq : bare);
    const fixed = mapDecls(val);
    if (fixed === val) return m;
    if (dq !== undefined) return pre + '"' + fixed + '"';
    if (sq !== undefined) return pre + "'" + fixed + "'";
    return pre + '"' + fixed + '"';
  }), mapCssText);
const unmapHtml = (html) => {
  if (!hasWj(html)) return html;
  return rewriteHtml(html, null, (tag) =>
    tag.replace(STYLE_ATTR_RE, (m, pre, dq, sq, bare) => {
      const val = dq !== undefined ? dq : (sq !== undefined ? sq : bare);
      const fixed = unmapDecls(val);
      if (fixed === val) return m;
      if (dq !== undefined) return pre + '"' + fixed + '"';
      if (sq !== undefined) return pre + "'" + fixed + "'";
      return pre + '"' + fixed + '"';
    }), unmapCssText);
};
"""


_HOST_PATCH_BODY = (_FONT_CORE_JS + r"""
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
  } catch (e) {}
  // legacy window.orientation：真机竖持 0。**这个名字桌面 WebKit 没有**
  // （`'orientation' in window` 为 false，g56 实测），要补；而
  // `onorientationchange` 恰恰相反——**原生就有**，是 window 自有访问器、
  // 可枚举（g56/g57 实测；IDL 里它走非标准的 WindowEventHandler 面，
  // 不在 `GlobalEventHandlers.idl` 的可枚举声明里）。所以这里只补读数，
  // 处理器属性交给原生，不要重复包装。
  try {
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

    // 事件处理属性 ondeviceorientation / ondevicemotion。
    //
    // 这两个名字在 WebKit 的 IDL 里带 `[Conditional=DEVICE_ORIENTATION]
    // [SecureContext]`，所以**安全上下文里是原生就有的**：http://127.0.0.1
    // （回环 = 安全上下文）上 `'ondeviceorientation' in window` 为 true、
    // 描述子是原生访问器（g39/g41 实测）。about:blank 与 data: 不是安全
    // 上下文，那里才不存在——早先 s42 在 about:blank 上测出「桌面 WebKit
    // 根本没有这两个名字」是**测错了页面**。
    //
    // 因此 __wkBindHandler 在安全页面上会因 `name in target` 短路，什么都不
    // 做（原生已经对了）；只有在非安全上下文才补。两条路径都要保持：非安全
    // 页面上确实要补，否则 `'ondeviceorientation' in window` 会比真机少。
    __wkBindHandler(self, 'ondeviceorientation', 'deviceorientation', true);
    __wkBindHandler(self, 'ondevicemotion', 'devicemotion', true);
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
  // 为 true），桌面 WebKit 构建没有。三个都带 `[NotEnumerable]`
  // （`DOMWindow.idl:113-115`），所以第四个参数传 false——写 true 会让
  // `Object.keys(window)` 比真机多三项（F-244）。
  try {
    __wkBindHandler(self, 'ongesturestart', 'gesturestart', false);
    __wkBindHandler(self, 'ongesturechange', 'gesturechange', false);
    __wkBindHandler(self, 'ongestureend', 'gestureend', false);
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

const define = (proto, name, desc) => {
  try { Object.defineProperty(proto, name, desc); } catch (e) {}
};
const replaceMethod = (proto, name, fn) => {
  define(proto, name, { value: __nativeSrc(fn, name), configurable: true, writable: true });
};

// ---- 写入口：内联样式的所有入口 ----
try {
  const SP = (typeof CSSStyleProperties !== 'undefined') ? CSSStyleProperties.prototype : null;
  const SD = CSSStyleDeclaration.prototype;
  if (SP) {
    ['fontFamily', 'font'].forEach(function (prop) {
      const d = Object.getOwnPropertyDescriptor(SP, prop);
      if (!d || !d.get || !d.set) return;
      const og = d.get, os = d.set;
      define(SP, prop, {
        get: __nativeSrc(function () {
          const v = og.call(this);
          return prop === 'font' ? unmapShorthand(v) : unmapFamilies(v);
        }, 'get ' + prop),
        set: __nativeSrc(function (v) {
          os.call(this, prop === 'font' ? mapShorthand(String(v)) : mapFamilies(String(v)));
        }, 'set ' + prop),
        configurable: true, enumerable: d.enumerable,
      });
    });
  }
  const origGPV = SD.getPropertyValue;
  const origSP = SD.setProperty;
  rawDeclValue = origGPV;
  const cssDesc = Object.getOwnPropertyDescriptor(SD, 'cssText');
  replaceMethod(SD, 'getPropertyValue', function getPropertyValue(n) {
    const v = origGPV.apply(this, arguments);
    return isFontShorthand(n) ? unmapShorthand(v)
      : (isFamProp(n) ? unmapFamilies(v)
        : (trim(n).toLowerCase() === 'src' ? unmapSrc(v) : v));
  });
  // CSSFontFaceDescriptors 是 CSSStyleDeclaration 的子类（原型链
  // CSSFontFaceDescriptors → CSSStyleDeclaration → Object），`rule.style` 与
  // `@font-face` 的规则对象拿到的都是它的实例。`style.src` 这个自有访问器
  // 不吃 getPropertyValue 的包装，直接吐带 U+2060 的源串（probe_ffread2：
  // src 是 accessor），要单独包一层读。
  if (typeof CSSFontFaceDescriptors !== 'undefined') {
    const FDP = CSSFontFaceDescriptors.prototype;
    const fd = Object.getOwnPropertyDescriptor(FDP, 'src');
    if (fd && fd.get && fd.set) {
      define(FDP, 'src', {
        get: __nativeSrc(function () { return unmapSrc(fd.get.call(this)); }, 'get src'),
        set: __nativeSrc(function (v) { fd.set.call(this, fixSrc(String(v))); }, 'set src'),
        configurable: true, enumerable: fd.enumerable,
      });
    }
  }
  replaceMethod(SD, 'setProperty', function setProperty(n, v) {
    if (isFamProp(n)) {
      v = isFontShorthand(n) ? mapShorthand(String(v)) : mapFamilies(String(v));
    } else if (trim(n).toLowerCase() === 'src') {
      v = fixSrc(String(v));
    }
    return origSP.apply(this, [n, v].concat(Array.prototype.slice.call(arguments, 2)));
  });
  if (cssDesc && cssDesc.get && cssDesc.set) {
    define(SD, 'cssText', {
      get: __nativeSrc(function () { return unmapDecls(cssDesc.get.call(this)); }, 'get cssText'),
      set: __nativeSrc(function (v) { cssDesc.set.call(this, mapDecls(String(v))); }, 'set cssText'),
      configurable: true, enumerable: cssDesc.enumerable,
    });
  }
  const ea = Element.prototype.setAttribute;
  replaceMethod(Element.prototype, 'setAttribute', function setAttribute(n, v) {
    if (trim(n).toLowerCase() === 'style') v = mapDecls(v);
    return ea.apply(this, [n, v].concat(Array.prototype.slice.call(arguments, 2)));
  });
  const eans = Element.prototype.setAttributeNS;
  replaceMethod(Element.prototype, 'setAttributeNS', function setAttributeNS(ns, n, v) {
    if (trim(n).toLowerCase() === 'style') v = mapDecls(v);
    return eans.apply(this, [ns, n, v].concat(Array.prototype.slice.call(arguments, 3)));
  });
} catch (e) {}

// ---- 读出口：属性与 HTML 序列化里不能带 U+2060，也不能多出引号 ----
const nativeGetAttribute = Element.prototype.getAttribute;
try {
  const ega = nativeGetAttribute;
  replaceMethod(Element.prototype, 'getAttribute', function getAttribute(n) {
    const v = ega.apply(this, arguments);
    return trim(n).toLowerCase() === 'style' ? unmapDecls(v) : v;
  });
  const egans = Element.prototype.getAttributeNS;
  replaceMethod(Element.prototype, 'getAttributeNS', function getAttributeNS(ns, n) {
    const v = egans.apply(this, arguments);
    return trim(n).toLowerCase() === 'style' ? unmapDecls(v) : v;
  });
  const stripHtml = (proto, prop, fn) => {
    const d = Object.getOwnPropertyDescriptor(proto, prop);
    if (!d || !d.get) return;
    const og = d.get;
    define(proto, prop, {
      get: __nativeSrc(function () { return fn(this, og.call(this)); }, 'get ' + prop),
      set: d.set, configurable: true, enumerable: d.enumerable,
    });
  };
  // <style> 正文的读出口。<style> 的文本节点里是映射后的族名（带 U+2060）
  // 和 local() 里插进去的 U+2060，凡吐出这串文本的读法都要摘回原生写法，
  // 否则同一个元素两种读法对不上：
  //   - innerHTML / outerHTML 走 unmapHtml（整段 HTML 重写）；
  //   - textContent / nodeValue / data / wholeText / Range#toString 走
  //     unmapCssRead（只摘样式表正文里的）。
  // 判据按「这段文本是不是样式表正文」来：<style> 自身、它的子文本节点，以及
  // 包含 <style> 的元素（`documentElement.textContent` 这类整体读法）。
  const inStyleEl = (n) => {
    try {
      if (!n) return false;
      if (n.nodeType === 1) return String(n.nodeName).toUpperCase() === 'STYLE';
      if (n.nodeType === 3 || n.nodeType === 4) {
        const p = n.parentNode;
        return !!(p && String(p.nodeName).toUpperCase() === 'STYLE');
      }
      return false;
    } catch (e) { return false; }
  };
  const unmapCssRead = (n, v) => {
    if (!hasWj(v)) return v;
    if (inStyleEl(n)) return unmapCssText(v);
    // 容器整体读法：Element / Document / DocumentFragment（影子根在这里，
    // 它的 nodeType 是 11，实测 sr.textContent 会带 U+2060）都实现了
    // querySelector，按「子树里有 <style>」判即可。
    try {
      if (n && n.querySelector && n.querySelector('style')) return unmapCssText(v);
    } catch (e) {}
    return v;
  };
  // <style> 自身的 innerHTML 里是**CSS 正文**而不是 HTML：unmapHtml 按标签
  // 扫，整段找不到 `<` 会原样返回（实测 st.innerHTML 仍带 U+2060），要改走
  // unmapCssText。其余元素照旧按 HTML 重写。
  const unmapHtmlEl = (el, v) => inStyleEl(el) ? unmapCssText(v) : unmapHtml(v);
  stripHtml(Element.prototype, 'innerHTML', unmapHtmlEl);
  stripHtml(Element.prototype, 'outerHTML', (el, v) => unmapHtml(v));
  if (typeof ShadowRoot !== 'undefined') stripHtml(ShadowRoot.prototype, 'innerHTML', (el, v) => unmapHtml(v));
  // Attr 节点是另一条读出口：`el.attributes[0].value / .nodeValue /
  // .textContent` 直接吐出引擎里真实的属性值（带 U+2060）。Element 上的
  // 包装一点也拦不到它，而 `[...el.attributes]` 是检测站查 style 属性的
  // 常见写法。访问器分属两个原型：value 在 Attr，nodeValue / textContent
  // 在 Node（实测，probe98）。
  const isStyleAttr = (node) =>
    node && node.nodeType === 2 && trim(node.name).toLowerCase() === 'style';
  const stripAttr = (proto, prop) => {
    const d = Object.getOwnPropertyDescriptor(proto, prop);
    if (!d || !d.get) return;
    // 写方向同样要包：`attr.value = 'font-family:Tahoma'` 与
    // `el.getAttributeNode('style').value += …` 都绕开 setAttribute，
    // 把宿主族名直接写进树（实测 902.5）。
    const os = d.set;
    define(proto, prop, {
      get: __nativeSrc(function () {
        const v = d.get.call(this);
        return isStyleAttr(this) ? unmapDecls(v) : unmapCssRead(this, v);
      }, 'get ' + prop),
      set: os ? __nativeSrc(function (v) {
        os.call(this, isStyleAttr(this) ? mapDecls(String(v)) : v);
      }, 'set ' + prop) : os,
      configurable: true, enumerable: d.enumerable,
    });
  };
  if (typeof Attr !== 'undefined') {
    stripAttr(Attr.prototype, 'value');
    stripAttr(Node.prototype, 'nodeValue');
    stripAttr(Node.prototype, 'textContent');
  }
  // CharacterData#data / Text#wholeText 是文本节点的两个专用读出口
  // （wholeText 的访问器在 Text 上，不在 CharacterData 上，实测
  // probe_whole），Range#toString 又把整段文本拼出来，三处都要摘。data 的
  // 写方向不映射（<style> 正文走同步规则扫描，见下方写入口的注释），只包读。
  const stripRead = (proto, prop) => {
    const d = Object.getOwnPropertyDescriptor(proto, prop);
    if (!d || !d.get) return;
    const og = d.get;
    define(proto, prop, {
      get: __nativeSrc(function () { return unmapCssRead(this, og.call(this)); },
                       'get ' + prop),
      set: d.set, configurable: true, enumerable: d.enumerable,
    });
  };
  if (typeof CharacterData !== 'undefined') stripRead(CharacterData.prototype, 'data');
  if (typeof Text !== 'undefined') stripRead(Text.prototype, 'wholeText');
  if (typeof Range !== 'undefined') {
    const rt = Range.prototype.toString;
    if (typeof rt === 'function') {
      replaceMethod(Range.prototype, 'toString', function toString() {
        const s = rt.apply(this, arguments);
        if (!hasWj(s)) return s;
        let node = null;
        try {
          node = this.commonAncestorContainer ||
            (this.startContainer ? this.startContainer.parentNode : null);
        } catch (e) {}
        return unmapCssRead(node, s);
      });
    }
  }
  // 每个子树里各 node 的读法合在一起：祖先 textContent 命中带 <style> 的
  // 元素就够了；单独一段文本按字面摘 U+2060 会把页面自己写的 U+2060 也摘掉，
  // 所以文本节点一定要按 inStyleEl 判。
} catch (e) {}

// ---- 写入口：innerHTML / outerHTML / document.write 的解析在同一任务内完成，
// MutationObserver 赶不上，必须在这里同步改写 ----
// 改完 <style> 的内容后要同步补扫规则，扫描器定义在后面（依赖 fixAll），
// 先占位，避免这里引用未定义。
let afterSheetWrite = null;
try {
  const setHtml = (proto, prop, fn) => {
    const d = Object.getOwnPropertyDescriptor(proto, prop);
    if (!d || !d.set) return;
    const os = d.set;
    define(proto, prop, {
      get: d.get,
      set: __nativeSrc(function (v) {
        const s = String(v);
        // `<style>.innerHTML = 'p{font-family:Tahoma}'` 的入参是 **CSS 正文**
        // 而不是 HTML：按标签扫的 mapHtml 整段找不到 `<`，原样落进样式表
        // （实测裸值 902.5）。样式表正文交给后面的同步规则扫描改写——不走
        // 文本映射，是为了让 site 读回 textContent/innerHTML 时拿到原生写法。
        const styleBody = prop === 'innerHTML' && this &&
          String(this.nodeName).toUpperCase() === 'STYLE';
        os.call(this, styleBody ? s : fn(s));
        if (styleBody && afterSheetWrite) afterSheetWrite();
      }, 'set ' + prop),
      configurable: true, enumerable: d.enumerable,
    });
  };
  setHtml(Element.prototype, 'innerHTML', mapHtml);
  setHtml(Element.prototype, 'outerHTML', mapHtml);
  if (typeof ShadowRoot !== 'undefined') setHtml(ShadowRoot.prototype, 'innerHTML', mapHtml);
  if (typeof Document !== 'undefined') {
    const dw = Document.prototype.write;
    replaceMethod(Document.prototype, 'write', function write() {
      const args = Array.prototype.slice.call(arguments);
      for (let i = 0; i < args.length; i++) args[i] = mapHtml(String(args[i]));
      return dw.apply(this, args);
    });
    const dwl = Document.prototype.writeln;
    replaceMethod(Document.prototype, 'writeln', function writeln() {
      const args = Array.prototype.slice.call(arguments);
      for (let i = 0; i < args.length; i++) args[i] = mapHtml(String(args[i]));
      return dwl.apply(this, args);
    });
  }
  // 另外三条 HTML 字符串入口，同样是「解析 + 同一任务内可测」，不包就会
  // 留下同步窗口（实测裸值 902.5 vs 基线 777.7）：
  //   insertAdjacentHTML（Element）
  //   Range#createContextualFragment（解析出游离片段，随后 appendChild）
  //   DOMParser#parseFromString（惰性文档，随后 adopt 进本页）
  const origInsertAdjacent = Element.prototype.insertAdjacentHTML;
  replaceMethod(Element.prototype, 'insertAdjacentHTML',
                function insertAdjacentHTML(pos, text) {
                  const args = Array.prototype.slice.call(arguments);
                  if (args.length > 1) args[1] = mapHtml(String(text));
                  return origInsertAdjacent.apply(this, args);
                });
  if (typeof Range !== 'undefined' && Range.prototype.createContextualFragment) {
    const origCtx = Range.prototype.createContextualFragment;
    replaceMethod(Range.prototype, 'createContextualFragment',
                  function createContextualFragment(html) {
                    return origCtx.call(this, mapHtml(String(html)));
                  });
  }
  // DOMParser#parseFromString（惰性文档，随后 adopt 进本页）——上面注释
  // 承诺的第三条入口，之前漏了实际代码。
  if (typeof DOMParser !== 'undefined') {
    const origParse = DOMParser.prototype.parseFromString;
    replaceMethod(DOMParser.prototype, 'parseFromString',
                  function parseFromString(str, type) {
                    const t = String(type);
                    return origParse.call(this,                      (t === 'text/html' || t === 'application/xhtml+xml')
                        ? mapHtml(String(str)) : str, type);
                  });
  }
  // setHTMLUnsafe / Document.parseHTMLUnsafe（Element 与 ShadowRoot 各一份）
  // 是第五条 HTML 字符串入口，且**不经过**任何被包的 setter（实测包了
  // innerHTML / setAttribute / document.write / Range / DOMParser 之后
  // 一条都不命中，probe_unsafe3/4）。它的第二个参数是声明式 shadow root
  // 的选项，原样透传。
  const mapUnsafeArgs = (args) => {
    const a = Array.prototype.slice.call(args);
    if (a.length > 0) a[0] = mapHtml(String(a[0]));
    return a;
  };
  const HTMLUnsafeOwners = [Element.prototype];
  if (typeof ShadowRoot !== 'undefined') HTMLUnsafeOwners.push(ShadowRoot.prototype);
  for (const proto of HTMLUnsafeOwners) {
    const orig = proto.setHTMLUnsafe;
    if (typeof orig !== 'function') continue;
    replaceMethod(proto, 'setHTMLUnsafe', function setHTMLUnsafe() {
      const r = orig.apply(this, mapUnsafeArgs(arguments));
      // 灌进来的 <style> 已在树里，同一任务内就会参与布局；声明式 shadow
      // root 也在这一步建出来，所以要等写入之后再扫一次。
      if (afterSheetWrite) afterSheetWrite();
      return r;
    });
  }
  if (typeof Document !== 'undefined' && typeof Document.parseHTMLUnsafe === 'function') {
    const origDocUnsafe = Document.parseHTMLUnsafe;
    replaceMethod(Document, 'parseHTMLUnsafe', function parseHTMLUnsafe() {
      return origDocUnsafe.apply(this, mapUnsafeArgs(arguments));
    });
  }
  // <style> / <link> 的规则变更在同一任务内就会被布局用到，MO（微任务）赶
  // 不上。下面这些写入口（含直接改文本节点的 data）走完都同步补一次扫描。
  // 同一条任务里连续改 N 次也只扫一次：脏标记 + 微任务收口（probe100 实测
  // 打补丁与裸引擎同为 406ms / 157ms，主线程无可见开销）。
  let sheetDirty = false;
  let sheetFlushQueued = false;
  const flushSheets = () => {
    sheetFlushQueued = false;
    if (!sheetDirty) return;
    sheetDirty = false;
    try { fixAll(); } catch (e) {}
  };
  // 必须**同步**扫描：页面在同一个任务里改完样式立刻布局，微任务级收口
  // 都太晚（实测 902.5）。scan() 会自己跳过已带 U+2060 的规则，重复调用
  // 只在首次真正改写。
  const doSheetWrite = () => {
    sheetDirty = true;
    flushSheets();
  };
  // 上面 innerHTML 包装里占位的钩子——那里扫描器还没定义。
  afterSheetWrite = doSheetWrite;
  const inStyle = (n) => {
    try {
      if (n && n.nodeName === 'STYLE') return true;
      const p = n && n.parentNode;
      return !!(p && p.nodeName === 'STYLE');
    } catch (e) { return false; }
  };
  const sheetTouched = (n) => {
    try {
      if (!n) return false;
      if (n.nodeName === 'STYLE' || n.nodeName === 'LINK') return true;
      return !!(n.querySelector && n.querySelector('style,link'));
    } catch (e) { return false; }
  };
  const origAppend = Node.prototype.appendChild;
  const origInsertBefore = Node.prototype.insertBefore;
  replaceMethod(Node.prototype, 'appendChild', function appendChild(n) {
    const r = origAppend.call(this, n);
    if (sheetTouched(n) || inStyle(n)) doSheetWrite();
    return r;
  });
  replaceMethod(Node.prototype, 'insertBefore', function insertBefore(n, ref) {
    const r = origInsertBefore.call(this, n, ref);
    if (sheetTouched(n) || inStyle(n)) doSheetWrite();
    return r;
  });
  // append / prepend / replaceChildren 不在 Node.prototype 上（实测那里是
  // undefined，调用却能跑），父方法分别挂在 Element / Document /
  // DocumentFragment 各自的原型上，三处都要包。
  const parentProtos = [Element];
  if (typeof Document !== 'undefined') parentProtos.push(Document);
  if (typeof DocumentFragment !== 'undefined') parentProtos.push(DocumentFragment);
  for (const C of parentProtos) {
    for (const m of ['append', 'prepend', 'replaceChildren']) {
      const orig = C.prototype[m];
      if (typeof orig !== 'function') continue;
      replaceMethod(C.prototype, m, function () {
        const args = Array.prototype.slice.call(arguments);
        const r = orig.apply(this, args);
        const self = this;
        if (String(self && self.nodeName).toUpperCase() === 'STYLE' ||
            args.some(sheetTouched)) doSheetWrite();
        return r;
      });
    }
  }
  // 文本节点的 data / nodeValue 直写（`style.firstChild.data = '…'`）。
  const cd = Object.getOwnPropertyDescriptor(CharacterData.prototype, 'data');
  if (cd && cd.set) {
    define(CharacterData.prototype, 'data', {
      get: cd.get, configurable: true, enumerable: cd.enumerable,
      set: __nativeSrc(function (v) {
        cd.set.call(this, v);
        if (inStyle(this)) doSheetWrite();
      }, 'set data'),
    });
  }
  for (const prop of ['textContent', 'nodeValue']) {
    const d = Object.getOwnPropertyDescriptor(Node.prototype, prop);
    if (!d || !d.set) continue;
    define(Node.prototype, prop, {
      get: d.get, configurable: true, enumerable: d.enumerable,
      set: __nativeSrc(function (v) {
        d.set.call(this, v);
        if (inStyle(this)) doSheetWrite();
      }, 'set ' + prop),
    });
  }
} catch (e) {}



// ---- canvas：ctx.font 是解析后的 CSS font 简写 ----
try {
  const cvProto = CanvasRenderingContext2D.prototype;
  const d = Object.getOwnPropertyDescriptor(cvProto, 'font');
  if (d && d.get && d.set) {
    const og = d.get, os = d.set;
    define(cvProto, 'font', {
      get: __nativeSrc(function () { return unmapShorthand(og.call(this)); }, 'get font'),
      set: __nativeSrc(function (v) { os.call(this, mapShorthand(String(v))); }, 'set font'),
      configurable: true, enumerable: d.enumerable,
    });
  }
} catch (e) {}

// ---- FontFace：页面自己写的 local() 源会解析到宿主字体 ----
try {
  const RealFF = window.FontFace;
  if (typeof RealFF === 'function') {
    const W = function FontFace(family, source, descriptors) {
      const nt = new.target;
      if (nt === undefined) return RealFF.apply(this, arguments);
      if (arguments.length < 2) {
        return Reflect.construct(RealFF, arguments.length === 1 ? [family] : [], nt);
      }
      const fixed = fixSrc(String(source));
      return Reflect.construct(RealFF,
        arguments.length < 3 ? [family, fixed] : [family, fixed, descriptors], nt);
    };
    try {
      Object.defineProperty(W, 'prototype', {
        value: RealFF.prototype, writable: false, enumerable: false, configurable: false,
      });
    } catch (e) {}
    try {
      Object.defineProperty(W, 'length', {
        value: 2, writable: false, enumerable: false, configurable: true,
      });
    } catch (e) {}
    try {
      Object.defineProperty(RealFF.prototype, 'constructor', {
        value: W, writable: true, enumerable: false, configurable: true,
      });
    } catch (e) {}
    window.FontFace = __nativeSrc(W, 'FontFace', { asCtor: true, length: 2 });
  }
} catch (e) {}

// ---- 样式表：@font-face 的 src 与规则里的 font-family ----
const fixRule = (r) => {
  let n = 0;
  try {
    const st = r.style;
    if (!st) return n;
    // 判定「改过没有」必须看**原生**值：上面 getPropertyValue 的读出口已经
    // 会把 U+2060 摘掉，拿映射后的值再跑一遍 fixSrc 会永远判「没改」，每次
    // 扫描都白写一次。
    const raw = (p) => (rawDeclValue ? rawDeclValue.call(st, p) : st.getPropertyValue(p));
    if (r.type === 5) {
      const src = raw('src');
      const fixed = fixSrc(src);
      if (fixed !== src) { st.setProperty('src', fixed); n++; }
    }
    const fam = raw('font-family');
    if (fam) {
      const fixed = mapFamilies(fam);
      if (fixed !== fam) { st.setProperty('font-family', fixed); n++; }
    }
  } catch (e) {}
  return n;
};
const walkRules = (rules, depth) => {
  let n = 0;
  if (!rules || depth > 8) return n;
  for (let i = 0; i < rules.length; i++) {
    const r = rules[i];
    n += fixRule(r);
    try { if (r.cssRules) n += walkRules(r.cssRules, depth + 1); } catch (e) {}
    // @import 的样式表是另一张表，没有 cssRules，只有 styleSheet。里面的
    // 规则是异步到达的（第二层比第一层晚），到达时 <style> 会派发一次 load
    // （probe_nested_events：L1 4ms / load 5ms / L2 6ms）。只递归 cssRules
    // 会把整条 @import 链漏掉——实测第一层 902.5、第二层深层族 1055.984
    // 原样命中宿主字体（probe_shadow）。
    try { if (r.styleSheet) n += fixSheet(r.styleSheet); } catch (e) {}
  }
  return n;
};
const fixSheet = (sh) => { try { return walkRules(sh.cssRules, 0); } catch (e) { return 0; } };
// 样式表查找的四条通道：文档样式表、文档构造式样式表、文档里每个 shadow
// root（原生声明式 / setHTMLUnsafe 建出来的也在内）以及它们各自构造式的表。
// 只扫 document.styleSheets + document.adoptedStyleSheets 会漏掉影子树：
// 声明式 shadow root 里的 <style> 实测裸值 902.5 原样落地（probe_decl2）。
// shadow root 里还能再嵌 shadow root（嵌套组件），往下走一层。
const fixShadowRoots = (n) => {
  try {
    const els = document.querySelectorAll('*');
    for (let i = 0; i < els.length; i++) {
      const sr = els[i].shadowRoot;
      if (!sr) continue;
      let roots = [sr];
      for (let k = 0; k < roots.length && k < 8; k++) {
        const r = roots[k];
        try {
          const sheets = r.styleSheets;
          for (let j = 0; j < sheets.length; j++) n += fixSheet(sheets[j]);
        } catch (e) {}
        try {
          const ad = r.adoptedStyleSheets || [];
          for (let j = 0; j < ad.length; j++) n += fixSheet(ad[j]);
        } catch (e) {}
        try {
          const inner = r.querySelectorAll('*');
          for (let j = 0; j < inner.length; j++) {
            if (inner[j].shadowRoot) roots.push(inner[j].shadowRoot);
          }
        } catch (e) {}
      }
    }
  } catch (e) {}
  return n;
};
const fixAll = () => {
  let n = 0;
  try {
    const sheets = document.styleSheets;
    for (let i = 0; i < sheets.length; i++) n += fixSheet(sheets[i]);
  } catch (e) {}
  try {
    const ad = document.adoptedStyleSheets || [];
    for (let i = 0; i < ad.length; i++) n += fixSheet(ad[i]);
  } catch (e) {}
  n += fixShadowRoots(0);
  return n;
};
try {
  const SS = CSSStyleSheet.prototype;
  const origInsert = SS.insertRule;
  replaceMethod(SS, 'insertRule', function insertRule(text, index) {
    const i = origInsert.apply(this, arguments);
    try { if (this.cssRules && this.cssRules[i]) walkRules([this.cssRules[i]], 0); } catch (e) {}
    return i;
  });
  const origReplace = SS.replaceSync;
  if (origReplace) {
    replaceMethod(SS, 'replaceSync', function replaceSync() {
      const r = origReplace.apply(this, arguments);
      fixSheet(this);
      return r;
    });
  }
  if (SS.addRule) {
    const origAdd = SS.addRule;
    replaceMethod(SS, 'addRule', function addRule(sel, body, index) {
      const args = Array.prototype.slice.call(arguments);
      if (args.length > 1) args[1] = mapDecls(String(body));
      const r = origAdd.apply(this, args);
      try { fixSheet(this); } catch (e) {}
      return r;
    });
  }
} catch (e) {}

// ---- 读出口：getComputedStyle 与规则序列化 ----
try {
  const prevGCS = window.getComputedStyle;
  const gcs = function getComputedStyle(el, pseudo) {
    const cs = prevGCS.call(this, el, pseudo);
    if (!cs) return cs;
    const gpv = __nativeSrc(function getPropertyValue(n) {
      const v = cs.getPropertyValue(n);
      return isFontShorthand(n) ? unmapShorthand(v)
        : (isFamProp(n) ? unmapFamilies(v)
          : (trim(n).toLowerCase() === 'src' ? unmapSrc(v) : v));
    }, 'getPropertyValue', { length: 1 });
    return new Proxy(cs, {
      get(t, k) {
        if (k === 'getPropertyValue') return gpv;
        const v = t[k];
        if (typeof v === 'string') {
          return /(?:^|-)font(?:-family)?$/i.test(k) ? unmapFamilies(v) : v;
        }
        return typeof v === 'function' ? v.bind(t) : v;
      },
    });
  };
  window.getComputedStyle = __nativeSrc(gcs, 'getComputedStyle', { length: 1 });
} catch (e) {}
try {
  const RD = (typeof CSSRule !== 'undefined') ? CSSRule.prototype : null;
  const d = RD && Object.getOwnPropertyDescriptor(RD, 'cssText');
  if (d && d.get) {
    define(RD, 'cssText', {
      get: __nativeSrc(function () { return unmapCssText(d.get.call(this)); }, 'get cssText'),
      set: d.set, configurable: true, enumerable: d.enumerable,
    });
  }
} catch (e) {}

// XMLSerializer 是第六条序列化出口：innerHTML / outerHTML / getAttribute /
// getHTML / cssText 都已摘掉 U+2060，它却直接按树序列化，吐出的 style 属性
// 带 WJ（实测 /tmp/wkimp/probe_ser.py）。只处理 HTML 命名空间的结果——
// 页面自己塞进 XML 文档的 U+2060 不归本补丁管。
try {
  const XS = (typeof XMLSerializer !== 'undefined') ? XMLSerializer.prototype : null;
  if (XS && XS.serializeToString) {
    const origSer = XS.serializeToString;
    const HTML_NS = 'http://www.w3.org/1999/xhtml';
    // Document / DocumentFragment 自身的 namespaceURI 是 null（实测），
    // 要看它们承载的节点。
    const htmlish = (n) => {
      try {
        if (!n) return false;
        if (n.namespaceURI === HTML_NS) return true;
        const root = n.nodeType === 9 ? n.documentElement
          : (n.nodeType === 11 ? n.firstElementChild : null);
        return !!(root && root.namespaceURI === HTML_NS);
      } catch (e) { return false; }
    };
    replaceMethod(XS, 'serializeToString', function serializeToString(node) {
      const s = origSer.apply(this, arguments);
      if (typeof s !== 'string' || !hasWj(s)) return s;
      return htmlish(node) ? unmapHtml(s) : s;
    });
  }
} catch (e) {}

// getHTML()（Element / ShadowRoot）是第七条序列化出口：它和 innerHTML
// 一样按树序列化，但走的是独立方法，innerHTML 的包装拦不到（实测 patched
// 下 Element#getHTML 与 ShadowRoot#getHTML 都吐带 WJ 的 style 属性）。
try {
  const getHtmlOwners = [Element.prototype];
  if (typeof ShadowRoot !== 'undefined') getHtmlOwners.push(ShadowRoot.prototype);
  for (const proto of getHtmlOwners) {
    const origGet = proto.getHTML;
    if (typeof origGet !== 'function') continue;
    replaceMethod(proto, 'getHTML', function getHTML() {
      return unmapHtml(origGet.apply(this, arguments));
    });
  }
} catch (e) {}

// 排版 API（Typed OM）是另外两条出口，getComputedStyle / cssText 的包装都
// 拦不到（实测 /tmp/wkimp/probe_csm.py、probe_asm.py）：
//   读：computedStyleMap()/attributeStyleMap 取回的 CSSStyleValue 自带
//       toString，直接吐带 U+2060 的族名；descriptor 上的 `font` 属性与
//       getPropertyValue 是另一套序列化，本来就是干净的。
//       toString 只在 CSSStyleValue 基类上定义一次（子类都没有），包一层
//       就盖住全部实例。
//   写：StylePropertyMap#set/append 收字符串或 CSSStyleValue，完全不经过
//       CSSStyleDeclaration，宿主族名原样进 style 属性（实测 902.5）；
//       CSSStyleValue.parse/parseAll 造出来的值再喂给 set 也是同理。
try {
  const CV = (typeof CSSStyleValue !== 'undefined') ? CSSStyleValue : null;
  const mapArg = (n, v) => {
    const s = String(v);
    return isFontShorthand(n) ? mapShorthand(s) : mapFamilies(s);
  };
  if (CV) {
    const d = Object.getOwnPropertyDescriptor(CV.prototype, 'toString');
    if (d && d.value) {
      const orig = d.value;
      define(CV.prototype, 'toString', {
        value: __nativeSrc(function toString() {
          const s = orig.call(this);
          return hasWj(s) ? unmapFamilies(unmapShorthand(s)) : s;
        }, 'toString'),
        configurable: true, writable: true, enumerable: d.enumerable,
      });
    }
    ['parse', 'parseAll'].forEach(function (m) {
      const orig = CV[m];
      if (typeof orig !== 'function') return;
      replaceMethod(CV, m, function (prop, val) {
        return orig.call(this, prop, isFamProp(prop) ? mapArg(prop, val) : val);
      });
    });
  }
  const SM = (typeof StylePropertyMap !== 'undefined') ? StylePropertyMap.prototype : null;
  if (SM) {
    ['set', 'append'].forEach(function (m) {
      const orig = SM[m];
      if (typeof orig !== 'function') return;
      replaceMethod(SM, m, function (prop, val) {
        if (!isFamProp(prop)) return orig.apply(this, arguments);
        const args = Array.prototype.slice.call(arguments);
        // 列表形态（`set('font-family', ['Tahoma', 'serif'])`）逐个改
        args[1] = Array.isArray(val) ? val.map((x) => mapArg(prop, x))
          : (typeof val === 'string' ? mapArg(prop, val) : val);
        return orig.apply(this, args);
      });
    });
  }
} catch (e) {}

// ---- 解析期兜底：已经进树的样式表与 style 属性 ----
const scan = () => { try { fixAll(); } catch (e) {} };
const fixStyleAttr = (el) => {
  try {
    if (!el || el.nodeType !== 1) return;
    const v = nativeGetAttribute.call(el, 'style');
    if (v && !hasWj(v)) {
      const out = mapDecls(v);
      if (out !== v) el.setAttribute('style', out);
    }
    if (el.querySelectorAll) {
      const all = el.querySelectorAll('[style]');
      for (let i = 0; i < all.length; i++) fixStyleAttr(all[i]);
    }
  } catch (e) {}
};
try {
  if (document.documentElement) {
    scan();
    document.addEventListener('DOMContentLoaded', scan, { once: true });
    window.addEventListener('load', scan, { once: true });
    document.addEventListener('load', scan, true);
  } else {
    document.addEventListener('readystatechange', scan, { once: true });
  }
  const mo = new MutationObserver(function (recs) {
    let needScan = false;
    for (let i = 0; i < recs.length; i++) {
      const r = recs[i];
      if (r.type === 'attributes') {
        fixStyleAttr(r.target);
        needScan = true;
        continue;
      }
      if (r.type === 'characterData') {
        const p = r.target.parentNode;
        if (p && p.nodeName === 'STYLE') needScan = true;
        continue;
      }
      const nodes = r.addedNodes;
      for (let j = 0; j < nodes.length; j++) {
        const n = nodes[j];
        fixStyleAttr(n);
        if (n.nodeName === 'STYLE' || n.nodeName === 'LINK') needScan = true;
        else if (n.querySelector && n.querySelector('style,link')) needScan = true;
      }
    }
    if (needScan) scan();
  });
  mo.observe(document, {
    childList: true, subtree: true, characterData: true, attributes: true,
    attributeFilter: ['style', 'href', 'media', 'disabled'],
  });
} catch (e) {}
"""
)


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
        # 字体封堵：Worker 的 OffscreenCanvas 与 FontFace 读的是同一份宿主
        # 字体表，页面上的补丁在 Worker 里一个都继承不到，所以整份下放。
        "fontBlock": _font_block_encoded(spec),
        "fonts": [str(f) for f in (spec.get("fonts") or []) if str(f)],
    }
    # F-243：BOOT 从「IIFE + 全局收件箱（self.__wkWURL / __wkBootFn）」
    # 改成**自足函数** `function __wkBoot(REAL) { … }`，由引导源码末尾调用。
    # 理由：
    #   - 旧实现往 Worker 全局写了一串 `__wk*` 属性；`Object.getOwnPropertyNames(self)`
    #     一行就是判据（s40 实测旧方案 leak 非空）。
    #   - 嵌套 Worker 要重建引导，就得不靠全局收件箱拿到自身源码：
    #     `origFts.call(__wkBoot)` 在函数体内部即可，且不受 Function#toString
    #     遮罩影响（origFts 是装遮罩前的原生引用，在这里是**取真源**的正确工具）。
    #   - 模块 Worker 里静态 import 会被提升，依赖先于模块体执行，导引必须靠
    #     TLA 动态 `await import(abs)` 才能让 BOOT 先跑（见 _WORKER_WRAP_BODY）。
    return (
        "function __wkBoot(REAL) {\n"
        "  const wkFts = Function.prototype.toString;  // 装遮罩前的原生引用\n"
        # ensure_ascii=False：族名里 1391 条含非 ASCII（`.Aqua かな`、
        # `Apple SD ªÍµπ∞ÌµÒ Neo`），默认转义成 \uXXXX 是每字符 6 字节，
        # 这一处就让 Worker BOOT 多出 4 KB 且全是噪声。
        "  const S = " + _json.dumps(payload, ensure_ascii=False) + ";\n"
        # 字体封堵的核心逻辑与页面侧同源，直接复用 _FONT_CORE_JS（它只依赖
        # S，不碰 DOM）。漏了这一段时下面的安装会抛 ReferenceError，而外层
        # try/catch 会把它吞掉——Worker 通道静默失效，读数仍是宿主字体。
        + _FONT_CORE_JS
        + "  // 真机 Worker 里不存在的全局：先删，再补配额\n"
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
        # 不能在这里 return：桌面 WebKit 的 Worker 里根本没有 StorageManager
        # （实测 self.StorageManager === undefined），提前返回会把后面的字体
        # 安装整段跳过，而外层 try/catch 让这个失败完全无声。
        "    if (P && P.estimate) {\n"
        "      const orig = P.estimate;\n"
        "      const wrapped = function estimate() {\n"
        "        return orig.apply(this, arguments).then(function (r) {\n"
        "          return { quota: S.quota,\n"
        "                   usage: (r && typeof r.usage === 'number') ? r.usage : 0 };\n"
        "        });\n"
        "      };\n"
        "      Object.defineProperty(P, 'estimate', {\n"
        "        value: wkMask(wrapped, 'estimate', { length: 0 }),\n"
        "        writable: true, enumerable: true, configurable: true,\n"
        "      });\n"
        "    }\n"
        "  } catch (e) {}\n"
        "// ---- Worker 作用域：OffscreenCanvas 的 font 与 FontFace ----\n"
        "// Worker 是独立全局，页面上的补丁一个都继承不到（Playwright 的 init script\n"
        "// 也不进 Worker），所以这里按同一份核心逻辑重装访问器。\n"
        "try {\n"
        "  const OC = self.OffscreenCanvasRenderingContext2D;\n"
        "  const d = OC && Object.getOwnPropertyDescriptor(OC.prototype, 'font');\n"
        "  if (d && d.get && d.set) {\n"
        "    const og = d.get, os = d.set;\n"
        "    Object.defineProperty(OC.prototype, 'font', {\n"
        "      get: wkMask(function () { return unmapShorthand(og.call(this)); }, 'get font'),\n"
        "      set: wkMask(function (v) { os.call(this, mapShorthand(String(v))); }, 'set font'),\n"
        "      configurable: true, enumerable: d.enumerable,\n"
        "    });\n"
        "  }\n"
        "} catch (e) {}\n"
        "try {\n"
        "  const RealFF = self.FontFace;\n"
        "  if (typeof RealFF === 'function') {\n"
        "    const W = function FontFace(family, source, descriptors) {\n"
        "      const nt = new.target;\n"
        "      if (nt === undefined) return RealFF.apply(this, arguments);\n"
        "      if (arguments.length < 2) {\n"
        "        return Reflect.construct(RealFF, arguments.length === 1 ? [family] : [], nt);\n"
        "      }\n"
        "      const fixed = fixSrc(String(source));\n"
        "      return Reflect.construct(RealFF,\n"
        "        arguments.length < 3 ? [family, fixed] : [family, fixed, descriptors], nt);\n"
        "    };\n"
        "    try {\n"
        "      Object.defineProperty(W, 'prototype', {\n"
        "        value: RealFF.prototype, writable: false, enumerable: false, configurable: false,\n"
        "      });\n"
        "    } catch (e) {}\n"
        "    try {\n"
        "      Object.defineProperty(W, 'length', {\n"
        "        value: 2, writable: false, enumerable: false, configurable: true,\n"
        "      });\n"
        "    } catch (e) {}\n"
        "    try {\n"
        "      Object.defineProperty(RealFF.prototype, 'constructor', {\n"
        "        value: W, writable: true, enumerable: false, configurable: true,\n"
        "      });\n"
        "    } catch (e) {}\n"
        "    self.FontFace = wkMask(W, 'FontFace', { asCtor: true, length: 2 });\n"
        "  }\n"
        "} catch (e) {}\n"
        # ---- URL 影子：只对 http(s) 引导的 Worker 装 ----
        # blob: 引导的 Worker（调用方的 blob、或下面模块 Worker 的引导本
        # 身）没有真实 URL 可影子，REAL 传 null 就跳过——不制造一个真机不存
        # 在的 location 读数比装错了更安全（原生 blob worker 的 location 就
        # 是 blob:，它本来就是「真实 URL」）。
        "  if (!REAL) return;\n"
        "  const res = (u) => {\n"
        "    try { return new URL(String(u), REAL).href; } catch (e) { return u; }\n"
        "  };\n"
        "  const U = new URL(REAL);\n"
        # 影子 location：WorkerLocation.prototype 的 getter 换成常量。
        # 用 wkMask 包一层载体，getter 的 toString 仍读作 JSC 原生形态（F-240）。
        "  try {\n"
        "    const LP = Object.getPrototypeOf(self.location);\n"
        "    const fields = [['href', U.href], ['origin', U.origin],\n"
        "                    ['protocol', U.protocol], ['host', U.host],\n"
        "                    ['hostname', U.hostname], ['port', U.port],\n"
        "                    ['pathname', U.pathname], ['search', U.search],\n"
        "                    ['hash', U.hash]];\n"
        "    for (let i = 0; i < fields.length; i++) {\n"
        "      const k = fields[i][0], v = fields[i][1];\n"
        "      Object.defineProperty(LP, k, {\n"
        "        get: wkMask(function () { return v; }, 'get ' + k, { length: 0 }),\n"
        "        configurable: true, enumerable: true,\n"
        "      });\n"
        "    }\n"
        "    Object.defineProperty(LP, 'toString', {\n"
        "      value: wkMask(function toString() { return U.href; },\n"
        "                    'toString', { length: 0 }),\n"
        "      writable: true, configurable: true, enumerable: true,\n"
        "    });\n"
        "  } catch (e) {}\n"
        # 自身源码：遮罩装好之后取也行（registry 里没有 __wkBoot，落回原生），
        # 但用装遮罩前的 wkFts 更直白——这里要的就是真源码。
        "  const SRC = wkFts.call(__wkBoot);\n"
        "  const guide = (abs, mod) => '(' + SRC + ')(' + JSON.stringify(abs) + ');\\n;\\n'\n"
        "    + (mod ? 'await import(' + JSON.stringify(abs) + ');'\n"
        "           : 'importScripts(' + JSON.stringify(abs) + ');');\n"
        "  const replaceFn = (name, fn, enumerable) => {\n"
        "    try {\n"
        "      Object.defineProperty(self, name, { value: fn, writable: true,\n"
        "        enumerable: !!enumerable, configurable: true });\n"
        "    } catch (e) {}\n"
        "  };\n"
        # 影子的四个 I/O 入口。Worker 里没有 window，页面侧那套「先存原生
        # 再包」在这里同样适用；每一个都过 wkMask，toString 读作 JSC 原生。
        "  try {\n"
        "    const natIS = self.importScripts;\n"
        "    if (natIS) {\n"
        "      replaceFn('importScripts', wkMask(function importScripts() {\n"
        "        return natIS.apply(self, Array.prototype.map.call(arguments, res));\n"
        "      }, 'importScripts', { length: 0 }), true);\n"
        "    }\n"
        "  } catch (e) {}\n"
        "  try {\n"
        "    const natFetch = self.fetch;\n"
        "    if (natFetch) {\n"
        "      replaceFn('fetch', wkMask(function fetch(input, init) {\n"
        "        return natFetch.call(self,\n"
        "          typeof input === 'string' ? res(input) : input, init);\n"
        "      }, 'fetch', { length: 1 }), true);\n"
        "    }\n"
        "  } catch (e) {}\n"
        + _WORKER_URL_SHIM_JS +
        "}\n"
    )


_WORKER_URL_SHIM_JS = r"""
  // Request：`new Request('./x')` 的第一参数同样按真实 URL 解析。
  // 这是 fetch 之外的第二条入口，漏掉它就等于「fetch 对了、Request 错了」。
  try {
    const NR = self.Request;
    if (NR) {
      const W = wkMask(function Request(input, init) {
        const nt = new.target;
        const a = (typeof input === 'string') ? [res(input), init] : [input, init];
        if (!nt) return NR.apply(this, a);
        return Reflect.construct(NR, a, nt);
      }, 'Request', { asCtor: true, length: 1 });
      try {
        Object.defineProperty(W, 'prototype', {
          value: NR.prototype, writable: false, enumerable: false, configurable: false,
        });
      } catch (e) {}
      try {
        Object.defineProperty(NR.prototype, 'constructor', {
          value: W, writable: true, enumerable: false, configurable: true,
        });
      } catch (e) {}
      replaceFn('Request', W, true);
    }
  } catch (e) {}
  // XMLHttpRequest.open 的第二个参数。
  try {
    const XP = self.XMLHttpRequest && self.XMLHttpRequest.prototype;
    const XO = XP && XP.open;
    if (XO) {
      Object.defineProperty(XP, 'open', {
        value: wkMask(function open(m, url) {
          const a = Array.prototype.slice.call(arguments);
          if (typeof a[1] === 'string') a[1] = res(a[1]);
          return XO.apply(this, a);
        }, 'open', { length: XO.length }),
        writable: true, enumerable: true, configurable: true,
      });
    }
  } catch (e) {}
  // 嵌套 Worker：Worker 里的 `self.Worker` 是另一个构造器（不属于页面），
  // 页面侧那层 Proxy 继承不到，所以这里再包一层。子 Worker 是**新全局**，
  // 可以安全地重跑 BOOT；引导里重新嵌入 BOOT 源码（递归）。
  // blob: 子 Worker 不重引导——它的源码归调用方所有，内联会改变
  // import.meta.url，且 blob 子 Worker 本来就是「没有真实 URL」的形态。
  try {
    const NW = self.Worker;
    if (NW) {
      const W = wkMask(function (url, opts) {
        let abs;
        try { abs = new URL(String(url), REAL).href; } catch (e) { return new NW(url, opts); }
        if (abs.slice(0, 5) === 'blob:') return new NW(url, opts);
        const mod = !!(opts && opts.type === 'module');
        try {
          const bu = URL.createObjectURL(new Blob([guide(abs, mod)],
                                                 { type: 'text/javascript' }));
          return new NW(bu, mod ? Object.assign({}, opts, { type: 'module' }) : opts);
        } catch (e) { return new NW(abs, opts); }
      }, 'Worker', { asCtor: true, length: 1 });
      try {
        Object.defineProperty(W, 'prototype', {
          value: NW.prototype, writable: false, enumerable: false, configurable: false,
        });
      } catch (e) {}
      try {
        Object.defineProperty(NW.prototype, 'constructor', {
          value: W, writable: true, enumerable: false, configurable: true,
        });
      } catch (e) {}
      replaceFn('Worker', W, true);
    }
  } catch (e) {}
  // SharedWorker：脚本在另一个全局里跑，这里只把相对 URL 按真实 URL 解析。
  // 不重引导：SharedWorker 的全局被多个连接共享，按连接重跑 BOOT 会把
  // Function#toString 一层层套下去，且无法判断「是否已装」而不留可探测的
  // 标记。残留见台账 §126（与「init script 不进 Worker」同源）。
  try {
    const NS = self.SharedWorker;
    if (NS) {
      const W = wkMask(function (url, opts) {
        let abs;
        try { abs = new URL(String(url), REAL).href; } catch (e) { return new NS(url, opts); }
        return new NS(abs, opts);
      }, 'SharedWorker', { asCtor: true, length: 1 });
      try {
        Object.defineProperty(W, 'prototype', {
          value: NS.prototype, writable: false, enumerable: false, configurable: false,
        });
      } catch (e) {}
      try {
        Object.defineProperty(NS.prototype, 'constructor', {
          value: W, writable: true, enumerable: false, configurable: true,
        });
      } catch (e) {}
      replaceFn('SharedWorker', W, true);
    }
  } catch (e) {}
"""


_WORKER_WRAP_BODY = r"""
  // ---- 11) Worker 构造器包装 --------------------------------------------
  // F-243：两种 Worker 各有自己的引导形态。
  //   经典 http(s)：`(BOOT)(REAL)` 然后 `importScripts(REAL)`
  //   模块 http(s)：`(BOOT)(REAL)` 然后 `await import(REAL)`，并以
  //                 {type:'module'} 构造
  // 模块 Worker 不能用静态 `import REAL` 引导：静态 import 会被提升，依赖
  // 模块先于模块体执行，页面源码依赖里的首行同步读数会拿到宿主值（s40
  // 实测原生就是这样）。TLA 动态 import 让 BOOT 先跑，依赖解析后置——
  // 实测依赖里读 platform 已经是修正值。
  //
  // blob: worker 的源码**同步 XHR 读出来内联**（WebKit 对没有 MIME type
  // 的 blob 拒绝 importScripts：`new Blob([src])` → NetworkError: Load
  // failed），内联后无论调用方怎么造 blob 都不受影响。
  //
  // F-241：BOOT 必须排在源码首行之前。唯一的例外是指令序言：'use strict'
  // 只有作为**首条语句**才生效，把 BOOT 插到它前面会让整个 Worker 从严格
  // 模式变回宽松模式（未声明变量赋值不再抛错），那是行为改变而不是修正。
  // 所以先吃掉开头的 'use strict' / 'use asm'（含前导注释与空白），再插
  // BOOT。只认这两个字面量且必须带分号：别的开头字符串语句（许可证横幅
  // 之类）挪到 BOOT 之后没有语义影响，而 ASI 无分号的序言在打包产物里不
  // 存在，保守到「认不出就 BOOT 在前」即可。
  //
  // 只代理 http(s) 与 blob: 两种 scheme。data: / file: 等一律原样放行：
  // 它们的 Worker 本来就解析不了相对 URL，套一层 blob 引导反而会制造一个
  // 原生不存在的失败面。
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
      const bootedSource = (abs, isModule) => {
        if (abs.slice(0, 5) === 'blob:') {
          const text = inlineBlobSource(abs);
          if (text === null) return null;
          if (isModule) {
            // 模块 blob：源码按模块内联，BOOT 在前，TLA 不需要（没有可解析
            // 的相对依赖——原生 blob 模块解析相对说明符同样失败）。
            return { src: '(' + BOOT + ')(null);\n;\n' + text, mod: true };
          }
          // 序言必须**保住首位**：'use strict' 只在指令序言里生效，而指令
          // 序言只能出现在脚本开头。先写序言、再写 BOOT，否则原 blob 的
          // 严格模式会静默失效（s41 实测：'use strict' 的 blob 在包装后
          // 未声明赋值不再抛错）。
          const cut = prologueEnd(text);
          return { src: text.slice(0, cut) + '\n;\n'
                     + '(' + BOOT + ')(null);\n;\n'
                     + text.slice(cut), mod: false };
        }
        if (isModule) {
          return { src: '(' + BOOT + ')(' + JSON.stringify(abs) + ');\n;\n'
                     + 'await import(' + JSON.stringify(abs) + ');\n', mod: true };
        }
        return { src: '(' + BOOT + ')(' + JSON.stringify(abs) + ');\n;\n'
                   + 'importScripts(' + JSON.stringify(abs) + ');\n', mod: false };
      };
      const isHttp = (abs) => abs.slice(0, 7) === 'http://' || abs.slice(0, 8) === 'https://';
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
          if (abs.slice(0, 5) !== 'blob:' && !isHttp(abs)) {
            return Reflect.construct(target, args, newTarget);
          }
          const isModule = !!(args[1] && args[1].type === 'module');
          const g = bootedSource(abs, isModule);
          if (g === null) return Reflect.construct(target, args, newTarget);
          try {
            const blobUrl = URL.createObjectURL(
              new Blob([g.src], { type: 'text/javascript' }));
            // 模块引导必须把 type:'module' 交给原生构造器，否则 TLA 的
            // `await` 在经典 Worker 里是语法错误；经典引导则原样透传
            // opts（含 name）。
            const opts = g.mod
              ? Object.assign({}, args[1], { type: 'module' })
              : args[1];
            return Reflect.construct(target, [blobUrl, opts], newTarget);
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
