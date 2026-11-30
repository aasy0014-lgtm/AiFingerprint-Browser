#!/usr/bin/env python3
"""WebKit 内核运行期门禁（iPad 档案，真引擎）。

为什么单独一份：`mobile_launch_verify.py` 的 439 项全部按 fp-chromium 的
CDP 面写死（kernel 字段、ws_endpoint、Blink 口径的断言），把 WebKit 塞进
那条链路要重写一半断言。这份脚本只覆盖 WebKit 内核**独有**的风险面：

  1. 补丁面不自曝——`Function.prototype.toString.call` 逐个读补丁函数，
     必须是 JSC 多行原生形态，自有属性必须恰是 length/name（F-240）。
  2. 形状——Worker 的 length / prototype 成员表 / EventTarget 链 /
     instanceof / `new (Object.create(W))()` 抛 TypeError。
  3. 读数自洽——safe-area 的 camelCase 与 CSS 名同值；页面与 Worker 的
     quota 同值；实例不自带 `__webkitCompass*` 自有属性。
  4. 跨 realm——phantom iframe 的 Function#toString 读主 realm 的补丁函数
     同样返回原生形态（creepjs 的判据）。
  5. 全局面——不多出 `__*` / `fpwb*` 之类可疑全局。

用法：
    .venv/bin/python scripts/mobile_webkit_verify.py            # iPad Pro 11
    VERIFY_DEVICE='iPad Air 13" (M3)' .venv/bin/python scripts/mobile_webkit_verify.py
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

# 独立 FPWB_HOME：验证不能灌真实库（db 导入时绑死 DB_PATH）。
os.environ.setdefault("FPWB_HOME", tempfile.mkdtemp(prefix="fpwb_wkverify_"))

from app import config as cfg  # noqa: E402
from app import db  # noqa: E402

db.DB_PATH = cfg.DB_PATH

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
        print(f"  ❌ {name}" + (f"\n       {detail}" if detail else ""))


def section(title: str) -> None:
    print(f"\n{'=' * 70}\n  {title}\n{'=' * 70}")


PAGE = ("<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1,"
        "viewport-fit=cover'>"
        # @import 必须排在样式表最前（否则整条被引擎丢掉），所以放在规则前。
        "<style id='fp-s'>@import url('/imp-l1.css');\n"
        ".fp-q{font-family:Tahoma, monospace}</style>"
        "</head><body>wk verify<p id='fp-p'>p</p></body></html>")

# @import 的两层链：门禁本地起服务，所以这条能真验（不是只有临时探针）。
# 第一层同时引入第二层，覆盖「规则在 import 表里再跟一层 styleSheet」。
IMP_L1 = ("@import url('/imp-l2.css');\n"
          ".fw-imp1{font-family:Tahoma, monospace}\n")
IMP_L2 = ".fw-imp2{font-family:Tahoma, monospace}\n"

WORKER_NAMES = ["Notification", "PushManager", "PushSubscription",
                "PushSubscriptionOptions", "PressureObserver", "PressureRecord",
                "StorageManager", "CacheStorage"]

# ---- F-243：http(s) / 模块 Worker 的引导面 ----
# 这些 fixture 必须真从网络取（而不是 blob），才能证明引导之后
# `self.location.href` 是**真 URL**、相对 URL 按真 URL 解析、且模块 Worker
# 的依赖先于模块体就看到补丁。页面侧包装把 Worker 改道 blob 引导，所以每一条
# 断言都在验「改道之后还剩多少原生语义」。
W_PROBE = r"""
const rep = {href: self.location.href, str: String(self.location),
  origin: self.location.origin, path: self.location.pathname,
  plat: self.navigator.platform};
rep.leak = Object.getOwnPropertyNames(self)
  .filter((n) => n.indexOf('__') === 0 || n.indexOf('wk') >= 0);
rep.isTostr = self.importScripts.toString();
rep.fTostr = self.fetch.toString();
rep.wTostr = self.Worker.toString();
rep.wLen = self.Worker.length;
rep.wCtor = self.Worker.prototype.constructor === self.Worker;
rep.locGetter = (() => {
  try {
    const d = Object.getOwnPropertyDescriptor(
      Object.getPrototypeOf(self.location), 'href');
    return d && d.get ? d.get.toString() : null;
  } catch (e) { return null; }
})();
rep.reqUrl = (() => { try { return new Request('./wy-data.json').url; }
                      catch (e) { return 'ERR ' + e.name; } })();
try { importScripts('./wy-rel.js'); rep.relImport = self.__wyRel || 'no-set'; }
catch (e) { rep.relImport = 'ERR ' + e.name + ': ' + e.message; }
let pending = 4;  // 两个 fetch + 两个嵌套 Worker，谁先到都算数
let posted = false;
const fin = () => { if (--pending <= 0 && !posted) { posted = true; postMessage(rep); } };
setTimeout(() => { if (!posted) { posted = true; postMessage(rep); } }, 3000);
fetch('./wy-data.json').then((r) => r.json()).then((j) => { rep.relFetch = j.rel; fin(); })
  .catch((e) => { rep.relFetch = 'ERR ' + e.name; fin(); });
fetch(new Request('./wy-data.json')).then((r) => r.json())
  .then((j) => { rep.reqFetch = j.rel; fin(); })
  .catch((e) => { rep.reqFetch = 'ERR ' + e.name; fin(); });
try {
  const c = new Worker('./wy-child.js');
  c.onmessage = (e) => { rep.child = e.data; c.terminate(); fin(); };
  c.onerror = (e) => { rep.child = {err: String(e.message)}; fin(); };
} catch (e) { rep.child = {err: 'THROW ' + e.name}; fin(); }
try {
  const m = new Worker('./wy-cm.js', {type: 'module'});
  m.onmessage = (e) => { rep.childMod = e.data; m.terminate(); fin(); };
  m.onerror = (e) => { rep.childMod = {err: String(e.message)}; fin(); };
} catch (e) { rep.childMod = {err: 'THROW ' + e.name}; fin(); }
"""

M_PROBE = r"""
import { marker } from './wy-dep.mjs';
const rep = {href: self.location.href, str: String(self.location),
  origin: self.location.origin, meta: import.meta.url, marker: marker,
  plat: self.navigator.platform,
  depPlat: globalThis.__wyDepPlat || '(unset)',
  depLoc: globalThis.__wyDepLoc || '(unset)',
  leak: Object.getOwnPropertyNames(self)
    .filter((n) => n.indexOf('__') === 0 || n.indexOf('wk') >= 0)};
import('./wy-dyn.mjs').then((m) => { rep.dyn = m.dy; postMessage(rep); })
  .catch((e) => { rep.dyn = 'ERR ' + e.name; postMessage(rep); });
"""

W_COMMON = r"""postMessage({href: self.location.href, plat: self.navigator.platform,
  leak: Object.getOwnPropertyNames(self)
    .filter((n) => n.indexOf('__') === 0 || n.indexOf('wk') >= 0)});"""
W_CM = r"""import { marker } from './wy-dep.mjs';
postMessage({href: self.location.href, meta: import.meta.url, marker: marker,
  plat: self.navigator.platform});"""
W_DEP = (b"globalThis.__wyDepPlat = self.navigator.platform;"
         b"globalThis.__wyDepLoc = self.location.href;"
         b"export const marker = 'dep-ok';")

# 页面里构造 Worker 并等第一条消息；超时/onerror 都折成可断言的形状。
W_WORKER_RUN = """async ({url, type}) => new Promise((resolve) => {
  let w;
  try { w = new Worker(url, type ? {type: type} : undefined); }
  catch (e) { resolve({ctor: String(e)}); return; }
  const done = (v) => { try { w.terminate(); } catch (e) {} resolve(v); };
  const t = setTimeout(() => done({err: 'timeout'}), 8000);
  w.onmessage = (e) => { clearTimeout(t); done({msg: e.data}); };
  w.onerror = (e) => { clearTimeout(t);
    done({onerror: String(e.message), fn: String(e.filename)}); };
})"""

# F-244：事件处理属性。同一套操作序列跑补丁名与原生名（原生用
# onhashchange，它本来就存在且是访问器），逐项比较——这样断言不依赖
# 「原生没有这个名」，也就不会把「原生本来就没有」误当成通过。
HANDLER_JS = r"""({names}) => {
  const out = {semantics: [], pinned: [], per: []};
  out.own = names.filter((n) => Object.getOwnPropertyNames(window).includes(n));
  out.keys = names.filter((n) => Object.keys(window).includes(n));
  out.leaks = Object.getOwnPropertyNames(window)
    .filter((n) => n.indexOf('__') === 0);
  out.badDesc = [];
  out.badSrc = [];
  out.badEnum = [];
  // 真机的可枚举性按 IDL 分两档（F-244 实测 + WebKit 源码）：
  //   · `ondeviceorientation` / `ondevicemotion` —— 无 `[NotEnumerable]`，
  //     `enumerable: true`（`DOMWindow+DeviceOrientation.idl:30`）；
  //   · `ongesture{start,change,end}` —— 带 `[NotEnumerable]`，
  //     `enumerable: false`（`DOMWindow.idl:113-115`；codegen 映射见
  //     `CodeGeneratorJS.pm:2345`）。
  // 一律写成 true 会让 `Object.keys(window)` 比真机多三项，一行判据。
  //
  // `onorientationchange` 是个反例：它**原生就有且可枚举**（g56/g57 实测），
  // 内核不碰它。把它放进 names 是为了同时锁住「不被我们误改」与
  // 「Object.keys 里该出现」两条。
  //
  // touch 一系（`ontouch*` / `onwebkitmouseforce*`）在 IDL 里全是
  // `[NotEnumerable]`（`GlobalEventHandlers.idl:113-121`），原生引擎如实执行；
  // 内核同样不碰，另用 `nonenumNative` 单列回归断言。
  const wantEnum = (n) => n.indexOf('ongesture') !== 0;
  // 内核完全不碰、但必须保持 [NotEnumerable] 的原生处理器（IDL 同上）。
  // 这不是「我们装对了」，而是「我们没把它碰坏」——补丁一旦顺手用了
  // defineGet 这类 enumerable:true 的装器，这里立刻红。
  out.nonenumNative = [];
  for (const n of ['ontouchstart', 'ontouchmove', 'ontouchend', 'ontouchcancel',
                   'ontouchforcechange', 'onwebkitmouseforcechanged',
                   'onwebkitmouseforcedown', 'onwebkitmouseforcewillbegin',
                   'onwebkitmouseforceup']) {
    const d = Object.getOwnPropertyDescriptor(window, n);
    if (d && d.enumerable !== false) out.nonenumNative.push(n + '=' + d.enumerable);
  }
  for (const n of names) {
    const d = Object.getOwnPropertyDescriptor(window, n);
    if (!d || !d.get || !d.set || d.configurable !== true
        || d.get.length !== 0 || d.get.name !== 'get ' + n
        || d.set.length !== 1 || d.set.name !== 'set ' + n) {
      out.badDesc.push(n + ' ' + JSON.stringify(d && {
        get: !!d.get, set: !!d.set, enum: d.enumerable, cfg: d.configurable,
        len: d.get && d.get.length, name: d.get && d.get.name}));
    }
    if (d && d.enumerable !== wantEnum(n)) {
      out.badEnum.push(n + ' enumerable=' + d.enumerable
                       + ' want=' + wantEnum(n));
    }
    for (const f of [d && d.get, d && d.set]) {
      const s = f ? Function.prototype.toString.call(f) : '';
      if (s.indexOf('[native code]') < 0 || s.indexOf('\n') < 0) {
        out.badSrc.push(n + ': ' + s);
      }
    }
  }
  // 每条名单独跑一套语义，逐名对拍原生 onhashchange（同一套操作序列，
  // 只有名与事件类型不同）——不能只测第一个名：`ondeviceorientation`
  // 在 http 页上是原生自带的（`[Conditional=DEVICE_ORIENTATION,
  // SecureContext]`，见 `DOMWindow+DeviceOrientation.idl`），补丁会按
  // `if (name in target) return false` 短路，真正走我们代码的是 gesture
  // 三个。只测第一个名就测不到我们的实现。
  const run = (prop, type) => {
    const r = {};
    // 必须同时是读写口：`key(x)` 要真赋值。写成 `() => window[prop]`
    // 会把参数丢掉，整段语义断言就退化成「空槽读回 null」——两侧同值、
    // 全绿，却一个赋值都没发生（本节能被抓到过这一次）。
    const key = (...a) => {
      if (a.length) window[prop] = a[0];
      return window[prop];
    };
    r.emptyNull = key() === null;
    const f = function () {};
    key(f); r.fn = key() === f;
    key(null); r.nullv = key();
    key(5); r.num = key();
    key('s'); r.str = key();
    const o = {a: 1}; key(o); r.obj = key() === o;
    key(true); r.bool = key();
    key(null);
    const seq = [];
    const L = () => seq.push('L');
    window.addEventListener(type, L);
    // 事件类型名两边不同（deviceorientation / hashchange），所以只记
    // 「就是派发出去的那个事件」这个布尔，不把 type 字符串拼进读数。
    key(function (e) { seq.push('H:' + (this === window) + ':'
                                + (!!e && e.type === type)); return false; });
    const e1 = new Event(type, {cancelable: true});
    window.dispatchEvent(e1);
    r.dispatch = seq.join(',') + '|' + e1.defaultPrevented;
    window.removeEventListener(type, L);
    key(null);
    const ord = [];
    const A = () => ord.push('A'), B = () => ord.push('B');
    window.addEventListener(type, A);
    key(() => ord.push('h1'));
    window.addEventListener(type, B);
    key(() => ord.push('h2'));
    window.dispatchEvent(new Event(type));
    r.order = ord.join(',');
    window.removeEventListener(type, A);
    window.removeEventListener(type, B);
    // 段落之间必须复位：handler 是**状态**，上一段留下的锚点会让下一段
    // 测出的位置不是它自己造的（s55 实测：漏了这行，原生侧也读出 h,A,B）。
    key(null);
    const o2 = [];
    const A2 = () => o2.push('A'), B2 = () => o2.push('B');
    window.addEventListener(type, A2);
    key({x: 1});
    window.addEventListener(type, B2);
    key(() => o2.push('h'));
    window.dispatchEvent(new Event(type));
    r.objThenFn = o2.join(',');
    window.removeEventListener(type, A2);
    window.removeEventListener(type, B2);
    key(null);
    const o3 = [];
    const A3 = () => o3.push('A');
    window.addEventListener(type, A3);
    key(() => o3.push('h1'));
    key(null);
    key(() => o3.push('h3'));
    window.dispatchEvent(new Event(type));
    r.resetOrder = o3.join(',');
    window.removeEventListener(type, A3);
    key(null);
    const hs = [];
    const ho = {handleEvent() { hs.push(1); }};
    key(ho);
    window.dispatchEvent(new Event(type));
    r.handleEventObj = (key() === ho) + '|' + hs.length;
    key(null);
    // 访问器品牌（g31 / g41 实测）：原生访问器 `.call({})` 抛 TypeError，
    // `this` 为 null / undefined 时照常走。包装器若不做这条检查，
    // `.call({})` 读回 null 而原生抛错——一行判据。
    //
    // 四种「看起来像 window」的伪造一起来：`{get window(){return this}}`
    // 骗过 `self === self.window`，`Object.create(Window.prototype)` 骗过
    // 纯原型链命中，`{constructor: {prototype: <自>}}` 骗过朴素的原型环判定。
    // 原生对这四种全抛（g44 / g46 / g49 实测），所以探针按同一个集合比。
    //
    // 补丁侧不是自己复刻这套规则，而是**借一个原生访问器当判据**
    // （`__wkBrand`，取 window 自有的 `onresize` getter）：原生访问器对
    // 同一批接收者的判定 16/16 一致（g51/g52/g54），手写规则做不到——
    // g49 那一版就把跨 realm 的真 iframe window 判成陌生接收者。
    // `brandIframeWin` 因此不是锦上添花：它是「别自己写规则」的那条钉子。
    const dd = Object.getOwnPropertyDescriptor(window, prop);
    const brand = (recv) => { try { dd.get.call(recv); return 'ok'; }
                              catch (e) { return e.name; } };
    // 错误消息也要逐字对：原生恒为
    //   The Window.<name> getter can only be used on instances of Window
    // （g55 实测，六个原生访问器格式一致）。消息写成别的样子，
    // `try{...}catch(e){e.message}` 一行就露。
    const brandMsg = (recv, kind) => {
      try {
        if (kind === 'set') dd.set.call(recv, function () {});
        else dd.get.call(recv);
        return 'ok';
      } catch (e) { return e.message; }
    };
    r.brandObj = brand({});
    r.brandMsgGet = brandMsg({}, 'get');
    r.brandMsgSet = brandMsg({}, 'set');
    r.brandNull = brand(null);
    r.brandUndef = brand(undefined);
    r.brandSelfRef = brand({get window() { return this; }});
    r.brandCreateProto = brand(Object.create(
      Object.getPrototypeOf(Object.getPrototypeOf(window))));
    r.brandFakeCtor = brand((() => {
      const o = {};
      const c = function () {};
      c.prototype = o;
      Object.defineProperty(o, 'constructor', {value: c});
      return o;
    })());
    // 真 iframe window 必须放行（跨 realm 是真 window，不是伪造）。
    const __f = document.createElement('iframe');
    document.body.appendChild(__f);
    r.brandIframeWin = brand(__f.contentWindow);
    __f.remove();
    let setBrand;
    try { dd.set.call({}, function () {}); setBrand = 'ok'; }
    catch (e) { setBrand = e.name; }
    r.setBrandObj = setBrand;
    return r;
  };
  // 控制组：onhashchange 在原生与补丁页里都是 window 自有访问器（s54 实测）。
  // 但要先确认它在**补丁之后**仍可读出描述子——run() 里读不到就会抛，
  // 整个探针变 NaN，后面每条断言都失真。
  if (!window.onhashchange && !Object.getOwnPropertyDescriptor(
        window, 'onhashchange')) {
    out.badControl = 'onhashchange 缺失';
  }
  const N = run('onhashchange', 'hashchange');
  const nd = Object.getOwnPropertyDescriptor(window, 'onhashchange');
  const labels = {
    emptyNull: '空槽读回 null',
    fn: '函数同一引用读回',
    nullv: 'null 读回 null',
    num: '数字读回 null',
    str: '字符串读回 null',
    obj: '对象留存（与原生同）',
    bool: '布尔读回 null',
    dispatch: '派发：this=window、参数是事件、返回 false → preventDefault',
    order: '顺序 A→handler→B（重赋不换位）',
    objThenFn: '对象占锚点：对象→函数不换位',
    resetOrder: '置 null 再设 → 排到末尾',
    handleEventObj: 'handleEvent 对象留存但不派发',
    brandObj: '陌生接收者 .call({}) 抛 TypeError',
    brandMsgGet: '品牌错误消息逐字（getter）',
    brandMsgSet: '品牌错误消息逐字（setter）',
    brandNull: 'this=null 照常走',
    brandUndef: 'this=undefined 照常走',
    brandSelfRef: '自指 window 的伪造对象也抛（不靠 self===self.window）',
    brandCreateProto: 'Object.create(Window.prototype) 也抛',
    brandFakeCtor: '自造 constructor.prototype 环也抛',
    brandIframeWin: '真 iframe window 放行（跨 realm）',
    setBrandObj: 'setter 陌生接收者也抛 TypeError',
  };
  // 两边同值只证明「与原生一致」，不证明原生本身是对的：探针自己写坏
  // （上面 key 只读那次）时两侧会一起退化成空转。所以每条再钉一个
  // **原生实测的期望值**，跑一次原生就能独立校验（s51 / g31 实测）。
  const expect = {
    emptyNull: true, fn: true, nullv: null, num: null, str: null, obj: true,
    bool: null, dispatch: 'L,H:true:true|true', order: 'A,h2,B',
    objThenFn: 'A,h,B',
    resetOrder: 'A,h3', handleEventObj: 'true|0',
    brandObj: 'TypeError', brandNull: 'ok', brandUndef: 'ok',
    brandSelfRef: 'TypeError', brandCreateProto: 'TypeError',
    brandFakeCtor: 'TypeError', brandIframeWin: 'ok',
    setBrandObj: 'TypeError',
  };
  // 品牌错误消息按各自属性名逐字钉死（g55 实测）。
  const msgFor = (n, kind) => 'The Window.' + n + ' ' + kind
                             + ' can only be used on instances of Window';
  // 「补丁 vs 原生」那一路要把属性名归一掉——两侧本来就只有名字不同
  // （`onhashchange` 是控制组）。归一后剩余部分仍逐字比。
  const normMsg = (s, n) => (typeof s === 'string' && s.indexOf('The Window.') === 0
    ? s.split('The Window.' + n + ' ').join('The Window.<n> ') : s);
  for (const prop of names) {
    const P = run(prop, prop.slice(2));
    for (const k of Object.keys(labels)) {
      const isMsg = (k === 'brandMsgGet' || k === 'brandMsgSet');
      const pv = isMsg ? normMsg(P[k], prop) : P[k];
      const nv = isMsg ? normMsg(N[k], 'onhashchange') : N[k];
      out.per.push([prop + ' · ' + labels[k] + '（补丁 ' +
                    String(P[k]) + ' / 原生 ' + String(N[k]) + '）',
        String(pv) === String(nv), 'patched=' + String(P[k])
                                   + ' native=' + String(N[k])]);
      const want = isMsg
        ? msgFor(prop, k === 'brandMsgGet' ? 'getter' : 'setter')
        : expect[k];
      out.pinned.push([prop + ' · ' + labels[k] + '[补丁=实测期望]',
        String(P[k]) === String(want),
        'patched=' + String(P[k]) + ' expect=' + String(want)]);
    }
    const pd = Object.getOwnPropertyDescriptor(window, prop);
    out.per.push([prop + ' · 描述子结构 = 原生 onhashchange',
      !!pd && !!nd && !!pd.get && !!nd.get && !!pd.set && !!nd.set
        && pd.get.length === nd.get.length
        && pd.set.length === nd.set.length
        && pd.configurable === nd.configurable,
      JSON.stringify({patched: pd ? {get: !!pd.get, set: !!pd.set,
                                     len: pd.get && pd.get.length,
                                     enum: pd.enumerable} : null,
                      native: nd ? {get: !!nd.get, set: !!nd.set,
                                    len: nd.get && nd.get.length,
                                    enum: nd.enumerable} : null})]);
    out.per.push([prop + ' · 可枚举性按 IDL（' + (wantEnum(prop)
                    ? '真机 true' : '真机 false') + '）',
      !!pd && pd.enumerable === wantEnum(prop),
      pd ? ('enumerable=' + pd.enumerable) : 'missing']);
  }
  return out;
}
"""

WORKER_FIXTURES = {
    "/wy-w.js": (W_PROBE.encode(), "text/javascript; charset=utf-8"),
    "/wy-m.js": (M_PROBE.encode(), "text/javascript; charset=utf-8"),
    "/wy-rel.js": (b"self.__wyRel = 'ok';", "text/javascript; charset=utf-8"),
    "/wy-data.json": (b'{"rel":"ok"}', "application/json"),
    "/wy-child.js": (W_COMMON.encode(), "text/javascript; charset=utf-8"),
    "/wy-cm.js": (W_CM.encode(), "text/javascript; charset=utf-8"),
    "/wy-dep.mjs": (W_DEP, "text/javascript; charset=utf-8"),
    "/wy-dyn.mjs": (b"export const dy = 'dyn-ok';", "text/javascript; charset=utf-8"),
}

# 字体门禁：用宽度判族是否解析到宿主字体。文本与字号固定，量的是
# canvas 的 measureText 宽度——比读 font-family 更硬，因为族名会被补丁
# 读出口还原成原生写法，只有宽度能证明引擎真的没用那张字体。
FONT_JS = r"""async (args) => {
  const T = 'mmmmmmmmmmlli1|WQ@';
  const out = {blocked: {}, allow: {}, patch: {}};
  const c = document.createElement('canvas').getContext('2d');
  const w = (f) => { c.font = '72px ' + f; return +c.measureText(T).width.toFixed(3); };
  out.base = w('monospace');
  for (const n of ['Tahoma', 'Krungthep', 'Luminari']) out.blocked[n] = w(n + ', monospace');
  for (const n of ['Menlo', 'Helvetica']) out.allow[n] = w(n + ', monospace');
  c.font = 'bold 16px Tahoma, serif'; out.cvRead = c.font;

  const p = document.getElementById('fp-p');
  p.style.fontFamily = 'Tahoma, serif'; out.famRead = p.style.fontFamily;
  p.style.cssText = 'color: red; font-family: Tahoma, serif';
  out.cssRead = p.style.cssText;
  out.attrRead = p.getAttribute('style');

  // innerHTML 走的是我们包过的入口，同一个任务里就能测，没有 MO 窗口。
  const box = document.createElement('div');
  box.innerHTML = '<span style="font-family:Tahoma, monospace">' + T + '</span>';
  const sp = box.firstChild;
  sp.style.cssText += ';display:inline-block;white-space:pre;margin:0;font-size:72px';
  document.body.appendChild(box);
  out.innerHTMLSync = +sp.getBoundingClientRect().width.toFixed(3);

  const sh = document.getElementById('fp-s').sheet;
  // @import 进的是 fp-s 的第一条规则，.fp-q 因此排到第二条
  const qRule = Array.prototype.find.call(sh.cssRules,
    (r) => r.style && r.style.fontFamily);
  out.rule = {fam: qRule.style.fontFamily, text: qRule.cssText};

  // <style> 元素建成之后再灌内容：六条写入口都要在同一任务里生效。
  // innerHTML 的入参是 CSS 正文而不是 HTML，append/replaceChildren 挂的是
  // Element.prototype 而不是 Node.prototype——这两处都曾经漏过。
  const mw = (cls) => {
    const s = document.createElement('span');
    s.style.cssText = 'display:inline-block;white-space:pre;margin:0;' +
      'font-size:72px';
    s.className = cls; s.textContent = T;
    document.body.appendChild(s);
    const v = +s.getBoundingClientRect().width.toFixed(3);
    s.remove(); return v;
  };
  const css = (cls) => '.' + cls + '{font-family:Tahoma, monospace}';
  const cls = {appendText: 'a1', append: 'a2', innerHTML: 'a3',
               nodeData: 'a4', nodeValue: 'a5', replaceText: 'a6'};
  const styles = {
    appendText: (st) => st.appendChild(document.createTextNode(css('a1'))),
    append: (st) => st.append(css('a2')),
    innerHTML: (st) => { st.innerHTML = css('a3'); },
    nodeData: (st) => { st.appendChild(document.createTextNode(''));
                        st.firstChild.data = css('a4'); },
    nodeValue: (st) => { st.appendChild(document.createTextNode(''));
                         st.firstChild.nodeValue = css('a5'); },
    replaceText: (st) => st.replaceChildren(document.createTextNode(css('a6'))),
  };
  out.styleWrite = {};
  Object.keys(styles).forEach((k) => {
    const st = document.createElement('style');
    document.head.appendChild(st);
    styles[k](st);
    out.styleWrite[k] = mw(cls[k]);
    st.remove();
  });

  const t = (n) => new Promise((res) => {
    try {
      const f = new FontFace('fp_q', 'local("' + n + '")');
      f.load().then(() => res('loaded'), (e) => res(e.name));
    } catch (e) { res('ERR'); }
  });
  out.ff = {blocked: await t('Tahoma'), allowed: await t('Menlo')};
  out.leakWj = document.documentElement.outerHTML.indexOf('⁠') >= 0;

  // @font-face 的 local()：被封锁的族不删、也不换成占位名，只在族名尾部插
  // U+2060——引擎解析不到（face 状态与真机缺字一致），而文本与 CSSOM 读回
  // 摘掉 U+2060 后与原生逐字相同。读回里有 `__fp_absent__` 或 U+2060 都算
  // 穿帮，所以这里既断文本又断 CSSOM。
  const ff = (css) => {
    const s = document.createElement('style');
    s.textContent = css;
    document.head.appendChild(s);
    const r = s.sheet.cssRules[0];
    const res = {
      src: r.style.getPropertyValue('src'),
      attr: r.style.src,
      cssText: r.cssText,
      text: s.textContent,
      dom: s.innerHTML,
      fam: r.style.fontFamily,
      w: null,
    };
    // 量宽必须在样式表还在文档里时做，移除之后 face 就不存在了，量到的是
    // 后备族（会把「根本没封住」误判成通过）。
    c.font = '72px ' + res.fam + ', monospace';
    res.w = +c.measureText(T).width.toFixed(3);
    s.remove();
    return res;
  };
  out.ffSrc = {
    one: ff('@font-face{font-family:G1;src:local("Tahoma")}'),
    mixed: ff('@font-face{font-family:G2;src:local("Tahoma"),local("Menlo")}'),
    url: ff('@font-face{font-family:G3;src:url(x.woff) format("woff"),local("Tahoma")}'),
  };
  // 同一个 <style> 的六条文本读口必须给同一份原生写法
  const tp = document.createElement('style');
  tp.textContent = '@font-face{font-family:G4;src:local("Tahoma")}'
    + '.g{font-family:Tahoma, monospace}';
  document.head.appendChild(tp);
  const rg = document.createRange();
  rg.selectNodeContents(tp);
  const tpTexts = [tp.textContent, tp.innerHTML, tp.firstChild.data,
                   tp.firstChild.wholeText, rg.toString()];
  out.ffText = {
    texts: tpTexts,
    hasWj: tpTexts.some((s) => s.indexOf('⁠') >= 0),
    absent: tpTexts.some((s) => s.indexOf('__fp_absent__') >= 0),
  };
  tp.remove();

  // 补丁面不自曝：与 §1 同一套判据，但只覆盖字体这条链。
  const fts = Function.prototype.toString;
  const d = Object.getOwnPropertyDescriptor;
  const probe = (label, fn) => {
    const bad = [];
    if (typeof fn !== 'function') { out.patch[label] = 'absent'; return; }
    const src = fts.call(fn);
    if (src.indexOf('[native code]') < 0) bad.push('real source');
    if (src.indexOf('\n') < 0) bad.push('V8 single-line');
    const own = Object.getOwnPropertyNames(fn).join(',');
    if (own !== 'length,name' && own !== 'length,name,prototype')
      bad.push('own=' + own);
    if (String(fn) !== src) bad.push('String() != Function#toString');
    out.patch[label] = bad.join(' | ');
  };
  probe('setAttribute', Element.prototype.setAttribute);
  probe('getAttribute', Element.prototype.getAttribute);
  probe('fontFamily get', d(CSSStyleProperties.prototype, 'fontFamily').get);
  probe('fontFamily set', d(CSSStyleProperties.prototype, 'fontFamily').set);
  probe('cssText get', d(CSSStyleDeclaration.prototype, 'cssText').get);
  probe('insertRule', CSSStyleSheet.prototype.insertRule);
  probe('canvas font set', d(CanvasRenderingContext2D.prototype, 'font').set);
  probe('getComputedStyle', window.getComputedStyle);
  probe('FontFace', window.FontFace);
  probe('setHTMLUnsafe', Element.prototype.setHTMLUnsafe);
  probe('serializeToString', XMLSerializer.prototype.serializeToString);
  probe('getHTML', Element.prototype.getHTML);
  probe('CSSStyleValue#toString', CSSStyleValue.prototype.toString);
  probe('StylePropertyMap#set', StylePropertyMap.prototype.set);
  {
    const fd = Object.getOwnPropertyDescriptor(CSSFontFaceDescriptors.prototype, 'src');
    probe('FontFaceDescriptors#src get', fd && fd.get);
    probe('FontFaceDescriptors#src set', fd && fd.set);
  }
  probe('CharacterData#data get', d(CharacterData.prototype, 'data').get);
  probe('Text#wholeText get', d(Text.prototype, 'wholeText').get);
  probe('Node#textContent get', d(Node.prototype, 'textContent').get);
  probe('Range#toString', Range.prototype.toString);

  // 影子树 / @import / setHTMLUnsafe / XMLSerializer：前一轮只扫文档样式表，
  // 这四条通道都原样命中宿主字体。
  const ms = (root, cls) => {
    const x = document.createElement('span');
    x.className = cls; x.textContent = T;
    x.style.cssText = 'display:inline-block;white-space:pre;margin:0;font-size:72px';
    root.appendChild(x);
    const v = +x.getBoundingClientRect().width.toFixed(3);
    x.remove(); return v;
  };
  const host = document.createElement('div');
  document.body.appendChild(host);
  const sr = host.attachShadow({mode: 'open'});
  const ss = document.createElement('style');
  ss.textContent = '.fw-sh{font-family:Tahoma, monospace}';
  sr.appendChild(ss);
  out.shadowStyle = ms(sr, 'fw-sh');
  const acs = new CSSStyleSheet();
  acs.replaceSync('.fw-sc{font-family:Tahoma, monospace}');
  sr.adoptedStyleSheets = [acs];
  out.shadowAdopted = ms(sr, 'fw-sc');
  // setHTMLUnsafe：Element 与 ShadowRoot 两个归属，且不经任何已包 setter
  const uh = document.createElement('div');
  document.body.appendChild(uh);
  uh.setHTMLUnsafe('<style>.fw-uh{font-family:Tahoma, monospace}</style>' +
                   '<span class="fw-ua" style="font-family:Tahoma, monospace">' + T + '</span>');
  out.unsafeStyle = ms(uh, 'fw-uh');
  const ua = uh.querySelector('.fw-ua');
  ua.style.cssText += ';display:inline-block;white-space:pre;margin:0;font-size:72px';
  out.unsafeAttr = +ua.getBoundingClientRect().width.toFixed(3);
  const usr = document.createElement('div');
  document.body.appendChild(usr);
  const uss = usr.attachShadow({mode: 'open'});
  uss.setHTMLUnsafe('<style>.fw-us{font-family:Tahoma, monospace}</style>');
  out.unsafeShadow = ms(uss, 'fw-us');

  // 序列化出口：XMLSerializer 与 getHTML 都不走 innerHTML / getAttribute
  // 那几条包装。
  out.xmlWj = new XMLSerializer().serializeToString(
    document.getElementById('fp-p')).indexOf('⁠') >= 0;
  const gh = document.getElementById('fp-p');
  const ghBox = document.createElement('div');
  ghBox.appendChild(gh.cloneNode(true));
  out.getHTMLWj = ghBox.getHTML().indexOf('⁠') >= 0;

  // Typed OM：computedStyleMap / attributeStyleMap 两条出口都绕开
  // CSSStyleDeclaration（probe_csm / probe_asm）。fp-p 的字体由上面写成
  // `Tahoma, serif`，但它的字号仍是默认 16px——比较「读回 === 原生值」
  // 而不是拿宽度比基线。
  const fpp = document.getElementById('fp-p');
  const show = (v) => (Array.isArray(v) ? v.map(String) : String(v));
  out.typedRead = {
    computedFam: String(fpp.computedStyleMap().get('font-family')),
    computedAll: show(fpp.computedStyleMap().getAll('font-family')),
    attrFam: String(fpp.attributeStyleMap.get('font-family')),
    parseFam: String(CSSStyleValue.parse('font-family', 'Tahoma, serif')),
  };
  const typedEntry = (prop, val) => {
    const d = document.createElement('span');
    d.id = 'fp-typed';
    d.textContent = T;
    d.style.cssText = 'display:inline-block;white-space:pre;margin:0;font-size:72px';
    document.body.appendChild(d);
    let err = null;
    try { d.attributeStyleMap.set(prop, val); } catch (e) { err = String(e); }
    const v = +d.getBoundingClientRect().width.toFixed(3);
    const attr = d.getAttribute('style') || '';
    d.remove();
    return {w: v, wj: attr.indexOf('⁠') >= 0, err};
  };
  // 行内布局宽（不是 canvas measureText 宽）由 monospace 定基线——
  // typedEntry 量的是元素盒宽，两者差几个千分位，不能混用。
  const monoSpan = (() => {
    const d = document.createElement('span');
    d.textContent = T;
    d.style.cssText = 'display:inline-block;white-space:pre;margin:0;' +
      'font-size:72px;font-family:monospace';
    document.body.appendChild(d);
    const v = +d.getBoundingClientRect().width.toFixed(3);
    d.remove();
    return v;
  })();
  out.spanBase = monoSpan;
  out.typedWrite = {
    string: typedEntry('font-family', 'Tahoma, monospace'),
    shorthand: typedEntry('font', '72px Tahoma, monospace'),
    list: typedEntry('font-family', ['Tahoma', 'monospace']),
    parsed: typedEntry('font-family', CSSStyleValue.parse('font-family', 'Tahoma, monospace')),
  };
  // @import 链：门禁有服务端，两层都能真验。第一层由 <style> 自己
  // @import，第二层再嵌一层——要等引擎把整棵树装完，否则量到的是空规则。
  const st = document.getElementById('fp-s');
  const impRoot = st.sheet && st.sheet.cssRules[0];
  const impLeaf = impRoot && impRoot.styleSheet && impRoot.styleSheet.cssRules[0];
  for (let i = 0; i < 400; i++) {
    if (impLeaf && impLeaf.styleSheet && impLeaf.styleSheet.cssRules.length) break;
    await new Promise((res) => setTimeout(res, 5));
    if (i === 399) break;
  }
  const impRule1 = impRoot && impRoot.styleSheet && impRoot.styleSheet.cssRules[1];
  const impRule2 = impLeaf && impLeaf.styleSheet && impLeaf.styleSheet.cssRules[0];
  out.imp = {
    loaded1: !!(impRule1 && impRule1.style),
    loaded2: !!(impRule2 && impRule2.style),
    rule1: impRule1 && impRule1.style ? impRule1.style.fontFamily : null,
    rule2: impRule2 && impRule2.style ? impRule2.style.fontFamily : null,
    text: impLeaf && impLeaf.cssText,
    w1: null, w2: null,
  };
  const impw = (cls) => {
    const d = document.createElement('span');
    d.className = cls; d.textContent = T;
    d.style.cssText = 'display:inline-block;white-space:pre;margin:0;font-size:72px';
    document.body.appendChild(d);
    const v = +d.getBoundingClientRect().width.toFixed(3);
    d.remove(); return v;
  };
  if (out.imp.loaded1) out.imp.w1 = impw('fw-imp1');
  if (out.imp.loaded2) out.imp.w2 = impw('fw-imp2');

  // 封锁表的差分编码：页面里按同一套规则解一遍，与 Python 侧逐条对拍。
  // 只验宽度会漏掉「表缩水但恰好还是把 Tahoma 封住了」这种退化。
  out.dec = (() => {
    const enc = args && args.enc;
    if (typeof enc !== 'string' || !enc) return {n: 0, same: false};
    const t0 = performance.now();
    const outArr = []; const lines = enc.split('\n'); let prev = '';
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (line.length < 3) continue;
      const k = parseInt(line.slice(0, 2), 36);
      if (!(k >= 0) || k > prev.length) { outArr.length = 0; break; }
      const raw = line.slice(2); let suf = '';
      for (let j = 0; j < raw.length; j++) {
        const ch = raw.charAt(j);
        if (ch === '\\' && j + 1 < raw.length) {
          const nx = raw.charAt(++j); suf += (nx === 'n') ? '\n' : nx;
        } else suf += ch;
      }
      prev = prev.slice(0, k) + suf; outArr.push(prev);
    }
    return {n: outArr.length, ms: +(performance.now() - t0).toFixed(1),
            sample: outArr.slice(0, 2).concat(outArr.slice(-2))};
  })();
  return out;
}"""

# Worker 侧同理。BOOT 由内核拼在 Worker 源码前，所以这里发的是一条普通
# Worker，读的就是真实安装后的全局。
FONT_WORKER_JS = r"""() => new Promise((resolve) => {
  const body = 'const T = "mmmmmmmmmmlli1|WQ@";'
    + 'const c = new OffscreenCanvas(10, 10).getContext("2d");'
    + 'const w = (f) => { c.font = "72px " + f; return +c.measureText(T).width.toFixed(3); };'
    + 'const out = {blocked: {}, allow: {}, patch: {}};'
    + 'out.base = w("monospace");'
    + 'for (const n of ["Tahoma", "Bodoni 72"]) out.blocked[n] = w(n + ", monospace");'
    + 'out.allow = {Menlo: w("Menlo, monospace")};'
    + 'c.font = "bold 16px Tahoma, serif"; out.cvRead = c.font;'
    + 'const d = Object.getOwnPropertyDescriptor;'
    + 'const fts = Function.prototype.toString;'
    + 'const probe = (label, fn) => { const bad = [];'
    + '  if (typeof fn !== "function") { out.patch[label] = "absent"; return; }'
    + '  const src = fts.call(fn);'
    + '  if (src.indexOf("[native code]") < 0) bad.push("real source");'
    + '  if (src.indexOf("\\n") < 0) bad.push("V8 single-line");'
    + '  const own = Object.getOwnPropertyNames(fn).join(",");'
    + '  if (own !== "length,name" && own !== "length,name,prototype") bad.push("own=" + own);'
    + '  out.patch[label] = bad.join(" | "); };'
    + 'probe("canvas font get", d(OffscreenCanvasRenderingContext2D.prototype, "font").get);'
    + 'probe("canvas font set", d(OffscreenCanvasRenderingContext2D.prototype, "font").set);'
    + 'probe("FontFace", self.FontFace);'
    + 'const t = (n) => new Promise((res) => { try {'
    + '  const f = new FontFace("fp_q", \'local("\' + n + \'")\');'
    + '  f.load().then(() => res("loaded"), (e) => res(e.name));'
    + '} catch (e) { res("ERR"); } });'
    + 'Promise.all([t("Tahoma"), t("Menlo")]).then((r) => {'
    + '  out.ff = {blocked: r[0], allowed: r[1]}; postMessage(out); });';
  const w = new Worker(URL.createObjectURL(
    new Blob([body], {type: 'text/javascript'})));
  const t = setTimeout(() => { w.terminate(); resolve({err: 'worker timeout'}); },
                       8000);
  w.onmessage = (e) => { clearTimeout(t); resolve(e.data); };
  w.onerror = (e) => { clearTimeout(t); resolve({err: String(e.message || e)}); };
})"""

SURFACE_JS = r"""() => {
  const out = {items: {}, bad: []};
  const fts = Function.prototype.toString;
  const d = Object.getOwnPropertyDescriptor;
  const probe = (label, fn, expLen, expName) => {
    if (typeof fn !== 'function') { out.items[label] = {absent: true}; return; }
    const src = fts.call(fn);
    const own = Object.getOwnPropertyNames(fn);
    const bad = [];
    if (src.indexOf('[native code]') < 0) bad.push('real source: ' + src.slice(0, 60));
    if (src.indexOf('\n') < 0) bad.push('V8 single-line');
    if (own.indexOf('toString') >= 0) bad.push('own toString');
    if (own.join(',') !== 'length,name') bad.push('own=' + own.join(','));
    if (typeof expLen === 'number' && fn.length !== expLen)
      bad.push('length ' + fn.length + ' != ' + expLen);
    if (expName && fn.name !== expName) bad.push('name "' + fn.name + '" != ' + expName);
    if (String(fn) !== src) bad.push('String() != Function#toString');
    out.items[label] = {src: src.slice(0, 40), len: fn.length, name: fn.name};
    if (bad.length) out.bad.push(label + ': ' + bad.join(' | '));
  };

  probe('getComputedStyle', window.getComputedStyle, 1, 'getComputedStyle');
  probe('webdriver', d(Navigator.prototype, 'webdriver').get, 0, 'get webdriver');
  if (d(Navigator.prototype, 'platform'))
    probe('platform', d(Navigator.prototype, 'platform').get, 0, 'get platform');
  probe('maxTouchPoints', d(Navigator.prototype, 'maxTouchPoints').get, 0,
        'get maxTouchPoints');
  probe('screenX', d(window, 'screenX').get, 0, 'get screenX');
  probe('screenY', d(window, 'screenY').get, 0, 'get screenY');
  probe('outerWidth', d(window, 'outerWidth').get, 0, 'get outerWidth');
  probe('outerHeight', d(window, 'outerHeight').get, 0, 'get outerHeight');
  probe('orientation', d(window, 'orientation').get, 0, 'get orientation');
  probe('soType', d(ScreenOrientation.prototype, 'type').get, 0, 'get type');
  probe('soAngle', d(ScreenOrientation.prototype, 'angle').get, 0, 'get angle');
  probe('CSS.supports', CSS.supports, 1, 'supports');
  probe('toString', fts, 0, 'toString');
  if (typeof StorageManager !== 'undefined' && StorageManager.prototype.estimate)
    probe('estimate', StorageManager.prototype.estimate, 0, 'estimate');
  if (typeof SpeechSynthesis !== 'undefined' &&
      d(SpeechSynthesis.prototype, 'getVoices'))
    probe('getVoices', d(SpeechSynthesis.prototype, 'getVoices').value, 0,
          'getVoices');
  if (window.DeviceOrientationEvent) {
    const P = DeviceOrientationEvent.prototype;
    probe('initOri', P.initDeviceOrientationEvent, 0, 'initDeviceOrientationEvent');
    probe('reqPerm', DeviceOrientationEvent.requestPermission, 0, 'requestPermission');
    const cd = d(P, 'webkitCompassHeading');
    if (cd) probe('get compassHeading', cd.get, 0, 'get webkitCompassHeading');
    const ev = document.createEvent('DeviceOrientationEvent');
    ev.initDeviceOrientationEvent('deviceorientation', true, true, 1, 2, 3, 45, 10);
    out.compass = {h: ev.webkitCompassHeading, a: ev.webkitCompassAccuracy,
                   own: Object.getOwnPropertyNames(ev)};
    if (out.compass.own.join(',') !== 'isTrusted')
      out.bad.push('DeviceOrientationEvent instance own=' + out.compass.own.join(','));
  }
  if (d(window, 'ondeviceorientation'))
    probe('get ondeviceorientation', d(window, 'ondeviceorientation').get, 0,
          'get ondeviceorientation');
  if (d(window, 'ongesturestart'))
    probe('get ongesturestart', d(window, 'ongesturestart').get, 0,
          'get ongesturestart');
  const td = d(CSSStyleDeclaration.prototype, 'webkitTouchCallout');
  if (td) {
    probe('get webkitTouchCallout', td.get, 0, 'get webkitTouchCallout');
    probe('getPropertyValue', CSSStyleDeclaration.prototype.getPropertyValue, 1,
          'getPropertyValue');
    probe('setProperty', CSSStyleDeclaration.prototype.setProperty, 2, 'setProperty');
    probe('removeProperty', CSSStyleDeclaration.prototype.removeProperty, 1,
          'removeProperty');
    probe('get cssText', d(CSSStyleDeclaration.prototype, 'cssText').get, 0,
          'get cssText');
  }

  // Worker 形状
  const W = window.Worker;
  const wd = d(window, 'Worker');
  out.worker = {
    src: fts.call(W), own: Object.getOwnPropertyNames(W),
    len: W.length, name: W.name,
    desc: wd ? [wd.writable, wd.enumerable, wd.configurable] : null,
    protoOwn: W.prototype ? Object.getOwnPropertyNames(W.prototype) : null,
    ctorIsW: !!(W.prototype && W.prototype.constructor === W),
    chain: (function () {
      const names = []; let p = W.prototype;
      while (p) { const c = d(p, 'constructor');
                  names.push(c && c.value ? c.value.name : '<anon>');
                  p = Object.getPrototypeOf(p); }
      return names; })(),
    newThrows: (function () { try { new (Object.create(W))(); return false; }
                             catch (e) { return e.constructor.name; } })(),
  };
  if (out.worker.own.join(',') !== 'length,name,prototype')
    out.bad.push('Worker own=' + out.worker.own.join(','));
  if (out.worker.len !== 1) out.bad.push('Worker.length=' + out.worker.len);
  if (!out.worker.ctorIsW) out.bad.push('Worker.prototype.constructor !== Worker');
  if (out.worker.chain.join('>') !== 'Worker>EventTarget>Object')
    out.bad.push('Worker chain=' + out.worker.chain.join('>'));
  if (out.worker.newThrows !== 'TypeError')
    out.bad.push('new Object.create(Worker) did not throw TypeError');
  if (out.worker.src.indexOf('\n') < 0)
    out.bad.push('Worker source is V8 single-line');

  // 全局泄漏面
  out.globals = Object.getOwnPropertyNames(window).filter(
    (n) => /^(__|fpwb|wk)/i.test(n));

  // safe-area 自洽（camelCase 与 CSS 名必须同值）
  const el = document.createElement('div');
  el.setAttribute('style', 'padding-bottom: env(safe-area-inset-bottom)');
  document.body.appendChild(el);
  const cs = getComputedStyle(el);
  out.safeArea = {camel: cs.paddingBottom,
                  dashed: cs.getPropertyValue('padding-bottom')};
  if (out.safeArea.camel !== out.safeArea.dashed)
    out.bad.push('safe-area ' + out.safeArea.camel + ' != ' + out.safeArea.dashed);
  el.remove();

  // 跨 realm（phantom iframe 读主 realm 的补丁函数）
  const f = document.createElement('iframe');
  document.body.appendChild(f);
  const w = f.contentWindow;
  const sub = (fn) => w.Function.prototype.toString.call(fn);
  out.cross = {
    webdriver: sub(d(Navigator.prototype, 'webdriver').get),
    gcs: sub(window.getComputedStyle),
    worker: sub(window.Worker),
    subNative: sub(w.eval),
  };
  ['webdriver', 'gcs', 'worker', 'subNative'].forEach((k) => {
    if (out.cross[k].indexOf('[native code]') < 0)
      out.bad.push('crossRealm ' + k + ': ' + out.cross[k].slice(0, 60));
  });
  return out;
}"""

WORKER_JS = r"""() => new Promise((resolve, reject) => {
  const N = __NAMES__;
  const src = 'setTimeout(function () {'
    + ' var out = {}; var N = ' + JSON.stringify(N) + ';'
    + ' for (var i = 0; i < N.length; i++) { out[N[i]] = String(typeof self[N[i]]); }'
    + ' var est = StorageManager.prototype.estimate;'
    + ' out.estSrc = Function.prototype.toString.call(est);'
    + ' out.estOwn = Object.getOwnPropertyNames(est);'
    + ' out.estLen = est.length;'
    + ' out.platform = self.navigator.platform;'
    + ' var pd = Object.getOwnPropertyDescriptor(WorkerNavigator.prototype, "platform");'
    + ' out.platSrc = pd ? Function.prototype.toString.call(pd.get) : null;'
    + ' out.platOwn = pd ? Object.getOwnPropertyNames(pd.get) : null;'
    + ' navigator.storage.estimate().then(function (r) {'
    + '   out.quota = r.quota; out.usage = r.usage; postMessage(out);'
    + ' }).catch(function (e) { out.err = String(e); postMessage(out); });'
    + '}, 0);';
  try {
    const w = new Worker(URL.createObjectURL(new Blob([src])));
    const t = setTimeout(() => reject(new Error('worker timeout')), 12000);
    w.onmessage = (e) => { clearTimeout(t); resolve(e.data); };
    w.onerror = (e) => { clearTimeout(t); reject(new Error('worker error')); };
  } catch (e) { reject(e); }
})""".replace("__NAMES__", json.dumps(WORKER_NAMES))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/imp-l1.css":
            body, ctype = IMP_L1.encode(), "text/css; charset=utf-8"
        elif path == "/imp-l2.css":
            body, ctype = IMP_L2.encode(), "text/css; charset=utf-8"
        elif path in WORKER_FIXTURES:
            body, ctype = WORKER_FIXTURES[path]
        else:
            body, ctype = PAGE.encode(), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


async def run(device: str, desktop_mode: bool = False) -> int:
    from app.fingerprint_engine import create_fingerprint
    from app.launcher import LaunchManager
    from app.mobile_cdp_injector import derive_spec
    import app.mobile_fingerprints as mf

    lib = json.loads((REPO / "app/data/mobile_devices.json")
                     .read_text(encoding="utf-8"))
    rec = next((x for x in lib["devices"] if x["market_name"] == device), None)
    if rec is None:
        print(f"❌ 机型库里没有 {device!r}")
        return 2
    orig_pick = mf._pick_device
    mf._pick_device = lambda *a, **k: copy.deepcopy(rec)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/"

    cfg.ensure_dirs()
    db.init_db()
    fp = create_fingerprint("ios", "preset", "Apple", device_model=device,
                            desktop_mode=desktop_mode)
    fpd = fp["fingerprint"]
    screen = fpd["screen"]
    extra = fpd["mobileExtra"]
    spec = derive_spec(fpd, "ios", locale="zh-CN")
    exp_quota = int(spec.get("storageQuotaBytes") or 0)

    section(f"WebKit 内核门禁：{fp['manufacturer']} {fp['device_model']}")
    print(f"  系统/浏览器: {extra.get('osVersion')} / {extra.get('browser')}")
    print(f"  CSS 屏幕   : {screen['cssWidth']}x{screen['cssHeight']}"
          f" @{screen['devicePixelRatio']}")
    print(f"  首屏视口高 : {screen['cssViewportHeight']}")
    print(f"  安全区     : cover={spec.get('safeArea')} "
          f"no-cover={spec.get('safeAreaNoCover')}")
    print(f"  存储配额   : {exp_quota}")

    profile = {
        "id": "wk-verify", "name": "wk-verify", "kernel": "webkit",
        "target_os": "ios", "fingerprint": fp,
        "launch": {"headless": True, "geoip": False, "humanize": False,
                   "locale": "zh-CN", "timezone": "America/Los_Angeles",
                   "start_url": url},
        "proxy": None,
    }
    manager = LaunchManager()
    try:
        res = await manager.start(profile)
        section("启动结果")
        for key in ("kernel", "mobile_viewport", "mobile_dpr", "mobile_platform",
                    "mobile_max_touch", "engine"):
            print(f"  {key}: {res.get(key)}")
        check("内核字段是 webkit", res.get("kernel") == "webkit")
        check("engine 段是 webkit", res.get("engine") == "webkit")

        inst = manager.get_instance(profile["id"])
        page = inst.page
        await page.goto(url, wait_until="domcontentloaded", timeout=20000)
        surface = await page.evaluate(SURFACE_JS)

        section("1) 补丁面不自曝（Function#toString / 自有属性 / length / name）")
        for label, item in surface["items"].items():
            if item.get("absent"):
                print(f"  · {label}: 原生缺席（该补丁段未触发）")
                continue
            check(f"{label} → {item['src'][:28]}", True)
        check("补丁面无破绽（真实源码 / 自有 toString / V8 单行 / 长度 / 名字）",
              not surface["bad"], "\n       ".join(surface["bad"]))

        section("2) Worker 构造器形状")
        w = surface["worker"]
        check(f"Worker.length = {w['len']}", w["len"] == 1)
        check(f"Worker 自有属性 = {','.join(w['own'])}",
              w["own"] == ["length", "name", "prototype"])
        check(f"原型链 = {'>'.join(w['chain'])}",
              w["chain"] == ["Worker", "EventTarget", "Object"])
        check("Worker.prototype.constructor === Worker", w["ctorIsW"])
        check("原型成员表与原生一致",
              w["protoOwn"] == ["constructor", "onmessage", "onmessageerror",
                                "onerror", "terminate", "postMessage"],
              str(w["protoOwn"]))
        check("new (Object.create(Worker)) 抛 TypeError", w["newThrows"] == "TypeError")
        check("Worker 源码是 JSC 多行原生形态", "\n" in w["src"]
              and "[native code]" in w["src"], w["src"])

        section("3) 读数自洽")
        sa = surface["safeArea"]
        check(f"safe-area：paddingBottom={sa['camel']} 与 "
              f"getPropertyValue={sa['dashed']} 同值",
              sa["camel"] == sa["dashed"], str(sa))
        if "compass" in surface:
            c = surface["compass"]
            check(f"罗盘读数 {c['h']}/{c['a']}", c["h"] == 45 and c["a"] == 10)
            check("事件实例自有属性只有 isTrusted",
                  c["own"] == ["isTrusted"], str(c["own"]))

        section("4) 跨 realm（phantom iframe 的 Function#toString）")
        for k, v in surface["cross"].items():
            check(f"{k} 跨 realm 读作原生", "[native code]" in v, v)

        section("5) 全局面")
        check(f"无可疑全局 {surface['globals']}", not surface["globals"],
              str(surface["globals"]))

        section("6) Worker 作用域")
        wout = await page.evaluate(WORKER_JS)
        for n in ("Notification", "PushManager", "PushSubscription",
                  "PushSubscriptionOptions", "PressureObserver", "PressureRecord"):
            check(f"Worker 里 {n} 缺席", wout.get(n) == "undefined", str(wout.get(n)))
        check("Worker 里 StorageManager 仍在", wout.get("StorageManager") == "function")
        check("Worker 里 CacheStorage 仍在", wout.get("CacheStorage") == "function")
        check(f"Worker quota = {wout.get('quota')}（档案 {exp_quota}）",
              wout.get("quota") == exp_quota, str(wout.get("err")))
        check("Worker 里 estimate 读作 JSC 原生形态",
              "[native code]" in (wout.get("estSrc") or "")
              and "\n" in (wout.get("estSrc") or ""), str(wout.get("estSrc")))
        check("Worker 里 estimate 自有属性 = length,name",
              wout.get("estOwn") == ["length", "name"], str(wout.get("estOwn")))
        check("Worker 里 estimate.length = 0", wout.get("estLen") == 0)

        section("7) 页面与 Worker 的 quota 同值")
        page_quota = await page.evaluate(
            "() => navigator.storage.estimate().then((r) => r.quota)")
        check(f"页面 quota = {page_quota}", page_quota == exp_quota)
        check("页面 / Worker quota 一致", page_quota == wout.get("quota"))

        section("8) 身份面（F-241：platform / 语音列表）")
        # 移动形态（iPad UA）的真机 platform 是 "iPad"，桌面模式是 "MacIntel"。
        # 两者都必须与档案一致——「UA 是 iPad、platform 是 MacIntel」是一行判据。
        want_platform = str(spec.get("platform") or "")
        got_platform = await page.evaluate("() => navigator.platform")
        check(f"页面 platform = {got_platform}（档案 {want_platform}）",
              got_platform == want_platform, repr(got_platform))
        check(f"Worker platform = {wout.get('platform')}（档案 {want_platform}）",
              wout.get("platform") == want_platform, repr(wout.get("platform")))
        if want_platform != "MacIntel":
            check("platform 是补丁面（非原生 MacIntel）",
                  "[native code]" in (wout.get("platSrc") or "")
                  and "\n" in (wout.get("platSrc") or ""),
                  str(wout.get("platSrc")))
            check("Worker platform 自有属性 = length,name",
                  wout.get("platOwn") == ["length", "name"],
                  str(wout.get("platOwn")))
        # 语音列表：iOS 口径恒为空（F-45 / §14 排除表）。宿主 macOS 会在
        # ~200ms 后灌入 69 条，必须等到那之后仍为空才算数。
        voices = await page.evaluate(r"""async () => {
          await new Promise((r) => setTimeout(r, 1200));
          const v = speechSynthesis.getVoices();
          const gv = Object.getOwnPropertyDescriptor(
            SpeechSynthesis.prototype, 'getVoices');
          return {n: v.length, isArray: Array.isArray(v),
                  src: gv && gv.value ? Function.prototype.toString.call(gv.value) : null,
                  own: gv && gv.value ? Object.getOwnPropertyNames(gv.value) : null};
        }""")
        check(f"语音列表为空（宿主 macOS 有 69 条）→ {voices['n']}",
              voices["n"] == 0, str(voices))
        check("getVoices 返回数组", voices["isArray"] is True)
        check("getVoices 读作 JSC 原生形态",
              "[native code]" in (voices["src"] or "")
              and "\n" in (voices["src"] or ""), str(voices["src"]))
        check("getVoices 自有属性 = length,name",
              voices["own"] == ["length", "name"], str(voices["own"]))
        # F-241：BOOT 排在 Worker 首行之前（旧实现追加在末尾，首行同步读
        # 拿到的仍是宿主值）。三种源码形态：无序言 / 'use strict' 开头 /
        # 注释后 strict。前两者验值，三者都要验严格模式没被 BOOT 打掉。
        boot = await page.evaluate(r"""async () => {
          const run = (code) => new Promise((res) => {
            const w = new Worker(URL.createObjectURL(
              new Blob([code], {type: 'text/javascript'})));
            let out = null;
            w.onmessage = (e) => { out = e.data; };
            w.onerror = (e) => { out = {err: String(e.message || e)}; };
            setTimeout(() => { w.terminate(); res(out); }, 1200);
          });
          const sloppy = (n) => '(function(){try{' + n + '=1;return "sloppy";}'
            + 'catch(e){return "strict";}})()';
          return {
            plain: await run('self.postMessage({p: self.navigator.platform,'
              + ' m: ' + sloppy('__u1') + '});'),
            strict: await run("'use strict';\nself.postMessage({p: self.navigator.platform,"
              + ' m: ' + sloppy('__u2') + '});'),
            strictComment: await run('// banner\n/* lic */\n\'use strict\';\n'
              + 'self.postMessage({p: self.navigator.platform, m: '
              + sloppy('__u3') + '});'),
          };
        }""")
        check("Worker 首行同步读到 platform（无序言）",
              boot["plain"].get("p") == want_platform, str(boot["plain"]))
        check("Worker 首行同步读到 platform（'use strict' 开头）",
              boot["strict"].get("p") == want_platform, str(boot["strict"]))
        check("'use strict' 仍生效（BOOT 未打掉严格模式）",
              boot["strict"].get("m") == "strict", str(boot["strict"]))
        check("注释后的 'use strict' 仍生效",
              boot["strictComment"].get("m") == "strict"
              and boot["strictComment"].get("p") == want_platform,
              str(boot["strictComment"]))
        check("无序言时仍是宽松模式（未被误加 strict）",
              boot["plain"].get("m") == "sloppy", str(boot["plain"]))

        section("9) http(s)/模块 Worker 的引导面（F-243）")
        # 页面侧包装把 Worker 改道 blob 引导。改道之后必须仍满足：
        #   · location 是真 URL（不是 blob:）；
        #   · 相对 URL 按真 URL 解析（importScripts / fetch / Request /
        #     嵌套 Worker 四条入口）；
        #   · 模块 Worker 能跑，依赖先于模块体就看到补丁平台；
        #   · 影子面读作 JSC 原生、Worker 形状不变、Worker 全局不多东西。
        wres = await page.evaluate(
            W_WORKER_RUN, {"url": "/wy-w.js", "type": None})
        cw = wres.get("msg") or {}
        check(f"经典 http Worker 可用 {wres.get('onerror') or ''}",
              bool(cw), str(wres))
        if cw:
            base = f"http://127.0.0.1:{port}/wy-w.js"
            check(f"Worker location.href = {cw.get('href')}", cw.get("href") == base,
                  repr(cw.get("href")))
            check(f"Worker location 不是 blob: → {cw.get('str')}",
                  cw.get("str") == base and cw.get("origin") == f"http://127.0.0.1:{port}",
                  repr(cw.get("str")))
            check(f"Worker platform = {cw.get('plat')}（档案 {want_platform}）",
                  cw.get("plat") == want_platform, repr(cw.get("plat")))
            check(f"Worker 全局无泄漏 {cw.get('leak')}", cw.get("leak") == [],
                  str(cw.get("leak")))
            check(f"importScripts 相对解析 → {cw.get('relImport')}",
                  cw.get("relImport") == "ok", str(cw.get("relImport")))
            check(f"fetch 相对解析 → {cw.get('relFetch')}", cw.get("relFetch") == "ok")
            check(f"new Request 相对解析 → {cw.get('reqFetch')}",
                  cw.get("reqFetch") == "ok")
            check(f"Request.url 解析为真 URL → {cw.get('reqUrl')}",
                  cw.get("reqUrl") == f"http://127.0.0.1:{port}/wy-data.json",
                  repr(cw.get("reqUrl")))
            for label, key in (("importScripts", "isTostr"), ("fetch", "fTostr"),
                               ("Worker", "wTostr"), ("location href getter", "locGetter")):
                src = cw.get(key) or ""
                check(f"Worker 里 {label} 读作 JSC 原生",
                      "[native code]" in src and "\n" in src, repr(src[:60]))
            check(f"Worker.length = {cw.get('wLen')}", cw.get("wLen") == 1)
            check("Worker.prototype.constructor === Worker", cw.get("wCtor") is True)
            ch = cw.get("child") or {}
            check(f"嵌套 Worker 的 location 是真 URL → {ch.get('href')}",
                  ch.get("href") == f"http://127.0.0.1:{port}/wy-child.js", str(ch))
            check(f"嵌套 Worker 也补丁 platform → {ch.get('plat')}",
                  ch.get("plat") == want_platform, str(ch))
            check(f"嵌套 Worker 也补丁作用域（quota 同页面 → "
                  f"{ch.get('leak')}）", ch.get("leak") == [], str(ch))
            cm = cw.get("childMod") or {}
            check(f"嵌套模块 Worker 的 location/meta 是真 URL → {cm.get('href')}",
                  cm.get("href") == f"http://127.0.0.1:{port}/wy-cm.js"
                  and cm.get("meta") == cm.get("href"), str(cm))
            check(f"嵌套模块 Worker 也补丁 platform → {cm.get('plat')}",
                  cm.get("plat") == want_platform, str(cm))
        mres = await page.evaluate(
            W_WORKER_RUN, {"url": "/wy-m.js", "type": "module"})
        mw = mres.get("msg") or {}
        check(f"模块 Worker 可用 {mres.get('onerror') or ''}",
              bool(mw), str(mres))
        if mw:
            mb = f"http://127.0.0.1:{port}/wy-m.js"
            check(f"模块 Worker location.href = {mw.get('href')}",
                  mw.get("href") == mb, repr(mw.get("href")))
            check(f"模块 Worker import.meta.url = {mw.get('meta')}",
                  mw.get("meta") == mb, repr(mw.get("meta")))
            check(f"模块 Worker 静态依赖装载 → {mw.get('marker')}",
                  mw.get("marker") == "dep-ok", str(mw.get("marker")))
            check(f"模块 Worker 动态 import → {mw.get('dyn')}",
                  mw.get("dyn") == "dyn-ok", str(mw.get("dyn")))
            check(f"模块 Worker platform = {mw.get('plat')}",
                  mw.get("plat") == want_platform, repr(mw.get("plat")))
            check(f"模块依赖先于模块体看到补丁 platform → {mw.get('depPlat')}",
                  mw.get("depPlat") == want_platform, str(mw.get("depPlat")))
            check(f"模块依赖里 location 也是真 URL → {mw.get('depLoc')}",
                  mw.get("depLoc") == mb, str(mw.get("depLoc")))
            check(f"模块 Worker 全局无泄漏（含依赖写入）",
                  [n for n in (mw.get("leak") or []) if n != "__wyDepPlat"
                   and n != "__wyDepLoc"] == [], str(mw.get("leak")))

        section("10) 事件处理属性（F-244：ondeviceorientation / ongesture*）")
        # 真机上这几个名是 window 自有访问器；补丁版必须逐项对齐原生
        # `onhashchange`（同一套操作序列，同名属性唯一的不同是名字本身）。
        # 旧实现把值存进 `this.__onxxx`，一行 getOwnPropertyNames 就露。
        #
        # `onorientationchange` 也算进来：它原生就有、可枚举，内核不碰
        # （g56/g57 实测）。放进来是为了抓「被我们误改成另一套形状」。
        HANDLERS = ["ondeviceorientation", "ondevicemotion",
                    "ongesturestart", "ongesturechange", "ongestureend",
                    "onorientationchange"]
        hs = await page.evaluate(HANDLER_JS, {"names": HANDLERS})
        check(f"{len(HANDLERS)} 个处理器名都在 window 自身上 {hs.get('own')}",
              hs.get("own") == HANDLERS, str(hs.get("own")))
        # 只有 `ongesture*` 不进 Object.keys：它们带 `[NotEnumerable]`
        # （DOMWindow.idl:113-115）。旧断言要求五个全在，等于把真机的
        # 可枚举性写反了——这一条与内核里 `enumerable: true` 的错误正好
        # 互为印证，所以一起改。
        want_keys = [n for n in HANDLERS if not n.startswith("ongesture")]
        check(f"Object.keys(window) 里的处理器名 = {want_keys}",
              hs.get("keys") == want_keys, str(hs.get("keys")))
        check(f"window 上无 __ 影子属性 {hs.get('leaks')}", hs.get("leaks") == [],
              str(hs.get("leaks")))
        check("描述子是访问器：可配置 / length 0 / name 'get X'",
              not hs.get("badDesc"), "\n       ".join(hs.get("badDesc") or []))
        check("可枚举性按 IDL（device* / orientationchange true，gesture* false）",
              not hs.get("badEnum"), "\n       ".join(hs.get("badEnum") or []))
        # 内核不碰但 IDL 标了 [NotEnumerable] 的一族（GlobalEventHandlers.idl:113-121）。
        check(f"touch / mouseforce 一系仍是 [NotEnumerable] {hs.get('nonenumNative')}",
              not hs.get("nonenumNative"),
              "\n       ".join(hs.get("nonenumNative") or []))
        check("get/set 读作 JSC 原生形态", not hs.get("badSrc"),
              "\n       ".join(hs.get("badSrc") or []))
        for label, ok, detail in hs["per"]:
            check(f"{label}", ok, detail)
        for label, ok, detail in hs["pinned"]:
            check(f"{label}", ok, detail)

        section("11) 字体封堵（宿主字体不出现在任何测量通道）")
        # 封锁表的差分编码先对拍：Python 侧编码、页面里解码，两边逐条一致
        # 才算这张表真的落到了页面上（不然宽度断言仍可能过，只是表的规模
        # 悄悄缩了）。
        from app.kernels import webkit_kernel as _wk
        _names = sorted(_wk._font_block_payload(spec))
        _enc = _wk._font_block_encoded(spec)
        font = await page.evaluate(FONT_JS, {"enc": _enc})
        # 判据用「宽度」而不是族名：宿主有、真机没有的族（Tahoma / Krungthep /
        # Luminari）在未打补丁时量出各自字形宽，打了补丁后回退到后备族，
        # 宽度必须与 monospace 基线相同。声明表内的族（Menlo / Helvetica）
        # 必须保持各自宽度——把真机也有的字体一并封掉就是另一种穿帮。
        base = font["base"]
        for name in ("Tahoma", "Krungthep", "Luminari"):
            got = font["blocked"][name]
            check(f"canvas 封堵 {name}：{got} = 基线 {base}",
                  abs(got - base) < 0.01, str(font["blocked"]))
        for name in ("Menlo", "Helvetica"):
            got = font["allow"][name]
            check(f"canvas 放行 {name}：{got} ≠ 基线 {base}",
                  abs(got - base) > 0.01, str(font["allow"]))
        # 读出口必须与原生逐字相同：族名、简写、cssText、style 属性。
        check(f"canvas.font 读回 {font['cvRead']!r}",
              font["cvRead"] == "bold 16px Tahoma, serif", repr(font["cvRead"]))
        check(f"style.fontFamily 读回 {font['famRead']!r}",
              font["famRead"] == "Tahoma, serif", repr(font["famRead"]))
        check(f"style.cssText 读回 {font['cssRead']!r}",
              font["cssRead"] == "color: red; font-family: Tahoma, serif;",
              repr(font["cssRead"]))
        check(f"getAttribute('style') 读回 {font['attrRead']!r}",
              font["attrRead"] == "color: red; font-family: Tahoma, serif;",
              repr(font["attrRead"]))
        check(f"innerHTML 写入后同步测量已封堵：{font['innerHTMLSync']}",
              abs(font["innerHTMLSync"] - base) < 0.01, str(font["innerHTMLSync"]))
        check(f"样式表规则族名读回 {font['rule']['fam']!r}",
              font["rule"]["fam"] == "Tahoma, monospace", str(font["rule"]))
        check(f"CSSRule.cssText 读回 {font['rule']['text']!r}",
              font["rule"]["text"] == ".fp-q { font-family: Tahoma, monospace; }",
              str(font["rule"]))
        # 已入树的 <style> 再灌正文：每条写入口都要在同一任务里被封住。
        # 裸引擎这六条全是 902.5（probe110）。
        for k, v in font["styleWrite"].items():
            check(f"<style> {k} 写入后同步测量：{v} = 基线 {base}",
                  abs(v - base) < 0.01, str(font["styleWrite"]))
        # 影子树里的样式表、声明式 shadow DOM 与 setHTMLUnsafe：这三条都
        # 绕开 document.styleSheets（probe_shadow / probe_decl2 / probe_unsafe2）。
        for label, key in (("shadow root <style>", "shadowStyle"),
                           ("shadow 构造式样式表", "shadowAdopted"),
                           ("setHTMLUnsafe 的 <style>", "unsafeStyle"),
                           ("setHTMLUnsafe 的 style 属性", "unsafeAttr"),
                           ("ShadowRoot#setHTMLUnsafe", "unsafeShadow")):
            got = font.get(key)
            check(f"{label}同步测量：{got} = 基线 {base}",
                  isinstance(got, (int, float)) and abs(got - base) < 0.01, str(got))
        check("XMLSerializer 序列化不含 U+2060",
              font.get("xmlWj") is False, str(font.get("xmlWj")))
        check("getHTML 序列化不含 U+2060",
              font.get("getHTMLWj") is False, str(font.get("getHTMLWj")))
        # Typed OM：读回要与原生逐字相同，写入口要在同一任务里被封住。
        typed = font.get("typedRead") or {}
        check(f"computedStyleMap 族名读回 {typed.get('computedFam')!r}",
              typed.get("computedFam") == "Tahoma, serif", str(typed))
        check(f"computedStyleMap getAll 读回 {typed.get('computedAll')!r}",
              typed.get("computedAll") == ["Tahoma, serif"], str(typed))
        check(f"attributeStyleMap 族名读回 {typed.get('attrFam')!r}",
              typed.get("attrFam") == "Tahoma, serif", str(typed))
        check(f"CSSStyleValue.parse 读回 {typed.get('parseFam')!r}",
              typed.get("parseFam") == "Tahoma, serif", str(typed))
        for k, v in (font.get("typedWrite") or {}).items():
            ok = (isinstance(v.get("w"), (int, float))
                  and abs(v["w"] - font["spanBase"]) < 0.01 and v.get("wj") is False
                  and not v.get("err"))
            check(f"attributeStyleMap.set({k}) 封堵：{v.get('w')} = 行内基线 {font['spanBase']}",
                  ok, str(v))
        # @import：两层都要装上，且规则与测量双证（probe_import 的临时验证
        # 落进门禁）。
        imp = font.get("imp") or {}
        check("@import 两层都已装载", imp.get("loaded1") and imp.get("loaded2"), str(imp))
        check(f"@import 第一层规则族名读回 {imp.get('rule1')!r}",
              imp.get("rule1") == "Tahoma, monospace", str(imp))
        check(f"@import 第二层规则族名读回 {imp.get('rule2')!r}",
              imp.get("rule2") == "Tahoma, monospace", str(imp))
        for level in (1, 2):
            got = imp.get(f"w{level}")
            check(f"@import 第{level}层测量：{got} = 行内基线 {font['spanBase']}",
                  isinstance(got, (int, float))
                  and abs(got - font["spanBase"]) < 0.01, str(imp))
        # 封锁表编码：条数与首尾样本都要对上（n 相同但内容漂移的退化能抓到）。
        dec = font.get("dec") or {}
        want_sample = _names[:2] + _names[-2:]
        check(f"封锁表解码条数 {dec.get('n')} = 原表 {len(_names)}",
              dec.get("n") == len(_names), str(dec))
        check(f"封锁表解码样本 {dec.get('sample')!r}",
              dec.get("sample") == want_sample,
              f"want {want_sample!r} got {dec.get('sample')!r}")
        # 编码体积不得回涨：明文紧凑 JSON 88,925 B；差分后应显著更小。
        check(f"封锁表编码体积 {len(_enc)} B < 60,000 B（明文 88,925）",
              len(_enc) < 60000, str(len(_enc)))
        check(f"FontFace(local) 宿主族失败 → {font['ff']['blocked']}",
              font["ff"]["blocked"] == "NetworkError", str(font["ff"]))
        check(f"FontFace(local) 声明表族可用 → {font['ff']['allowed']}",
              font["ff"]["allowed"] == "loaded", str(font["ff"]))
        check("序列化面不含 U+2060", font["leakWj"] is False, str(font["leakWj"]))
        # @font-face 的 local()：原生写法逐字读回、face 照样解析不到。
        fs_ = font.get("ffSrc") or {}
        want_src = {
            "one": ('local("Tahoma")',
                    '@font-face { font-family: G1; src: local("Tahoma"); }',
                    '@font-face{font-family:G1;src:local("Tahoma")}'),
            "mixed": ('local("Tahoma"), local("Menlo")',
                      '@font-face { font-family: G2; src: local("Tahoma"), local("Menlo"); }',
                      '@font-face{font-family:G2;src:local("Tahoma"),local("Menlo")}'),
            "url": ('url("x.woff") format("woff"), local("Tahoma")',
                    None,
                    '@font-face{font-family:G3;src:url(x.woff) format("woff"),local("Tahoma")}'),
        }
        for key, (src, ctxt, text) in want_src.items():
            got = fs_.get(key) or {}
            check(f"@font-face src({key}) 读回 {got.get('src')!r}", got.get("src") == src, str(got))
            check(f"@font-face src({key}) 属性与 getPropertyValue 一致",
                  got.get("attr") == src, str(got))
            if ctxt:
                check(f"@font-face src({key}) cssText 读回 {got.get('cssText')!r}",
                      got.get("cssText") == ctxt, str(got))
            check(f"@font-face src({key}) 文本读回 {got.get('text')!r}",
                  got.get("text") == text and got.get("dom") == text, str(got))
        # 只有被封锁的 local()：face 解析不到，宽度回到基线；带放行族/url() 的
        # 那条源照常往后走。两条都是 canvas 量宽，基线用 canvas 的 monospace。
        check(f"全封锁 local() 的 face 量回基线 {fs_.get('one', {}).get('w')}",
              isinstance(fs_.get("one", {}).get("w"), (int, float))
              and abs(fs_["one"]["w"] - base) < 0.01, str(fs_.get("one")))
        check(f"封锁+放行 local() 走到 Menlo {fs_.get('mixed', {}).get('w')}",
              isinstance(fs_.get("mixed", {}).get("w"), (int, float))
              and abs(fs_["mixed"]["w"] - base) > 0.01, str(fs_.get("mixed")))
        ft = font.get("ffText") or {}
        texts = ft.get("texts") or []
        check("同一 <style> 的 textContent/innerHTML/data/wholeText/Range 一致",
              len(texts) == 5 and len(set(texts)) == 1, str(ft))
        check("文本读口不含 U+2060", ft.get("hasWj") is False, str(ft))
        check("文本读口不含占位名 __fp_absent__", ft.get("absent") is False, str(ft))
        for label, bad in font["patch"].items():
            check(f"字体补丁面 {label} 不自曝", not bad, str(bad))
        # Worker 作用域的 OffscreenCanvas 与 FontFace 是另一份全局，
        # 页面上的安装一个都继承不到（F-242）。
        wf = await page.evaluate(FONT_WORKER_JS)
        if wf.get("err"):
            check("Worker 字体通道可用", False, str(wf))
        else:
            for name in ("Tahoma", "Bodoni 72"):
                check(f"Worker 封堵 {name}：{wf['blocked'].get(name)} = 基线 {wf['base']}",
                      abs((wf["blocked"].get(name) or -1) - wf["base"]) < 0.01,
                      str(wf["blocked"]))
            check(f"Worker 放行 Menlo：{wf['allow'].get('Menlo')} ≠ 基线 {wf['base']}",
                  abs((wf["allow"].get("Menlo") or -1) - wf["base"]) > 0.01,
                  str(wf["allow"]))
            check(f"Worker canvas.font 读回 {wf['cvRead']!r}",
                  wf["cvRead"] == "bold 16px Tahoma, serif", repr(wf["cvRead"]))
            check(f"Worker FontFace(local) 宿主族失败 → {wf['ff']['blocked']}",
                  wf["ff"]["blocked"] == "NetworkError", str(wf["ff"]))
            check(f"Worker FontFace(local) 声明表族可用 → {wf['ff']['allowed']}",
                  wf["ff"]["allowed"] == "loaded", str(wf["ff"]))
            for label, bad in wf["patch"].items():
                check(f"Worker 字体补丁面 {label} 不自曝", not bad, str(bad))
    finally:
        try:
            await manager.stop(profile["id"])
        except Exception:
            pass
        srv.shutdown()
        mf._pick_device = orig_pick

    section(f"结果：{_PASS} 通过 / {_FAIL} 失败")
    if _FAIL:
        for name in _FAILURES:
            print(f"  ❌ {name}")
        return 1
    print("✅ 全部通过")
    return 0


def main() -> int:
    """默认跑移动形态；VERIFY_DESKTOP=1 跑 iPadOS 桌面模式（F-235）。

    两种形态的身份面必须分开验：移动形态 platform 是 iPad，桌面模式是
    MacIntel，而桌面模式的原生值本来就是 MacIntel——补丁在值相同时不安装，
    所以门禁得知道该期待哪一档。
    """
    device = os.environ.get("VERIFY_DEVICE") or 'iPad Pro 11" (M4)'
    desktop = os.environ.get("VERIFY_DESKTOP") == "1"
    return asyncio.run(run(device, desktop))


if __name__ == "__main__":
    raise SystemExit(main())
