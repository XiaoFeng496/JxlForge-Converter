# -*- coding: utf-8 -*-
"""高位深像素载体 ImageDoc 与 numpy 保位深动作链（numpy 为可选依赖）。

设计要点：
* 未安装 numpy 时模块仍可正常 import（``NUMPY_AVAILABLE=False``），调用方据此走
  原有 Pillow 8bit 路径或按策略提示降位；
* ``data`` 为 ``(H, W, C)`` 的 float32 数组、值域 ``[0, 1]``，C 支持 1（灰度）/
  2（灰度+alpha）/ 3（RGB）/ 4（RGBA），另带 ``icc_profile`` 与 PNG 色彩块；
* uint16 与 float32[0,1] 往返：``rint(v * 65535)`` 对全部 65536 个整数精确可逆；
* 图像编解码不靠 Pillow 的 16bit RGB（Pillow 根本没有 RGB;16 模式，读入即丢低字节）：
  - 灰度 16bit（``I;16``）由 Pillow 直接给精确 uint16；
  - RGB/RGBA 16bit PNG 与 JXL 经 libjxl（cjxl 无损 / djxl）落临时 16bit PAM，
    ``np.frombuffer('>u2')`` 一读即得逐值无损像素；
  - 无压缩 / zlib-Deflate 的 16bit TIFF 用内置纯 numpy 直读器（支持 Predictor 2）。
"""
from __future__ import annotations

import os
import struct
import warnings
import zlib

try:
    import numpy as np
    NUMPY_AVAILABLE = True
except ImportError:  # pragma: no cover - 由测试显式模拟该分支
    np = None
    NUMPY_AVAILABLE = False

from PIL import Image, ImageDraw

from . import i18n, processor


class UnsupportedHighDepthError(RuntimeError):
    """该高位深源无法在不丢失位深的前提下读成 ImageDoc（触发策略 A 回退）。"""


# ── 轻量头解析 / 高位深探测 ─────────────────────────────────────────────
def png_ihdr(path):
    """读 PNG IHDR，返回 ``(width, height, bit_depth, color_type, interlace)`` 或 None。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(33)
    except OSError:
        return None
    if len(head) < 33 or head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return None
    w, h, bd, ct, _comp, _filt, interlace = struct.unpack(">IIBBBBB", head[16:29])
    return w, h, bd, ct, interlace


def png_color_chunks(path):
    """只扫 PNG chunk 头，提取 ``(gAMA/cHRM/sRGB/iCCP 原始块列表, icc_profile bytes)``。"""
    raw_chunks = []
    icc = None
    try:
        with open(path, "rb") as fh:
            if fh.read(8) != b"\x89PNG\r\n\x1a\n":
                return raw_chunks, None
            while True:
                head = fh.read(8)
                if len(head) < 8:
                    break
                ln = struct.unpack(">I", head[:4])[0]
                ctype = head[4:]
                if ctype == b"iCCP":
                    payload = fh.read(ln)
                    fh.read(4)  # CRC
                    raw_chunks.append((ctype, payload))
                    nul = payload.find(b"\x00")
                    # iCCP 格式：名字 \x00 压缩方法(0=deflate) 压缩流
                    if nul >= 0 and nul + 2 <= len(payload) and payload[nul + 1] == 0:
                        try:
                            icc = zlib.decompress(payload[nul + 2:])
                        except zlib.error:
                            pass
                elif ctype in (b"sRGB", b"gAMA", b"cHRM"):
                    payload = fh.read(ln)
                    fh.read(4)  # CRC
                    raw_chunks.append((ctype, payload))
                elif ctype in (b"IDAT", b"IEND"):
                    break
                else:
                    # 非目标块直接按 payload+CRC 长度跳过（避免读大 EXIF 进内存）
                    fh.seek(ln + 4, 1)
    except OSError:
        pass
    # 重排为规范顺序：gAMA, cHRM, 然后 iCCP 或 sRGB（iCCP 与 sRGB 不同时写）
    order = {b"gAMA": 0, b"cHRM": 1, b"iCCP": 2, b"sRGB": 3}
    raw_chunks.sort(key=lambda kv: order.get(kv[0], 9))
    if icc is not None:
        raw_chunks = [(t, d) for (t, d) in raw_chunks if t != b"sRGB"]
    else:
        raw_chunks = [(t, d) for (t, d) in raw_chunks if t != b"iCCP"]
    return raw_chunks, icc


def tiff_bit_info(path):
    """读取 TIFF 的 ``(max_bits, samples_per_pixel, compression)``（不解码像素）。"""
    try:
        with Image.open(path) as im:
            tags = im.tag_v2
            bps = tags.get(258, 8)
            if not isinstance(bps, (tuple, list)):
                bps = (bps,)
            spp = tags.get(277, len(bps) or 1)
            comp = tags.get(259, 1)
            return max(int(x) for x in bps), int(spp), int(comp)
    except Exception:
        return None


_JXL_BITS_CACHE = {}
_AVIF_BITS_CACHE = {}


def avif_bit_depth(path):
    """从 AVIF 的 ISOBMFF ``pixi`` 盒解析每通道位深（8/10/12）；失败返回 None。

    ``pixi`` FullBox 体：version(1)+flags(3)+num_channels(1)+bits_per_channel(N)。
    Pillow 只能按 8bit 解 AVIF，高位深探测必须读容器头。
    """
    try:
        key = (os.path.abspath(path), os.path.getmtime(path))
    except OSError:
        return None
    if key in _AVIF_BITS_CACHE:
        return _AVIF_BITS_CACHE[key]
    bits_found = None
    try:
        with open(path, "rb") as fh:
            head = fh.read(2 * 1024 * 1024)
    except OSError:
        head = b""
    pos = 0
    import struct as _struct
    while True:
        idx = head.find(b"pixi", pos)
        if idx < 0:
            break
        try:
            if idx >= 4:
                box_size = _struct.unpack(">I", head[idx - 4:idx])[0]
                body = head[idx + 4: idx - 4 + box_size]
                n = body[4]
                if 1 <= n <= 4 and len(body) >= 5 + n:
                    bits = list(body[5:5 + n])
                    if bits and all(b in (8, 10, 12, 16) for b in bits):
                        bits_found = max(bits)
                        break
        except Exception:
            pass
        pos = idx + 4
    _AVIF_BITS_CACHE[key] = bits_found
    return bits_found


def _probe_jxl_bit_depth(path):
    """用 jxlinfo 头解析拿 JXL 位深（不解像素，毫秒级，带 mtime 缓存）。"""
    import re
    import subprocess
    from . import converter
    jxlinfo = converter.find_jxlinfo()
    if not jxlinfo:
        return None
    try:
        key = (os.path.abspath(path), os.path.getmtime(path))
    except OSError:
        return None
    if key in _JXL_BITS_CACHE:
        return _JXL_BITS_CACHE[key]
    try:
        r = subprocess.run(
            [jxlinfo, path], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=10, creationflags=getattr(converter, "_CREATE_NO_WINDOW", 0),
        )
        out = (r.stdout or "") + (r.stderr or "")
    except Exception:
        out = ""
    label = None
    m = re.search(r"(\d+)-bit\b", out)
    if m and int(m.group(1)) >= 16:
        label = "16-bit"
    _JXL_BITS_CACHE[key] = label
    return label


def probe_bit_depth(path):
    """轻量探测源位深标签（``'16-bit'`` / ``'32-bit'`` / ``'浮点'`` / None）。"""
    ext = os.path.splitext(str(path))[1].lower()
    if ext == ".jxl":
        return _probe_jxl_bit_depth(path)
    if ext in (".png", ".apng"):
        ihdr = png_ihdr(path)
        if ihdr and ihdr[2] == 16:
            return "16-bit"
        return None
    if ext in (".tif", ".tiff"):
        info = tiff_bit_info(path)
        if info and info[0] >= 16:
            return "16-bit"
        return None
    if ext == ".avif":
        bits = avif_bit_depth(path)
        if bits and bits > 8:
            return "%d-bit" % bits
        return None
    try:
        with Image.open(path) as im:
            return processor.is_high_bit_depth(im)
    except Exception:
        return None


def can_preserve_high_depth(path):
    """判断 *path*（已确认为高位深）能否走保位深动作链（供 Option A 预判）。"""
    if not NUMPY_AVAILABLE:
        return False
    ext = os.path.splitext(str(path))[1].lower()
    if ext == ".jxl":
        return True
    if ext in (".png", ".apng"):
        ihdr = png_ihdr(path)
        return bool(ihdr and ihdr[2] == 16)
    if ext in (".tif", ".tiff"):
        info = tiff_bit_info(path)
        if not info or info[0] != 16:
            return False
        # Pillow 对灰度 I;16 本身精确；彩色 16bit 需无压缩/Deflate 直读
        comp = info[2]
        return comp in (1, 8, 32946) or _is_pillow_i16(path)
    if ext == ".avif":
        # 高位深 AVIF 必须靠 libavif 的 avifdec -d 16 解出 16bit PNG
        try:
            from .backends import avif_cli
            return avif_cli.find_tool("avifdec") is not None
        except Exception:
            return False
    try:
        with Image.open(path) as im:
            return im.mode in ("I;16", "I;16B", "I;16L", "I;16N", "I", "F")
    except Exception:
        return False


def _is_pillow_i16(path):
    try:
        with Image.open(path) as im:
            return im.mode.startswith("I;16")
    except Exception:
        return False


# ── PAM 读写 / 16bit PNG 写出 ───────────────────────────────────────────
def read_pam(path):
    """读取 P7(PAM) / P6(PPM) / P5(PGM)，返回 ``(uint8 或 uint16 ndarray, maxval)``。

    PAM/PPM/PGM 的 16bit 样本一律大端字节序（PNG 规范同源）。支持 ``#`` 注释行。
    """
    with open(path, "rb") as fh:
        data = fh.read()
    if data.startswith(b"P7"):
        end = data.find(b"ENDHDR\n")
        if end < 0:
            raise ValueError("invalid PAM header (missing ENDHDR)")
        header_lines = data[:end].decode("ascii", errors="replace").splitlines()[1:]
        offset = end + len(b"ENDHDR\n")
    elif data[:2] in (b"P6", b"P5"):
        # P6/P5 头为 4 个空白分隔 token（P6/P5, width, height, maxval），允许 # 注释
        tokens = []
        pos = 2
        n = len(data)
        while len(tokens) < 4 and pos < n:
            while pos < n and data[pos:pos + 1].isspace():
                pos += 1
            if pos < n and data[pos:pos + 1] == b"#":
                nl = data.find(b"\n", pos)
                pos = n if nl < 0 else nl + 1
                continue
            start = pos
            while pos < n and not data[pos:pos + 1].isspace():
                pos += 1
            tokens.append(data[start:pos].decode("ascii"))
        if len(tokens) < 4:
            raise ValueError("invalid PNM header")
        offset = pos + 1  # maxval 后的单个空白分隔符
        w, h, maxval = int(tokens[1]), int(tokens[2]), int(tokens[3])
        depth = 3 if data[:2] == b"P6" else 1
        return _samples_from_bytes(data[offset:], w, h, depth, maxval), maxval
    else:
        raise ValueError("not a PAM/PPM/PGM file")

    meta = {}
    for line in header_lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if len(parts) >= 2:
            meta[parts[0]] = parts[1]
    w, h = int(meta["WIDTH"]), int(meta["HEIGHT"])
    depth, maxval = int(meta["DEPTH"]), int(meta["MAXVAL"])
    arr = _samples_from_bytes(data[offset:], w, h, depth, maxval)
    return arr, maxval


def _samples_from_bytes(body, w, h, depth, maxval):
    if maxval > 255:
        arr = np.frombuffer(body[:w * h * depth * 2], dtype=">u2").astype(np.uint16)
    else:
        arr = np.frombuffer(body[:w * h * depth], dtype=np.uint8)
    expected = w * h * depth
    if arr.size != expected:
        raise ValueError("truncated PAM/PNM pixel data")
    return arr.reshape(h, w, depth)


def png_16_bytes(arr_u16, icc_profile=None, png_color_chunks=None):
    """把 ``(H,W,C)`` uint16 数组编码为 16bit PNG bytes（Sub 行滤波，numpy 向量化）。"""
    if arr_u16.ndim == 2:
        arr_u16 = arr_u16[:, :, None]
    h, w, ch = arr_u16.shape
    ct = {1: 0, 2: 4, 3: 2, 4: 6}.get(ch)
    if ct is None:
        raise ValueError("unsupported channel count %d for PNG" % ch)
    rows = arr_u16.astype(">u2").tobytes()
    bpr = w * ch * 2
    bpp = ch * 2
    grid = np.frombuffer(rows, dtype=np.uint8).reshape(h, bpr)
    # Sub filter（type 1）：byte[i] = (raw[i] - raw[i-bpp]) & 0xFF，向量化到所有行
    filt = grid.copy()
    filt[:, bpp:] = ((grid[:, bpp:].astype(np.int32) - grid[:, :-bpp]) & 0xFF).astype(np.uint8)
    scanlines = np.empty((h, bpr + 1), dtype=np.uint8)
    scanlines[:, 0] = 1
    scanlines[:, 1:] = filt

    def chunk(ctype, payload):
        return (struct.pack(">I", len(payload)) + ctype + payload
                + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF))

    out = bytearray(b"\x89PNG\r\n\x1a\n")
    out += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 16, ct, 0, 0, 0))
    if icc_profile:
        out += chunk(b"iCCP", b"JxlForge\x00\x00" + zlib.compress(bytes(icc_profile), 9))
    elif png_color_chunks:
        for t, d in png_color_chunks:
            if t in (b"gAMA", b"cHRM", b"sRGB"):
                out += chunk(t, d)
    out += chunk(b"IDAT", zlib.compress(scanlines.tobytes(), 6))
    out += chunk(b"IEND", b"")
    return bytes(out)


def write_png16(path, arr_u16, icc_profile=None, png_color_chunks=None):
    with open(path, "wb") as fh:
        fh.write(png_16_bytes(arr_u16, icc_profile=icc_profile,
                              png_color_chunks=png_color_chunks))


# ── 16bit TIFF 直读（无压缩 / Deflate，Predictor 1/2）──────────────────
_TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8}


def read_tiff16_numpy(path):
    """读取 16bit TIFF（Compression=1/8/32946）为 ``(H,W,C)`` uint16；不支持则抛错。"""
    data = open(path, "rb").read()
    if data[:2] == b"II":
        en = "<"
    elif data[:2] == b"MM":
        en = ">"
    else:
        raise ValueError("not a TIFF")
    if struct.unpack(en + "H", data[2:4])[0] != 42:
        raise ValueError("unsupported TIFF variant (not classic TIFF)")
    ifd_off = struct.unpack(en + "I", data[4:8])[0]
    count = struct.unpack(en + "H", data[ifd_off:ifd_off + 2])[0]
    tags = {}
    for i in range(count):
        pos = ifd_off + 2 + i * 12
        tag, typ, cnt = struct.unpack(en + "HHI", data[pos:pos + 8])
        sz = _TIFF_TYPE_SIZES.get(typ, 1) * cnt
        raw_field = data[pos + 8:pos + 12]
        if sz <= 4:
            raw_val = raw_field[:sz]
        else:
            voff = struct.unpack(en + "I", raw_field)[0]
            raw_val = data[voff:voff + sz]
        if typ == 3:  # SHORT
            vals = struct.unpack(en + "H" * cnt, raw_val[:2 * cnt])
        elif typ == 4:  # LONG
            vals = struct.unpack(en + "I" * cnt, raw_val[:4 * cnt])
        else:
            vals = (raw_val,)
        tags[tag] = vals[0] if cnt == 1 else vals

    w, h = int(tags[256]), int(tags[257])
    bps = tags.get(258, 8)
    bps_list = list(bps) if isinstance(bps, (tuple, list)) else [bps]
    spp = int(tags.get(277, len(bps_list) or 1))
    comp = int(tags.get(259, 1))
    predictor = int(tags.get(317, 1))
    planar = int(tags.get(284, 1))
    photo = int(tags.get(262, 1 if spp >= 3 else 1))
    if comp not in (1, 8, 32946) or predictor not in (1, 2) or planar != 1:
        raise ValueError("unsupported TIFF compression/predictor/planar")
    if any(b != 16 for b in bps_list) or spp not in (1, 2, 3, 4):
        raise ValueError("only 16-bit per sample TIFF supported")
    offsets = tags[273] if isinstance(tags[273], (tuple, list)) else [tags[273]]
    bytecounts = tags[279] if isinstance(tags[279], (tuple, list)) else [tags[279]]
    rows_per_strip = int(tags.get(278, h))

    chunks = []
    for off, bc in zip(offsets, bytecounts):
        raw = data[int(off):int(off) + int(bc)]
        if comp in (8, 32946):
            raw = zlib.decompress(raw)
        chunks.append(raw)
    samples = np.frombuffer(b"".join(chunks), dtype=np.dtype(en + "u2"))
    expected = w * h * spp
    if samples.size < expected:
        raise ValueError("TIFF strip data shorter than expected")
    arr = samples[:expected].reshape(h, w, spp).astype(np.uint32)
    if predictor == 2:
        arr = np.cumsum(arr, axis=1, dtype=np.uint64) % 65536
    arr = arr.astype(np.uint16)
    if photo == 0:
        arr = (65535 - arr).astype(np.uint16)
    _ = rows_per_strip
    icc = tags.get(34675)
    if isinstance(icc, bytes):
        icc_bytes = icc
    else:
        icc_bytes = None
    return arr, icc_bytes


# ── ImageDoc 数据载体 ──────────────────────────────────────────────────
class ImageDoc:
    """高位深浮点图像文档（内部 float32 ``[0,1]``）。"""

    def __init__(self, data, icc_profile=None, png_color_chunks=None, bit_depth=16):
        self.data = np.asarray(data, dtype=np.float32)
        if self.data.ndim == 2:
            self.data = self.data[:, :, None]
        self.icc_profile = icc_profile
        self.png_color_chunks = list(png_color_chunks or [])
        self.bit_depth = bit_depth  # 目标保存位深（16 或 8）

    @property
    def size(self):
        return (self.data.shape[1], self.data.shape[0])

    @property
    def channels(self):
        return self.data.shape[2]

    @property
    def color_channels(self):
        c = self.data.shape[2]
        return 3 if c >= 3 else 1

    @property
    def has_alpha(self):
        c = self.data.shape[2]
        return c in (2, 4)

    def copy(self):
        return ImageDoc(self.data.copy(), self.icc_profile,
                        list(self.png_color_chunks), self.bit_depth)

    def with_color_channels(self, new_color, alpha=None):
        """替换色彩通道（保持/替换 alpha），并堆叠回 ``(H,W,C)``。"""
        nc = new_color
        if nc.ndim == 2:
            nc = nc[:, :, None]
        if self.has_alpha:
            a = self.data[:, :, self.color_channels:self.color_channels + 1] if alpha is None else (
                alpha[:, :, None] if alpha.ndim == 2 else alpha)
            out = np.concatenate([nc, a], axis=2)
        else:
            out = nc
        doc = self.copy()
        doc.data = out.astype(np.float32)
        return doc

    def to_uint16(self):
        arr = np.rint(np.clip(self.data, 0.0, 1.0) * 65535.0).astype(np.uint16)
        return arr[:, :, 0] if arr.shape[2] == 1 else arr

    def save_png(self, path):
        write_png16(path, self.to_uint16(), icc_profile=self.icc_profile,
                    png_color_chunks=self.png_color_chunks)

    def to_pillow_8bit(self):
        arr = np.rint(np.clip(self.data, 0.0, 1.0) * 255.0).astype(np.uint8)
        c = arr.shape[2]
        if c == 1:
            return Image.fromarray(arr[:, :, 0], mode="L")
        return Image.fromarray(arr, mode={2: "LA", 3: "RGB", 4: "RGBA"}[c])

    @classmethod
    def from_pillow(cls, img, icc_profile=None):
        """从 Pillow Image 构造（``I;16`` 保 16bit，``I/F`` 按极值归一，其余按 8bit）。"""
        if icc_profile is None:
            icc_profile = img.info.get("icc_profile")
        mode = img.mode
        if mode.startswith("I;16"):
            arr = np.asarray(img, dtype=np.uint16)
            data = arr.astype(np.float32) / 65535.0
            return cls(data, icc_profile=icc_profile, bit_depth=16)
        if mode in ("I", "F"):
            arr = np.asarray(img, dtype=np.float32)
            lo, hi = float(arr.min()) if arr.size else 0.0, float(arr.max()) if arr.size else 1.0
            if lo < 0.0 or hi > 1.0:
                span = (hi - lo) or 1.0
                arr = (arr - lo) / span
            return cls(arr, icc_profile=icc_profile, bit_depth=16)
        arr = np.asarray(img, dtype=np.float32)
        if mode not in ("L", "LA", "RGB", "RGBA"):
            img2 = img.convert("RGBA")
            arr = np.asarray(img2, dtype=np.float32)
            return cls(arr / 255.0, icc_profile=icc_profile, bit_depth=8)
        return cls(arr / 255.0, icc_profile=icc_profile, bit_depth=8)


def load_high_depth_doc(src, tmp_files, decode_fn, encode_png_to_jxl_fn=None):
    """把高位深源无损读成 :class:`ImageDoc`。

    参数：
      ``tmp_files``：临时文件路径 list（调用方负责清理），本函数把创建的临时路径 append 进去。
      ``decode_fn(src, dst, **kw) -> (ok, msg)``：djxl 解码函数（带 priority/num_threads）。
      ``encode_png_to_jxl_lossless(src, dst) -> (ok, msg)``：对非 JXL 源做无损中转
          的函数（默认内部用 ``converter.encode(src, dst, distance=0, quality=None)``）。
    无法保位深读取时抛 :class:`UnsupportedHighDepthError`。
    """
    import tempfile

    ext = os.path.splitext(str(src))[1].lower()

    def _mk(suffix):
        fd, p = tempfile.mkstemp(suffix=suffix)
        os.close(fd)
        tmp_files.append(p)
        return p

    if ext == ".jxl":
        pam_path = _mk(".pam")
        ok, msg = decode_fn(src, pam_path)
        if not ok:
            raise UnsupportedHighDepthError(i18n.t("djxl 解码失败：%s") % msg)
        arr, maxval = read_pam(pam_path)
        data = arr.astype(np.float32) / float(maxval or 65535)
        if maxval <= 255:
            return ImageDoc(data, bit_depth=8)
        # PAM 不含 ICC；仅高位深时再跑一次 djxl 到 PNG 只读 iCCP 块头（不解像素）
        png_meta = _mk(".png")
        icc_profile, chunks = None, []
        ok2, _ = decode_fn(src, png_meta)
        if ok2:
            chunks, icc_profile = png_color_chunks(png_meta)
        return ImageDoc(data, icc_profile=icc_profile, png_color_chunks=chunks, bit_depth=16)

    if ext in (".png", ".apng"):
        ihdr = png_ihdr(src)
        if not ihdr or ihdr[2] != 16:
            raise UnsupportedHighDepthError("not a 16-bit PNG")
        ct = ihdr[3]
        chunks, icc_profile = png_color_chunks(src)
        if ct == 0 and ihdr[4] == 0:
            # 灰度 16bit 无交错：Pillow I;16 精确直读
            with Image.open(src) as im:
                arr = np.asarray(im, dtype=np.uint16)
            return ImageDoc(arr.astype(np.float32) / 65535.0,
                            icc_profile=icc_profile, png_color_chunks=chunks, bit_depth=16)
        # RGB/RGBA/GA 16bit：经无损 JXL 中转让 djxl 吐精确 PAM 像素
        tmp_jxl = _mk(".jxl")
        if encode_png_to_jxl_fn is None:
            from . import converter
            ok_e, msg_e, _t = converter.encode(src, tmp_jxl, distance=0, quality=None,
                                               lossless_jpeg=False)
        else:
            res = encode_png_to_jxl_fn(src, tmp_jxl)
            ok_e, msg_e = res[0], res[1]
        if not ok_e:
            raise UnsupportedHighDepthError(msg_e)
        pam_path = _mk(".pam")
        ok_d, msg_d = decode_fn(tmp_jxl, pam_path)
        if not ok_d:
            raise UnsupportedHighDepthError(msg_d)
        arr, maxval = read_pam(pam_path)
        data = arr.astype(np.float32) / float(maxval or 65535)
        return ImageDoc(data, icc_profile=icc_profile, png_color_chunks=chunks, bit_depth=16)

    if ext == ".avif":
        from .backends import avif_cli
        tmp_png = _mk(".png")
        ok_a, msg_a = avif_cli.decode(src, tmp_png, depth=16)
        if not ok_a:
            raise UnsupportedHighDepthError(i18n.t("avifdec 解码失败：%s") % msg_a)
        return load_high_depth_doc(tmp_png, tmp_files, decode_fn, encode_png_to_jxl_fn)

    if ext in (".tif", ".tiff"):
        info = tiff_bit_info(src)
        if not info or info[0] != 16:
            raise UnsupportedHighDepthError("not 16-bit TIFF")
        if _is_pillow_i16(src):
            with Image.open(src) as im:
                arr = np.asarray(im, dtype=np.uint16)
                icc = im.info.get("icc_profile")
            return ImageDoc(arr.astype(np.float32) / 65535.0,
                            icc_profile=icc, bit_depth=16)
        try:
            arr, icc = read_tiff16_numpy(src)
            return ImageDoc(arr.astype(np.float32) / 65535.0,
                            icc_profile=icc, bit_depth=16)
        except Exception as exc:
            raise UnsupportedHighDepthError(str(exc)) from exc

    # 兜底：Pillow 自身能无损表达的 I;16 / I / F
    try:
        with Image.open(src) as im:
            if processor.is_high_bit_depth(im):
                return ImageDoc.from_pillow(im)
    except Exception:
        pass
    raise UnsupportedHighDepthError("unsupported high-bit-depth source format")


# ── numpy 动作实现 ─────────────────────────────────────────────────────
def _lum01(rgb):
    """rgb: (..., 3) float32 [0,1] → ITU-R 601 luma（与 Pillow convert('L') 权重一致）。"""
    if rgb.shape[-1] == 1:
        return rgb[..., 0]
    return rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114


def _box_blur_1d(arr, r, axis):
    """沿 axis 做半径 r 的归一化方框均值（边缘复制，cumsum 精确 O(N)）。

    用基础切片视图 + 预分配输出（``np.subtract(..., out=...)``），避免 ``np.take``
    花式索引拷贝、``concatenate`` 整表拷贝及多级 float64 临时数组——实测 16bit 大半径
    高斯模糊由此提速约 5~8 倍。
    """
    if r <= 0:
        return arr
    w = 2 * r + 1
    pad_w = [(0, 0)] * arr.ndim
    pad_w[axis] = (r, r)
    padded = np.pad(arr, pad_w, mode="edge")
    cs = np.cumsum(padded, axis=axis, dtype=np.float64)
    del padded
    n_out = arr.shape[axis]
    cs_shape = list(cs.shape)
    cs_shape[axis] += 1
    cs2 = np.empty(cs_shape, dtype=np.float64)
    sl_zero = [slice(None)] * arr.ndim
    sl_zero[axis] = slice(0, 1)
    sl_rest = [slice(None)] * arr.ndim
    sl_rest[axis] = slice(1, None)
    cs2[tuple(sl_zero)] = 0.0
    cs2[tuple(sl_rest)] = cs
    del cs
    sl_hi = [slice(None)] * arr.ndim
    sl_lo = [slice(None)] * arr.ndim
    sl_hi[axis] = slice(w, w + n_out)
    sl_lo[axis] = slice(0, n_out)
    out = np.empty(arr.shape, dtype=np.float32)
    np.subtract(cs2[tuple(sl_hi)], cs2[tuple(sl_lo)], out=out)
    out *= (1.0 / w)
    return out


def _boxes_for_gauss(sigma, n=3):
    """Pillow GaussianBlur 同款的三趟方框近似参数（返回奇数核宽）。"""
    sigma = float(sigma)
    w_ideal = (12.0 * sigma * sigma / n + 1.0) ** 0.5
    wl = int(w_ideal)
    wu = wl + 1
    m_ideal = (12.0 * sigma * sigma - n * wl * wl - 4 * n * wl - 3 * n) / (-4.0 * wl - 4)
    m = int(m_ideal + 0.5)
    sizes = [wl if i < m else wu for i in range(n)]
    out = []
    for s in sizes:
        if s % 2 == 0:
            s += 1
        out.append(max(1, s))
    return out


def _filter_channel_gaussian(ch2d, radius):
    out = ch2d
    for size in _boxes_for_gauss(radius, 3):
        r = size // 2
        out = _box_blur_1d(_box_blur_1d(out, r, 1), r, 0)
    return out


def _filter_channel_box(ch2d, radius):
    r = max(0, int(round(radius)))
    return _box_blur_1d(_box_blur_1d(ch2d, r, 1), r, 0)


def _median_2d(ch2d_u16, size):
    """2D uint16 中值滤波（按行分块 sliding_window_view，控制内存峰值）。"""
    k = int(size)
    if k <= 1:
        return ch2d_u16
    h, w = ch2d_u16.shape
    pad = k // 2
    padded = np.pad(ch2d_u16, ((pad, pad), (pad, pad)), mode="edge")
    out = np.empty((h, w), dtype=np.uint16)
    tile = 64
    for y0 in range(0, h, tile):
        y1 = min(h, y0 + tile)
        sub = padded[y0:y1 + 2 * pad]
        win = np.lib.stride_tricks.sliding_window_view(sub, (k, k), axis=(0, 1))
        # win shape: (rows, w, k, k)；k 为奇数，中位数即唯一中间元素，
        # 用整数 partition 直接取中位（避免 np.median 转 float64 并求均值）
        flat = win.reshape(win.shape[0], win.shape[1], -1)
        mid = flat.shape[-1] // 2
        med = np.partition(flat, mid, axis=-1)[..., mid]
        out[y0:y1] = med[:y1 - y0]
    return out


def _np_smooth_rgb(rgb):
    """ImageEnhance.Sharpness 的退化图：3x3 SMOOTH 核 [1,1,1;1,5;...]/13（边缘复制）。"""
    padded = np.pad(rgb, ((1, 1), (1, 1), (0, 0)), mode="edge")
    acc = (padded[:-2, :-2] + padded[:-2, 1:-1] + padded[:-2, 2:]
           + padded[1:-1, :-2] + 5.0 * padded[1:-1, 1:-1] + padded[1:-1, 2:]
           + padded[2:, :-2] + padded[2:, 1:-1] + padded[2:, 2:])
    return (acc / 13.0).astype(np.float32)


def _autocontrast_8ch(rgb_comp, cutoff):
    """模拟 Pillow ImageOps.autocontrast 对 RGB 的行为：按每通道 256 桶直方图截断拉满。"""
    q = np.rint(np.clip(rgb_comp, 0.0, 1.0) * 255.0).astype(np.int32)
    out = np.empty_like(rgb_comp, dtype=np.float32)
    n = q.shape[0] * q.shape[1]
    cut = int(n * cutoff // 100)
    for ch in range(3):
        vals, hist = np.unique(q[..., ch], return_counts=True)
        full = np.zeros(256, dtype=np.int64)
        full[vals] = hist
        c = cut
        lo = 0
        for lo in range(256):
            if c <= full[lo]:
                break
            c -= full[lo]
        c = cut
        hi = 255
        for hi in range(255, -1, -1):
            if c <= full[hi]:
                break
            c -= full[hi]
        if hi <= lo:
            out[..., ch] = q[..., ch].astype(np.float32) / 255.0
        else:
            out[..., ch] = (rgb_comp[..., ch] - lo / 255.0) / ((hi - lo) / 255.0)
    return np.clip(out, 0.0, 1.0).astype(np.float32)


def _resolve_resample(name):
    return processor._resolve_resample(name)


def apply_actions_imagedoc(doc, actions):
    """对 :class:`ImageDoc` 顺序执行动作，保持其 16bit 浮点精度与色彩配置。"""
    if not NUMPY_AVAILABLE:
        raise RuntimeError("numpy is required for high-bit-depth action chain")
    cur = doc.copy()
    prepared = processor.migrate_legacy_actions(actions or [])
    for action in prepared:
        if not isinstance(action, dict):
            continue
        atype = action.get("type")
        atype = processor.ACTION_ID_BY_LABEL.get(atype, atype)
        p = action.get("params", {}) or {}
        if atype == "resize":
            cur = _nd_resize(cur, p)
        elif atype == "crop":
            cur = _nd_crop(cur, p)
        elif atype == "rotate":
            cur = _nd_rotate(cur, p)
        elif atype == "brightness":
            f = processor._clamp(processor._num(p, "factor", 1.0), 0.0, 3.0)
            if f != 1.0:
                k = cur.color_channels
                c2 = np.clip(cur.data[..., :k] * f, 0.0, 1.0)
                cur = cur.with_color_channels(c2)
        elif atype == "contrast":
            f = processor._clamp(processor._num(p, "factor", 1.0), 0.0, 3.0)
            if f != 1.0:
                k = cur.color_channels
                rgb = cur.data[..., :k]
                mean = float(_lum01(rgb).mean()) if f is not None else 0.0
                c2 = np.clip(mean + (rgb - mean) * f, 0.0, 1.0)
                cur = cur.with_color_channels(c2)
        elif atype == "brightness_contrast":
            img_doc = apply_actions_imagedoc(cur, [
                {"type": "brightness", "params": {"factor": processor._num(p, "brightness", 1.0)}},
                {"type": "contrast", "params": {"factor": processor._num(p, "contrast", 1.0)}},
            ])
            cur = img_doc
        elif atype == "exposure":
            ev = processor._num(p, "ev", 0.0)
            if ev != 0.0:
                gain = 2.0 ** processor._clamp(ev, -3.0, 3.0)
                k = cur.color_channels
                c2 = np.clip(cur.data[..., :k] * gain, 0.0, 1.0)
                cur = cur.with_color_channels(c2)
        elif atype == "shadow_highlight":
            shadow = processor._clamp(float(p.get("shadow", 1.0) or 1.0), 0.0, 2.0)
            highlight = processor._clamp(float(p.get("highlight", 1.0) or 1.0), 0.0, 2.0)
            if shadow != 1.0 or highlight != 1.0:
                k = cur.color_channels
                rgb = cur.data[..., :k]
                l = _lum01(rgb)
                factor = np.clip(1.0 - (1.0 - shadow) * (1.0 - l) - (1.0 - highlight) * l,
                                 0.0, 2.0)
                c2 = np.clip(rgb * factor[..., None], 0.0, 1.0)
                cur = cur.with_color_channels(c2)
        elif atype == "saturation":
            f = processor._clamp(processor._num(p, "factor", 1.0), 0.0, 3.0)
            if f != 1.0:
                k = cur.color_channels
                rgb = cur.data[..., :k]
                l = _lum01(rgb)[..., None]
                c2 = np.clip(l + (rgb - l) * f, 0.0, 1.0)
                cur = cur.with_color_channels(c2)
        elif atype == "vibrance":
            f = processor._num(p, "factor", 1.0)
            if f != 1.0:
                t = processor._clamp(f - 1.0, -1.0, 1.0)
                k = cur.color_channels
                rgb = cur.data[..., :k]
                mx = rgb.max(axis=-1)
                mn = rgb.min(axis=-1)
                avg = (mx + mn) * 0.5
                s = np.clip(mx - mn, 0.0, 1.0)
                gain = 1.0 + t * (1.0 - s)
                c2 = np.clip(avg[..., None] + (rgb - avg[..., None]) * gain[..., None], 0.0, 1.0)
                cur = cur.with_color_channels(c2)
        elif atype == "normalize":
            cutoff = processor._clamp(int(p.get("cutoff", 0) or 0), 0, 50)
            k = cur.color_channels
            if k == 3 and cutoff == 0 and cur.has_alpha:
                a = cur.data[..., 3:4]
                comp = cur.data[..., :3] * a + (1.0 - a)
                # cutoff=0 无截断时直接按极值映射（等价 Pillow autocontrast cutoff=0）
                lo = comp.reshape(-1, 3).min(axis=0)
                hi = comp.reshape(-1, 3).max(axis=0)
                span = np.where(hi > lo, hi - lo, 1.0)
                c2 = np.where((hi > lo)[None, None, :], (comp - lo) / span, comp)
                c2 = np.clip(c2, 0.0, 1.0).astype(np.float32)
            elif k == 3:
                a = cur.data[..., 3:4] if cur.has_alpha else 1.0
                comp = cur.data[..., :3] * a + (1.0 - a)
                c2 = _autocontrast_8ch(comp, cutoff)
            else:
                v = cur.data[..., :1]
                lo, hi = float(v.min()), float(v.max())
                c2 = ((v - lo) / (hi - lo)) if hi > lo else v
            cur = cur.with_color_channels(np.clip(c2, 0.0, 1.0).astype(np.float32))
        elif atype == "sharpen":
            f = float(p.get("factor", 1.0) or 1.0)
            if f != 1.0:
                k = cur.color_channels
                rgb = cur.data[..., :k]
                c2 = np.clip(_np_smooth_rgb(rgb) * (1.0 - f) + rgb * f, 0.0, 1.0)
                cur = cur.with_color_channels(c2)
        elif atype == "blur":
            cur = _nd_blur(cur, p)
        elif atype == "watermark":
            cur = _nd_watermark(cur, p)
        else:
            warnings.warn(
                "unknown action type %r skipped (stale config? run migration)"
                % (atype,), RuntimeWarning, stacklevel=2)
    return cur


def _nd_resize(doc, p):
    tw = int(p.get("width", 0) or 0)
    th = int(p.get("height", 0) or 0)
    iw, ih = doc.size
    if tw <= 0 and th <= 0:
        return doc
    if tw <= 0:
        tw = max(1, int(round(iw * (th / ih))))
    elif th <= 0:
        th = max(1, int(round(ih * (tw / iw))))
    else:
        ratio = min(tw / iw, th / ih)
        tw, th = max(1, int(round(iw * ratio))), max(1, int(round(ih * ratio)))
    resample = _resolve_resample(p.get("algorithm"))
    # Pillow F 模式（32bit float 单通道）原生支持 LANCZOS/BICUBIC/... C 重采样
    chans = []
    for c in range(doc.channels):
        im_f = Image.fromarray(doc.data[:, :, c].astype(np.float32), mode="F")
        chans.append(np.asarray(im_f.resize((tw, th), resample), dtype=np.float32))
    out = np.stack(chans, axis=2)
    return _doc_with_channels_all(doc, np.clip(out, 0.0, 1.0))


def _doc_with_channels_all(doc, full_arr):
    out = doc.copy()
    out.data = full_arr.astype(np.float32)
    return out


def _nd_crop(doc, p):
    iw, ih = doc.size
    left = int(p.get("left", 0) or 0)
    top = int(p.get("top", 0) or 0)
    width = int(p.get("width", 0) or 0)
    height = int(p.get("height", 0) or 0)
    right = left + width if width > 0 else iw
    bottom = top + height if height > 0 else ih
    left = int(processor._clamp(left, 0, iw))
    right = int(processor._clamp(right, 0, iw))
    top = int(processor._clamp(top, 0, ih))
    bottom = int(processor._clamp(bottom, 0, ih))
    if right <= left or bottom <= top:
        return doc
    return _doc_with_channels_all(doc, doc.data[top:bottom, left:right, :].copy())


def _nd_rotate(doc, p):
    angle = float(p.get("angle", 0) or 0)
    chans = []
    for c in range(doc.channels):
        im_f = Image.fromarray(doc.data[:, :, c].astype(np.float32), mode="F")
        chans.append(np.asarray(im_f.rotate(-angle, expand=True, fillcolor=0.0), dtype=np.float32))
    # 各通道 expand 后尺寸一致，stack 即得 (H,W,C)
    return _doc_with_channels_all(doc, np.stack(chans, axis=2))


def _nd_blur(doc, p):
    radius = processor._num(p, "radius", 2.0)
    if radius <= 0:
        return doc
    radius = processor._clamp(radius, 0.0, 250.0)
    method = str(p.get("method") or "GAUSSIAN").upper()
    is_median = method == "MEDIAN"
    if method not in ("BOX", "MEDIAN"):
        method = "GAUSSIAN"

    k = doc.color_channels
    rgb = np.clip(doc.data[..., :k], 0.0, 1.0).astype(np.float32)
    if is_median:
        size = int(processor._clamp(round(radius), 1.0, 9.0))
        if size % 2 == 0:
            size += 1
        # 与 8bit _blur_rgba_premultiplied(..., blur_alpha=False) 对齐：
        # 先预乘再中值滤波防透明垃圾色渗入，alpha 保持原值并据此反预乘。
        a = doc.data[:, :, k:k + 1] if doc.has_alpha else None
        if a is not None and float(a.min()) < 1.0 - 1e-6:
            src = np.clip(rgb * a, 0.0, 1.0)
        else:
            src = rgb
        q = np.rint(src * 65535.0).astype(np.uint16)
        med = np.stack([_median_2d(q[:, :, c], size) for c in range(k)], axis=2)
        med_f = med.astype(np.float32) / 65535.0
        if a is not None and float(a.min()) < 1.0 - 1e-6:
            out_c = np.where(a > 1e-6, np.clip(med_f / np.maximum(a, 1e-6), 0.0, 1.0), 0.0)
        else:
            out_c = med_f
        return doc.with_color_channels(out_c)

    if method == "BOX":
        filt_fn = lambda arr: _filter_channel_box(arr, radius)
    else:
        filt_fn = lambda arr: _filter_channel_gaussian(arr, radius)

    if doc.has_alpha:
        a = doc.data[:, :, k]
        opaque = float(a.min()) >= 1.0 - 1e-6
        if opaque:
            out_c = np.stack([filt_fn(rgb[:, :, c]) for c in range(k)], axis=2)
            return doc.with_color_channels(np.clip(out_c, 0.0, 1.0))
        # 预乘 → 模糊 → 反预乘，防透明区垃圾 RGB 渗色
        prem = rgb * a[..., None]
        blur_prem = np.stack([filt_fn(prem[:, :, c]) for c in range(k)], axis=2)
        blur_a = filt_fn(a)
        safe_a = np.where(blur_a > 1e-6, blur_a, 1.0)
        out_c = np.where(blur_a[..., None] > 1e-6, blur_prem / safe_a[..., None], 0.0)
        return doc.with_color_channels(np.clip(out_c, 0.0, 1.0), alpha=np.clip(blur_a, 0.0, 1.0))

    out_c = np.stack([filt_fn(rgb[:, :, c]) for c in range(k)], axis=2)
    return doc.with_color_channels(np.clip(out_c, 0.0, 1.0))


def _nd_watermark(doc, p):
    text = (p.get("text", "") or "").strip()
    if not text:
        return doc
    from PIL import Image as _Image
    w, h = doc.size
    # 把文字层单独画出来做 float32 alpha 合成（不污染非文字区的高位深像素）
    size = int(p.get("font_size", 32) or 32)
    opacity = int(processor._clamp(int(p.get("opacity", 128) or 128), 0, 255))
    position = p.get("position", "bottom_right") or "bottom_right"
    color_name = p.get("color") or "white"
    rgb_c = (0.0, 0.0, 0.0) if color_name == "black" else (1.0, 1.0, 1.0)
    font = processor._load_font(size)
    layer = _Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    try:
        bbox = draw.textbbox((0, 0), text, font=font)
    except Exception:
        bbox = (0, 0, size * max(1, len(text)), int(size * 1.2))
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    margin = max(8, size // 4)
    x, y = processor._watermark_offset(position, w, h, tw, th, margin)
    draw.text((x - bbox[0], y - bbox[1]), text, font=font,
              fill=(int(rgb_c[0] * 255), int(rgb_c[1] * 255), int(rgb_c[2] * 255), opacity))
    la = np.asarray(layer, dtype=np.float32) / 255.0
    la_a = la[..., 3:4]
    k = doc.color_channels
    base_c = doc.data[..., :k]
    if k == 1:
        base_c = np.repeat(base_c, 3, axis=2)
    out_a = la_a + doc.data[..., k:k + 1] * (1.0 - la_a) if doc.has_alpha else la_a + (1.0 - la_a)
    out_a_safe = np.where(out_a > 1e-6, out_a, 1.0)
    prem_l = la[..., :3] * la_a
    if doc.has_alpha:
        prem_b = base_c * doc.data[..., k:k + 1]
    else:
        prem_b = base_c
    out_c = (prem_l + prem_b * (1.0 - la_a)) / out_a_safe
    if k == 1:
        # 灰度底 + 彩色水印：保留彩色叠加结果（若水印为黑/白，三色相等）
        nc = out_c.mean(axis=2, keepdims=True)
    else:
        nc = out_c
    return doc.with_color_channels(np.clip(nc, 0.0, 1.0),
                                   alpha=np.clip(out_a, 0.0, 1.0) if doc.has_alpha else None)
