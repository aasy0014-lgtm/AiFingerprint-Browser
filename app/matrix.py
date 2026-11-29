"""指纹矩阵风控：分布统计、查重与关联风险扫描。

反检测产品的核心风控逻辑：单个环境的指纹再真实，矩阵内部若出现
"两套几乎一样的指纹"（同一 GPU 渲染器 + 屏幕 + UA 组合），平台侧
只需聚类即可将整个矩阵关联起来。本模块扫描全部环境，输出：
- 特征分布（OS/GPU/屏幕/内存），识别"指纹聚集"
- 可见签名重复组（同一 UA+屏幕+GPU 出现在多个环境）→ 高危
- 拥挤度（同一 GPU+屏幕 组合超过阈值）→ 中危
- 逐环境风险标记与处置建议（重新生成指纹）
"""
from collections import Counter
import hashlib
from typing import Any

from . import db
from .fingerprint_engine import create_fingerprint


def _features(profile: dict) -> dict[str, Any]:
    """从环境提取特征用于矩阵风控分析（兼容移动端）"""
    fp = profile.get("fingerprint") or {}
    
    # 获取 UA、屏幕、GPU
    # 注意：移动端 preset 的机型数据同样存放在 fingerprint 字段
    # （preset 字段仅桌面 camoufox 预设使用）
    if fp.get("mode") == "preset" and (fp.get("preset") or {}):
        nav = (fp.get("preset") or {}).get("navigator") or {}
        screen = (fp.get("preset") or {}).get("screen") or {}
        webgl = (fp.get("preset") or {}).get("webgl") or {}
    else:
        bf = fp.get("fingerprint") or {}
        nav = bf.get("navigator") or {}
        screen = bf.get("screen") or {}
        webgl = bf.get("videoCard") or {}
    
    screen_key = f"{screen.get('width')}x{screen.get('height')}" if screen.get("width") else "未知"

    # Android 的 reduced UA 通常不含机型名；机型只会在 UA-CH 高熵协商
    # 后出现。因此把机型作为诊断字段单独保留，不并入低熵重复键：即使
    # 两个档案机型不同，服务端在尚未协商高熵提示时仍可能看到同一可见签名。
    mobile_extra = (fp.get("fingerprint") or {}).get("mobileExtra") or {}
    if not mobile_extra:
        mobile_extra = (fp.get("preset") or {}).get("mobileExtra") or {}
    device_model = (mobile_extra.get("model") or mobile_extra.get("marketName")
                    or fp.get("deviceModel") or profile.get("device_model")
                    or "未知")
    
    proxy = profile.get("proxy") or {}
    # Keep the correlation key out of the public report.  A shared sticky
    # proxy session is still a useful matrix signal, but the proxy username or
    # password must never be echoed by the management API.
    proxy_parts = (
        str(proxy.get("scheme") or ""),
        str(proxy.get("host") or ""),
        str(proxy.get("port") or ""),
        str(proxy.get("username") or ""),
    )
    proxy_key = hashlib.sha256("|".join(proxy_parts).encode("utf-8")).hexdigest() \
        if any(proxy_parts) else None

    return {
        "profile_id": profile["id"],
        "name": profile["name"],
        "os": profile["target_os"],
        "ua": nav.get("userAgent") or "未知",
        "screen": screen_key,
        "gpu": webgl.get("unmaskedRenderer") or webgl.get("renderer") or "未知",
        "hw": nav.get("hardwareConcurrency"),
        "device_model": str(device_model),
        "proxy_key": proxy_key,
    }


def build_report() -> dict[str, Any]:
    profiles = db.list_profiles()
    feats = [_features(p) for p in profiles]

    def counter(key: str) -> list[dict[str, Any]]:
        c = Counter(f[key] for f in feats)
        return [{"value": v, "count": n} for v, n in c.most_common()]

    # 可见签名重复：UA + 屏幕 + GPU 完全一致。这里刻意不并入
    # UA-CH model，因为旧抓包表明该流程可能尚未协商高熵提示。
    exact_groups: dict[tuple, list[dict]] = {}
    for f in feats:
        exact_groups.setdefault((f["ua"], f["screen"], f["gpu"]), []).append(f)
    duplicates = [
        {"size": len(members), "members": members, "signature": key}
        for key, members in exact_groups.items() if len(members) > 1
    ]

    # 种子复制：Canvas/Audio 噪声种子相同 = 指纹被整体复制（导入/克隆），高危
    seed_groups: dict[tuple, list[dict]] = {}
    for p, f in zip(profiles, feats):
        seeds = (p.get("fingerprint") or {}).get("seeds") or {}
        key = (seeds.get("canvas"), seeds.get("audio"))
        if key != (None, None):
            entry = {k: f[k] for k in ("profile_id", "name")}
            seed_groups.setdefault(key, []).append(entry)
    seed_dupes = [
        {"size": len(members), "members": members}
        for key, members in seed_groups.items() if len(members) > 1
    ]
    seed_dupe_ids = {m["profile_id"] for g in seed_dupes for m in g["members"]}

    # 拥挤度：同一 GPU+屏幕 组合 ≥4 个环境（跨 UA）
    crowd_counter: dict[tuple, list[dict]] = {}
    for f in feats:
        crowd_counter.setdefault((f["gpu"], f["screen"]), []).append(f)
    crowded = [
        {"size": len(members), "members": [m["profile_id"] for m in members]}
        for key, members in crowd_counter.items() if len(members) >= 4
    ]
    crowded_ids = {pid for g in crowded for pid in g["members"]}
    dup_ids = {m["profile_id"] for g in duplicates for m in g["members"]}

    proxy_groups: dict[str, list[dict[str, Any]]] = {}
    for f in feats:
        if f.get("proxy_key"):
            proxy_groups.setdefault(str(f["proxy_key"]), []).append(f)
    proxy_reuse = [
        {"size": len(members),
         "members": [{"profile_id": m["profile_id"], "name": m["name"]}
                     for m in members]}
        for members in proxy_groups.values() if len(members) > 1
    ]
    proxy_reuse_ids = {m["profile_id"] for g in proxy_reuse for m in g["members"]}

    risks = []
    for f in feats:
        if f["profile_id"] in seed_dupe_ids and f["profile_id"] not in dup_ids:
            risks.append({"profile_id": f["profile_id"], "name": f["name"],
                          "risk": "high", "kind": "seed_duplicate",
                          "action": "regenerate",
                          "reason": "噪声种子与其它环境相同（指纹被复制/克隆）"})
        elif f["profile_id"] in dup_ids:
            risks.append({"profile_id": f["profile_id"], "name": f["name"],
                          "risk": "high", "kind": "fingerprint_duplicate",
                          "action": "regenerate",
                          "reason": "与其它环境共享相同的低熵可见签名（UA + 屏幕 + GPU），服务端可能聚类关联"})
        elif f["profile_id"] in crowded_ids:
            risks.append({"profile_id": f["profile_id"], "name": f["name"],
                          "risk": "medium", "kind": "fingerprint_crowded",
                          "action": "regenerate",
                          "reason": "GPU+屏幕组合过于拥挤（≥4 个环境共用）"})
        elif f["profile_id"] in proxy_reuse_ids:
            risks.append({"profile_id": f["profile_id"], "name": f["name"],
                          "risk": "medium", "kind": "proxy_reuse",
                          "action": "edit_proxy",
                          "reason": "与其它环境复用同一代理会话（出口/会话关联风险）；请为每个环境分配独立且稳定的 session"})

    return {
        "total": len(profiles),
        "distribution": {
            "os": counter("os"),
            "gpu": counter("gpu"),
            "screen": counter("screen"),
            "hardware_concurrency": counter("hw"),
        },
        "duplicates": duplicates,
        "seed_duplicates": seed_dupes,
        "crowded": crowded,
        "proxy_reuse": proxy_reuse,
        "risks": risks,
        "summary": {
            "high": sum(1 for r in risks if r["risk"] == "high"),
            "medium": sum(1 for r in risks if r["risk"] == "medium"),
            "clean": len(profiles) - len(risks),
        },
    }


def _feature_key(fp_data: dict, target_os: str) -> tuple:
    """矩阵去重键：(UA, 屏幕, GPU)。UA 版本号全矩阵一致，实际区分靠屏幕+GPU。"""
    from .fingerprint_engine import summarize

    s = summarize(fp_data)
    return (s.get("user_agent") or "", s.get("screen") or "", s.get("webgl_renderer") or "")


def regenerate_risky(profile_ids: list[str]) -> list[dict[str, Any]]:
    """为风险环境重新生成指纹（保持环境身份/Cookie 不变，只换指纹皮肤）。

    矩阵感知：WebGL/屏幕参数池有限，随机重生成可能再次撞上现有环境的
    (UA+屏幕+GPU) 组合。生成时避开已有组合，并偏好不拥挤的 GPU+屏幕配对。
    """
    from .fingerprint_engine import create_fingerprint

    profiles = db.list_profiles()
    all_keys = [(p["id"], _feature_key(p["fingerprint"], p["target_os"]))
                for p in profiles]
    from collections import Counter

    # 占用按**人数**计，不能用一个 set：同一旧键有两台时 set 里只剩一条，
    # 撤一台就把键整个抹掉，第二台于是把「自己人还站着」误判成空位，
    # 两台都走 pinned 档、撞回同一个键，去重就白做了。
    held = Counter(k for _, k in all_keys)
    # 拥挤度同理按**档案数**计：同一 (屏幕,GPU) 上有 8 台档案时唯一键只有 1 个，
    # 用 set 建计数器会把拥挤度算成 1，阈值等于永不触发。
    crowd = Counter((k[1], k[2]) for _, k in all_keys)

    # 本批档案马上就要离开各自的旧键，先按人数撤掉。不撤的话 pinned 档永远
    # 「自己撞自己」——真机上机型+版本决定屏幕/GPU/UA，换种子不改这三项，
    # 候选键必然等于旧键——每台档案都会被无谓降档换机型。分批撤（而不是
    # 只看有没有人占）才能既不误伤自己、又保住「同键多台只许一台不动」。
    batch = set(profile_ids)
    departing = Counter()
    for pid, k in all_keys:
        if pid in batch:
            departing[k] += 1
    held.subtract(departing)
    depart_screen = Counter()
    for k, n in departing.items():
        depart_screen[(k[1], k[2])] += n
    crowd.subtract(depart_screen)

    out = []
    for pid in profile_ids:
        p = db.get_profile(pid)
        if not p:
            out.append({"profile_id": pid, "ok": False, "error": "环境不存在"})
            continue
        import json

        mode = (p["fingerprint"] or {}).get("mode", "generate")
        stored_extra = (((p["fingerprint"] or {}).get("fingerprint") or {})
                        .get("mobileExtra") or {})
        # 沿用环境的移动端浏览器口径（如 iOS Chrome），否则重生成会静默回退 Safari
        stored_browser = stored_extra.get("browser")
        # 设备形态（phone/tablet）是身份不是皮肤：它决定触控面数与 iOS 桌面
        # 模式是否成立（F-235），任何降级都不许丢。
        stored_type = stored_extra.get("deviceType")
        if not stored_type and (p["fingerprint"] or {}).get("device_model"):
            from .mobile_fingerprints import find_device
            _dev = find_device(p["target_os"], p["fingerprint"]["device_model"], None)
            stored_type = _dev.get("type") if _dev else None

        # 钉住值按「先保身份、再保皮肤」分两档。iOS 平板的 UA/屏幕/GPU 全由
        # 机型+版本派生，钉死这两项等于去重变成空操作——8 台同样钉住的 iPad
        # 重生成后仍是同一个键。所以「只管重生成」这个动作必须在「机型是
        # 皮肤」与「机型是身份」之间明说取舍，而不是悄悄把第 8 台换成 iPhone。
        # 形态（phone/tablet）与桌面模式永远保留；机型/版本在第二档放开。
        model = (p["fingerprint"] or {}).get("device_model")
        version = stored_extra.get("osVersion")
        desktop = stored_extra.get("desktopMode")
        tiers = [
            ("pinned", dict(browser=stored_browser, device_model=model,
                            os_version=version, desktop_mode=desktop,
                            device_type=stored_type)),
            ("identity_kept_model_released",
             dict(browser=stored_browser, device_model=None, os_version=None,
                  desktop_mode=desktop, device_type=stored_type)),
        ]
        old_key = _feature_key(p["fingerprint"], p["target_os"])
        old_screen = (old_key[1], old_key[2])
        candidate, used_tier = None, None
        for _ in range(8):  # 有界重试：先保证不与现有矩阵精确撞车
            for name, pinned in tiers:
                try:
                    cand = create_fingerprint(p["target_os"], mode, **pinned)
                except ValueError:
                    continue  # 钉住值在原机型池外（换形态/下架）→ 试下一档
                if candidate is None:
                    candidate, used_tier = cand, name  # 兜底：至少用第一档结果
                key = _feature_key(cand, p["target_os"])
                if held[key] == 0 and crowd[(key[1], key[2])] < 3:
                    candidate, used_tier = cand, name
                    break
            else:
                continue
            break
        if candidate is None:
            # 失败要说实话：旧指纹原样留在库里，计数也得原样还回去。
            held[old_key] += 1
            crowd[old_screen] += 1
            out.append({"profile_id": pid, "ok": False,
                        "error": "无法为该环境重生成指纹（钉住机型在库中不可用）"})
            continue
        db.update_profile(pid, {
            "fingerprint_json": json.dumps(candidate, ensure_ascii=False),
        })
        new_key = _feature_key(candidate, p["target_os"])
        held[new_key] += 1
        crowd[(new_key[1], new_key[2])] += 1
        entry = {"profile_id": pid, "ok": True, "name": p["name"]}
        if used_tier != "pinned":
            # 明确告知调用方：这次去重放开了钉住的机型/版本，形态与桌面模式没动。
            entry["identity"] = used_tier
        out.append(entry)
    return out
