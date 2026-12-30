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


def get_version():
    """返回 cwebp 的版本号（如 ``1.6.0``）；未找到或读取失败返回 None。"""
    return tools.probe_version(find_tool("cwebp"), ["-version"])


def build_args(input_path, output_path, quality=None, lossless=False,
               exact=True, method=None, metadata="all", preset=None,
               alpha_q=None, sharp_yuv=False, filter_strength=None,
               sharpness=None, target_size_kb=None):
    args = ["cwebp"]
    if preset:
        # cwebp 要求 -preset 必须最先出现（帮助：-preset must come first）。
        args += ["-preset", str(preset)]
    args += [input_path, "-o", output_path]
    # -size 以字节为单位；界面按 KB 输入。无损模式 cwebp 会忽略 -size。
    size_kb = None
    if not lossless and target_size_kb is not None:
        try:
            _size_kb = int(target_size_kb)
        except (TypeError, ValueError):
            _size_kb = 0
        if _size_kb > 0:
            size_kb = _size_kb
    if lossless:
        # cwebp 无损下 -q 是「压缩强度」（0 最快、100 最大压缩率），不是画质；
        # 默认 75（与 cwebp 裸默认一致），可由界面「无损压缩强度」条调节。
        # -m 默认 6；-exact 默认开启，保留透明区不可见 RGB。
        m = 6 if method is None else int(method)
        q = 75 if quality is None else max(0, min(100, int(round(float(quality)))))
        args += ["-lossless", "-m", str(m), "-q", str(q)]
        if exact:
            args.append("-exact")
    else:
        # 指定 -size 时 cwebp 会自行反复试压逼近目标大小，-q 此时是多余参数，
        # 不输出以免让人误以为质量条仍然生效。
        if size_kb is None:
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
    if size_kb is not None:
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
