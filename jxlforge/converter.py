# -*- coding: utf-8 -*-
"""libjxl 命令行的对外门面（兼容旧调用与测试桩点）。

实现已拆到 :mod:`jxlforge.backends.jxl_cli`（参数拼装、工具/版本/EXR 探测、
JXL 元数据判定）与 :class:`jxlforge.backends.jxl_cli.JxlCliBackend`（后端接口）。
本模块保留：

* 所有历史公开函数与同名签名（内部委托给 ``backends.jxl_cli``）；
* 子进程登记与终止（``_run`` / ``run_command`` / ``terminate_current`` 以及
  ``_current_process`` / ``_active_processes``）——进程管理本身与图片格式无关，
  自定义命令也复用同一套 ``_run``，因此「强制停止」对所有子进程一视同仁。

测试若替换 ``converter._run`` / ``converter.encode`` / ``converter.decode``，
本门面与上层路由都会动态取模块属性，替换照常生效。
"""
from __future__ import annotations

import os
import subprocess
import tempfile

from . import i18n
from .backends import base as _backend_base
from .backends import jxl_cli as _jxl_cli

# 常量与查找工具直接再导出（引用同一 dict / 同一实现）。
_PRIORITY_FLAGS = _jxl_cli._PRIORITY_FLAGS
DEFAULT_PRIORITY = _jxl_cli.DEFAULT_PRIORITY
_CREATE_NO_WINDOW = _jxl_cli._CREATE_NO_WINDOW

# Module-level handles to spawned processes, kept in this module so external
# code / tests inspecting ``converter._current_process`` see live values.
_current_process = None
_active_processes = set()


def terminate_current():
    """Terminate every child process currently spawned by this module."""
    global _current_process
    for proc in list(_active_processes):
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    proc = _current_process
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass


# ── 工具与参数（薄委托）────────────────────────────────────────────────
def detect_os():
    return _jxl_cli.detect_os()


def find_tool(tool_name):
    return _jxl_cli.find_tool(tool_name)


def check_tools():
    return _jxl_cli.check_tools()


def find_jxlinfo():
    return _jxl_cli.find_jxlinfo()


def get_cjxl_version():
    return _jxl_cli.get_cjxl_version()


def get_djxl_version():
    return _jxl_cli.get_djxl_version()


def cjxl_supports_exr():
    return _jxl_cli.cjxl_supports_exr()


def build_args(*args, **kwargs):
    return _jxl_cli.build_args(*args, **kwargs)


def parse_encoding_tag(text):
    return _jxl_cli.parse_encoding_tag(text)


def is_jpeg(path):
    """Return True if ``path`` is a JPEG file by extension（公共接口）。"""
    return _jxl_cli.is_jpeg(path)


# 历史别名：外部旧代码/测试若仍引用 _is_jpeg 不报错；新代码一律用 is_jpeg。
_is_jpeg = is_jpeg


# 共享同一份 JPEG 重建探测缓存，外部 ``converter._jpeg_recon_cache.clear()`` 直接生效。
_jpeg_recon_cache = _jxl_cli._jpeg_recon_cache


def is_lossless_jpeg_jxl(path):
    """判断 JXL 是否含无损 JPEG 重建数据；动态走本模块 find_jxlinfo/find_tool 以便测试替换。"""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    key = (os.path.abspath(path), mtime)
    if key in _jpeg_recon_cache:
        return _jpeg_recon_cache[key]
    result = _jxl_cli._detect_jpeg_recon(
        path,
        find_jxlinfo_fn=lambda: find_jxlinfo(),
        find_tool_fn=lambda name: find_tool(name),
    )
    _jpeg_recon_cache[key] = result
    return result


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
    """Encode via libjxl CLI; arguments and return contract unchanged."""
    return _jxl_cli.encode(
        input_path,
        output_path,
        effort=effort,
        distance=distance,
        quality=quality,
        lossless_jpeg=lossless_jpeg,
        priority=priority,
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


def decode(input_path, output_path, priority=DEFAULT_PRIORITY, num_threads=None):
    """Decode via djxl; returns ``(ok, message)`` as before."""
    return _jxl_cli.decode(
        input_path, output_path, priority=priority, num_threads=num_threads,
    )


def run_command(args, priority=DEFAULT_PRIORITY):
    """公共命令执行入口：执行任意命令并返回 ``(ok, message, stderr)``。

    与 ``_run`` 共用同一子进程登记表（内部动态调用 ``_run``），因此：
    * 用户「自定义命令」无需再触碰私有函数 ``converter._run``；
    * 强制停止时 ``terminate_current()`` 同样能杀掉自定义命令子进程。
    """
    return _run(args, priority=priority)


def get_jxl_backend() -> _backend_base.Backend:
    """返回默认 JXL 后端实例（动态绑定本模块 encode/decode/cjxl_supports_exr）。

    上层路由通过该后端发起转换时，测试对 ``converter.encode`` / ``decode`` /
    ``cjxl_supports_exr`` 的桩依然生效。
    """
    import sys as _sys
    _self = _sys.modules[__name__]

    def _enc(src, dst, **kw):
        res = _self.encode(src, dst, **kw)
        return res[0], res[1], (res[2] if len(res) > 2 else "")

    def _dec(src, dst, **kw):
        return _self.decode(src, dst, **kw)

    return _jxl_cli.JxlCliBackend(
        encode_fn=_enc,
        decode_fn=_dec,
        exr_support_fn=lambda: _self.cjxl_supports_exr(),
    )


def _run(args, priority=DEFAULT_PRIORITY):
    """Execute a command and return (success: bool, message: str, stderr: str).

    用 ``subprocess.Popen`` 显式 spawn 子进程，并登记到 ``_current_process``
    / ``_active_processes`` 供 :func:`terminate_current` 中断。

    **刻意不使用 ``communicate()`` 抓输出**：``communicate()`` 在 Windows 上遇到
    另一线程 ``TerminateProcess`` 杀进程时，读线程常迟迟收不到 EOF 而卡到子进程
    自然结束。这里把 stderr 重定向到一次性临时文件、stdout 丢弃，再用
    ``proc.wait()`` 等待，使「强制停止」即时生效。
    """
    global _current_process
    if args and args[0] in ("cjxl", "djxl", "jxlinfo"):
        resolved = find_tool(args[0])
        if resolved:
            args = [resolved] + list(args[1:])
    flag = _PRIORITY_FLAGS.get(priority, _PRIORITY_FLAGS[DEFAULT_PRIORITY])

    err_fd, err_path = tempfile.mkstemp(prefix="jxlforge_stderr_", suffix=".txt")
    try:
        try:
            proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=err_fd,
                creationflags=_CREATE_NO_WINDOW | flag,
            )
        except FileNotFoundError:
            try:
                os.close(err_fd)
            except OSError:
                pass
            _safe_remove(err_path)
            _current_process = None
            return False, i18n.t("未找到可执行文件：%s（请确认其已加入系统 PATH）") % args[0], ""
        except OSError as exc:
            try:
                os.close(err_fd)
            except OSError:
                pass
            _safe_remove(err_path)
            _current_process = None
            return False, i18n.t("执行命令失败：%s") % exc, ""
        err_fd = None
    except Exception:
        if err_fd is not None:
            try:
                os.close(err_fd)
            except OSError:
                pass
        _safe_remove(err_path)
        raise

    _current_process = proc
    _active_processes.add(proc)
    try:
        try:
            proc.wait()
        except Exception:
            pass
    finally:
        _active_processes.discard(proc)
        if _current_process is proc:
            _current_process = None

    stderr_text = ""
    try:
        with open(err_path, "rb") as fh:
            stderr_text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        stderr_text = ""
    _safe_remove(err_path)

    if proc.returncode != 0:
        detail = (stderr_text or "").strip() or i18n.t("未知错误")
        return False, i18n.t("命令返回错误（退出码 %d）：%s") % (proc.returncode, detail), stderr_text
    return True, i18n.t("操作成功完成。"), stderr_text


def _safe_remove(path):
    """Best-effort 删除临时文件；不存在或删除失败均静默忽略。"""
    try:
        os.remove(path)
    except OSError:
        pass
