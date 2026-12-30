# -*- coding: utf-8 -*-
"""libavif 命令行后端（avifenc / avifdec）。

* 输出位深 8/10/12（AV1 上限 12-bit，不存在 16-bit AVIF）；
* 输入高位深 AVIF 用 ``avifdec -d 16`` 输出 16-bit PNG 再走高位深链；
* 解/编码均只能通过 CLI（Pillow 内置 libavif 仅 8-bit 输出）。
"""
from __future__ import annotations

from .. import i18n
from .base import Backend, BackendCapabilities, DecodeResult, EncodeResult
from . import tools

WINDOWS_DIRS = (
    r"C:/Program Files/libavif",
)


def find_tool(name):
    return tools.find_tool(name, windows_dirs=WINDOWS_DIRS)


def get_version():
    """返回 avifenc 的版本信息（去掉前缀 ``Version: ``）；失败返回 None。"""
    line = tools.probe_version(find_tool("avifenc"), ["--version"])
    if not line:
        return None
    if line.startswith("Version:"):
        line = line[len("Version:"):].strip()
    return line


def build_args(input_path, output_path, quality=90, lossless=False, depth=8,
               speed=None, subsampling=None, jobs=None, yuv_range=None,
               progressive=False, ignore_exif=False, ignore_xmp=False,
               ignore_icc=False):
    d = 8 if depth is None else int(depth)
    if d not in (8, 10, 12):
        d = 8
    args = ["avifenc", input_path, output_path, "-d", str(d)]
    sp = None if speed is None else max(0, min(10, int(speed)))
    if lossless:
        args.append("-l")
    else:
        q = 90 if quality is None else max(0, min(100, int(round(float(quality)))))
        args += ["-q", str(q), "-s", str(6 if sp is None else sp)]
    if lossless and sp is not None:
        # 无损也可显式指定速度档位（avifenc 接受 -l 与 -s 并存）。
        args += ["-s", str(sp)]
    # subsampling: None=保持历史默认（有损 420，无损不传）；""/"auto"=不传，交给工具自动判断。
    if subsampling is None:
        sub = None if lossless else "420"
    elif str(subsampling).lower() in ("", "auto"):
        sub = None
    else:
        sub = str(subsampling)
    if sub:
        args += ["-y", sub]
    if yuv_range and str(yuv_range).lower() != "auto":
        args += ["-r", str(yuv_range)]
    if progressive:
        args.append("--progressive")
    if jobs is not None:
        args += ["-j", str(int(jobs))]
    # 「保留元数据 / 颜色配置」总开关关闭时，让 avifenc 忽略输入中的对应元数据。
    if ignore_exif:
        args.append("--ignore-exif")
    if ignore_xmp:
        args.append("--ignore-xmp")
    if ignore_icc:
        args.append("--ignore-icc")
    return args


def encode(input_path, output_path, quality=90, lossless=False, depth=8,
           speed=None, subsampling=None, jobs=None, yuv_range=None,
           progressive=False, priority=None, ignore_exif=False, ignore_xmp=False,
           ignore_icc=False):
    """Run avifenc; returns ``(ok, message, tag)``."""
    from .. import converter
    exe = find_tool("avifenc")
    if not exe:
        return False, i18n.t("未找到 avifenc 可执行文件（请安装 libavif 或将其加入 PATH）"), ""
    if priority is None:
        priority = converter.DEFAULT_PRIORITY
    args = build_args(input_path, output_path, quality=quality, lossless=lossless,
                      depth=depth, speed=speed, subsampling=subsampling, jobs=jobs,
                      yuv_range=yuv_range, progressive=progressive,
                      ignore_exif=ignore_exif, ignore_xmp=ignore_xmp,
                      ignore_icc=ignore_icc)
    args[0] = exe
    ok, msg, _err = converter.run_command(args, priority=priority)
    if lossless:
        tag = "[AVIF, lossless, %dbit]" % int(depth)
    else:
        q = 90 if quality is None else max(0, min(100, int(round(float(quality)))))
        tag = "[AVIF, q%d, %dbit]" % (q, int(depth))
    return ok, msg, tag


def decode(input_path, output_path, depth=16, priority=None):
    """Run avifdec to PNG (``-d 16`` keeps 10/12-bit AVIF values)."""
    from .. import converter
    exe = find_tool("avifdec")
    if not exe:
        return False, i18n.t("未找到 avifdec 可执行文件（请安装 libavif 或将其加入 PATH）")
    if priority is None:
        priority = converter.DEFAULT_PRIORITY
    args = [exe, "-d", str(int(depth)), input_path, output_path]
    ok, msg, _err = converter.run_command(args, priority=priority)
    return ok, msg


class AvifCliBackend(Backend):
    name = "avif_cli"

    def capabilities(self):
        return BackendCapabilities(
            name=self.name,
            native_read_exts=frozenset({".avif"}),
            native_encode_exts=frozenset({".avif"}),
            native_decode_exts=frozenset({".avif"}),
        )

    def encode(self, input_path, output_path, **opts):
        return EncodeResult(*encode(input_path, output_path, **opts))

    def decode(self, input_path, output_path, **opts):
        ok, msg = decode(input_path, output_path, **opts)
        return DecodeResult(ok, msg)
