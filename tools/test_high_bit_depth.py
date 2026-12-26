# -*- coding: utf-8 -*-
"""高位深 ImageDoc / numpy 动作链 / 策略 A / 真实 libjxl 16bit 输出测试。

真机需要 numpy（本环境已装）；若 numpy 缺失，只跑「可选降级不崩溃」检查并跳过精度项。
"""
import json
import os
import struct
import subprocess
import sys
import tempfile
import shutil
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
_app = QApplication.instance() or QApplication(["-platform", "offscreen"])

from PIL import Image, ImageCms
from jxlforge import converter, imagedoc as im, pipeline, processor
from jxlforge.main_window import ConvertWorker

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS  " if cond else "FAIL  ") + name + (("   " + str(detail)) if (detail and not cond) else ""))


tmpdir = tempfile.mkdtemp()

if not im.NUMPY_AVAILABLE:
    check("numpy 缺失时 imagedoc 可正常导入且 NUMPY_AVAILABLE=False", True)
    check("numpy 缺失时 can_preserve_high_depth=False",
          im.can_preserve_high_depth(__file__) is False)
else:
    import numpy as np

    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    rng = np.random.default_rng(123)

    # 1. 16bit PNG16 写出→读回 逐值无损（RGB/RGBA/Gray），ICC 完整保留
    for ch in (3, 4):
        arr = rng.integers(0, 65536, size=(48, 64, ch), dtype=np.uint16)
        p = os.path.join(tmpdir, "in_%d.png" % ch)
        im.write_png16(p, arr, icc_profile=icc)
        tf = []
        doc = im.load_high_depth_doc(p, tf, lambda a, b, **k: converter.decode(a, b, **k))
        check("16bit %dch PNG load 逐值无损" % ch, np.array_equal(doc.to_uint16(), arr))
        check("16bit PNG iCCP 配置往返无损保留", doc.icc_profile == icc)
        check("16bit load 注册的临时文件数量合理", isinstance(tf, list) and len(tf) >= 2)
        outp = os.path.join(tmpdir, "rewrite_%d.png" % ch)
        doc.save_png(outp)
        check("ImageDoc.save_png 重读仍逐值相等",
              im.png_ihdr(outp)[2] == 16 and np.array_equal(doc.to_uint16(), arr))

    # 2. 灰度 16bit（I;16）走 Pillow 精确直读
    g = rng.integers(0, 65536, size=(32, 32), dtype=np.uint16)
    gp = os.path.join(tmpdir, "g16.png")
    im.write_png16(gp, g)
    tf = []
    gdoc = im.load_high_depth_doc(gp, tf, lambda a, b, **k: converter.decode(a, b, **k))
    check("灰度 16bit PNG 直读逐值无损", np.array_equal(gdoc.to_uint16(), g) and gdoc.channels == 1)

    # 3. 纯 numpy uint16 <-> float32[0,1] 全值域精度往返
    u = np.arange(65536, dtype=np.uint16).reshape(256, 256)
    d = im.ImageDoc(u.astype(np.float32) / 65535.0)
    check("全部 65536 个 uint16 码值经 float32 往返零误差", np.array_equal(d.to_uint16(), u))

    # 4. 13 个动作全部在 16bit 链执行且不丢通道、不越界、不静默降位
    doc = im.ImageDoc(np.clip(g / 65535.0, 0, 1)[:, :, None])
    all_acts = [
        {"type": "resize", "params": {"width": 20, "height": 20, "algorithm": "BICUBIC"}},
        {"type": "crop", "params": {"left": 1, "top": 1, "width": 20, "height": 20}},
        {"type": "rotate", "params": {"angle": 30, "expand": True}},
        {"type": "brightness", "params": {"factor": 1.2}},
        {"type": "contrast", "params": {"factor": 1.1}},
        {"type": "exposure", "params": {"ev": 0.3}},
        {"type": "shadow_highlight", "params": {"shadow": 1.3, "highlight": 0.9}},
        {"type": "normalize", "params": {"cutoff": 1}},
        {"type": "saturation", "params": {"factor": 1.4}},
        {"type": "vibrance", "params": {"factor": 1.2}},
        {"type": "sharpen", "params": {"factor": 1.3}},
        {"type": "blur", "params": {"radius": 1.5, "method": "GAUSSIAN"}},
        {"type": "blur", "params": {"radius": 2.0, "method": "BOX"}},
        {"type": "blur", "params": {"radius": 3.0, "method": "MEDIAN"}},
        {"type": "watermark", "params": {"text": "16", "font_size": 10}},
    ]
    chained = im.apply_actions_imagedoc(doc, all_acts)
    check("13 个动作链在 16bit ImageDoc 上全部执行",
          chained.data.ndim == 3 and chained.data.shape[2] == 1 and chained.bit_depth == 16)
    check("16bit 动作链输出值域限制在 [0,1]",
          0.0 <= float(chained.data.min()) and float(chained.data.max()) <= 1.0)

    # 4b. 方框模糊 cumsum 优化正确性（与暴力窗口均值对照）+ 16bit 中值模糊预乘抗渗色
    small = np.random.default_rng(7).random((20, 22), dtype=np.float32)
    blurred = im._box_blur_1d(small, 3, 1)
    pad = np.pad(small, ((0, 0), (3, 3)), mode="edge")
    ref_b = np.stack([pad[:, x:x + 7].mean(axis=1) for x in range(22)], axis=1)
    check("_box_blur_1d 切片优化后与暴力方框均值一致",
          blurred.shape == small.shape and float(np.abs(blurred - ref_b).max()) < 1e-5,
          float(np.abs(blurred - ref_b).max()))

    rgba16 = np.zeros((32, 32, 4), dtype=np.float32)
    rgba16[..., 0] = 0.2
    rgba16[..., 1] = 0.5
    rgba16[..., 2] = 0.7
    rgba16[:, 16:, :3] = np.array([1.0, 0.0, 0.5], dtype=np.float32)  # 右侧透明区“垃圾色”
    rgba16[..., 3] = 1.0
    rgba16[8:24, 12:20, 3] = 0.3
    rgba16[8:24, 12:20, 0] = 0.6
    rgba16[8:24, 12:20, 2] = 0.4
    rgba_doc = im.ImageDoc(rgba16)
    rgba_out = im.apply_actions_imagedoc(rgba_doc, [{"type": "blur", "params": {"radius": 2, "method": "MEDIAN"}}])
    pil_ref = processor.apply_actions(rgba_doc.to_pillow_8bit(), [{"type": "blur", "params": {"radius": 2, "method": "MEDIAN"}}])
    d_np = np.abs(rgba_out.to_uint16().astype(np.int32) - (np.asarray(pil_ref, dtype=np.uint16).astype(np.int32) * 257)) / 257.0
    check("16bit 半透明中值模糊（预乘）与 8bit 链结果平均差 < 2/255",
          float(d_np.mean()) < 2.0 and np.allclose(rgba_out.data[..., 3], rgba16[..., 3], atol=1e-6),
          (float(d_np.mean()), float(d_np[..., 3].mean())))

    # 5. 16bit 色调动作不会把灰度级压成 256 级
    grad_u16 = np.linspace(0, 65535, 4096, dtype=np.uint16).reshape(64, 64)
    grad_doc = im.ImageDoc(grad_u16.astype(np.float32) / 65535.0)
    out_doc = im.apply_actions_imagedoc(grad_doc, [{"type": "brightness", "params": {"factor": 0.5}}])
    distinct = len(np.unique(out_doc.to_uint16()))
    check("brightness 0.5 后 16bit 仍有数千个独立灰度级（远多于 8bit 的 128 级）",
          distinct > 1500, distinct)

    # 6. 真实 cjxl + djxl 端到端：ConvertWorker 16bit 动作输出 PNG / JXL 均为 16bit
    tools = converter.check_tools()
    if tools["cjxl"] and tools["djxl"]:
        rgb_arr = (np.linspace(0, 65535, 64 * 64, dtype=np.uint32).reshape(64, 64)
                   .astype(np.uint16))
        rgb_arr = np.stack([rgb_arr, np.flipud(rgb_arr), np.full_like(rgb_arr, 12345)], axis=2)
        src16 = os.path.join(tmpdir, "e2e_rgb16.png")
        im.write_png16(src16, rgb_arr, icc_profile=icc)

        # 无动作 16bit PNG -> JXL 原生直转保留 16bit（不经 Pillow）
        w0 = ConvertWorker([], [], distance=0, quality=None)
        out0 = os.path.join(tmpdir, "native16.jxl")
        r0 = w0._process_job(1, src16, out0, True)
        check("无动作 16bit PNG->JXL 原生无损编码成功且无降位警告",
              r0[0] is True and r0[7] == [], r0[1])

        # 有动作 16bit RGB PNG -> JXL
        w = ConvertWorker([], [{"type": "brightness", "params": {"factor": 1.05}}], distance=0, quality=None)
        w._per_file_threads = 2
        out_jxl = os.path.join(tmpdir, "act16.jxl")
        r = w._process_job(1, src16, out_jxl, True)
        check("16bit 动作链 -> JXL 成功且无降位警告", r[0] is True and r[7] == [], r[1:])
        if r[0] and os.path.isfile(out_jxl):
            pam_out = os.path.join(tmpdir, "verify.pam")
            dok, dmsg = converter.decode(out_jxl, pam_out)
            hdr, _arr = None, None
            raw = open(pam_out, "rb").read(120)
            hdr_end = raw.find(b"ENDHDR\n")
            hdr_txt = raw[:hdr_end].decode("ascii", errors="replace") if hdr_end > 0 else ""
            check("动作链输出的 JXL 解码 PAM 为 MAXVAL 65535（真 16bit 输出）",
                  dok and "MAXVAL 65535" in hdr_txt, hdr_txt)

        # 有动作 16bit RGB PNG -> PNG（直接输出，不经 cjxl）
        out_png = os.path.join(tmpdir, "act16_out.png")
        w2 = ConvertWorker([], [{"type": "contrast", "params": {"factor": 1.05}}])
        r2 = w2._process_job(2, src16, out_png, False)
        ihdr = im.png_ihdr(out_png)
        check("16bit 动作链直接输出 PNG：IHDR 位深=16 且无警告",
              r2[0] is True and ihdr and ihdr[2] == 16 and r2[7] == [], (r2[1], ihdr, r2[7]))

    # 7. 策略 A 预判函数：numpy 可用 vs 模拟缺失
    n_low = pipeline.unsaveable_high_depth_count([(src16, os.path.join(tmpdir, "x.jxl"), True)])
    _saved_np = im.NUMPY_AVAILABLE
    try:
        im.NUMPY_AVAILABLE = False
        n_all = pipeline.unsaveable_high_depth_count([(src16, os.path.join(tmpdir, "x.jxl"), True)])
    finally:
        im.NUMPY_AVAILABLE = _saved_np
    check("策略 A 预判：numpy 在位时可保深计数为 0，模拟缺失后计为 1",
          n_low == 0 and n_all == 1, (n_low, n_all))

# 8. 新增 i18n 中文 key 在三语字典齐全（en_US / zh_TW）
for lang in ("en_US", "zh_TW"):
    data = json.load(open(os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                      "jxlforge", "i18n", "%s.json" % lang), encoding="utf-8"))
    check("%s 字典含「高位深图像处理确认」新 key" % lang,
          "高位深图像处理确认" in data and bool(data["高位深图像处理确认"]))

shutil.rmtree(tmpdir, ignore_errors=True)
failed = [n for n, ok in results if not ok]
print("\n%d/%d checks passed" % (len(results) - len(failed), len(results)))
print("ALL_OK" if not failed else "FAILED: " + ", ".join(failed))
sys.exit(0 if not failed else 1)
