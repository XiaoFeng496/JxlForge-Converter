# -*- coding: utf-8 -*-
"""Headless test: 高位深警告只在「真实降采样到 8-bit」时给出。

新契约（解耦硬编码 8bit 后）：
  * 装了 numpy 且源可保位深 → 16bit 动作链 / 中转保留 16bit，**不弹**降位警告；
  * 显式 ``high_depth_policy="downsample"`` 或模拟 numpy 不可用 → 回退 8bit，
    必须给出原有高位深降位警告；
  * 8-bit 输入两条路径均不产生警告；
  * 提醒确实通过 log_signal 落到状态页。
"""
import os
import sys
import tempfile
import shutil

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from PySide6.QtWidgets import QApplication

_app = QApplication.instance() or QApplication(["-platform", "offscreen"])

import jxlforge.converter as conv_mod
from jxlforge import imagedoc
from jxlforge.main_window import ConvertWorker
from PIL import Image

results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL"), name)


tmpdir = tempfile.mkdtemp()

_real = conv_mod.encode
conv_mod.encode = lambda input_path, output_path, **kw: (True, "操作成功完成。", "")

WARN_KEY = "输入为 %s 高位深图像，已降采样至 8-bit，高位深（HDR）数据不可逆丢失。"
WARN_PREFIX = WARN_KEY.split("%s")[0]


def make_hi16_png(path):
    Image.new("I;16", (16, 16), 1000).save(path, "PNG")
    return Image.open(path).mode


def make_lo8_png(path):
    Image.new("L", (16, 16), 100).save(path, "PNG")


ACTION = [{"type": "brightness", "enabled": True, "params": {"factor": 1.2}}]
_hi16_ok = imagedoc.NUMPY_AVAILABLE

# --- 1. 动作路径 16-bit：默认可保位深时不降位、不警告 ---
src_hi = os.path.join(tmpdir, "hi16.png")
mode = make_hi16_png(src_hi)
check("16-bit PNG 重开模式为 I;16", mode == "I;16")

worker = ConvertWorker([], ACTION)
res = worker._process_job(1, src_hi, os.path.join(tmpdir, "hi16_out.png"), False)
ok, _msg, _tag, _i, _o, _s, _d, warnings = res
check("动作路径 16-bit（保位深）：转换成功", ok is True)
check("动作路径 16-bit（保位深）：无误报降位警告",
      (not _hi16_ok and any(WARN_PREFIX in w for w in warnings)) or warnings == [])
if _hi16_ok:
    with Image.open(os.path.join(tmpdir, "hi16_out.png")) as out_im:
        check("动作路径 16-bit 输出 PNG 仍为 I;16", out_im.mode == "I;16")

# 输出 JXL（stub encode）同样不报降位警告
worker = ConvertWorker([], ACTION)
ok2, _m2, _t2, _i, _o, _s, _d, w2 = worker._process_job(
    2, src_hi, os.path.join(tmpdir, "hi16.jxl"), True)
check("动作路径 16-bit 输出 JXL：保位深成功且不警告",
      ok2 is True and (w2 == [] if _hi16_ok else any(WARN_PREFIX in w for w in w2)))

# --- 2. 强制 downsample / numpy 缺失：确实回退 8bit 并警告 ---
w_ds = ConvertWorker([], ACTION, high_depth_policy="downsample")
res_ds = w_ds._process_job(3, src_hi, os.path.join(tmpdir, "hi16_ds.jxl"), True)
ok_ds, _m, _t, _i, _o, _s, _d, w_ds_list = res_ds
check("强制 downsample：转换成功且警告含高位深提醒",
      ok_ds is True and any(WARN_PREFIX in w for w in w_ds_list))
check("强制 downsample：提醒标注 16-bit", any("16-bit" in w for w in w_ds_list))

_real_np_flag = imagedoc.NUMPY_AVAILABLE
try:
    imagedoc.NUMPY_AVAILABLE = False
    w_nonp = ConvertWorker([], ACTION)
    res_np = w_nonp._process_job(4, src_hi, os.path.join(tmpdir, "hi16_nonp.jxl"), True)
    check("numpy 缺失（策略 A 回退）：警告如实触发",
          res_np[0] is True and any(WARN_PREFIX in w for w in res_np[7]))
finally:
    imagedoc.NUMPY_AVAILABLE = _real_np_flag

# --- 3. 8-bit 输入：任何路径都不警告 ---
src_lo = os.path.join(tmpdir, "lo8.png")
make_lo8_png(src_lo)
worker = ConvertWorker([], ACTION)
res_lo = worker._process_job(5, src_lo, os.path.join(tmpdir, "lo8.jxl"), True)
check("动作路径 8-bit：转换成功且无警告", res_lo[0] is True and res_lo[7] == [])

# --- 4. 中转路径 16-bit TIFF 与 8-bit TIFF ---
src_tif_hi = os.path.join(tmpdir, "hi16.tif")
Image.new("I;16", (16, 16), 2000).save(src_tif_hi, "TIFF")
warnings_t = []
w_t = ConvertWorker([], [])
w_t._encode_source(src_tif_hi, os.path.join(tmpdir, "h.tif.jxl"), [], warnings_t)
check("中转路径 16-bit TIFF：保位深时无警告（不可保时才报）",
      warnings_t == [] if _hi16_ok else any(WARN_PREFIX in w for w in warnings_t))

warnings_tds = []
w_tds = ConvertWorker([], [], high_depth_policy="downsample")
w_tds._encode_source(src_tif_hi, os.path.join(tmpdir, "h2.tif.jxl"), [], warnings_tds)
check("中转路径 16-bit TIFF 强制 downsample：警告触发",
      any(WARN_PREFIX in w for w in warnings_tds))

src_tif_lo = os.path.join(tmpdir, "lo8.tif")
Image.new("L", (16, 16), 100).save(src_tif_lo, "TIFF")
warnings_tl = []
w_tl = ConvertWorker([], [])
w_tl._encode_source(src_tif_lo, os.path.join(tmpdir, "l.tif.jxl"), [], warnings_tl)
check("中转路径 8-bit TIFF：无警告", warnings_tl == [])

# --- 5. 状态页实际落字：log_signal 收到缩进提醒行 ---
logs = []
worker = ConvertWorker([], ACTION)
worker.log_signal.connect(logs.append)
worker._stat_processed = 0
worker._stat_in_bytes = 0
worker._stat_out_bytes = 0
worker._stat_ok = 0
worker._stat_err = 0
worker._record_result(3, src_hi, True, "ok", 100, 50, "[tag]", False,
                      [WARN_KEY % "16-bit"])
check("状态页落字：含缩进提醒行",
      any("\t" + (WARN_KEY % "16-bit") == line for line in logs))

conv_mod.encode = _real
shutil.rmtree(tmpdir, ignore_errors=True)

failed = [n for n, ok in results if not ok]
print("\n%d/%d checks passed" % (len(results) - len(failed), len(results)))
print("ALL_OK" if not failed else "FAILED: " + ", ".join(failed))
sys.exit(0 if not failed else 1)
