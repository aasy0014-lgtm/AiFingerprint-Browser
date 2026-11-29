#!/usr/bin/env python3
"""真机 Chrome Android 的传感器权限面探针（只读，不改设备数据）。

用途：在**真实手机**的 Chrome 上测量 DeviceMotionEvent / DeviceOrientationEvent
的 requestPermission 暴露面与语义，用于核对仿真侧口径。本机（macOS）没有
Android 设备时无法运行，脚本会明确报错而不是给出推断结论。

前置条件：
  1. 手机已开「USB 调试」并用数据线连上（`adb devices` 有一台 device）；
  2. 手机上装着 Chrome（stable / beta / dev / canary 任一）。

用法：
    .venv/bin/python scripts/android_sensor_permission_probe.py            # 自动选第一台
    .venv/bin/python scripts/android_sensor_permission_probe.py <serial>   # 指定设备
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, "/tmp/fb04/lib")  # websocket-client（纯 py，无需安装）

CHROME_PKGS = (
    "com.android.chrome",
    "com.android.chrome.beta",
    "com.android.chrome.dev",
    "com.android.chrome.canary",
)
SOCKET = "chrome_devtools_remote"
LOCAL_PORT = 9222
# 必须是 https：requestPermission 只在安全上下文存在。
TARGET_URL = "https://example.com/"

PROBE_JS = r"""
(async () => {
  const out = {};
  out.page = {href: location.href, secure: isSecureContext};
  const C = {motion: window.DeviceMotionEvent, orientation: window.DeviceOrientationEvent};
  out.exposure = {};
  for (const k of Object.keys(C)) {
    const ctor = C[k];
    if (!ctor) { out.exposure[k] = 'ctor absent'; continue; }
    const d = Object.getOwnPropertyDescriptor(ctor, 'requestPermission');
    out.exposure[k] = {
      inConstructor: 'requestPermission' in ctor,
      typeOf: typeof ctor.requestPermission,
      desc: d ? {w: d.writable, e: d.enumerable, c: d.configurable,
                 name: d.value && d.value.name, length: d.value && d.value.length} : null,
    };
  }
  const settle = (p, ms) => new Promise((res) => {
    let done = false;
    const t = setTimeout(() => { if (!done) { done = true; res('PENDING>' + ms + 'ms'); } }, ms);
    Promise.resolve(p).then(
      (v) => { if (!done) { done = true; clearTimeout(t); res('resolved:' + v); } },
      (e) => { if (!done) { done = true; clearTimeout(t); res('rejected:' + e.name); } });
  });
  if (typeof DeviceMotionEvent !== 'undefined' && DeviceMotionEvent.requestPermission) {
    out.noGesture = await settle(DeviceMotionEvent.requestPermission(), 4000);
    out.activationNow = {
      active: navigator.userActivation ? navigator.userActivation.isActive : null,
      beenActive: navigator.userActivation ? navigator.userActivation.hasBeenActive : null,
    };
  }
  out.permissions = {};
  for (const n of ['accelerometer', 'gyroscope', 'magnetometer']) {
    try {
      out.permissions[n] = (await navigator.permissions.query({name: n})).state;
    } catch (e) {
      out.permissions[n] = e.name + ': ' + String(e.message).slice(0, 60);
    }
  }
  out.motionEvents = await new Promise((res) => {
    let n = 0;
    const h = (e) => { if (e.acceleration && e.acceleration.x !== null) { n++; } };
    window.addEventListener('devicemotion', h);
    setTimeout(() => { window.removeEventListener('devicemotion', h); res(n); }, 1500);
  });
  return out;
})()
"""


def sh(args, timeout=30):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def die(msg):
    print("ABORT:", msg, file=sys.stderr)
    raise SystemExit(2)


def pick_device(arg=None):
    r = sh(["adb", "devices", "-l"])
    lines = [l for l in r.stdout.splitlines()[1:] if l.strip() and "\tdevice" in l]
    if not lines:
        die("没有已授权的 Android 设备。请打开「USB 调试」并插上数据线，"
            "确认 `adb devices` 里有一行 device 后再运行。\n"
            f"（当前输出：{r.stdout.strip()!r}）")
    serial = lines[0].split("\t")[0]
    if arg:
        if arg not in [l.split("\t")[0] for l in lines]:
            die(f"指定设备 {arg} 不在线；在线设备：{[l.split()[0] for l in lines]}")
        serial = arg
    return serial


def find_chrome(serial):
    r = sh(["adb", "-s", serial, "shell", "pm", "list", "packages"])
    installed = [l.strip().replace("package:", "") for l in r.stdout.splitlines() if "package:" in l]
    for pkg in CHROME_PKGS:
        if pkg in installed:
            v = sh(["adb", "-s", serial, "shell", "dumpsys", "package", pkg])
            ver = next((l.strip() for l in v.stdout.splitlines() if "versionName" in l), "?")
            return pkg, ver
    die(f"设备上没有 Chrome（找过 {CHROME_PKGS}）。")


def main():
    serial = pick_device(sys.argv[1] if len(sys.argv) > 1 else None)
    pkg, ver = find_chrome(serial)
    print(f"设备: {serial}\n浏览器: {pkg} ({ver})")

    sh(["adb", "-s", serial, "shell", "am", "start", "-n",
        f"{pkg}/com.google.android.apps.chrome.Main",
        "-a", "android.intent.action.VIEW", "-d", TARGET_URL])
    time.sleep(4)
    f = sh(["adb", "-s", serial, "forward", f"tcp:{LOCAL_PORT}", f"localabstract:{SOCKET}"])
    if f.returncode:
        die(f"端口转发失败（Chrome 未暴露 {SOCKET}）。{f.stderr.strip()[:200]}")

    try:
        info = json.loads(urllib.request.urlopen(
            f"http://127.0.0.1:{LOCAL_PORT}/json/list", timeout=15).read())
    except Exception as e:
        die(f"读不到 DevTools 列表：{e}")
    pages = [t for t in info if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        die("没有可附加的页面目标；先在 Chrome 里打开一个 https 页面。")
    page = pages[0]
    print(f"页面: {page.get('url')}\n")

    import websocket
    ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=60, max_size=None)
    mid = [0]

    def send(method, params=None):
        mid[0] += 1
        ws.send(json.dumps({"id": mid[0], "method": method, "params": params or {}}))
        while True:
            r = json.loads(ws.recv())
            if r.get("id") == mid[0]:
                return r

    send("Runtime.enable")
    r = send("Runtime.evaluate", {"expression": PROBE_JS,
                                  "returnByValue": True, "awaitPromise": True})
    if "error" in r:
        die(f"求值失败：{r['error'].get('message')}")
    val = r.get("result", {}).get("result", {}).get("value")
    if not isinstance(val, dict):
        die(f"探针返回异常：{str(r)[:300]}")

    print(json.dumps(val, ensure_ascii=False, indent=2))
    print("\n对照口径（本仓库 152 内核 + BCD 8.1.8 已实测/记录）：")
    print("  chrome_android requestPermission_static = version_added 152")
    print("  原生 152 桌面内核：exposure=function(x2)、无手势 resolved:granted、")
    print("  permissions.query(accelerometer/gyroscope/magnetometer)=granted")
    print("  → 真机若与此不一致（尤其 noGesture 为 prompt/denied 或 PENDING），")
    print("    说明 Android 侧需要新增仿真项，届时回写 _ANDROID_* 清单与本脚本注释。")
    ws.close()
    sh(["adb", "-s", serial, "forward", "--remove", f"tcp:{LOCAL_PORT}"])


if __name__ == "__main__":
    main()
