# -*- coding: utf-8 -*-
"""libjxl 命令行后端（cjxl / djxl / jxlinfo）：参数拼装、工具探测与编码/解码实现。

进程实际 spawn / 登记 / 终止统一由 ``jxlforge.converter._run`` 执行（保留原有
模块级 ``_current_process`` 状态与测试桩点）。本模块只负责 JXL 专属知识，并通过
:class:`JxlCliBackend` 暴露与具体格式无关的后端接口。
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile

from .. import i18n
from .base import Backend, BackendCapabilities, DecodeResult, EncodeResult
from . import tools as _tools

# cjxl 编码时向 stderr 打印 "Encoding [<codec>, <mode>, effort: N]"，
# 抓取方括号内的完整原文作为状态页每文件的编码模式标签。
_ENCODING_TAG_RE = re.compile(r"Encoding\s*\[([^\]]+)\]")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Windows process-priority classes keyed by a stable string so the value can be
# persisted in QSettings and stay readable across platforms.
_PRIORITY_FLAGS = {
    "idle": getattr(subprocess, "IDLE_PRIORITY_CLASS", 0),
    "below_normal": getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
    "normal": getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0),
    "above_normal": getattr(subprocess, "ABOVE_NORMAL_PRIORITY_CLASS", 0),
    "high": getattr(subprocess, "HIGH_PRIORITY_CLASS", 0),
}
DEFAULT_PRIORITY = "below_normal"

# cjxl 原生支持的读图扩展名（实测 --help：JXL, PPM, PNM, PFM, PAM, PGX, PNG, APNG,
# GIF, JPEG；EXR 仅在部分 libjxl 构建中编入，须由 cjxl_supports_exr() 二次判定）。
NATIVE_READ_EXTS = frozenset({
    ".jxl", ".png", ".apng", ".gif", ".jpg", ".jpeg", ".jpe", ".jfif",
    ".ppm", ".pgm", ".pbm", ".pnm", ".pfm", ".pam", ".pgx",
})
EXR_EXT = ".exr"


def _default_runner(args, priority=DEFAULT_PRIORITY):
    """调用 converter._run（每次动态取模块属性，保证测试替换 converter._run 生效）。"""
    from .. import converter as _conv
    return _conv._run(args, priority=priority)


def terminate_current():
    from .. import converter as _conv
    return _conv.terminate_current()


def detect_os():
    """Return a normalized OS id: windows / macos / linux / unknown."""
    system = platform.system().lower()
    if system == "windows":
        return "windows"
    if system == "darwin":
        return "macos"
    if system == "linux":
        return "linux"
    return "unknown"


def _tool_search_dirs():
    """Directories to probe for a bundled libjxl copy（自带 jxlforge/bin 优先）。"""
    dirs = list(_tools.bundled_bin_dirs())
    dirs.append(os.path.dirname(sys.executable))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(meipass)
    return dirs


def _windows_default_dirs():
    """Common libjxl install locations."""
    return [
        r"C:\Program Files\libjxl\bin",
        r"C:\Program Files (x86)\libjxl\bin",
    ]


def find_tool(tool_name):
    """Locate a libjxl executable, preferring a bundled copy over system PATH."""
    for d in _tool_search_dirs():
        for ext in ("", ".exe", ".cmd", ".bat"):
            cand = os.path.join(d, tool_name + ext)
            if os.path.isfile(cand):
                return cand
    found = shutil.which(tool_name)
    if found:
        return found
    if detect_os() == "windows":
        for ext in (".exe", ".cmd", ".bat"):
            found = shutil.which(tool_name + ext)
            if found:
                return found
    if detect_os() == "windows":
        for d in _windows_default_dirs():
            cand = os.path.join(d, tool_name + ".exe")
            if os.path.isfile(cand):
                return cand
    return None


def check_tools():
    """Return a dict mapping cjxl / djxl to their paths or None."""
    return {
        "cjxl": find_tool("cjxl"),
        "djxl": find_tool("djxl"),
    }


def find_jxlinfo():
    """Locate the jxlinfo tool, preferring a bundled copy (see ``find_tool``)."""
    for d in _tool_search_dirs():
        for ext in ("", ".exe", ".cmd", ".bat"):
            cand = os.path.join(d, "jxlinfo" + ext)
            if os.path.isfile(cand):
                return cand
    found = shutil.which("jxlinfo")
    if found:
        return found
    if detect_os() == "windows":
        for ext in (".exe", ".cmd", ".bat"):
            found = shutil.which("jxlinfo" + ext)
            if found:
                return found
    if detect_os() == "windows":
        for d in _windows_default_dirs():
            cand = os.path.join(d, "jxlinfo.exe")
            if os.path.isfile(cand):
                return cand
    return None


def get_cjxl_version():
    """Return the cjxl version banner, e.g.

    ``JPEG XL encoder v0.13.0 5a7da83 [_AVX2_,SSE4,SSE2] {Clang 22.1.3}``

    ``--version`` prints ``cjxl v0.13.0 ...``; we normalize the leading
    ``cjxl `` to ``JPEG XL encoder `` so the banner matches the first line
    emitted by running cjxl with no arguments. Returns ``None`` when cjxl is
    missing or its version cannot be read.
    """
    path = find_tool("cjxl")
    if not path:
        return None
    try:
        result = subprocess.run(
            [path, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, ValueError):
        return None
    line = (result.stdout or result.stderr or "").strip().splitlines()
    if not line:
        return None
    banner = line[0].strip()
    if banner.startswith("cjxl "):
        banner = "JPEG XL encoder " + banner[len("cjxl "):]
    return banner


def get_djxl_version():
    """Return the djxl version banner, e.g.

    ``JPEG XL decoder v0.13.0 5a7da83 [_AVX2_,SSE4,SSE2] {Clang 22.1.3}``

    ``--version`` prints ``djxl v0.13.0 ...``; we normalize the leading
    ``djxl `` to ``JPEG XL decoder `` so the banner matches the first line
    emitted by running djxl with no arguments. Returns ``None`` when djxl is
    missing or its version cannot be read.
    """
    path = find_tool("djxl")
    if not path:
        return None
    try:
        result = subprocess.run(
            [path, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, ValueError):
        return None
    line = (result.stdout or result.stderr or "").strip().splitlines()
    if not line:
        return None
    banner = line[0].strip()
    if banner.startswith("djxl "):
        banner = "JPEG XL decoder " + banner[len("djxl "):]
    return banner


_cjxl_exr_support = None


def cjxl_supports_exr():
    """Return True iff the resolved cjxl build can read OpenEXR (.exr) input."""
    global _cjxl_exr_support
    if _cjxl_exr_support is not None:
        return _cjxl_exr_support
    exe = find_tool("cjxl")
    if not exe:
        _cjxl_exr_support = False
        return False
    try:
        result = subprocess.run(
            [exe, "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            creationflags=_CREATE_NO_WINDOW,
            timeout=15,
        )
        out = (result.stdout or "") + (result.stderr or "")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        out = ""
    _cjxl_exr_support = "exr" in out.lower()
    return _cjxl_exr_support


def build_args(
    input_path,
    output_path,
    effort=7,
    distance=None,
    quality=None,
    lossless_jpeg=None,
    progressive=False,
    modular=None,
    num_threads=None,
    brotli_effort=None,
    epf=None,
    noise=None,
    resampling=None,
    container=None,
    codestream_level=None,
    faster_decoding=None,
    strip=None,
    allow_jpeg_reconstruction=None,
):
    """Assemble the cjxl argument list for an encode, WITHOUT running it.

    ``lossless_jpeg`` here is the *resolved* flag value (``None`` / ``0`` / ``1``)
    — ``None`` means "don't pass the flag". ``encode`` computes that value from
    its boolean ``lossless_jpeg`` argument plus the JPEG auto-detection rule.
    """
    args = ["cjxl", input_path, output_path, "-e", str(effort)]
    if distance is not None:
        args += ["-d", str(distance)]
    if quality is not None:
        args += ["--quality", str(quality)]
    if lossless_jpeg is not None:
        args.append("--lossless_jpeg=%s" % lossless_jpeg)
    if progressive:
        args.append("--progressive")
    if modular is not None:
        args.append("--modular=%s" % modular)
    if faster_decoding is not None:
        args.append("--faster_decoding=%s" % faster_decoding)
    if num_threads is not None:
        args += ["--num_threads", str(num_threads)]
    if brotli_effort is not None:
        args.append("--brotli_effort=%s" % brotli_effort)
    if epf is not None:
        args.append("--epf=%s" % epf)
    if noise is not None:
        args.append("--noise=%s" % noise)
    if resampling is not None:
        args.append("--resampling=%s" % resampling)
    if container is not None:
        args.append("--container=%s" % container)
    if codestream_level is not None:
        args.append("--codestream_level=%s" % codestream_level)
    if allow_jpeg_reconstruction is not None:
        args.append("--allow_jpeg_reconstruction=%s" % int(allow_jpeg_reconstruction))
    # cjxl -x strip=exif / xmp：剥离指定元数据（用于「保留元数据」开关关闭时）。
    if strip:
        keys = (strip if isinstance(strip, (list, tuple, set))
                else [p.strip() for p in str(strip).split(",")])
        for key in keys:
            if key:
                args += ["-x", "strip=%s" % key]
    return args


def is_jpeg(path):
    """Return True if ``path`` looks like a JPEG file by extension."""
    return str(path).lower().endswith((".jpg", ".jpeg", ".jpe", ".jfif"))


# 保留旧私有名兼容外部直接引用。
_is_jpeg = is_jpeg


def encode(
    input_path,
    output_path,
    effort=7,
    distance=None,
    quality=None,
    lossless_jpeg=False,
    priority=DEFAULT_PRIORITY,
    progressive=False,
    modular=None,
    num_threads=None,
    brotli_effort=None,
    epf=None,
    noise=None,
    resampling=None,
    container=None,
    codestream_level=None,
    faster_decoding=None,
    strip=None,
    allow_jpeg_reconstruction=None,
):
    """Run cjxl to encode ``input_path`` into a JPEG XL file at ``output_path``.

    ``lossless_jpeg=True`` adds ``--lossless_jpeg=1``; JPEG inputs with lossy
    quality and ``lossless_jpeg=False`` explicitly pass ``--lossless_jpeg=0``
    to avoid newer cjxl builds' default ``=1`` rejecting ``quality < 100``.
    """
    lj_flag = None
    if lossless_jpeg:
        lj_flag = 1
    elif is_jpeg(input_path) and quality is not None:
        lj_flag = 0
    args = build_args(
        input_path,
        output_path,
        effort=effort,
        distance=distance,
        quality=quality,
        lossless_jpeg=lj_flag,
        progressive=progressive,
        modular=modular,
        num_threads=num_threads,
        brotli_effort=brotli_effort,
        epf=epf,
        noise=noise,
        resampling=resampling,
        container=container,
        codestream_level=codestream_level,
        faster_decoding=faster_decoding,
        strip=strip,
        allow_jpeg_reconstruction=allow_jpeg_reconstruction,
    )
    ok, msg, err = _default_runner(args, priority=priority)
    tag = parse_encoding_tag(err)
    return ok, msg, tag


def decode(input_path, output_path, priority=DEFAULT_PRIORITY, num_threads=None):
    """Run djxl to decode a JPEG XL file into output_path (raster format by suffix)."""
    args = ["djxl", input_path, output_path]
    if num_threads is not None:
        args += ["--num_threads", str(num_threads)]
    ok, msg, _ = _default_runner(args, priority=priority)
    return ok, msg


def parse_encoding_tag(text):
    """从 cjxl 真实 stderr 输出里提取编码模式标签（含方括号）；无匹配返回空串。"""
    if not text:
        return ""
    m = _ENCODING_TAG_RE.search(text)
    if not m:
        return ""
    return "[" + m.group(1).strip() + "]"


_jpeg_recon_cache = {}


def is_lossless_jpeg_jxl(path):
    """判断 JXL 是否由「无损 JPEG 重编码」生成（可经 djxl 比特级还原为原 JPG）。"""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    key = (os.path.abspath(path), mtime)
    if key in _jpeg_recon_cache:
        return _jpeg_recon_cache[key]
    result = _detect_jpeg_recon(path)
    _jpeg_recon_cache[key] = result
    return result


def _detect_jpeg_recon(path, find_jxlinfo_fn=None, find_tool_fn=None):
    """is_lossless_jpeg_jxl 的实际探测（无缓存）；可注入工具查找函数供门面动态转发。"""
    jxlinfo = (find_jxlinfo_fn or find_jxlinfo)()
    if jxlinfo:
        try:
            proc = subprocess.run(
                [jxlinfo, path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=_CREATE_NO_WINDOW,
            )
        except (OSError, ValueError):
            return None
        out = (proc.stdout or "") + (proc.stderr or "")
        if "JPEG bitstream reconstruction data available" in out:
            return True
        if proc.returncode == 0:
            return False
        return None

    djxl = (find_tool_fn or find_tool)("djxl")
    if not djxl:
        return None
    fd, tmp = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        try:
            proc = subprocess.run(
                [djxl, path, tmp],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=_CREATE_NO_WINDOW,
            )
        except (OSError, ValueError):
            return None
        err = proc.stderr or ""
        if "could not decode losslessly to JPEG" in err:
            return False
        if "Reconstructed to JPEG" in err:
            return True
        return None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


class JxlCliBackend(Backend):
    """libjxl CLI 后端适配器。

    默认调用本模块的 ``encode``/``decode``（最终落到 ``converter._run``）；
    也可注入 ``encode_fn``/``decode_fn``（如门面态注入 ``converter.encode``，
    使测试对 ``converter.encode`` 的桩继续生效）。
    """

    name = "libjxl_cli"

    def __init__(self, encode_fn=None, decode_fn=None, exr_support_fn=None):
        self._encode_fn = encode_fn
        self._decode_fn = decode_fn
        self._exr_support_fn = exr_support_fn

    def capabilities(self) -> BackendCapabilities:
        exts = set(NATIVE_READ_EXTS)
        supports_exr = (self._exr_support_fn() if self._exr_support_fn
                        else cjxl_supports_exr())
        if supports_exr:
            exts.add(EXR_EXT)
        return BackendCapabilities(
            name=self.name,
            native_read_exts=frozenset(exts),
            native_encode_exts=frozenset({".jxl"}),
            native_decode_exts=frozenset({".png", ".jpg", ".jpeg", ".ppm", ".pam", ".pfm", ".tiff", ".tif"}),
            supports_lossless_jpeg=True,
        )

    def can_read(self, input_path) -> bool:
        ext = os.path.splitext(str(input_path))[1].lower()
        if ext == EXR_EXT:
            supports_exr = (self._exr_support_fn() if self._exr_support_fn
                            else cjxl_supports_exr())
            return bool(supports_exr)
        return ext in NATIVE_READ_EXTS

    def encode(self, input_path, output_path, **opts) -> EncodeResult:
        if self._encode_fn is not None:
            ok, msg, tag = self._encode_fn(input_path, output_path, **opts)
        else:
            ok, msg, tag = encode(input_path, output_path, **opts)
        return EncodeResult(bool(ok), msg, tag or "", path_taken="native")

    def decode(self, input_path, output_path, **opts) -> DecodeResult:
        if self._decode_fn is not None:
            res = self._decode_fn(input_path, output_path, **opts)
        else:
            res = decode(input_path, output_path, **opts)
        ok, msg = res[0], res[1]
        tag = res[2] if len(res) > 2 else ""
        return DecodeResult(bool(ok), msg, tag or "", path_taken="decode")

    def supports_exr(self) -> bool:
        if self._exr_support_fn is not None:
            return bool(self._exr_support_fn())
        return bool(cjxl_supports_exr())
