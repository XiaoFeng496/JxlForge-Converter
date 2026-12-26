# -*- coding: utf-8 -*-
"""libwebp 命令行后端（cwebp / dwebp）。WebP 仅支持 8-bit。"""
from __future__ import annotations

from .. import i18n
from .base import Backend, BackendCapabilities, DecodeResult, EncodeResult
from . import tools

WINDOWS_DIRS = (
    r"C:/Program Files/libwebp/bin",
    r"C:/Program Files/libwebp",
)


def find_tool(name):
    return tools.find_tool(name, windows_dirs=WINDOWS_DIRS)


def build_args(input_path, output_path, quality=90, lossless=False,
               exact=True, method=None, metadata="all", preset=None,
               alpha_q=None, sharp_yuv=False, filter_strength=None,
               sharpness=None, target_size_kb=None):
    args = ["cwebp"]
    if preset:
        # cwebp 要求 -preset 必须最先出现（帮助：-preset must come first）。
        args += ["-preset", str(preset)]
    args += [input_path, "-o", output_path]
    if lossless:
        # 与 cwebp -lossless -m 6 -q 100 -exact 等价（最高档无损，保留透明区 RGB）；
        # 若用户显式指定 method 则以用户值为准。
        m = 6 if method is None else int(method)
        args += ["-lossless", "-m", str(m), "-q", "100"]
        if exact:
            args.append("-exact")
    else:
        q = 90 if quality is None else max(0, min(100, int(round(float(quality)))))
        args += ["-q", str(q)]
        if method is not None:
            args += ["-m", str(int(method))]
    if alpha_q is not None:
        args += ["-alpha_q", str(max(0, min(100, int(alpha_q))))]
    if sharp_yuv:
        args.append("-sharp_yuv")
    if filter_strength is not None:
        args += ["-f", str(max(0, min(100, int(filter_strength))))]
    if sharpness is not None:
        args += ["-sharpness", str(max(0, min(7, int(sharpness))))]
    if not lossless and target_size_kb is not None:
        # -size 以字节为单位；界面按 KB 输入。无损模式 cwebp 会忽略 -size。
        try:
            size_kb = int(target_size_kb)
        except (TypeError, ValueError):
            size_kb = 0
        if size_kb > 0:
            args += ["-size", str(size_kb * 1024)]
    if metadata:
        args += ["-metadata", str(metadata)]
    return args


def encode(input_path, output_path, quality=90, lossless=False, priority=None,
           **opts):
    """Run cwebp; returns ``(ok, message, tag)``."""
    from .. import converter
    exe = find_tool("cwebp")
    if not exe:
        return False, i18n.t("未找到 cwebp 可执行文件（请安装 libwebp 或将其加入 PATH）"), ""
    if priority is None:
        priority = converter.DEFAULT_PRIORITY
    args = build_args(input_path, output_path, quality=quality,
                      lossless=lossless, **opts)
    args[0] = exe
    ok, msg, _err = converter.run_command(args, priority=priority)
    if lossless:
        tag = "[WebP, lossless]"
    else:
        q = 90 if quality is None else max(0, min(100, int(round(float(quality)))))
        tag = "[WebP, q%d]" % q
    return ok, msg, tag


def decode(input_path, output_path, priority=None):
    from .. import converter
    exe = find_tool("dwebp")
    if not exe:
        return False, i18n.t("未找到 dwebp 可执行文件（请安装 libwebp 或将其加入 PATH）")
    if priority is None:
        priority = converter.DEFAULT_PRIORITY
    ok, msg, _err = converter.run_command([exe, input_path, "-o", output_path],
                                          priority=priority)
    return ok, msg


class WebPCliBackend(Backend):
    name = "webp_cli"

    def capabilities(self):
        return BackendCapabilities(
            name=self.name,
            native_read_exts=frozenset({".png", ".jpg", ".jpeg", ".webp", ".tif",
                                        ".tiff", ".ppm", ".pgm"}),
            native_encode_exts=frozenset({".webp"}),
            native_decode_exts=frozenset({".webp"}),
        )

    def encode(self, input_path, output_path, **opts):
        return EncodeResult(*encode(input_path, output_path, **opts))

    def decode(self, input_path, output_path, **opts):
        ok, msg = decode(input_path, output_path, **opts)
        return DecodeResult(ok, msg)
