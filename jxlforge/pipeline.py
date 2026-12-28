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


def is_animated_image(path):
    """Return True iff ``path`` is a multi-frame image (GIF / APNG / animated WebP)."""
    if not processor.AVAILABLE:
        return False
    try:
        from PIL import Image
        with Image.open(path) as im:
            return bool(getattr(im, "is_animated", False)) or getattr(im, "n_frames", 1) > 1
    except Exception:
        return False


def _has_icc_profile(path):
    """Return True iff Pillow sees an embedded ICC profile in ``path``."""
    if not processor.AVAILABLE:
        return False
    try:
        from PIL import Image
        with Image.open(path) as im:
            return bool((im.info or {}).get("icc_profile"))
    except Exception:
        return False


def should_skip_actions(src, out_path):
    """动图 → JXL 时动作链只处理首帧，交给 cjxl 原生编码才能保住完整动画。"""
    return target_format(out_path) == "jxl" and is_animated_image(src)


def animated_actions_skip_warning():
    return i18n.t("动图暂不支持编辑动作，已跳过所有动作并直接编码以保留完整动画。")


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
        "keep_metadata": _parse_bool(
            to.get("keep_metadata", ek.get("keep_metadata", True)), True),
        "keep_icc": _parse_bool(
            to.get("keep_icc", ek.get("keep_icc", True)), True),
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


def _parse_bool(val, default=True):
    """解析 keep_metadata / keep_icc 这类布尔开关（容忍 QSettings 字符串）。"""
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    text = str(val).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _parse_raw_profile(text):
    """解析 djxl/Pillow 输出的 "Raw profile type exif/xmp" 文本块为原始字节。"""
    try:
        lines = str(text).strip().splitlines()
        if len(lines) < 3:
            return None
        return bytes.fromhex("".join(lines[2:]))
    except (ValueError, TypeError):
        return None


def _meta_from_info(info):
    """从 Pillow Image.info 归一化出 {'icc','exif','xmp'}（bytes/str 或 None）。"""
    info = info or {}
    icc = info.get("icc_profile")
    exif = info.get("exif")
    xmp = info.get("xmp") or info.get("XML:com.adobe.xmp")
    for k, v in info.items():
        if isinstance(v, str) and "raw profile type" in str(k).lower():
            data = _parse_raw_profile(v)
            if not data:
                continue
            low = str(k).lower()
            if "exif" in low and not exif:
                exif = data
            elif "xmp" in low and not xmp:
                xmp = data
    if isinstance(icc, bytearray):
        icc = bytes(icc)
    if isinstance(exif, bytearray):
        exif = bytes(exif)
    if isinstance(xmp, bytearray):
        xmp = bytes(xmp)
    if isinstance(xmp, bytes):
        xmp = xmp.decode("utf-8", "replace")
    return {"icc": icc or None, "exif": exif or None, "xmp": xmp or None}


def _read_meta(path):
    """读取图像文件中可提取的 ICC / EXIF / XMP（失败返回全 None）。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            return _meta_from_info(im.info)
    except Exception:
        return {"icc": None, "exif": None, "xmp": None}


def _effective_meta(meta, opts):
    """按 keep_metadata / keep_icc 过滤元数据。"""
    meta = meta or {}
    opts = opts or {}
    keep_icc = _parse_bool(opts.get("keep_icc", True), True)
    keep_meta = _parse_bool(opts.get("keep_metadata", True), True)
    return {
        "icc": meta.get("icc") if keep_icc else None,
        "exif": meta.get("exif") if keep_meta else None,
        "xmp": meta.get("xmp") if keep_meta else None,
    }


def _png_pillow_save(img, out_path, opts=None, meta=None, **extra):
    """用 Pillow 保存 PNG，并按大一统开关写入/剥离 ICC、EXIF、XMP。"""
    opts = opts or {}
    if meta is None:
        meta = _meta_from_info(getattr(img, "info", {}) or {})
    eff = _effective_meta(meta, opts)
    from PIL.PngImagePlugin import PngInfo
    kw = dict(extra)
    # 显式传 None 可剥离 Pillow 会自动从 img.info 继承的 ICC。
    kw["icc_profile"] = eff["icc"]
    if eff.get("exif"):
        kw["exif"] = eff["exif"]
    if eff.get("xmp"):
        pnginfo = PngInfo()
        pnginfo.add_itxt("XML:com.adobe.xmp", eff["xmp"])
        kw["pnginfo"] = pnginfo
    img.save(out_path, "PNG", **kw)


def _inject_jpeg_metadata(path, exif=None, xmp=None, icc=None):
    """向 cjpegli 产出的 JPEG 插入 APP1 Exif/XMP 与 APP2 ICC 段（不重压缩像素）。"""
    if not exif and not xmp and not icc:
        return
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        if not data.startswith(b"\xff\xd8"):
            return
        pos = 2
        has_icc = False
        # 跳过已有 APPn 段（保持 JFIF APP0 在最前），并检查是否已有 ICC。
        while (pos + 4 <= len(data) and data[pos] == 0xFF
               and 0xE0 <= data[pos + 1] <= 0xEF):
            ln = int.from_bytes(data[pos + 2:pos + 4], "big")
            if ln < 2:
                break
            if (data[pos + 1] == 0xE2
                    and data[pos + 4:pos + 16] == b"ICC_PROFILE\x00"):
                has_icc = True
            pos += 2 + ln
        segs = b""
        if exif:
            payload = bytes(exif)
            if not payload.startswith(b"Exif\x00\x00"):
                payload = b"Exif\x00\x00" + payload
            if len(payload) + 2 <= 0xFFFF:
                segs += b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
        if xmp:
            xb = xmp.encode("utf-8") if isinstance(xmp, str) else bytes(xmp)
            payload = b"http://ns.adobe.com/xap/1.0/\x00" + xb
            if len(payload) + 2 <= 0xFFFF:
                segs += b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
        if icc and not has_icc:
            icc_b = bytes(icc)
            n = max(1, (len(icc_b) + 65518) // 65519)
            for idx in range(n):
                chunk = icc_b[idx * 65519:(idx + 1) * 65519]
                payload = (b"ICC_PROFILE\x00" + bytes([idx + 1, n]) + chunk)
                if len(payload) + 2 <= 0xFFFF:
                    segs += b"\xff\xe2" + (len(payload) + 2).to_bytes(2, "big") + payload
        if not segs:
            return
        with open(path, "wb") as fh:
            fh.write(data[:pos] + segs + data[pos:])
    except OSError:
        pass


def _strip_jpeg_metadata(path, strip_icc=False, strip_metadata=False):
    """从 JPEG 中无损剥离 APP1(Exif/XMP) 与 APP2(ICC_PROFILE) 段。"""
    if not strip_icc and not strip_metadata:
        return
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        if not data.startswith(b"\xff\xd8"):
            return
        out = bytearray(data[:2])
        pos = 2
        n = len(data)
        while pos + 1 < n:
            if data[pos] != 0xFF:
                out += data[pos:]
                break
            m = data[pos + 1]
            if m == 0xDA:  # SOS：其后为熵编码数据，原样保留
                out += data[pos:]
                break
            if m in (0xD8, 0xD9, 0x01) or 0xD0 <= m <= 0xD7:
                out += data[pos:pos + 2]
                pos += 2
                continue
            if pos + 4 > n:
                out += data[pos:]
                break
            ln = int.from_bytes(data[pos + 2:pos + 4], "big")
            if ln < 2:
                out += data[pos:]
                break
            payload = data[pos + 4:pos + 2 + ln]
            drop = False
            if strip_metadata and m == 0xE1 and (
                    payload.startswith(b"Exif\x00\x00")
                    or payload.startswith(b"http://ns.adobe.com/xap/1.0/\x00")):
                drop = True
            if strip_icc and m == 0xE2 and payload.startswith(b"ICC_PROFILE\x00"):
                drop = True
            if not drop:
                out += data[pos:pos + 2 + ln]
            pos += 2 + ln
        with open(path, "wb") as fh:
            fh.write(bytes(out))
    except OSError:
        pass


def _pillow_encode_save(img, out_path, target, opts, meta=None, quality=90,
                        lossless=False):
    """Pillow 回退保存 JPG/WebP/AVIF：按开关写入 ICC/EXIF/XMP。"""
    eff = _effective_meta(meta, opts)
    if target == "jpg":
        im2 = img if img.mode == "RGB" else img.convert("RGB")
        kw = {"quality": 100 if lossless else int(quality)}
        if eff.get("icc"):
            kw["icc_profile"] = eff["icc"]
        if eff.get("exif"):
            kw["exif"] = eff["exif"]
        im2.save(out_path, "JPEG", **kw)
        if eff.get("xmp"):
            _inject_jpeg_metadata(out_path, None, eff["xmp"])
        return
    if target == "webp":
        kw = ({"lossless": True, "quality": 100, "method": 6, "exact": True}
              if lossless else {"quality": int(quality)})
        if eff.get("icc"):
            kw["icc_profile"] = eff["icc"]
        if eff.get("exif"):
            kw["exif"] = eff["exif"]
        if eff.get("xmp"):
            kw["xmp"] = eff["xmp"]
        im2 = img if img.mode in ("L", "RGB", "RGBA") else img.convert(
            "RGBA" if "A" in img.getbands() else "RGB")
        try:
            im2.save(out_path, "WEBP", **kw)
        except (TypeError, ValueError):
            kw.pop("xmp", None)
            kw.pop("exif", None)
            im2.save(out_path, "WEBP", **kw)
        return
    if target == "avif":
        kw = {"quality": 100 if lossless else int(quality)}
        if eff.get("icc"):
            kw["icc_profile"] = eff["icc"]
        if eff.get("exif"):
            kw["exif"] = eff["exif"]
        if eff.get("xmp"):
            kw["xmp"] = eff["xmp"]
        im2 = img if img.mode in ("L", "RGB", "RGBA") else img.convert(
            "RGBA" if "A" in img.getbands() else "RGB")
        try:
            im2.save(out_path, "AVIF", **kw)
        except TypeError:
            kw.pop("xmp", None)
            kw.pop("exif", None)
            im2.save(out_path, "AVIF", **kw)


def _strip_png_metadata(path, strip_icc=False, strip_metadata=False):
    """按 PNG 块无损剥离 iCCP / eXIf / XMP 与 djxl Raw profile 文本块（不改像素/位深）。"""
    if not strip_icc and not strip_metadata:
        return
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return
        out = bytearray(data[:8])
        pos = 8
        n = len(data)
        while pos + 8 <= n:
            ln = int.from_bytes(data[pos:pos + 4], "big")
            ctype = data[pos + 4:pos + 8]
            end = pos + 12 + ln
            if end > n:
                out += data[pos:]
                break
            chunk = data[pos:end]
            drop = False
            if strip_icc and ctype == b"iCCP":
                drop = True
            elif strip_metadata and ctype == b"eXIf":
                drop = True
            elif strip_metadata and ctype in (b"tEXt", b"zTXt", b"iTXt"):
                payload = data[pos + 8:pos + 8 + ln]
                key = payload.split(b"\x00", 1)[0]
                if key == b"XML:com.adobe.xmp" or key.startswith(b"Raw profile type"):
                    drop = True
            if not drop:
                out += chunk
            pos = end
        with open(path, "wb") as fh:
            fh.write(bytes(out))
    except OSError:
        pass


def _doc_save_png(doc, path, opts):
    """保存 ImageDoc 为 16-bit PNG；keep_icc 关闭时一并剥离 ICC 与色彩块。"""
    eff = _effective_meta({"icc": doc.icc_profile}, opts)
    if eff.get("icc") != doc.icc_profile:
        try:
            doc = imagedoc.ImageDoc(doc.data, eff.get("icc"), [], doc.bit_depth)
        except Exception:
            pass
    doc.save_png(path)


def _webp_metadata_mode(opts):
    """按大一统开关推导 cwebp -metadata 取值。

    cwebp 在 Windows 上仅支持保留 ICC（EXIF/XMP 实际不写入），故命令行只由
    「保留颜色配置」决定：勾选 → icc，未勾选 → none。EXIF/XMP 由
    :func:`_rewrite_webp_metadata` 在 cwebp 输出后手工写入 WebP 容器。
    """
    keep_icc = _parse_bool(opts.get("keep_icc", True), True)
    return "icc" if keep_icc else "none"


# VP8X chunk 标志位（WebP 容器规范）
_VP8X_ICC = 0x20
_VP8X_ALPHA = 0x10
_VP8X_EXIF = 0x08
_VP8X_XMP = 0x04
_VP8X_ANIM = 0x02


def _webp_chunk(fourcc, payload):
    """构造一个 RIFF chunk（含奇数长度填充字节）。"""
    out = fourcc + len(payload).to_bytes(4, "little") + payload
    if len(payload) & 1:
        out += b"\x00"
    return out


def _vp8_canvas_info(fourcc, payload):
    """从 VP8 / VP8L 码流头解析画布尺寸与透明标记：(w, h, has_alpha)。"""
    if fourcc == b"VP8 " and len(payload) >= 10 and payload[3:6] == b"\x9d\x01\x2a":
        w = int.from_bytes(payload[6:8], "little") & 0x3FFF
        h = int.from_bytes(payload[8:10], "little") & 0x3FFF
        return w, h, False
    if fourcc == b"VP8L" and len(payload) >= 5 and payload[0] == 0x2F:
        bits = int.from_bytes(payload[1:5], "little")
        return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1,
                bool((bits >> 28) & 1))
    return None


def _rewrite_webp_metadata(path, exif=None, xmp=None, strip_icc=False,
                           strip_metadata=False):
    """按 RIFF 结构原地重写 WebP 的 ICCP / EXIF / XMP chunk（像素码流不动）。

    Windows 版 cwebp 的 ``-metadata`` 只能保留 ICC，EXIF/XMP 不会写入；而 WebP
    扩展容器本身支持 EXIF 与 XMP chunk，这里手工注入（必要时补建 VP8X 头），
    让「保留元数据」开关对 WebP 同样生效。``strip_*`` 为真时移除对应 chunk。
    """
    if (exif is None and xmp is None
            and not strip_icc and not strip_metadata):
        return
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
            return
        chunks = []
        pos = 12
        n = len(data)
        while pos + 8 <= n:
            fourcc = data[pos:pos + 4]
            ln = int.from_bytes(data[pos + 4:pos + 8], "little")
            end = pos + 8 + ln
            if end > n:
                return
            chunks.append((fourcc, data[pos + 8:end]))
            pos = end + (ln & 1)
        vp8x = None
        rest = []
        for fourcc, payload in chunks:
            if fourcc == b"VP8X" and vp8x is None:
                vp8x = payload
            else:
                rest.append((fourcc, payload))
        cur_exif = cur_xmp = cur_icc = None
        kept = []
        for fourcc, payload in rest:
            if fourcc == b"EXIF":
                cur_exif = payload
            elif fourcc == b"XMP ":
                cur_xmp = payload
            elif fourcc == b"ICCP":
                cur_icc = payload
            else:
                kept.append((fourcc, payload))
        if exif is not None:
            payload = bytes(exif)
            if payload.startswith(b"Exif\x00\x00"):
                payload = payload[6:]
            cur_exif = payload or None
        if xmp is not None:
            payload = (xmp.encode("utf-8") if isinstance(xmp, str)
                       else bytes(xmp))
            cur_xmp = payload or None
        if strip_metadata:
            cur_exif = None
            cur_xmp = None
        if strip_icc:
            cur_icc = None
        if vp8x is None and not (cur_icc or cur_exif or cur_xmp):
            return
        flags = 0
        dims = None
        if vp8x is not None and len(vp8x) >= 10:
            flags = vp8x[0]
            dims = (int.from_bytes(vp8x[4:7], "little") + 1,
                    int.from_bytes(vp8x[7:10], "little") + 1)
        if dims is None:
            for fourcc, payload in kept:
                info = _vp8_canvas_info(fourcc, payload)
                if info is not None:
                    dims = (info[0], info[1])
                    if info[2]:
                        flags |= _VP8X_ALPHA
                    break
        if dims is None:
            return
        if any(fc == b"ALPH" for fc, _ in kept):
            flags |= _VP8X_ALPHA
        if any(fc in (b"ANIM", b"ANMF") for fc, _ in kept):
            flags |= _VP8X_ANIM
        flags &= ~(_VP8X_ICC | _VP8X_EXIF | _VP8X_XMP)
        if cur_icc:
            flags |= _VP8X_ICC
        if cur_exif:
            flags |= _VP8X_EXIF
        if cur_xmp:
            flags |= _VP8X_XMP
        out = bytearray(b"RIFF\x00\x00\x00\x00WEBP")
        w, h = dims
        vp8x_payload = (bytes([flags, 0, 0, 0])
                        + (max(0, min(w - 1, 0xFFFFFF))).to_bytes(3, "little")
                        + (max(0, min(h - 1, 0xFFFFFF))).to_bytes(3, "little"))
        out += _webp_chunk(b"VP8X", vp8x_payload)
        if cur_icc:
            out += _webp_chunk(b"ICCP", cur_icc)
        for fourcc, payload in kept:
            out += _webp_chunk(fourcc, payload)
        if cur_exif:
            out += _webp_chunk(b"EXIF", cur_exif)
        if cur_xmp:
            out += _webp_chunk(b"XMP ", cur_xmp)
        out[4:8] = (len(out) - 8).to_bytes(4, "little")
        with open(path, "wb") as fh:
            fh.write(bytes(out))
    except OSError:
        pass


def _jxl_encode_kwargs(encode_kwargs, opts):
    """为 JXL 编码补充 keep_metadata 对应的 cjxl 剥离参数。"""
    kw = dict(encode_kwargs or {})
    if not _parse_bool(opts.get("keep_metadata", True), True):
        kw["strip"] = ("exif", "xmp")
        if kw.get("lossless_jpeg"):
            kw["allow_jpeg_reconstruction"] = 0
    return kw


def _jxl_encode(src, out_path, encode_kwargs, opts):
    return converter.encode(src, out_path, **_jxl_encode_kwargs(encode_kwargs, opts))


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


def _save_8bit_png(img, path, opts=None, meta=None):
    """把 Pillow 图像按 8bit PNG 落盘（高位深模式先按比例降到 8bit）。

    元数据由 opts 的 keep_metadata / keep_icc 决定保留或剥离。
    """
    from PIL import Image
    if meta is None:
        meta = _meta_from_info(getattr(img, "info", {}) or {})
    if img.mode in ("I", "F", "I;16", "I;16B", "I;16L", "I;16N"):
        img = _to_8bit_image(img)
    if img.mode not in ("1", "L", "LA", "P", "RGB", "RGBA"):
        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    _png_pillow_save(img, path, opts or {}, meta)


def _warn_missing_tool(warnings, msg):
    if warnings is not None:
        warnings.append(msg)


def _encode_prepared_png(png_path, out_path, target, opts, warnings=None):
    """把准备好的 PNG（8/16bit）编码成目标格式：官方 CLI 优先，缺失则 Pillow 回退。

    准备阶段的 PNG 已按 keep_metadata / keep_icc 清理；这里再按统一开关决定
    各编码器的元数据写入 / 忽略参数（JPG 注入 EXIF/XMP，WebP 生成 -metadata，
    AVIF 使用 --ignore-*）。
    """
    q = opts["quality"]
    lossless = opts["lossless"]
    depth = opts["avif_depth"]
    priority = opts["priority"]
    adv = opts.get("advanced") or {}
    keep_meta = _parse_bool(opts.get("keep_metadata", True), True)
    keep_icc = _parse_bool(opts.get("keep_icc", True), True)
    meta = _read_meta(png_path)
    eff = _effective_meta(meta, opts)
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
                if ok:
                    if (keep_icc and eff.get("icc")) or (
                            keep_meta and (eff.get("exif") or eff.get("xmp"))):
                        _inject_jpeg_metadata(out_path, eff.get("exif"),
                                              eff.get("xmp"), eff.get("icc"))
                    if not keep_icc or not keep_meta:
                        _strip_jpeg_metadata(
                            out_path, strip_icc=not keep_icc,
                            strip_metadata=not keep_meta)
                return EncodeResult(ok, msg, tag or "", "jpegli")
            _warn_missing_tool(warnings, i18n.t(
                "未找到 cjpegli 可执行文件，已回退 Pillow JPEG 编码（质量档位可能与 JPEGLI 不同）。"))
            from PIL import Image
            with Image.open(png_path) as im:
                _pillow_encode_save(im, out_path, "jpg", opts, meta=meta,
                                    quality=q, lossless=lossless)
            return EncodeResult(True, i18n.t("操作成功完成。"),
                                "[JPEG, q%d]" % q, "pillow_jpeg")

        if target == "webp":
            metadata_mode = _webp_metadata_mode(opts)
            if webp_cli.find_tool("cwebp"):
                ok, msg, tag = webp_cli.encode(
                    png_path, out_path, quality=q, lossless=lossless,
                    priority=priority,
                    preset=adv.get("preset"),
                    method=adv.get("method"),
                    metadata=metadata_mode,
                    alpha_q=adv.get("alpha_q"),
                    sharp_yuv=bool(adv.get("sharp_yuv", False)),
                    filter_strength=adv.get("filter_strength"),
                    sharpness=adv.get("sharpness"),
                    target_size_kb=adv.get("target_size_kb"),
                    exact=bool(adv.get("exact", True)))
                if ok:
                    # cwebp（Windows）无法写入 EXIF/XMP，编码后手工注入其 RIFF chunk。
                    _rewrite_webp_metadata(
                        out_path, exif=eff.get("exif"), xmp=eff.get("xmp"),
                        strip_icc=not keep_icc, strip_metadata=not keep_meta)
                return EncodeResult(ok, msg, tag or "", "webp_cli")
            _warn_missing_tool(warnings, i18n.t(
                "未找到 cwebp 可执行文件，已回退 Pillow WebP 编码。"))
            from PIL import Image
            with Image.open(png_path) as im:
                _pillow_encode_save(im, out_path, "webp", opts, meta=meta,
                                    quality=q, lossless=lossless)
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
                    progressive=bool(adv.get("progressive", False)),
                    ignore_exif=not keep_meta,
                    ignore_xmp=not keep_meta,
                    ignore_icc=not keep_icc)
                return EncodeResult(ok, msg, tag or "", "avifenc")
            extra = i18n.t("（仅支持 8-bit 输出）") if depth > 8 else ""
            _warn_missing_tool(warnings, i18n.t(
                "未找到 avifenc 可执行文件，已回退 Pillow AVIF 编码%s。") % extra)
            from PIL import Image
            with Image.open(png_path) as im:
                _pillow_encode_save(im, out_path, "avif", opts, meta=meta,
                                    quality=q, lossless=lossless)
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


def _save_pillow_image(img, out_path, target, opts, tmp_files, warnings=None,
                       meta=None):
    """8bit Pillow 结果写到目标格式（PNG/BMP 直存；JPEG/WebP/AVIF 交后端）。"""
    if meta is None:
        meta = _meta_from_info(getattr(img, "info", {}) or {})
    if target == "png":
        _png_pillow_save(img, out_path, opts, meta, **_png_save_kwargs(opts))
        return EncodeResult(True, i18n.t("已保存为 PNG。"), "", "pillow_png")
    if target == "bmp":
        img2 = img
        if img2.mode not in ("1", "L", "P", "RGB"):
            img2 = img2.convert("RGB")
        img2.save(out_path, "BMP")
        return EncodeResult(True, i18n.t("已保存为 BMP。"), "", "pillow_bmp")
    tmp_png = _make_temp_png(tmp_files)
    _save_8bit_png(img, tmp_png, opts, meta)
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
    opts = _target_options(encode_kwargs, target_opts)
    keep_meta = _parse_bool(opts.get("keep_metadata", True), True)
    keep_icc = _parse_bool(opts.get("keep_icc", True), True)
    if target == "jxl":
        encode_kwargs.pop("lossless_jpeg", None)
        if not keep_icc:
            # cjxl 无法用 -x strip=icc 剥离颜色配置：先解码为 PNG、块级去 ICC 后重编码。
            own_tmp2 = tmp_files is None
            tmp_files2 = [] if own_tmp2 else tmp_files
            try:
                tmp_png = _make_temp_png(tmp_files2)
                res2 = converter.decode(src, tmp_png, **decode_kwargs)
                if res2[0]:
                    _strip_png_metadata(tmp_png, strip_icc=True,
                                        strip_metadata=not keep_meta)
                    ok, message, tag = _jxl_encode(tmp_png, out_path,
                                                   encode_kwargs, opts)
                    return EncodeResult(ok, message, tag or "",
                                        path_taken="jxl_decode_reencode")
            except Exception:
                pass
            finally:
                if own_tmp2:
                    for t in tmp_files2:
                        try:
                            os.remove(t)
                        except OSError:
                            pass
        ok, message, tag = _jxl_encode(src, out_path, encode_kwargs, opts)
        return EncodeResult(ok, message, tag or "", path_taken="native_jxl")

    own_tmp = tmp_files is None
    if own_tmp:
        tmp_files = []
    try:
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
                        _png_pillow_save(im, out_path, opts,
                                         _meta_from_info(im.info), **pkw)
                except Exception as exc:
                    detail = str(exc).replace("\\\\", "\\")
                    return EncodeResult(False, i18n.t("编码 %s 失败：%s") % ("PNG", detail),
                                        "", path_taken="png_save_failed")
                return EncodeResult(True, i18n.t("已保存为 PNG。"), "",
                                    path_taken="djxl_repack_png")
            res = converter.decode(src, out_path, **decode_kwargs)
            ok, message = res[0], res[1]
            if ok and (not keep_icc or not keep_meta):
                _strip_png_metadata(out_path, strip_icc=not keep_icc,
                                    strip_metadata=not keep_meta)
            return EncodeResult(ok, message, "", path_taken="djxl_decode")
        # JXL 无损 JPEG 重建：比特级还原原 JPG（优先级高于 cjpegli 重编码）
        if target == "jpg" and converter.is_lossless_jpeg_jxl(src) is True:
            res = converter.decode(src, out_path, **decode_kwargs)
            ok, message = res[0], res[1]
            if ok and (not keep_icc or not keep_meta):
                _strip_jpeg_metadata(out_path, strip_icc=not keep_icc,
                                     strip_metadata=not keep_meta)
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
                _doc_save_png(doc, tmp_png, opts)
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
        if should_skip_actions(src, out_path):
            if warnings is not None:
                warnings.append(animated_actions_skip_warning())
            return encode_source(
                src, out_path, tmp_files, encode_kwargs=encode_kwargs,
                warnings=warnings, stopped_fn=stopped_fn,
                high_depth_policy=high_depth_policy, target_opts=target_opts,
            )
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
        meta8 = {"icc": doc.icc_profile, "exif": None, "xmp": None}
        if target == "jxl":
            tmp_png = _make_temp_png(tmp_files)
            _png_pillow_save(out, tmp_png, opts, meta8)
            ok, msg, tag = _jxl_encode(tmp_png, out_path,
                                       dict(encode_kwargs or {}), opts)
            return EncodeResult(ok, msg, tag or "", path_taken="pillow_png_jxl")
        return _save_pillow_image(out, out_path, target, opts, tmp_files,
                                  warnings, meta=meta8)

    out_doc = imagedoc.apply_actions_imagedoc(doc, actions)
    if target == "jxl":
        tmp_png = _make_temp_png(tmp_files)
        _doc_save_png(out_doc, tmp_png, opts)
        ok, msg, tag = _jxl_encode(tmp_png, out_path,
                                   dict(encode_kwargs or {}), opts)
        return EncodeResult(ok, msg, tag or "", path_taken="high_depth_16_png_jxl")
    if target == "png":
        _doc_save_png(out_doc, out_path, opts)
        return EncodeResult(True, i18n.t("已保存为 PNG。"), "", path_taken="high_depth_png")
    if target == "avif":
        tmp_png = _make_temp_png(tmp_files)
        _doc_save_png(out_doc, tmp_png, opts)
        if opts["avif_depth"] <= 8:
            _hi_depth_warning("16-bit", warnings)
        ok, msg, tag = _encode_prepared_png(tmp_png, out_path, "avif", opts, warnings)
        return EncodeResult(ok, msg, tag or "", path_taken="high_depth_16_avif")
    # jpg / webp / bmp：8bit 上限，降采样并记警告
    _hi_depth_warning("16-bit", warnings)
    return _save_pillow_image(out_doc.to_pillow_8bit(), out_path, target, opts,
                              tmp_files, warnings,
                              meta={"icc": out_doc.icc_profile, "exif": None, "xmp": None})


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

    meta = _meta_from_info(getattr(img, "info", {}) or {})
    out = processor.apply_actions(img, actions)
    if target == "jxl":
        tmp_png = _make_temp_png(tmp_files)
        _png_pillow_save(out, tmp_png, opts, meta)
        ok, msg, tag = _jxl_encode(tmp_png, out_path, encode_kwargs, opts)
        return EncodeResult(ok, msg, tag or "", path_taken="pillow_png_jxl")
    return _save_pillow_image(out, out_path, target, opts, tmp_files,
                              warnings, meta=meta)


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
            _doc_save_png(doc, tmp_png, opts)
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
        _save_8bit_png(img, tmp_png, opts, _meta_from_info(getattr(img, "info", {}) or {}))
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
        src_opts = _target_options(encode_kwargs, target_opts)
        try:
            wrote_16 = False
            if (src_depth and high_depth_policy != "downsample"
                    and imagedoc.NUMPY_AVAILABLE):
                try:
                    doc = imagedoc.load_high_depth_doc(src, tmp_files, _default_decode)
                    _doc_save_png(doc, out_path, src_opts)
                    wrote_16 = True
                except Exception:
                    wrote_16 = False
            if not wrote_16:
                img = Image.open(src)
                meta = _meta_from_info(getattr(img, "info", {}) or {})
                if high_depth_policy == "downsample":
                    img = _to_8bit_image(img)
                    meta = {"icc": None, "exif": meta.get("exif"),
                            "xmp": meta.get("xmp")}
                pkw = _png_save_kwargs(src_opts)
                _png_pillow_save(img, out_path, src_opts, meta, **pkw)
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

    src_opts = _target_options(encode_kwargs, target_opts)
    if ext in PILLOW_TRANSIT_EXTS:
        if ext in HEIF_EXTS and not ensure_heif_opener():
            return EncodeResult(False, i18n.t("HEIC/HEIF 需要安装 pi-heif 才能转换：pip install pi-heif"), "",
                                path_taken="heif_missing")
        return encode_via_pillow(src, out_path, tmp_files, encode_kwargs=encode_kwargs,
                                 warnings=warnings, high_depth_policy=high_depth_policy,
                                 target_opts=target_opts)
    if not src_opts["keep_icc"] and processor.AVAILABLE:
        # 动图且本身无 ICC：native cjxl 直接读可保住全部帧，无需 Pillow 单帧中转。
        if is_animated_image(src) and not _has_icc_profile(src):
            ok, message, tag = converter.encode(
                src, out_path, **_jxl_encode_kwargs(encode_kwargs, src_opts))
            return EncodeResult(ok, message, tag or "", path_taken="native")
        # cjxl 无法剥离输入已带 ICC：先经 Pillow 中转重写为无 ICC 的临时 PNG 再编码。
        return encode_via_pillow(src, out_path, tmp_files, encode_kwargs=encode_kwargs,
                                 warnings=warnings, high_depth_policy=high_depth_policy,
                                 target_opts=target_opts, strip_icc_reroute=True)

    ok, message, tag = converter.encode(
        src, out_path, **_jxl_encode_kwargs(encode_kwargs, src_opts))
    if ok:
        return EncodeResult(ok, message, tag or "", path_taken="native")
    # 停止后禁止二次兜底 spawn（避免「停止」被重试架空）
    if stopped_fn is not None and stopped_fn():
        return EncodeResult(False, message, tag or "", path_taken="stopped")
    return encode_via_pillow(src, out_path, tmp_files, native_error=message,
                             encode_kwargs=encode_kwargs, warnings=warnings,
                             high_depth_policy=high_depth_policy,
                             target_opts=target_opts)


def encode_via_pillow(src, out_path, tmp_files, native_error="", encode_kwargs=None,
                      warnings=None, high_depth_policy=DEFAULT_HIGH_DEPTH_POLICY,
                      target_opts=None, strip_icc_reroute=False):
    """Pillow（或高位深 TIFF 直读器）解码为临时 PNG（按开关保留/剥离元数据/16bit）再交 cjxl。"""
    encode_kwargs = dict(encode_kwargs or {})
    if not processor.AVAILABLE:
        base = (native_error + "\n    ") if native_error else ""
        return EncodeResult(False, base + "（提示：安装 Pillow 后可兼容 WebP 等更多输入格式）", "",
                            path_taken="pillow_missing")
    from PIL import Image
    ensure_heif_opener()
    opts = _target_options(encode_kwargs, target_opts)

    src_depth = imagedoc.probe_bit_depth(src)
    tmp_png = _make_temp_png(tmp_files)
    wrote_16 = False
    if src_depth and high_depth_policy != "downsample" and imagedoc.NUMPY_AVAILABLE:
        try:
            doc = imagedoc.load_high_depth_doc(src, tmp_files, _default_decode)
            _doc_save_png(doc, tmp_png, opts)
            wrote_16 = True
        except Exception:
            wrote_16 = False
    if not wrote_16:
        try:
            img = Image.open(src)
            meta = _meta_from_info(getattr(img, "info", {}) or {})
            if high_depth_policy == "downsample":
                img = _to_8bit_image(img)
                meta = {"icc": None, "exif": meta.get("exif"),
                        "xmp": meta.get("xmp")}
            _png_pillow_save(img, tmp_png, opts, meta)
        except Exception as exc:
            detail = str(exc).replace("\\\\", "\\")
            return EncodeResult(False, i18n.t("cjxl 无法读取该输入格式，且 Pillow 解码失败：%s") % detail, "",
                                path_taken="pillow_failed")

    if src_depth:
        ihdr = imagedoc.png_ihdr(tmp_png)
        out_bd = ihdr[2] if ihdr else 8
        if out_bd < 16:
            _hi_depth_warning(src_depth, warnings)

    res = converter.encode(tmp_png, out_path, **_jxl_encode_kwargs(encode_kwargs, opts))
    ok2, msg2, tag2 = res[0], res[1], (res[2] if len(res) > 2 else "")
    if ok2:
        msg = (i18n.t("已按「保留颜色配置」关闭剥离 ICC 后编码完成。")
               if strip_icc_reroute else
               i18n.t("通过 Pillow 兼容解码（输入格式 cjxl 不支持）后编码完成。"))
        return EncodeResult(True, msg, tag2 or "", path_taken="pillow_transit")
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
