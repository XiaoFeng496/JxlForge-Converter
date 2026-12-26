# -*- coding: utf-8 -*-
"""把随包白名单外部工具收集到打包目录（packaging/vendor_bin）。

白名单（自带工具优先，PATH/常见目录兜底）：
  * libjxl  : cjxl / djxl / jxlinfo（动态发布包若带 jxl*.dll 等最简 DLL 白名单则一并带入；
              仅有静态单文件构建时直接复制静态 exe）
  * jpegli  : cjpegli / djpegli（静态链接版，只取 bin 根下两个 exe，不取 MinGW 动态子目录）
  * libwebp : cwebp / dwebp（不带动画 WebP 工具）
  * libavif : avifenc / avifdec（不带 avifgainmaputil）
  * VC 运行库: VCRUNTIME140.dll / VCRUNTIME140_1.dll（从 Python 安装目录或 System32 取）

用法::

    python packaging/stage_tools.py                 # 收集到 packaging/vendor_bin
    python packaging/stage_tools.py --check         # 只检查目录是否完整
    python packaging/stage_tools.py --dest <dir>    # 指定目标目录

退出码 0=成功；非 0=缺少必需工具（并列出缺失清单）。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DEST = os.path.join(HERE, "vendor_bin")

# 环境变量可覆盖各工具安装根目录（默认 C:\Program Files\...）。
ENV_ROOTS = {
    "libjxl": "JXLFORGE_ROOT_LIBJXL",
    "jpegli": "JXLFORGE_ROOT_JPEGLI",
    "libwebp": "JXLFORGE_ROOT_LIBWEBP",
    "libavif": "JXLFORGE_ROOT_LIBAVIF",
}

DEFAULT_ROOTS = {
    "libjxl": [
        r"C:\Program Files\libjxl\bin",
        r"C:\Program Files (x86)\libjxl\bin",
    ],
    "jpegli": [
        r"C:\Program Files\libjpegli\bin",
    ],
    "libwebp": [
        r"C:\Program Files\libwebp\bin",
    ],
    "libavif": [
        r"C:\Program Files\libavif",
        r"C:\Program Files\libavif\bin",
    ],
}

# 工具白名单：name -> 所属组
TOOLS = [
    ("cjxl", "libjxl"),
    ("djxl", "libjxl"),
    ("jxlinfo", "libjxl"),
    ("cjpegli", "jpegli"),
    ("djpegli", "jpegli"),
    ("cwebp", "libwebp"),
    ("dwebp", "libwebp"),
    ("avifenc", "libavif"),
    ("avifdec", "libavif"),
]

# libjxl 动态发布包的最简 DLL 白名单（静态单文件版不存在这些文件，自动跳过）。
LIBJXL_DLL_WHITELIST = [
    "jxl.dll",
    "jxl_cms.dll",
    "jxl_threads.dll",
    "brotlicommon.dll",
    "brotlidec.dll",
    "brotlienc.dll",
    "jpeg62.dll",
    "libpng16.dll",
    "zlib1.dll",
    "gif.dll",
    "libwebp.dll",
    "libsharpyuv.dll",
]

VCRUNTIME_DLLS = ["vcruntime140.dll", "vcruntime140_1.dll"]


def _roots_for(group):
    env = os.environ.get(ENV_ROOTS[group])
    if env:
        return [env]
    return list(DEFAULT_ROOTS[group])


def _find_exe(name, roots):
    for root in roots:
        for cand in (name + ".exe", name):
            p = os.path.join(root, cand)
            if os.path.isfile(p):
                # jpegli 的 bin 下有「MinGW 动态链接版」子目录，绝不递归进去取动态版
                return p
    return None


def _find_dll(name, roots):
    for root in roots:
        p = os.path.join(root, name)
        if os.path.isfile(p):
            return p
    return None


def _vcruntime_sources():
    """按优先级给出 VCRUNTIME DLL 可能所在目录（Python 安装目录 → System32）。"""
    dirs = []
    base = getattr(sys, "base_prefix", None) or sys.prefix
    if base:
        dirs.append(base)
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    if exe_dir not in dirs:
        dirs.append(exe_dir)
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    dirs.append(os.path.join(system_root, "System32"))
    return dirs


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_if_changed(src, dst):
    """覆盖复制（同内容跳过），返回是否实际写入。"""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.isfile(dst):
        try:
            if os.path.getsize(dst) == os.path.getsize(src) \
                    and _sha256(dst) == _sha256(src):
                return False
        except OSError:
            pass
    tmp = dst + ".tmp"
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    return True


def stage(dest):
    os.makedirs(dest, exist_ok=True)
    plan = []  # (src, dst_basename, group)
    missing = []

    for name, group in TOOLS:
        src = _find_exe(name, _roots_for(group))
        if src is None:
            missing.append("%s.exe（%s：未找到；请设置 %s 或安装到默认目录）"
                           % (name, group, ENV_ROOTS[group]))
        else:
            plan.append((src, name + ".exe", group))

    # libjxl 动态 DLL：仅当 root 下确实存在 jxl.dll 时才按白名单带入全部可用 DLL
    libjxl_roots = _roots_for("libjxl")
    if _find_dll("jxl.dll", libjxl_roots):
        for dll in LIBJXL_DLL_WHITELIST:
            src = _find_dll(dll, libjxl_roots)
            if src:
                plan.append((src, dll, "libjxl-dll"))

    # VCRUNTIME140(_1).dll：随包放在工具同目录，保证 exe 不依赖系统 VC 运行库
    vc_dirs = _vcruntime_sources()
    for dll in VCRUNTIME_DLLS:
        src = None
        for d in vc_dirs:
            cand = os.path.join(d, dll)
            if os.path.isfile(cand):
                src = cand
                break
        if src:
            plan.append((src, dll, "vcruntime"))
        else:
            # 非致命：exe 自身可能静态链接或依赖系统已装运行库
            print("[提示] 未找到 %s（将依赖系统已有 VC 运行库）" % dll)

    total_bytes = 0
    copied = 0
    for src, dst_name, group in plan:
        dst = os.path.join(dest, dst_name)
        wrote = _copy_if_changed(src, dst)
        size = os.path.getsize(dst)
        total_bytes += size
        if wrote:
            copied += 1
        print("[%s] %-18s <- %s (%.1f KB, %s)" % (
            "copy" if wrote else "same", dst_name, src, size / 1024.0, group))

    # 清理上次留下但本次未选中/已过期的白名单外文件（不动未知文件）
    expected = {n.lower() for _s, n, _g in plan}
    known_previous = {n.lower() for n, _g in TOOLS}
    known_previous |= {d.lower() for d in LIBJXL_DLL_WHITELIST}
    known_previous |= {d.lower() for d in VCRUNTIME_DLLS}
    for fn in os.listdir(dest):
        low = fn.lower()
        if low in known_previous and low not in expected:
            try:
                os.remove(os.path.join(dest, fn))
                print("[remove] %s（本次白名单不再包含）" % fn)
            except OSError:
                pass

    print("[汇总] 目标目录：%s；文件 %d 个（新复制 %d），合计 %.2f MB"
          % (dest, len(plan), copied, total_bytes / (1024.0 * 1024.0)))
    if missing:
        print("[失败] 缺少必需工具：")
        for m in missing:
            print("       - " + m)
        return 1
    return 0


def check(dest):
    missing = []
    for name, _group in TOOLS:
        p = os.path.join(dest, name + ".exe")
        if not (os.path.isfile(p) and os.path.getsize(p) > 0):
            missing.append(name + ".exe")
    if missing:
        print("[失败] %s 缺少：%s" % (dest, ", ".join(missing)))
        return 1
    print("[OK] %s 工具齐全（%d 个 exe）" % (dest, len(TOOLS)))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="收集随包白名单 CLI 工具")
    ap.add_argument("--dest", default=DEFAULT_DEST, help="目标目录（默认 packaging/vendor_bin）")
    ap.add_argument("--check", action="store_true", help="只检查目标目录完整性")
    args = ap.parse_args(argv)
    if args.check:
        return check(args.dest)
    return stage(os.path.abspath(args.dest))


if __name__ == "__main__":
    sys.exit(main())
