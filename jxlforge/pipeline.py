# -*- coding: utf-8 -*-
"""统一转换路由层：把「源格式 × 动作链 × 输出格式」的路径决策收在一处。

原先这些分支分散在 ``ConvertWorker`` 的三四个方法里（有动作、无动作编码、Pillow
中转各写一遍 EXR/HEIC/高位深/兜底逻辑）。本模块集中承担路由；``ConvertWorker``
保留同名薄包装以兼容既有测试对实例方法的 patch。

解耦与兼容约定：
* 所有 cjxl/djxl 调用经 ``converter.encode`` / ``converter.decode``（运行时模块属性
  查找），因此测试替换 ``converter.encode`` 等依然生效；
* 自定义命令经公共接口 ``converter.run_command``（内部与 ``_run`` 共用子进程登记，
  不再触碰私有函数，同时「强制停止」照样能杀自定义命令）；
* 高位深路径：优先走 :mod:`jxlforge.imagedoc`（numpy float32 + 16bit PNG 中转）保持
  位深；只有确会发生不可逆降位时才追加原有高位深警告文案。
"""
from __future__ import annotations

import os
import shlex

from . import converter, i18n, imagedoc, processor
from .backends.base import EncodeResult

# 「cjxl 原生读不了、必须由 Pillow 中转」的位图格式（与原 main_window 定义一致）。
PILLOW_TRANSIT_EXTS = frozenset({
    ".bmp", ".tif", ".tiff", ".webp", ".avif", ".ico", ".heic", ".heif",
})
HEIF_EXTS = frozenset({".heic", ".heif"})

# 高位深策略：
#   preserve  —— 能保位深就走 16bit 链；实在不支持则按策略 A 回退 8bit 并给出警告
#   downsample —— 强制走原 8bit 动作/中转路径（用于测试或用户主动降位）
DEFAULT_HIGH_DEPTH_POLICY = "preserve"

_HEIF_OPENER_REGISTERED = False
_HEIF_PROBE_DONE = False


def ensure_heif_opener():
    """注册 pi_heif 的 HEIF/HEIC opener；返回是否可用（结果缓存）。"""
    global _HEIF_OPENER_REGISTERED, _HEIF_PROBE_DONE
    if _HEIF_PROBE_DONE:
        return _HEIF_OPENER_REGISTERED
    try:
        import pi_heif
        pi_heif.register_heif_opener()
        _HEIF_OPENER_REGISTERED = True
    except Exception:
        _HEIF_OPENER_REGISTERED = False
    _HEIF_PROBE_DONE = True
    return _HEIF_OPENER_REGISTERED


def _hi_depth_warning(label, warnings):
    if label and warnings is not None:
        warnings.append(
            i18n.t("输入为 %s 高位深图像，已降采样至 8-bit，高位深（HDR）数据不可逆丢失。")
            % label
        )


def run_custom_command(custom_cmd, src, out_path, priority=converter.DEFAULT_PRIORITY):
    """执行自定义命令（替换占位符后走公共 ``converter.run_command``），返回三元组。"""
    cmd = (custom_cmd or "").replace("<输入>", src).replace(
        "<输出>", out_path
    ).replace("<input>", src).replace("<output>", out_path)
    try:
        tokens = shlex.split(cmd, posix=False)
    except ValueError as exc:
        return False, i18n.t("自定义命令解析失败：%s") % exc, ""
    if not tokens:
        return False, i18n.t("自定义命令为空。"), ""
    ok, msg, err = converter.run_command(tokens, priority=priority)
    return ok, msg, converter.parse_encoding_tag(err)


def convert_jxl_direct(src, out_path, out_is_jxl, encode_kwargs=None, decode_kwargs=None):
    """无动作、非自定义命令的 .jxl 输入路径：JXL 直通重编码 或 djxl 解码成栅格图。"""
    encode_kwargs = dict(encode_kwargs or {})
    decode_kwargs = dict(decode_kwargs or {})
    if out_is_jxl:
        encode_kwargs.pop("lossless_jpeg", None)
        ok, message, tag = converter.encode(src, out_path, **encode_kwargs)
        return EncodeResult(ok, message, tag or "", path_taken="native_jxl")
    res = converter.decode(src, out_path, **decode_kwargs)
    ok, message = res[0], res[1]
    return EncodeResult(ok, message, "", path_taken="djxl_decode")


def convert_one(src, out_path, out_is_jxl, *, actions=None, custom_cmd=None,
                encode_kwargs=None, decode_kwargs=None, tmp_files=None,
                warnings=None, priority=converter.DEFAULT_PRIORITY,
                stopped_fn=None, high_depth_policy=DEFAULT_HIGH_DEPTH_POLICY):
    """单文件完整路由入口（不依赖 ConvertWorker 实例，便于独立测试）。"""
    tmp_files = tmp_files if tmp_files is not None else []
    if custom_cmd:
        ok, msg, tag = run_custom_command(custom_cmd, src, out_path, priority=priority)
        return EncodeResult(ok, msg, tag, path_taken="custom")
    if actions:
        return process_with_actions(
            src, out_path, out_is_jxl, actions, tmp_files,
            decode_kwargs=decode_kwargs, encode_kwargs=encode_kwargs,
            warnings=warnings, high_depth_policy=high_depth_policy,
        )
    if src.lower().endswith(".jxl"):
        return convert_jxl_direct(src, out_path, out_is_jxl,
                                  encode_kwargs=encode_kwargs, decode_kwargs=decode_kwargs)
    return encode_source(
        src, out_path, tmp_files, encode_kwargs=encode_kwargs,
        warnings=warnings, stopped_fn=stopped_fn, high_depth_policy=high_depth_policy,
    )


def _try_high_depth_actions(src, out_path, out_is_jxl, actions, tmp_files,
                            decode_kwargs, encode_kwargs):
    """尝试保位深动作链。返回 ``EncodeResult`` 或 ``None``（不适用/不支持保位深时回退）。"""
    if not imagedoc.NUMPY_AVAILABLE:
        return None
    if not imagedoc.probe_bit_depth(src):
        return None  # 非高位深源直接走原 8bit 路径，行为与历史完全一致

    def _dec(a, b):
        return converter.decode(a, b, **dict(decode_kwargs or {}))

    def _enc_lossless(a, b):
        kw = dict(encode_kwargs or {})
        kw.pop("lossless_jpeg", None)
        kw["distance"] = 0
        kw["quality"] = None
        # cjxl 临时无损中转不应继承用户的有损 -d/--quality（已覆盖为 -d 0）
        res = converter.encode(a, b, **kw)
        return res[0], res[1]

    try:
        doc = imagedoc.load_high_depth_doc(src, tmp_files, _dec, _enc_lossless)
    except imagedoc.UnsupportedHighDepthError:
        return None
    except Exception:
        return None

    if doc.bit_depth < 16:
        # 实际只是 8bit（如 8bit JXL）：走与旧代码一致的 8bit 动作逻辑，像素更贴近历史结果
        img = doc.to_pillow_8bit().convert("RGBA")
        out = processor.apply_actions(img, actions)
        if out_is_jxl:
            tmp_png = _make_temp_png(tmp_files)
            out.save(tmp_png, "PNG")
            ok, msg, tag = converter.encode(tmp_png, out_path, **dict(encode_kwargs or {}))
            return EncodeResult(ok, msg, tag or "", path_taken="pillow_png_jxl")
        out.save(out_path)
        return EncodeResult(True, i18n.t("已保存为 PNG。"), "", path_taken="pillow_png")

    out_doc = imagedoc.apply_actions_imagedoc(doc, actions)
    if out_is_jxl:
        tmp_png = _make_temp_png(tmp_files)
        out_doc.save_png(tmp_png)
        ok, msg, tag = converter.encode(tmp_png, out_path, **dict(encode_kwargs or {}))
        return EncodeResult(ok, msg, tag or "", path_taken="high_depth_16_png_jxl")
    if out_path.lower().endswith(".png"):
        out_doc.save_png(out_path)
        return EncodeResult(True, i18n.t("已保存为 PNG。"), "", path_taken="high_depth_png")
    out_doc.to_pillow_8bit().save(out_path)
    return EncodeResult(True, i18n.t("已保存为 PNG。"), "", path_taken="high_depth_raster")


def process_with_actions(src, out_path, out_is_jxl, actions, tmp_files,
                         decode_kwargs=None, encode_kwargs=None,
                         warnings=None, high_depth_policy=DEFAULT_HIGH_DEPTH_POLICY):
    """带动作链的单文件路由：EXR 拦截 → 保位深 16bit 链 → 原 Pillow 8bit 链。"""
    encode_kwargs = dict(encode_kwargs or {})
    decode_kwargs = dict(decode_kwargs or {})

    if src.lower().endswith(".exr"):
        if not converter.cjxl_supports_exr():
            return EncodeResult(False, i18n.t(
                "当前 libjxl 构建不支持 EXR（OpenEXR）输入，无法转换为 JXL。"
                "请改用支持 EXR 的 libjxl 版本，或将 EXR 先转为 PNG/TIFF。"
            ), "", path_taken="exr_blocked")
        return EncodeResult(False, i18n.t(
            "已为 EXR 启用编辑动作，但 Pillow 无法解码 EXR 像素（仅 libjxl 能读取）。"
            "请取消动作直接转换为 JXL，或先将 EXR 转为 PNG/TIFF 后再处理。"
        ), "", path_taken="exr_blocked")

    if high_depth_policy != "downsample":
        hd = _try_high_depth_actions(src, out_path, out_is_jxl, actions, tmp_files,
                                     decode_kwargs, encode_kwargs)
        if hd is not None:
            return hd

    # 原 Pillow 8bit 路径（I;16/I/F 按比例缩放，其余按 8bit RGBA 处理）
    if not processor.AVAILABLE:
        return EncodeResult(False, i18n.t("Pillow 未安装，无法执行图像处理动作。"), "",
                            path_taken="pillow_missing")
    from PIL import Image

    if src.lower().endswith(".jxl"):
        tmp_src = _make_temp_png(tmp_files)
        res = converter.decode(src, tmp_src, **decode_kwargs)
        ok, msg = res[0], res[1]
        if not ok:
            return EncodeResult(False, i18n.t("djxl 解码失败：%s") % msg, "",
                                path_taken="djxl_failed")
        img = Image.open(tmp_src)
    else:
        img = Image.open(src)

    _depth = processor.is_high_bit_depth(img) or imagedoc.probe_bit_depth(src)
    _hi_depth_warning(_depth, warnings)

    out = processor.apply_actions(img, actions)
    if out_is_jxl:
        tmp_png = _make_temp_png(tmp_files)
        out.save(tmp_png, "PNG")
        ok, msg, tag = converter.encode(tmp_png, out_path, **encode_kwargs)
        return EncodeResult(ok, msg, tag or "", path_taken="pillow_png_jxl")
    out.save(out_path)
    return EncodeResult(True, i18n.t("已保存为 PNG。"), "", path_taken="pillow_png")


def encode_source(src, out_path, tmp_files, encode_kwargs=None, warnings=None,
                  stopped_fn=None, high_depth_policy=DEFAULT_HIGH_DEPTH_POLICY):
    """无动作的非 JXL 源路由（原 ConvertWorker._encode_source 逻辑，单一真源）。"""
    encode_kwargs = dict(encode_kwargs or {})
    ext = os.path.splitext(src)[1].lower()

    if out_path.lower().endswith(".png"):
        if not processor.AVAILABLE:
            return EncodeResult(False, i18n.t("输出 PNG 需要 Pillow 支持（请先安装 Pillow）"), "",
                                path_taken="pillow_missing")
        from PIL import Image
        # 16bit TIFF/PNG 若直读器可用，优先写真 16bit PNG（避免 Pillow 把彩色 16bit 砍成 8bit）
        src_depth = imagedoc.probe_bit_depth(src)
        try:
            wrote_16 = False
            if (src_depth and high_depth_policy != "downsample"
                    and imagedoc.NUMPY_AVAILABLE):
                try:
                    doc = imagedoc.load_high_depth_doc(src, tmp_files, _default_decode)
                    doc.save_png(out_path)
                    wrote_16 = True
                except Exception:
                    wrote_16 = False
            if not wrote_16:
                img = Image.open(src)
                icc = img.info.get("icc_profile")
                if high_depth_policy == "downsample":
                    img = _to_8bit_image(img)
                    icc = None
                if icc:
                    img.save(out_path, "PNG", icc_profile=icc)
                else:
                    img.save(out_path, "PNG")
            # 按实际落盘 PNG 位深判断是否发生降位（消除 I;16 灰度假警告、补上彩色 16bit 真警告）
            if src_depth:
                ihdr = imagedoc.png_ihdr(out_path)
                out_bd = ihdr[2] if ihdr else 8
                if out_bd < 16:
                    _hi_depth_warning(src_depth, warnings)
            return EncodeResult(True, i18n.t("已保存为 PNG（Pillow 解码）。"), "",
                                path_taken="pillow_png")
        except Exception as exc:
            detail = str(exc).replace(chr(92) + chr(92), chr(92))
            return EncodeResult(False, i18n.t("Pillow 解码失败：%s") % detail, "",
                                path_taken="pillow_png_failed")

    if ext == ".exr":
        if not converter.cjxl_supports_exr():
            return EncodeResult(False, i18n.t("当前 libjxl 构建不支持 EXR（OpenEXR）输入，无法转换为 JXL。请改用支持 EXR 的 libjxl 版本，或将 EXR 先转为 PNG/TIFF。"), "",
                                path_taken="exr_blocked")
        ok, msg, tag = converter.encode(src, out_path, **encode_kwargs)
        return EncodeResult(ok, msg, tag or "", path_taken="native_exr")

    if ext in PILLOW_TRANSIT_EXTS:
        if ext in HEIF_EXTS and not ensure_heif_opener():
            return EncodeResult(False, i18n.t("HEIC/HEIF 需要安装 pi-heif 才能转换：pip install pi-heif"), "",
                                path_taken="heif_missing")
        return encode_via_pillow(src, out_path, tmp_files, encode_kwargs=encode_kwargs,
                                 warnings=warnings, high_depth_policy=high_depth_policy)

    ok, message, tag = converter.encode(src, out_path, **encode_kwargs)
    if ok:
        return EncodeResult(ok, message, tag or "", path_taken="native")
    # 停止后禁止二次兜底 spawn（避免「停止」被重试架空）
    if stopped_fn is not None and stopped_fn():
        return EncodeResult(False, message, tag or "", path_taken="stopped")
    return encode_via_pillow(src, out_path, tmp_files, native_error=message,
                             encode_kwargs=encode_kwargs, warnings=warnings,
                             high_depth_policy=high_depth_policy)


def encode_via_pillow(src, out_path, tmp_files, native_error="", encode_kwargs=None,
                      warnings=None, high_depth_policy=DEFAULT_HIGH_DEPTH_POLICY):
    """Pillow（或高位深 TIFF 直读器）解码为临时 PNG（保留 ICC / 16bit）再交 cjxl。"""
    encode_kwargs = dict(encode_kwargs or {})
    if not processor.AVAILABLE:
        base = (native_error + "\n    ") if native_error else ""
        return EncodeResult(False, base + "（提示：安装 Pillow 后可兼容 WebP 等更多输入格式）", "",
                            path_taken="pillow_missing")
    from PIL import Image
    ensure_heif_opener()

    src_depth = imagedoc.probe_bit_depth(src)
    tmp_png = _make_temp_png(tmp_files)
    wrote_16 = False
    if src_depth and high_depth_policy != "downsample" and imagedoc.NUMPY_AVAILABLE:
        try:
            doc = imagedoc.load_high_depth_doc(src, tmp_files, _default_decode)
            doc.save_png(tmp_png)
            wrote_16 = True
        except Exception:
            wrote_16 = False
    if not wrote_16:
        try:
            img = Image.open(src)
            if high_depth_policy == "downsample":
                img = _to_8bit_image(img)
            icc = None if high_depth_policy == "downsample" else img.info.get("icc_profile")
            if icc:
                img.save(tmp_png, "PNG", icc_profile=icc)
            else:
                img.save(tmp_png, "PNG")
        except Exception as exc:
            detail = str(exc).replace("\\\\", "\\")
            return EncodeResult(False, i18n.t("cjxl 无法读取该输入格式，且 Pillow 解码失败：%s") % detail, "",
                                path_taken="pillow_failed")

    if src_depth:
        ihdr = imagedoc.png_ihdr(tmp_png)
        out_bd = ihdr[2] if ihdr else 8
        if out_bd < 16:
            _hi_depth_warning(src_depth, warnings)

    res = converter.encode(tmp_png, out_path, **encode_kwargs)
    ok2, msg2, tag2 = res[0], res[1], (res[2] if len(res) > 2 else "")
    if ok2:
        return EncodeResult(True, i18n.t("通过 Pillow 兼容解码（输入格式 cjxl 不支持）后编码完成。"),
                            tag2 or "", path_taken="pillow_transit")
    return EncodeResult(False, msg2, tag2 or "", path_taken="pillow_transit_failed")


def _default_decode(a, b):
    return converter.decode(a, b)


def _to_8bit_image(img):
    """按比例归一化到 8bit 并确保 Pillow 模式落盘 PNG 为 8bit（I 模式默认写 16bit）。"""
    out = processor._normalize_to_8bit(img)
    if out.mode in ("I", "F", "I;16", "I;16B", "I;16L", "I;16N"):
        out = out.convert("L")
    return out


def _make_temp_png(tmp_files):
    import tempfile
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    tmp_files.append(path)
    return path


def unsaveable_high_depth_count(jobs):
    """统计 jobs 中「位深>8bit 但当前环境/格式无法保位深处理」的文件数（供 UI 策略 A 弹窗）。"""
    if not imagedoc.NUMPY_AVAILABLE:
        # numpy 缺失：所有高位深文件都无法保位深
        count = 0
        for src, *_ in jobs:
            if imagedoc.probe_bit_depth(src):
                count += 1
        return count
    count = 0
    for src, *_ in jobs:
        if not imagedoc.probe_bit_depth(src):
            continue
        if not imagedoc.can_preserve_high_depth(src):
            count += 1
    return count
