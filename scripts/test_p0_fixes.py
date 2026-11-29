#!/usr/bin/env python3
"""移动端仿真自检（真实机型库全量，非编造样本）

覆盖三张交叉面，任一不一致即视为穿帮：
1. Android WebGPU 映射：机型库声明的每个 GPU 都要能折算出 Dawn 口径；
   库外 GPU 必须返回 None（不伪造），否则与档案厂商矛盾。
2. iOS 安全区：按 deviceType(phone/tablet) + CSS 宽度落到真机读数。
3. 传感器状态机：无旧变量残留、初始化异常不得向页面挂载路径传播。
"""
import json
import re
import sys
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.mobile_cdp_injector import (  # noqa: E402
    _android_webgpu, _ios_safe_area, _SensorState, MobileEmulationSession,
    build_mobile_patch, build_worker_patch, derive_spec,
)
from app.mobile_fingerprints import create_mobile_fingerprint  # noqa: E402

LIB = json.loads((ROOT / "app/data/mobile_devices.json").read_text())
DEVICES = LIB["devices"]

# 真机竖屏 env(safe-area-inset-*) 读数（CSS px）：
# 刘海 47 / 灵动岛 59 / 16 Pro 系 62 / SE 全 0 / iPadOS 24·20
SAFE_AREA_EXPECT = {
    "iPhone SE 3": {"top": 0, "bottom": 0},
    "iPhone 16": {"top": 59, "bottom": 34},
    "iPhone 16 Pro Max": {"top": 62, "bottom": 34},
    "iPhone 15 Pro Max": {"top": 59, "bottom": 34},
    "iPad Pro 13\" (M4)": {"top": 24, "bottom": 20},
    "iPad mini 7": {"top": 24, "bottom": 20},
}


def check_webgpu():
    fails = []
    android = [d for d in DEVICES if d["platform"] == "android"]
    for d in android:
        renderer = d["gpu"]["renderer"]
        got = _android_webgpu(renderer)
        if not got or "vendor" not in got or "architecture" not in got:
            fails.append(f"{d['market_name']}: {renderer} -> {got}（应有 Dawn 口径）")

    # 库外/未知型号不得伪造：必须 None，而不是猜一个 Dawn 口径。
    # 注意 MediaTek/天玑用的就是 ARM Mali IP，Dawn 的 vendor 报 GPU IP 厂商
    # （arm）而非 SoC 厂商（mediatek），故 Mali-G57 命中 arm/valhall 属正确。
    for foreign in ("ANGLE (Apple, ANGLE Metal Renderer: Apple M3, Unspecified Version)",
                    "ANGLE (Intel, Intel Iris Xe Graphics, OpenGL 4.1)",
                    "ANGLE (ARM, Mali-G999 MC10, OpenGL ES 3.2)",  # 表外型号
                    "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060, OpenGL 4.5)"):
        if _android_webgpu(foreign) is not None:
            fails.append(f"库外 GPU 被伪造: {foreign} -> {_android_webgpu(foreign)}")

    empty = [_android_webgpu(x) for x in ("", None, {}, 123)]
    if any(v is not None for v in empty):
        fails.append(f"非法输入未返回 None: {empty}")

    hit = sum(1 for d in android
              if _android_webgpu(d["gpu"]["renderer"])
              and "vendor" in _android_webgpu(d["gpu"]["renderer"]))
    print(f"[1] Android WebGPU 映射：{hit}/{len(android)} 机型命中，"
          f"库外不伪造={'OK' if not any('伪造' in f for f in fails) else 'FAIL'}")
    for f in fails:
        print("   FAIL:", f)
    return not fails


def check_safe_area():
    fails = []
    checked = 0
    for d in DEVICES:
        if d["platform"] != "ios":
            continue
        s = d["screen"]
        got = _ios_safe_area(s["css_w"], s["css_h"], d["type"])
        name = d["market_name"]
        expect = SAFE_AREA_EXPECT.get(name)
        if expect and got != expect:
            fails.append(f"{name}: got {got} expect {expect}")
        # 结构不变式：tablet 恒 24/20；phone 的 bottom 恒 34（SE 例外全 0）
        if d["type"] == "tablet" and got != {"top": 24, "bottom": 20}:
            fails.append(f"{name}(tablet): {got} 应为 24/20")
        if d["type"] == "phone" and got not in ({"top": 0, "bottom": 0},) \
                and got["bottom"] != 34:
            fails.append(f"{name}(phone): {got} bottom 应为 34")
        checked += 1
    print(f"[2] iOS 安全区：{checked} 机型，"
          f"关键读数 {len(SAFE_AREA_EXPECT)} 项断言")
    for f in fails:
        print("   FAIL:", f)
    return not fails


def check_sensor_state_machine():
    src = (ROOT / "app/mobile_cdp_injector.py").read_text()
    fails = []

    if "_sensor_supported" in src:
        fails.append("旧变量 _sensor_supported 仍有残留")
    for state in ("NOT_ENABLED", "INITIALIZING", "RUNNING", "FAILED", "SKIPPED"):
        if not hasattr(_SensorState, state):
            fails.append(f"SensorState.{state} 缺失")

    body = src[src.index("async def _setup_sensors"):
               src.index("async def _push_sensor_readings")]
    # 回归守卫：_attach_page 的 except 会 discard(target_id) 并跳过补丁补挂，
    # 因此 _setup_sensors 不得向调用链抛出（不支持虚拟传感器的内核必须静默降级）
    if re.search(r"^\s+raise\s", body, re.M):
        fails.append("_setup_sensors 中存在裸 raise，会让整页仿真挂载被判失败")
    if "_SensorState.FAILED" not in body:
        fails.append("未支持传感器时未落到 FAILED 终态")

    # 非 Android 不得启动读数循环
    sess = MobileEmulationSession.__new__(MobileEmulationSession)
    sess.target_os = "ios"
    sess._sensor_state = _SensorState.NOT_ENABLED
    sess._sensor_task = None
    import asyncio
    asyncio.run(sess._setup_sensors("fake-sid"))
    if sess._sensor_state is not _SensorState.SKIPPED:
        fails.append(f"iOS 应为 SKIPPED，实际 {sess._sensor_state}")

    print("[3] 传感器状态机：枚举完整 / 无旧变量 / 不向挂载链抛出 / 平台门控")
    for f in fails:
        print("   FAIL:", f)
    return not fails


def check_launcher_session_guard():
    """launcher 建会话的守卫：标量路径缺屏幕尺寸会抛 ValueError 打挂启动。

    构造 MobileEmulationSession 时若 css 尺寸为 0 会直接 raise，而这段处于
    start() 的主 try 内 —— 抛出等于整个环境启动失败，不是优雅退化。
    """
    src = (ROOT / "app/launcher.py").read_text()
    fails = []

    # 必须按 viewport 的 width/height 实际取值守卫，裸 elif is_mobile 是回归
    if re.search(r"elif\s+is_mobile\s*:", src):
        fails.append("存在裸 `elif is_mobile:`，缺屏幕尺寸时构造期 ValueError 打挂启动")
    if not re.search(r"viewport\.get\([\"']width[\"']\)", src):
        fails.append("未按 viewport.width/height 守卫标量仿真路径")

    # 反向验证：构造期确实会抛，说明守卫是必要的而非臆想
    raised = False
    try:
        MobileEmulationSession("ws://x", fingerprint=None, target_os="android",
                               viewport=None, dpr=1.0, ua="Mozilla/5.0", platform="")
    except ValueError:
        raised = True
    if not raised:
        fails.append("预期 ValueError 未抛出：守卫检查已失去意义，请复核构造函数")

    print(f"[4] launcher 会话守卫：条件收敛 / 构造期抛错可复现={raised}")
    for f in fails:
        print("   FAIL:", f)
    return not fails


def check_ipad_profile_calibration():
    """F-238：上传的 iPad Pro 11 真机校准必须贯穿页面/Worker。"""
    fp = create_mobile_fingerprint(
        "ios", "preset", "Apple", device_model='iPad Pro 11" (M4)')
    spec = derive_spec(fp["fingerprint"], "ios", "zh-CN")
    page = build_mobile_patch(spec)
    worker = build_worker_patch(spec)
    legacy = deepcopy(fp["fingerprint"])
    legacy_extra = legacy.get("mobileExtra") or {}
    legacy_extra.pop("safeAreaNoCover", None)
    legacy_spec = derive_spec(legacy, "ios", "zh-CN")
    # 同值校准应走「直接重放」路径，不再先清零后等待 viewport meta
    # 事件；这覆盖首帧 no-cover 读到 0px 的竞态修复。
    import asyncio
    sess = MobileEmulationSession.__new__(MobileEmulationSession)
    sess._safe_sessions = {"sid"}
    sess.safe_area = spec["safeArea"]
    sess.safe_area_no_cover = spec["safeAreaNoCover"]
    sent = []

    async def _fake_send(method, params=None, *, session_id=None, timeout=15.0):
        sent.append((method, params, session_id))
        return {}

    sess._send = _fake_send
    asyncio.run(sess._safe_area_after_nav("sid"))
    direct_safe_area = (
        len(sent) == 1
        and sent[0][0] == "Emulation.setSafeAreaInsetsOverride"
        and sent[0][1]["insets"].get("bottom") == 25
    )
    ok = (
        spec.get("languages") == ["zh-CN"]
        and spec.get("storageQuotaBytes") == 41200000000
        and spec.get("safeArea") == {
            "top": 0, "bottom": 25, "left": 0, "right": 0}
        and spec.get("safeAreaNoCover") == {
            "top": 0, "bottom": 25, "left": 0, "right": 0}
        and legacy_spec.get("safeAreaNoCover") == {
            "top": 0, "bottom": 25, "left": 0, "right": 0}
        and '"languages": ["zh-CN"]' in page
        and '"languages": ["zh-CN"]' in worker
        and '"storageQuotaBytes": 41200000000' in page
        and '"storageQuotaBytes": 41200000000' in worker
        and direct_safe_area)
    print("[5] iPad Pro 11 profile：语言 / quota / cover+no-cover 安全区校准")
    if not ok:
        print("   FAIL:", {
            "languages": spec.get("languages"),
            "quota": spec.get("storageQuotaBytes"),
            "safeArea": spec.get("safeArea"),
            "safeAreaNoCover": spec.get("safeAreaNoCover"),
            "directSafeArea": direct_safe_area,
        })
    return ok


def main():
    print("=" * 64)
    print("移动端仿真自检（真实机型库全量）")
    print("=" * 64)
    results = [
        ("Android WebGPU 映射", check_webgpu()),
        ("iOS 安全区", check_safe_area()),
        ("传感器状态机", check_sensor_state_machine()),
        ("launcher 会话守卫", check_launcher_session_guard()),
        ("iPad profile 校准", check_ipad_profile_calibration()),
    ]
    print("-" * 64)
    for name, ok in results:
        print(f"{name:<24}{'PASS' if ok else 'FAIL'}")
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main())
