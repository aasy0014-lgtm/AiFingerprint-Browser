"""环境的导入/导出与整机备份恢复。

导出格式（可移植 JSON）：配置 + 指纹 + 可选的用户数据目录 zip（base64）。
整机备份：全部环境的配置与指纹（不含数据目录，体积可控）。
注意：导出内容包含代理密码明文与 Cookie（含 data_archive 时），文件需妥善保管。
"""
import base64
import io
import json
import shutil
import uuid
import zipfile
from pathlib import Path
from typing import Any

from . import db
from .config import PROFILE_ROOT
from .fingerprint_engine import create_fingerprint

FORMAT_VERSION = 1


def _ensure_kernel_available(kernel: str) -> None:
    """导入前校验内核在本机可用，避免落地一个永远无法启动的环境。

    与创建/改配环境（main._check_kernel_available）保持同一不变量；
    导入与整机恢复都必须经过这里。
    """
    from .kernels import (camoufox_kernel, chromium_kernel, fp_chromium_kernel,
                          webkit_kernel)

    mods = {"camoufox": camoufox_kernel, "chromium": chromium_kernel,
            "fp-chromium": fp_chromium_kernel, "webkit": webkit_kernel}
    mod = mods.get(kernel)
    if mod is None:
        raise ValueError(f"未知内核: {kernel}")
    available, detail = mod.is_available()
    if not available:
        raise ValueError(f"内核 {kernel} 本机不可用，无法导入：{detail}")


def export_profile(profile: dict, include_data: bool = False) -> dict:
    out = {
        "format_version": FORMAT_VERSION,
        "profile": {
            "name": profile["name"],
            "group_name": profile["group_name"],
            "notes": profile["notes"],
            "kernel": profile["kernel"],
            "target_os": profile["target_os"],
            "proxy": profile["proxy"],
            "launch": profile["launch"],
            "fingerprint": profile["fingerprint"],
        },
    }
    if include_data:
        user_dir = PROFILE_ROOT / profile["id"]
        if user_dir.exists():
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for f in user_dir.rglob("*"):
                    if f.is_file():
                        zf.write(f, f.relative_to(user_dir).as_posix())
            out["data_archive"] = base64.b64encode(buf.getvalue()).decode()
    return out


def import_profile(data: dict, name_override: str | None = None,
                   owner: str = "admin") -> dict:
    """从导出数据创建新环境（生成新 id；数据目录归档可选恢复）。"""
    profile = data["profile"]
    kernel = profile.get("kernel") or "camoufox"
    _ensure_kernel_available(kernel)
    # 指纹缺失或格式不符时重新生成，避免导入旧版/外部数据崩溃
    fingerprint = profile.get("fingerprint")
    if not isinstance(fingerprint, dict) or not fingerprint.get("seeds"):
        # 重建时沿用导出数据的移动端身份：口径（iOS Chrome 不回退 Safari）、
        # 机型、系统版本、桌面模式（F-235）。只换噪声种子，不能把 iPad 桌面
        # 模式导入成一台 iPhone。导出数据缺字段时传 None，即按库默认重建。
        base = fingerprint if isinstance(fingerprint, dict) else {}
        extra = (base.get("fingerprint") or {}).get("mobileExtra") or {}
        # 桌面模式只对平板成立。导出包说 desktopMode=true 却没带图形态时，
        # 随机抽到 iPhone 会 ValueError 让整个导入炸掉；桌面模式的导出必须
        # 是平板，按导出的 deviceType 走，缺省就是 tablet。
        desktop = extra.get("desktopMode")
        want_type = extra.get("deviceType") or ("tablet" if desktop else None)
        fingerprint = create_fingerprint(
            profile.get("target_os", "windows"),
            browser=extra.get("browser"),
            device_model=base.get("device_model"),
            os_version=extra.get("osVersion"),
            desktop_mode=desktop,
            device_type=want_type,
        )
    imported = db.create_profile(
        name=(name_override or profile.get("name") or "导入的环境"),
        group_name=profile.get("group_name") or "导入",
        notes=profile.get("notes") or "",
        kernel=kernel,
        target_os=profile.get("target_os") or "windows",
        proxy=profile.get("proxy"),
        fingerprint=fingerprint,
        launch=profile.get("launch") or {"start_url": "about:blank"},
        owner=owner,
    )
    archive = data.get("data_archive")
    if archive:
        try:
            user_dir = PROFILE_ROOT / imported["id"]
            user_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(base64.b64decode(archive))) as zf:
                zf.extractall(user_dir)
        except Exception:
            shutil.rmtree(PROFILE_ROOT / imported["id"], ignore_errors=True)
            db.delete_profile(imported["id"])
            raise ValueError("数据目录归档损坏，导入已回滚")
    return imported


def backup_all() -> dict:
    profiles = db.list_profiles()
    return {
        "format_version": FORMAT_VERSION,
        "kind": "fpworkbench-backup",
        "count": len(profiles),
        "created_at": profiles[0]["created_at"] if profiles else None,
        "profiles": [
            {"name": p["name"], "group_name": p["group_name"], "notes": p["notes"],
             "kernel": p["kernel"], "target_os": p["target_os"], "proxy": p["proxy"],
             "launch": p["launch"], "fingerprint": p["fingerprint"]}
            for p in profiles
        ],
    }


def restore_all(backup: dict, *, wipe: bool = True) -> int:
    """整机恢复：默认清空现有环境后按备份重建（数据目录不恢复，仅配置+指纹）。"""
    if backup.get("kind") != "fpworkbench-backup":
        raise ValueError("不是有效的整机备份文件")
    # 先校验全部内核可用，再清空重建：否则 wipe 完成后才因某个内核不可用而中断，
    # 会留下「已清空但没恢复回来」的空库
    for item in backup.get("profiles", []):
        _ensure_kernel_available((item or {}).get("kernel") or "camoufox")
    if wipe:
        for p in db.list_profiles():
            db.delete_profile(p["id"])
            shutil.rmtree(PROFILE_ROOT / p["id"], ignore_errors=True)
    count = 0
    for item in backup.get("profiles", []):
        import_profile({"format_version": FORMAT_VERSION, "profile": item})
        count += 1
    return count
