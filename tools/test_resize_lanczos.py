# -*- coding: utf-8 -*-
"""回归：调整大小的 Lanczos1 / Lanczos2 / Lanczos3 / Lanczos4 重采样算法。

Pillow 只内置 Lanczos3（``Image.Resampling.LANCZOS``），Lanczos1/2/4 由
``processor._lanczos_resize_np`` 纯 numpy 可分离实现。本测试锁住：
  1. 算法表与下拉标签（历史 ID ``LANCZOS`` 继续代表 Lanczos3，默认值不变）；
  2. 8bit 动作链与手写参考公式逐像素一致（含边缘复制与缩小抗混叠）；
  3. 四种 Lanczos 结果确实不同、常量图/alpha 正确；
  4. 高位深 numpy 动作链同样支持 Lanczos1/2/4 且不越界；
  5. 优化路径（剪零权重列、多线程分块）与串行逐像素结果一致。
"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PIL import Image

from jxlforge import imagedoc, processor

_fails = []


def check(label, cond, extra=""):
    if not cond:
        _fails.append(label)
        print("[FAIL] %s %s" % (label, extra))
    else:
        print("[ OK ] %s" % label)


# --- 1) 算法表 / 默认值 / 名称解析 ------------------------------------
_keys = [k for k, _ in processor.RESIZE_ALGORITHMS]
_labels = [lab for _, lab in processor.RESIZE_ALGORITHMS]
check("算法共 9 种", len(processor.RESIZE_ALGORITHMS) == 9)
check("前四个是 Lanczos1/2/3/4",
      _keys[:4] == ["LANCZOS1", "LANCZOS2", "LANCZOS", "LANCZOS4"]
      and _labels[:4] == ["Lanczos1", "Lanczos2", "Lanczos3", "Lanczos4"],
      "%s %s" % (_keys, _labels))
check("非 Lanczos 标签为 英文名（中文）格式",
      _labels[4:] == ["Bicubic（双三次）", "Bilinear（双线性）",
                      "Box（方框）", "Hamming（汉明）", "Nearest（最近邻）"],
      str(_labels[4:]))
check("默认算法仍是 LANCZOS（Lanczos3）",
      processor.DEFAULT_PARAMS["resize"]["algorithm"] == "LANCZOS")
check("_lanczos_order 映射",
      processor._lanczos_order("LANCZOS1") == 1
      and processor._lanczos_order("LANCZOS2") == 2
      and processor._lanczos_order("LANCZOS") == 3
      and processor._lanczos_order("LANCZOS3") == 3
      and processor._lanczos_order("LANCZOS4") == 4
      and processor._lanczos_order("BICUBIC") is None)


# --- 2) 8bit 动作链：与参考公式逐像素比对 ------------------------------
def _ref_1d(vals, dst, a):
    """一维 Lanczos-a 参考实现（float64 直接按公式算，边缘复制 + 归一化）。"""
    n = len(vals)
    scale = float(n) / dst
    fscale = max(1.0, scale)
    support = a * fscale
    out = []
    for i in range(dst):
        c = (i + 0.5) * scale - 0.5
        num = den = 0.0
        lo = int(math.floor(c - support))
        hi = int(math.ceil(c + support))
        for j in range(lo, hi + 1):
            d = c - j
            if abs(d) >= support:
                continue
            x = d / fscale
            wt = float(np.sinc(x) * np.sinc(x / a))
            jj = min(n - 1, max(0, j))
            num += vals[jj] * wt
            den += wt
        out.append(num / den)
    return np.rint(np.clip(np.array(out), 0, 255)).astype(int)


def run8(img, **params):
    return processor.apply_actions(
        img, [{"type": "resize", "params": params}])


# 水平：8x1 阶跃 → 5x1（不保持比例，直接给定宽高）
_h = np.zeros((1, 8, 4), dtype=np.uint8)
_h[0, 4:, 0] = 255
_h[0, :, 3] = 255
_h_im = Image.fromarray(_h, "RGBA")
_step_vals = [0, 0, 0, 0, 255, 255, 255, 255]
for key, a in (("LANCZOS1", 1), ("LANCZOS2", 2), ("LANCZOS4", 4)):
    out = run8(_h_im, width=5, height=1, keep_aspect=False, algorithm=key)
    got = np.asarray(out)[0, :, 0].astype(int)
    ref = _ref_1d(_step_vals, 5, a)
    check("8bit %s 水平方向与参考一致（±1 舍入）" % key,
          out.size == (5, 1) and out.mode == "RGBA"
          and np.abs(got - ref).max() <= 1,
          "got=%s ref=%s" % (got.tolist(), ref.tolist()))
    check("8bit %s 不透明度保持不变" % key,
          np.all(np.asarray(out)[0, :, 3] == 255))

# 垂直：1x8 阶跃 → 1x5
_v = np.zeros((8, 1, 4), dtype=np.uint8)
_v[4:, 0, 0] = 255
_v[:, 0, 3] = 255
_v_im = Image.fromarray(_v, "RGBA")
for key, a in (("LANCZOS1", 1), ("LANCZOS2", 2), ("LANCZOS4", 4)):
    out = run8(_v_im, width=1, height=5, keep_aspect=False, algorithm=key)
    got = np.asarray(out)[:, 0, 0].astype(int)
    ref = _ref_1d(_step_vals, 5, a)
    check("8bit %s 垂直方向与参考一致（±1 舍入）" % key,
          np.abs(got - ref).max() <= 1,
          "got=%s ref=%s" % (got.tolist(), ref.tolist()))

# 缩小（抗混叠核加宽）：40x40 随机图 → 13x13，与参考公式逐列/逐行乘积一致
_rng = np.random.default_rng(42)
_small_src = _rng.integers(0, 256, size=(40, 40, 4), dtype=np.uint8)
_small_im = Image.fromarray(_small_src, "RGBA")
for key, a in (("LANCZOS1", 1), ("LANCZOS2", 2), ("LANCZOS4", 4)):
    out = np.asarray(run8(_small_im, width=13, height=13,
                          keep_aspect=False, algorithm=key)).astype(float)
    # 参考：先水平后垂直（float64，仅最后钳位取整）
    ref = _small_src.astype(float)
    for axis in (1, 0):
        n = ref.shape[axis]
        dst = 13
        scale = n / dst
        fs = max(1.0, scale)
        sup = a * fs
        res = []
        for i in range(dst):
            c = (i + 0.5) * scale - 0.5
            acc = np.zeros_like(np.take(ref, 0, axis=axis), dtype=float)
            den = 0.0
            for j in range(int(math.floor(c - sup)), int(math.ceil(c + sup)) + 1):
                d = c - j
                if abs(d) >= sup:
                    continue
                x = d / fs
                wt = float(np.sinc(x) * np.sinc(x / a))
                jj = min(n - 1, max(0, j))
                acc += np.take(ref, jj, axis=axis) * wt
                den += wt
            res.append(acc / den)
        ref = np.stack(res, axis=axis)
    ref = np.rint(np.clip(ref, 0, 255))
    check("8bit %s 缩小与参考一致（±1）" % key,
          np.abs(out - ref).max() <= 1.0,
          "maxdiff=%.2f" % np.abs(out - ref).max())

# 常量图不产生振铃/偏移
_const = Image.new("RGBA", (17, 9), (100, 150, 200, 128))
for key in ("LANCZOS1", "LANCZOS2", "LANCZOS4"):
    arr = np.asarray(run8(_const, width=9, height=5,
                          keep_aspect=False, algorithm=key))
    check("%s 常量图保持不变" % key,
          np.all(arr[:, :, 0] == 100) and np.all(arr[:, :, 1] == 150)
          and np.all(arr[:, :, 2] == 200) and np.all(arr[:, :, 3] == 128))

# 四种 Lanczos 输出互不相同（确实用了不同 a 值）
_checker = np.zeros((32, 32, 4), dtype=np.uint8)
_checker[::2, ::2, :3] = 255
_checker[1::2, 1::2, :3] = 255
_checker[:, :, 3] = 255
_ci = Image.fromarray(_checker, "RGBA")
_outs = {}
for key in ("LANCZOS1", "LANCZOS2", "LANCZOS", "LANCZOS4"):
    _outs[key] = np.asarray(run8(_ci, width=19, height=19,
                                 keep_aspect=False, algorithm=key))
check("Lanczos1 与 Lanczos3 结果不同",
      not np.array_equal(_outs["LANCZOS1"], _outs["LANCZOS"]))
check("Lanczos2 与 Lanczos3 结果不同",
      not np.array_equal(_outs["LANCZOS2"], _outs["LANCZOS"]))
check("Lanczos4 与 Lanczos3 结果不同",
      not np.array_equal(_outs["LANCZOS4"], _outs["LANCZOS"]))
check("Lanczos2 与 Lanczos4 结果不同",
      not np.array_equal(_outs["LANCZOS2"], _outs["LANCZOS4"]))


# --- 3) 高位深 numpy 动作链 --------------------------------------------
if imagedoc.NUMPY_AVAILABLE:
    _doc = imagedoc.ImageDoc(
        np.random.default_rng(7).random((40, 60, 4), dtype=np.float32))
    _doc_out = {}
    for key in ("LANCZOS1", "LANCZOS2", "LANCZOS", "LANCZOS4"):
        o = imagedoc.apply_actions_imagedoc(
            _doc, [{"type": "resize",
                    "params": {"width": 31, "height": 19,
                               "keep_aspect": False, "algorithm": key}}])
        _doc_out[key] = o
        check("高位深 %s 尺寸/通道/值域正确" % key,
              o.size == (31, 19) and o.channels == 4
              and 0.0 <= float(o.data.min()) and float(o.data.max()) <= 1.0)
    check("高位深 Lanczos2 与 Lanczos4 结果不同",
          not np.array_equal(_doc_out["LANCZOS2"].data,
                             _doc_out["LANCZOS4"].data))
else:
    check("numpy 缺失（跳过高位深 Lanczos 检查）", True)


# --- 4) 性能优化路径：剪零权重列 + 多线程分块与串行逐像素一致 -----------
_ix, _wx = processor._lanczos_weights(100, 200, 1)
check("权重表不含整列恒为 0 的 tap",
      bool(np.all(np.any(_wx != 0.0, axis=0))),
      "cols=%d" % _wx.shape[1])

_big = np.random.default_rng(11).integers(
    0, 256, (360, 480, 4), dtype=np.uint8).astype(np.float32)
_old_workers = processor._LANCZOS_MAX_WORKERS
try:
    processor._LANCZOS_MAX_WORKERS = 1
    _serial_shrink = processor._lanczos_resize_np(_big, 300, 200, 4)
    _serial_enlarge = processor._lanczos_resize_np(_big[:40, :50], 100, 80, 1)
    processor._LANCZOS_MAX_WORKERS = 4
    _threaded_shrink = processor._lanczos_resize_np(_big, 300, 200, 4)
    _threaded_enlarge = processor._lanczos_resize_np(_big[:40, :50], 100, 80, 1)
finally:
    processor._LANCZOS_MAX_WORKERS = _old_workers
check("缩小路径多线程分块与串行一致",
      np.array_equal(_serial_shrink, _threaded_shrink))
check("放大路径（a=1）多线程分块与串行一致",
      np.array_equal(_serial_enlarge, _threaded_enlarge))

print()
if _fails:
    print("FAILED: %d" % len(_fails))
    sys.exit(1)
print("ALL PASS")
