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
        "viewport-fit=cover'></head><body>wk verify</body></html>")

WORKER_NAMES = ["Notification", "PushManager", "PushSubscription",
                "PushSubscriptionOptions", "PressureObserver", "PressureRecord",
                "StorageManager", "CacheStorage"]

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
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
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
