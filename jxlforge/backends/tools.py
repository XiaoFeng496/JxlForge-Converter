# -*- coding: utf-8 -*-
"""外部命令行工具的统一定位：随包自带目录优先，系统 PATH / 常见安装目录兜底。

打包版把白名单工具放在 ``<bundle>/_internal/jxlforge/bin/``（源码态即
``<repo>/jxlforge/bin/``）。本模块负责给出这个目录并封装 ``find_tool``，供各
CLI 后端（libjxl / jpegli / libwebp / libavif）共用。
"""
from __future__ import annotations

import os
import shutil
import sys


def bundled_bin_dirs():
    """自带工具目录（按优先级）。可用 ``JXLFORGE_BIN_DIR`` 覆盖（测试/便携环境）。"""
    dirs = []
    env = os.environ.get("JXLFORGE_BIN_DIR")
    if env:
        dirs.append(env)
    pkg_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    dirs.append(os.path.join(pkg_dir, "bin"))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(os.path.join(meipass, "jxlforge", "bin"))
    out = []
    seen = set()
    for d in dirs:
        key = os.path.normcase(os.path.abspath(d))
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _exe_suffixes():
    if os.name == "nt":
        return ("", ".exe", ".cmd", ".bat")
    return ("",)


def _look_in_dirs(dirs, name):
    for d in dirs:
        if not d:
            continue
        for ext in _exe_suffixes():
            cand = os.path.join(d, name + ext)
            if os.path.isfile(cand):
                return cand
    return None


def find_tool(name, search_dirs=(), windows_dirs=()):
    """定位可执行文件：自带 bin 目录 → ``search_dirs`` → PATH → 常见安装目录。

    ``search_dirs`` 供既有 libjxl 逻辑保持原搜索顺序（exe 同目录 / _MEIPASS）；
    ``windows_dirs`` 仅在 Windows 上作为最后兜底（如 ``C://Program Files\\libjpegli\\bin``）。
    """
    dirs = list(bundled_bin_dirs()) + list(search_dirs or ())
    found = _look_in_dirs(dirs, name)
    if found:
        return found
    found = shutil.which(name)
    if not found and os.name == "nt":
        for ext in (".exe", ".cmd", ".bat"):
            found = shutil.which(name + ext)
            if found:
                break
    if found:
        return found
    if os.name == "nt":
        found = _look_in_dirs(windows_dirs or (), name)
        if found:
            return found
    return None


def probe_version(exe, args):
    """运行 ``exe args`` 并返回首个非空输出行（版本横幅）；失败返回 None。"""
    import subprocess

    if not exe:
        return None
    try:
        r = subprocess.run(
            [exe] + list(args),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001
        return None
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    return lines[0] if lines else None
