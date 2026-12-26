# -*- coding: utf-8 -*-
"""回归测试：_encode_tag 依据输出格式返回正确标签。

历史 Bug：输出格式为 JPEG / PNG（走 djxl 解码/重建，不经 cjxl 编码）时，
_record_result 回退到 _encode_tag，而旧实现完全忽略输出格式，按 JXL 有损
参数推导出错误的 [VarDCT, q90] 出现在日志。修复：非 JXL 输出返回对应格式的
标签（JPEG→[JPEGLI, qN]，WebP→[WebP, ...]，AVIF→[AVIF, ..., Nbit]，BMP→[BMP]，
PNG→[PNG 重建]），且真实后端抓取优先（tag 非空时直接用它）。

本测试覆盖 _encode_tag 的规则分支，不启动任何真实 cjxl/djxl/cjpegli 二进制。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication

_app = QApplication.instance() or QApplication(["-platform", "offscreen"])

from jxlforge.main_window import ConvertWorker

failures = []


def check(name, ok):
    print(("PASS" if ok else "FAIL"), name)
    if not ok:
        failures.append(name)


# 输出 JPEG：走 cjpegli 编码，返回其标签而非 JXL 的 [VarDCT, q90]。
w_jpg = ConvertWorker([], [], 7, None, 90, False, out_fmt="jpg")
check("JPEG 输出：返回 [JPEGLI, q90]（而非错误的 [VarDCT, q90]）",
      w_jpg._encode_tag() == "[JPEGLI, q90]")

# JPEG 输出 + 无损模式（distance=0 且 quality=None）：质量档位落到 100。
w_jpg_ll = ConvertWorker([], [], 7, 0, None, False, out_fmt="jpg")
check("JPEG 输出无损模式：quality 缺省为 100 -> [JPEGLI, q100]",
      w_jpg_ll._encode_tag() == "[JPEGLI, q100]")

# 输出 WebP：有损 / 无损两类标签。
w_webp = ConvertWorker([], [], 7, None, 80, False, out_fmt="webp")
check("WebP 有损输出：[WebP, q80]", w_webp._encode_tag() == "[WebP, q80]")
w_webp_ll = ConvertWorker([], [], 7, 0, None, False, out_fmt="webp")
check("WebP 无损输出：[WebP, lossless]",
      w_webp_ll._encode_tag() == "[WebP, lossless]")

# 输出 AVIF：带位深后缀（8/10/12）。
w_avif = ConvertWorker([], [], 7, None, 75, False, out_fmt="avif", avif_depth=10)
check("AVIF 有损输出带位深：[AVIF, q75, 10bit]",
      w_avif._encode_tag() == "[AVIF, q75, 10bit]")
w_avif_ll = ConvertWorker([], [], 7, 0, None, False, out_fmt="avif", avif_depth=12)
check("AVIF 无损输出带位深：[AVIF, lossless, 12bit]",
      w_avif_ll._encode_tag() == "[AVIF, lossless, 12bit]")

# 输出 BMP。
w_bmp = ConvertWorker([], [], 7, None, 90, False, out_fmt="bmp")
check("BMP 输出：[BMP]", w_bmp._encode_tag() == "[BMP]")

# 输出 PNG：同理返回重建标签。
w_png = ConvertWorker([], [], 7, None, 90, False, out_fmt="png")
check("PNG 输出：返回 [PNG 重建]", w_png._encode_tag() == "[PNG 重建]")

# 输出 JXL 有损：兜底逻辑保持原 JXL 标签（真实抓取优先于它）。
w_jxl_lossy = ConvertWorker([], [], 7, None, 90, False, out_fmt="jxl")
check("JXL 有损：兜底仍返回 [VarDCT, q90]",
      w_jxl_lossy._encode_tag() == "[VarDCT, q90]")

# 输出 JXL 无损：保持 [Modular, lossless]。
w_jxl_lossless = ConvertWorker([], [], 7, 0, None, False, out_fmt="jxl")
check("JXL 无损：返回 [Modular, lossless]",
      w_jxl_lossless._encode_tag() == "[Modular, lossless]")

# 自定义命令优先级最高，即使输出格式为 JPEG 也优先返回 [自定义命令]。
w_custom = ConvertWorker([], [], 7, None, None, False, out_fmt="jpg",
                         custom_cmd="echo x")
check("自定义命令 + JPEG 输出：优先 [自定义命令]",
      w_custom._encode_tag() == "[自定义命令]")

# 未显式传 out_fmt 时默认 jxl，保持历史行为不被破坏。
w_default = ConvertWorker([], [], 7, None, 90, False)
check("未传 out_fmt：默认 jxl（兜底 [VarDCT, q90]）",
      w_default._encode_tag() == "[VarDCT, q90]")

print("")
if failures:
    print("FAILED: %d" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
else:
    print("ALL_OK")
