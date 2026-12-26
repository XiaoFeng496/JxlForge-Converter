# -*- coding: utf-8 -*-
"""jpegli 命令行后端（cjpegli / djpegli）。

cjpegli 只接受 PNG/PPM/PAM 等无损中间图（不读 JPEG/WebP 等），因此上层路由
必须先解码成临时 PNG。输出始终是 8-bit JPEG（baseline JPEG 不支持更高位深）。
"""
from __future__ import annotations

from .. import i18n
from .base import Backend, BackendCapabilities, DecodeResult, EncodeResult
from . import tools

WINDOWS_DIRS = (
    r"C:/Program Files/libjpegli/bin",
    r"C:/Program Files/libjpegli",
)

NATIVE_INPUT_EXTS = frozenset({
    ".png", ".apng", ".ppm", ".pgm", ".pbm", ".pnm", ".pam", ".pgx", ".pfm",
})


def find_tool(name):
    return tools.find_tool(name, windows_dirs=WINDOWS_DIRS)


def build_args(input_path, output_path, quality=90, subsampling=None,
               progressive=None, xyb=False, std_quant=False,
               noadaptive_quantization=False, fixed_code=False):
    q = 90 if quality is None else int(round(float(quality)))
    q = max(1, min(100, q))
    args = ["cjpegli", input_path, output_path, "--quiet", "-q", str(q)]
    if subsampling:
        args.append("--chroma_subsampling=%s" % subsampling)
    if fixed_code:
        # cjpegli 强制要求 --fixed_code 必须与 -p 0（顺序编码）同时使用；
        # 即使同时勾了渐进扫描层数，这里也以 -p 0 为准避免编码器报错。
        args += ["--fixed_code", "-p", "0"]
    elif progressive is not None:
        args.extend(["-p", str(int(progressive))])
    if xyb:
        args.append("--xyb")
    if std_quant:
        args.append("--std_quant")
    if noadaptive_quantization:
        args.append("--noadaptive_quantization")
    return args


def encode(input_path, output_path, quality=90, subsampling=None,
           progressive=None, xyb=False, std_quant=False,
           noadaptive_quantization=False, fixed_code=False, priority=None):
    """Run cjpegli; returns ``(ok, message, tag)``."""
    from .. import converter
    exe = find_tool("cjpegli")
    if not exe:
        return False, i18n.t("未找到 cjpegli 可执行文件（请安装 jpegli 或将其加入 PATH）"), ""
    if priority is None:
        priority = converter.DEFAULT_PRIORITY
    q = 90 if quality is None else max(1, min(100, int(round(float(quality)))))
    args = build_args(input_path, output_path, quality=q,
                      subsampling=subsampling, progressive=progressive,
                      xyb=xyb, std_quant=std_quant,
                      noadaptive_quantization=noadaptive_quantization,
                      fixed_code=fixed_code)
    args[0] = exe
    ok, msg, _err = converter.run_command(args, priority=priority)
    return ok, msg, "[JPEGLI, q%d]" % q


def decode(input_path, output_path, bitdepth=8, priority=None):
    """Run djpegli to decode a JPEG into an RGB raster (PNG/PPM/...)."""
    from .. import converter
    exe = find_tool("djpegli")
    if not exe:
        return False, i18n.t("未找到 djpegli 可执行文件（请安装 jpegli 或将其加入 PATH）")
    if priority is None:
        priority = converter.DEFAULT_PRIORITY
    args = [exe, input_path, output_path, "--quiet"]
    if int(bitdepth) == 16:
        args.append("--bitdepth=16")
    ok, msg, _err = converter.run_command(args, priority=priority)
    return ok, msg


class JpegliCliBackend(Backend):
    name = "jpegli_cli"

    def capabilities(self):
        return BackendCapabilities(
            name=self.name,
            native_read_exts=NATIVE_INPUT_EXTS,
            native_encode_exts=frozenset({".jpg", ".jpeg", ".jpe", ".jfif"}),
            native_decode_exts=frozenset({".jpg", ".jpeg", ".jpe", ".jfif"}),
        )

    def encode(self, input_path, output_path, **opts):
        return EncodeResult(*encode(input_path, output_path, **opts))

    def decode(self, input_path, output_path, **opts):
        ok, msg = decode(input_path, output_path, **opts)
        return DecodeResult(ok, msg)
