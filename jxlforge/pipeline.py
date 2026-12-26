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
  位深；只有确会发生不可逆降位时才追加原有高位深警告文案；
* 新增输出格式：JPEG（cjpegli）、WebP（cwebp）、AVIF（avifenc/avifdec）、BMP
  （Pillow）。官方 CLI 缺失时自动回退 Pillow 并在状态页提示。
"""
from __future__ import annotations

import os
import shlex

from . import converter, i18n, imagedoc, processor
from .backends import avif_cli, jpegli_cli, webp_cli
from .backends.base import EncodeResult

# 「cjxl 原生读不了、必须由 Pillow 中转」的位图格式（与原 main_window 定义一致）。
PILLOW_TRANSIT_EXTS = frozenset({
    ".bmp", ".tif", ".tiff", ".webp", ".avif", ".ico", ".heic", ".heif",
})
HEIF_EXTS = frozenset({".heic", ".heif"})

# 输出格式由「实际输出路径扩展名」决定（与历史 out_is_jxl 的判断口径一致：
# 保留原始扩展名时也按真实扩展名落盘）。
TARGET_BY_EXT = {
    ".jxl": "jxl",
    ".png": "png",
    ".apng": "png",
    ".jpg": "jpg",
    ".jpeg": "jpg",
    ".jpe": "jpg",
    ".jfif": "jpg",
    ".webp": "webp",
    ".avif": "avif",
    ".bmp": "bmp",
}

# 高位深策略：
#   preserve  —— 能保位深就走 16bit 链；实在不支持则按策略 A 回退 8bit 并给出警告
#   downsample —— 强制走原 8bit 动作/中转路径（用于测试或用户主动降位）
DEFAULT_HIGH_DEPTH_POLICY = "preserve"

_HEIF_OPENER_REGISTERED = False
_HEIF_PROBE_DONE = False


def target_format(path, out_is_jxl=None):
    """由输出扩展名得到目标格式键（jxl/png/jpg/webp/avif/bmp）。"""
    ext = os.path.splitext(str(path))[1].lower()
    if ext in TARGET_BY_EXT:
        return TARGET_BY_EXT[ext]
    if out_is_jxl is not None:
        return "jxl" if out_is_jxl else "png"
    return "jxl"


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


def _target_options(encode_kwargs=None, target_opts=None):
    """汇总非 JXL 编码器需要的目标参数（quality / lossless / avif 位深等）。

    兼容两种输入：``ConvertWorker._target_opts()`` 直接传的字典，或仅传了 JXL 的
    ``encode_kwargs``（按 ``distance == 0`` / ``lossless_jpeg`` 推断无损语义）。
    """
    ek = dict(encode_kwargs or {})
    to = dict(target_opts or {})
    lossless = to.get("lossless")
    if lossless is None:
        lossless = (ek.get("distance") == 0) or bool(ek.get("lossless_jpeg"))
    quality = to.get("quality", ek.get("quality"))
    if quality is None:
        quality = 100 if lossless else 90
    try:
        quality = int(round(float(quality)))
    except (TypeError, ValueError):
        quality = 90
    quality = max(0, min(100, quality))
    try:
        depth = int(to.get("avif_depth", to.get("depth", ek.get("avif_depth", 8))))
    except (TypeError, ValueError):
        depth = 8
    if depth not in (8, 10, 12):
        depth = 8
    priority = to.get("priority", ek.get("priority", converter.DEFAULT_PRIORITY))
    try:
        threads = to.get("num_threads", ek.get("num_threads"))
    except Exception:
        threads = None
    adv = to.get("advanced")
    if not isinstance(adv, dict):
        adv = ek.get("target_advanced") if isinstance(ek.get("target_advanced"), dict) else {}
    return {
        "quality": quality,
        "lossless": bool(lossless),
        "avif_depth": depth,
        "priority": priority,
        "num_threads": threads,
        "advanced": dict(adv),
    }


def _png_save_kwargs(opts):
    """PNG（Pillow 保存路径）可选压缩参数；未设置时返回空 dict（保持默认行为）。"""
    adv = (opts or {}).get("advanced") or {}
    kw = {}
    if "compress_level" in adv:
        try:
            kw["compress_level"] = max(0, min(9, int(adv["compress_level"])))
        except (TypeError, ValueError):
            pass
    if adv.get("optimize"):
        kw["optimize"] = True
    return kw


def _make_temp_png(tmp_files):
    import tempfile
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    tmp_files.append(path)
    return path


def _default_decode(a, b):
    return converter.decode(a, b)


def _to_8bit_image(img):
    """按比例归一化到 8bit 并确保 Pillow 模式落盘 PNG 为 8bit（I 模式默认写 16bit）。"""
    out = processor._normalize_to_8bit(img)
    if out.mode in ("I", "F", "I;16", "I;16B", "I;16L", "I;16N"):
        out = out.convert("L")
    return out


def _save_8bit_png(img, path):
    """把 Pillow 图像按 8bit PNG 落盘（高位深模式先按比例降到 8bit）。"""
    from PIL import Image
    if img.mode in ("I", "F", "I;16", "I;16B", "I;16L", "I;16N"):
        img = _to_8bit_image(img)
    if img.mode not in ("1", "L", "LA", "P", "RGB", "RGBA"):
        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    img.save(path, "PNG")


def _warn_missing_tool(warnings, msg):
    if warnings is not None:
        warnings.append(msg)


def _encode_prepared_png(png_path, out_path, target, opts, warnings=None):
    """把准备好的 PNG（8/16bit）编码成目标格式：官方 CLI 优先，缺失则 Pillow 回退。"""
    q = opts["quality"]
    lossless = opts["lossless"]
    depth = opts["avif_depth"]
    priority = opts["priority"]
    adv = opts.get("advanced") or {}
    try:
        if target == "jpg":
            if jpegli_cli.find_tool("cjpegli"):
                ok, msg, tag = jpegli_cli.encode(
                    png_path, out_path, quality=q, priority=priority,
                    subsampling=adv.get("chroma_subsampling"),
                    progressive=adv.get("progressive_level"),
                    xyb=bool(adv.get("xyb", False)),
                    std_quant=bool(adv.get("std_quant", False)),
                    noadaptive_quantization=bool(
                        adv.get("noadaptive_quantization", False)),
                    fixed_code=bool(adv.get("fixed_code", False)))
                return EncodeResult(ok, msg, tag or "", "jpegli")
            _warn_missing_tool(warnings, i18n.t(
                "未找到 cjpegli 可执行文件，已回退 Pillow JPEG 编码（质量档位可能与 JPEGLI 不同）。"))
            from PIL import Image
            with Image.open(png_path) as im:
                im.convert("RGB").save(out_path, "JPEG", quality=q)
            return EncodeResult(True, i18n.t("操作成功完成。"),
                                "[JPEG, q%d]" % q, "pillow_jpeg")

        if target == "webp":
            if webp_cli.find_tool("cwebp"):
                ok, msg, tag = webp_cli.encode(
                    png_path, out_path, quality=q, lossless=lossless,
                    priority=priority,
                    preset=adv.get("preset"),
                    method=adv.get("method"),
                    metadata=adv.get("metadata", "all"),
                    alpha_q=adv.get("alpha_q"),
                    sharp_yuv=bool(adv.get("sharp_yuv", False)),
                    filter_strength=adv.get("filter_strength"),
                    sharpness=adv.get("sharpness"),
                    target_size_kb=adv.get("target_size_kb"))
                return EncodeResult(ok, msg, tag or "", "webp_cli")
            _warn_missing_tool(warnings, i18n.t(
                "未找到 cwebp 可执行文件，已回退 Pillow WebP 编码。"))
            from PIL import Image
            with Image.open(png_path) as im:
                if im.mode not in ("L", "RGB", "RGBA"):
                    im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
                if lossless:
                    im.save(out_path, "WEBP", lossless=True, quality=100,
                            method=6, exact=True)
                else:
                    im.save(out_path, "WEBP", quality=q)
            tag = "[WebP, lossless]" if lossless else "[WebP, q%d]" % q
            return EncodeResult(True, i18n.t("操作成功完成。"), tag, "pillow_webp")

        if target == "avif":
            if avif_cli.find_tool("avifenc"):
                ok, msg, tag = avif_cli.encode(
                    png_path, out_path, quality=q, lossless=lossless, depth=depth,
                    jobs=opts.get("num_threads"), priority=priority,
                    speed=adv.get("speed"),
                    subsampling=adv.get("subsampling"),
                    yuv_range=adv.get("yuv_range"),
                    progressive=bool(adv.get("progressive", False)))
                return EncodeResult(ok, msg, tag or "", "avifenc")
            extra = i18n.t("（仅支持 8-bit 输出）") if depth > 8 else ""
            _warn_missing_tool(warnings, i18n.t(
                "未找到 avifenc 可执行文件，已回退 Pillow AVIF 编码%s。") % extra)
            from PIL import Image
            with Image.open(png_path) as im:
                if im.mode not in ("L", "RGB", "RGBA"):
                    im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
                im.save(out_path, "AVIF", quality=100 if lossless else q)
            tag = "[AVIF, %s, 8bit]" % ("lossless" if lossless else "q%d" % q)
            return EncodeResult(True, i18n.t("操作成功完成。"), tag, "pillow_avif")

        if target == "bmp":
            from PIL import Image
            with Image.open(png_path) as im:
                if im.mode not in ("1", "L", "P", "RGB"):
                    im = im.convert("RGB")
                im.save(out_path, "BMP")
            return EncodeResult(True, i18n.t("已保存为 BMP。"), "", "pillow_bmp")

        if target == "png":
            import shutil
            if os.path.abspath(png_path) != os.path.abspath(out_path):
                shutil.copyfile(png_path, out_path)
            return EncodeResult(True, i18n.t("已保存为 PNG。"), "", "png")
    except Exception as exc:
        detail = str(exc).replace("\\\\", "\\")
        return EncodeResult(False, i18n.t("编码 %s 失败：%s") % (target.upper(), detail), "",
                            "%s_failed" % target)
    return EncodeResult(False, i18n.t("不支持的输出格式：%s") % target, "",
                        "unsupported_target")


def _save_pillow_image(img, out_path, target, opts, tmp_files, warnings=None):
    """8bit Pillow 结果写到目标格式（PNG/BMP 直存；JPEG/WebP/AVIF 交后端）。"""
    if target == "png":
        img.save(out_path, "PNG", **_png_save_kwargs(opts))
        return EncodeResult(True, i18n.t("已保存为 PNG。"), "", "pillow_png")
    if target == "bmp":
        img2 = img
        if img2.mode not in ("1", "L", "P", "RGB"):
            img2 = img2.convert("RGB")
        img2.save(out_path, "BMP")
        return EncodeResult(True, i18n.t("已保存为 BMP。"), "", "pillow_bmp")
    tmp_png = _make_temp_png(tmp_files)
    _save_8bit_png(img, tmp_png)
    return _encode_prepared_png(tmp_png, out_path, target, opts, warnings)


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


def convert_jxl_direct(src, out_path, out_is_jxl, encode_kwargs=None,
                       decode_kwargs=None, target_opts=None, tmp_files=None,
                       warnings=None,
                       high_depth_policy=DEFAULT_HIGH_DEPTH_POLICY):
    """无动作、非自定义命令的 .jxl 输入路径：JXL 直通重编码 或解码成目标格式。

    * 目标 JXL：cjxl 直通重编码（剥掉 lossless_jpeg）；
    * 目标 PNG：djxl 直接解码（历史行为）；
    * 目标 JPEG：可比特级重建的 JXL 用 djxl 无损还原原 JPG；否则解码为
      PNG 后交给 cjpegli（高位深/回退规则同其它目标）；
    * 目标 WebP/AVIF/BMP：djxl 解码成临时 PNG 后交目标编码器。
    """
    encode_kwargs = dict(encode_kwargs or {})
    decode_kwargs = dict(decode_kwargs or {})
    target = target_format(out_path, out_is_jxl)
    if target == "jxl":
        encode_kwargs.pop("lossless_jpeg", None)
        ok, message, tag = converter.encode(src, out_path, **encode_kwargs)
        return EncodeResult(ok, message, tag or "", path_taken="native_jxl")

    own_tmp = tmp_files is None
    if own_tmp:
        tmp_files = []
    try:
        opts = _target_options(encode_kwargs, target_opts)
        if target == "png":
            pkw = _png_save_kwargs(opts)
            if pkw and not imagedoc.probe_bit_depth(src):
                # 用户设置了 PNG 压缩参数：djxl 先解到临时 PNG，再由 Pillow 按参数重存
                #（16bit 高位深源跳过，避免 Pillow 破坏位深）。
                tmp_png = _make_temp_png(tmp_files)
                res = converter.decode(src, tmp_png, **decode_kwargs)
                if not res[0]:
                    return EncodeResult(False, i18n.t("djxl 解码失败：%s") % res[1], "",
                                        path_taken="djxl_failed")
                try:
                    from PIL import Image
                    with Image.open(tmp_png) as im:
                        icc = im.info.get("icc_profile")
                        if icc:
                            im.save(out_path, "PNG", icc_profile=icc, **pkw)
                        else:
                            im.save(out_path, "PNG", **pkw)
                except Exception as exc:
                    detail = str(exc).replace("\\\\", "\\")
                    return EncodeResult(False, i18n.t("编码 %s 失败：%s") % ("PNG", detail),
                                        "", path_taken="png_save_failed")
                return EncodeResult(True, i18n.t("已保存为 PNG。"), "",
                                    path_taken="djxl_repack_png")
            res = converter.decode(src, out_path, **decode_kwargs)
            ok, message = res[0], res[1]
            return EncodeResult(ok, message, "", path_taken="djxl_decode")
        # JXL 无损 JPEG 重建：比特级还原原 JPG（优先级高于 cjpegli 重编码）
        if target == "jpg" and converter.is_lossless_jpeg_jxl(src) is True:
            res = converter.decode(src, out_path, **decode_kwargs)
            ok, message = res[0], res[1]
            return EncodeResult(ok, message, "[JPEG 重建]" if ok else "",
                                path_taken="djxl_recon_jpg")
        src_depth = imagedoc.probe_bit_depth(src)
        # 高位深 JXL → 10/12bit AVIF：16bit 文档中转保位深
        if (target == "avif" and opts["avif_depth"] > 8 and src_depth
                and high_depth_policy != "downsample"
                and imagedoc.NUMPY_AVAILABLE):
            try:
                doc = imagedoc.load_high_depth_doc(src, tmp_files, _default_decode)
                tmp_png = _make_temp_png(tmp_files)
                doc.save_png(tmp_png)
                ok, message, tag = _encode_prepared_png(
                    tmp_png, out_path, "avif", opts, warnings)
                return EncodeResult(ok, message, tag or "",
                                    path_taken="high_depth_16_avif")
            except Exception:
                pass
        tmp_png = _make_temp_png(tmp_files)
        res = converter.decode(src, tmp_png, **decode_kwargs)
        if not res[0]:
            return EncodeResult(False, i18n.t("djxl 解码失败：%s") % res[1], "",
                                path_taken="djxl_failed")
        if src_depth:
            target_bits = opts["avif_depth"] if target == "avif" else 8
            if target_bits <= 8:
                _hi_depth_warning(src_depth, warnings)
        ok, message, tag = _encode_prepared_png(
            tmp_png, out_path, target, opts, warnings)
        return EncodeResult(ok, message, tag or "",
                            path_taken="djxl_to_%s" % target)
    finally:
        if own_tmp:
            for t in tmp_files:
                try:
                    os.remove(t)
                except OSError:
                    pass


def convert_one(src, out_path, out_is_jxl, *, actions=None, custom_cmd=None,
                encode_kwargs=None, decode_kwargs=None, tmp_files=None,
                warnings=None, priority=converter.DEFAULT_PRIORITY,
                stopped_fn=None, high_depth_policy=DEFAULT_HIGH_DEPTH_POLICY,
                target_opts=None):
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
            target_opts=target_opts,
        )
    if src.lower().endswith(".jxl"):
        return convert_jxl_direct(
            src, out_path, out_is_jxl,
            encode_kwargs=encode_kwargs, decode_kwargs=decode_kwargs,
            target_opts=target_opts, tmp_files=tmp_files, warnings=warnings,
            high_depth_policy=high_depth_policy)
    return encode_source(
        src, out_path, tmp_files, encode_kwargs=encode_kwargs,
        warnings=warnings, stopped_fn=stopped_fn,
        high_depth_policy=high_depth_policy, target_opts=target_opts,
    )


def _try_high_depth_actions(src, out_path, out_is_jxl, actions, tmp_files,
                            decode_kwargs, encode_kwargs, target_opts=None,
                            warnings=None):
    """尝试保位深动作链。返回 ``EncodeResult`` 或 ``None``（不适用/不支持保位深时回退）。"""
    if not imagedoc.NUMPY_AVAILABLE:
        return None
    if not imagedoc.probe_bit_depth(src):
        return None  # 非高位深源直接走原 8bit 路径，行为与历史完全一致

    target = target_format(out_path, out_is_jxl)
    opts = _target_options(encode_kwargs, target_opts)
    # 仅 JXL / PNG / 10-12bit AVIF 能承载 >8bit；其余目标直接走 8bit 链并记降位警告
    if target not in ("jxl", "png") and not (target == "avif" and opts["avif_depth"] > 8):
        return None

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
        if target == "jxl":
            tmp_png = _make_temp_png(tmp_files)
            out.save(tmp_png, "PNG")
            ok, msg, tag = converter.encode(tmp_png, out_path, **dict(encode_kwargs or {}))
            return EncodeResult(ok, msg, tag or "", path_taken="pillow_png_jxl")
        return _save_pillow_image(out, out_path, target, opts, tmp_files, warnings)

    out_doc = imagedoc.apply_actions_imagedoc(doc, actions)
    if target == "jxl":
        tmp_png = _make_temp_png(tmp_files)
        out_doc.save_png(tmp_png)
        ok, msg, tag = converter.encode(tmp_png, out_path, **dict(encode_kwargs or {}))
        return EncodeResult(ok, msg, tag or "", path_taken="high_depth_16_png_jxl")
    if target == "png":
        out_doc.save_png(out_path)
        return EncodeResult(True, i18n.t("已保存为 PNG。"), "", path_taken="high_depth_png")
    if target == "avif":
        tmp_png = _make_temp_png(tmp_files)
        out_doc.save_png(tmp_png)
        if opts["avif_depth"] <= 8:
            _hi_depth_warning("16-bit", warnings)
        ok, msg, tag = _encode_prepared_png(tmp_png, out_path, "avif", opts, warnings)
        return EncodeResult(ok, msg, tag or "", path_taken="high_depth_16_avif")
    # jpg / webp / bmp：8bit 上限，降采样并记警告
    _hi_depth_warning("16-bit", warnings)
    return _save_pillow_image(out_doc.to_pillow_8bit(), out_path, target, opts,
                              tmp_files, warnings)


def process_with_actions(src, out_path, out_is_jxl, actions, tmp_files,
                         decode_kwargs=None, encode_kwargs=None,
                         warnings=None, high_depth_policy=DEFAULT_HIGH_DEPTH_POLICY,
                         target_opts=None):
    """带动作链的单文件路由：EXR 拦截 → 保位深 16bit 链 → 原 Pillow 8bit 链。"""
    encode_kwargs = dict(encode_kwargs or {})
    decode_kwargs = dict(decode_kwargs or {})
    target = target_format(out_path, out_is_jxl)
    opts = _target_options(encode_kwargs, target_opts)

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
                                     decode_kwargs, encode_kwargs,
                                     target_opts=target_opts, warnings=warnings)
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
    if target == "jxl":
        tmp_png = _make_temp_png(tmp_files)
        out.save(tmp_png, "PNG")
        ok, msg, tag = converter.encode(tmp_png, out_path, **encode_kwargs)
        return EncodeResult(ok, msg, tag or "", path_taken="pillow_png_jxl")
    return _save_pillow_image(out, out_path, target, opts, tmp_files, warnings)


def _encode_raster_target(src, out_path, target, tmp_files, encode_kwargs,
                          warnings, high_depth_policy, target_opts=None):
    """无动作、非 JXL 源 → JPEG/WebP/AVIF/BMP 的统一路径。"""
    ext = os.path.splitext(str(src))[1].lower()
    if ext == ".exr":
        return EncodeResult(False, i18n.t(
            "当前 libjxl 构建不支持 EXR（OpenEXR）输入，无法转换为 JXL。"
            "请改用支持 EXR 的 libjxl 版本，或将 EXR 先转为 PNG/TIFF。"
        ), "", path_taken="exr_blocked")
    if ext in HEIF_EXTS and not ensure_heif_opener():
        return EncodeResult(False, i18n.t(
            "HEIC/HEIF 需要安装 pi-heif 才能转换：pip install pi-heif"), "",
            path_taken="heif_missing")
    if not processor.AVAILABLE:
        return EncodeResult(False, i18n.t(
            "Pillow 未安装，无法读取该输入格式。"), "",
            path_taken="pillow_missing")
    opts = _target_options(encode_kwargs, target_opts)
    src_depth = imagedoc.probe_bit_depth(src)

    # 高位深源 → 10/12bit AVIF：走 16bit 文档中转（需 avifdec 读源 + avifenc 输出）
    if (target == "avif" and opts["avif_depth"] > 8 and src_depth
            and high_depth_policy != "downsample" and imagedoc.NUMPY_AVAILABLE):
        try:
            doc = imagedoc.load_high_depth_doc(src, tmp_files, _default_decode)
            tmp_png = _make_temp_png(tmp_files)
            doc.save_png(tmp_png)
            ok, msg, tag = _encode_prepared_png(tmp_png, out_path, "avif", opts, warnings)
            return EncodeResult(ok, msg, tag or "", path_taken="high_depth_16_avif")
        except Exception:
            pass

    try:
        from PIL import Image
        img = Image.open(src)
        _depth = processor.is_high_bit_depth(img) or src_depth
        if _depth:
            _hi_depth_warning(src_depth or _depth, warnings)
        tmp_png = _make_temp_png(tmp_files)
        _save_8bit_png(img, tmp_png)
    except Exception as exc:
        detail = str(exc).replace("\\\\", "\\")
        return EncodeResult(False, i18n.t("Pillow 解码失败：%s") % detail, "",
                            path_taken="pillow_failed")
    ok, msg, tag = _encode_prepared_png(tmp_png, out_path, target, opts, warnings)
    return EncodeResult(ok, msg, tag or "", path_taken="pillow_to_%s" % target)


def encode_source(src, out_path, tmp_files, encode_kwargs=None, warnings=None,
                  stopped_fn=None, high_depth_policy=DEFAULT_HIGH_DEPTH_POLICY,
                  target_opts=None):
    """无动作的非 JXL 源路由（原 ConvertWorker._encode_source 逻辑，单一真源）。"""
    encode_kwargs = dict(encode_kwargs or {})
    ext = os.path.splitext(src)[1].lower()
    target = target_format(out_path)

    if target == "png":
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
                src_opts = _target_options(encode_kwargs, target_opts)
                pkw = _png_save_kwargs(src_opts)
                if icc:
                    img.save(out_path, "PNG", icc_profile=icc, **pkw)
                else:
                    img.save(out_path, "PNG", **pkw)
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

    if target in ("jpg", "webp", "avif", "bmp"):
        return _encode_raster_target(src, out_path, target, tmp_files,
                                     encode_kwargs, warnings, high_depth_policy,
                                     target_opts=target_opts)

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


def unsaveable_high_depth_count(jobs, avif_depth=None):
    """统计 jobs 中「位深>8bit 但当前环境/目标格式无法保位深处理」的文件数。

    ``avif_depth`` 为 None 时保持历史行为（只看源/环境能否保深，供旧测试）；UI 调用
    会传入当前 AVIF 位深（非 AVIF 目标忽略该值），并额外按输出扩展名判断目标是否能
    承载高位深：JPG/WebP/BMP 只能 8bit，AVIF 仅 10/12bit 可选时算可保深。
    """
    count = 0
    for job in jobs:
        src = job[0]
        out_path = job[1] if len(job) > 1 else None
        if not imagedoc.probe_bit_depth(src):
            continue
        if not imagedoc.NUMPY_AVAILABLE or not imagedoc.can_preserve_high_depth(src):
            count += 1
            continue
        if avif_depth is not None and out_path:
            tgt = target_format(out_path)
            if tgt in ("jpg", "webp", "bmp"):
                count += 1
            elif tgt == "avif":
                try:
                    d = int(avif_depth)
                except (TypeError, ValueError):
                    d = 8
                if d <= 8:
                    count += 1
    return count
