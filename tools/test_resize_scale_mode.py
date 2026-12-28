# -*- coding: utf-8 -*-
"""回归：调整大小动作的「扩大/缩小」限制（8bit / 16bit / UI）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QCheckBox, QGridLayout

from jxlforge import imagedoc, main_window as mw, processor

app = QApplication.instance() or QApplication([])

_fails = []


def check(label, cond, extra=""):
    if not cond:
        _fails.append(label)
        print("[FAIL] %s %s" % (label, extra))
    else:
        print("[ OK ] %s" % label)


# --- 1) 默认参数与选项表 ----------------------------------------------
check("scale_mode 默认 any", processor.DEFAULT_PARAMS["resize"]["scale_mode"] == "any")
check("扩大/缩小有 3 个选项",
      [k for k, _ in processor.RESIZE_SCALE_MODES]
      == ["any", "shrink_only", "enlarge_only"])
check("扩大/缩小选项标签",
      [lab for _, lab in processor.RESIZE_SCALE_MODES] == ["不限", "仅缩小", "仅放大"])

# --- 2) 8bit 动作链：源 400x200 ---------------------------------------
src = Image.new("RGB", (400, 200), (120, 60, 30))


def run8(p):
    return processor.apply_actions(src, [{"type": "resize", "params": p}]).size


# 保持比例 + 不限（历史行为）
check("不限：缩小 contain", run8({"width": 100, "height": 100}) == (100, 50))
check("不限：放大 contain", run8({"width": 800, "height": 800}) == (800, 400))
# 保持比例 + 仅缩小
check("仅缩小：缩小照做",
      run8({"width": 100, "height": 100, "scale_mode": "shrink_only"}) == (100, 50))
check("仅缩小：放大被拦（保持原尺寸）",
      run8({"width": 800, "height": 800, "scale_mode": "shrink_only"}) == (400, 200))
check("仅缩小：800x100 框内 contain 缩小到 200x100",
      run8({"width": 800, "height": 100, "scale_mode": "shrink_only"}) == (200, 100))
check("仅缩小：只给宽放大被拦",
      run8({"width": 800, "scale_mode": "shrink_only"}) == (400, 200))
check("仅缩小：只给宽缩小照做",
      run8({"width": 100, "scale_mode": "shrink_only"}) == (100, 50))
# 保持比例 + 仅放大
check("仅放大：缩小被拦（保持原尺寸）",
      run8({"width": 100, "height": 100, "scale_mode": "enlarge_only"}) == (400, 200))
check("仅放大：放大照做",
      run8({"width": 800, "height": 800, "scale_mode": "enlarge_only"}) == (800, 400))
check("仅放大：混合框（一边放大一边缩小）不改图",
      run8({"width": 800, "height": 100, "scale_mode": "enlarge_only"}) == (400, 200))
check("仅放大：只给宽缩小被拦",
      run8({"width": 100, "scale_mode": "enlarge_only"}) == (400, 200))
check("仅放大：只给宽放大照做",
      run8({"width": 800, "scale_mode": "enlarge_only"}) == (800, 400))
# 宽高均 0：三种模式都原样
for mode in ("any", "shrink_only", "enlarge_only"):
    check("宽高均 0 + %s 原样返回" % mode,
          run8({"width": 0, "height": 0, "scale_mode": mode}) == (400, 200))

# 不保持比例 + 扩大/缩小（逐轴夹到原图边界）
check("不保持比例 + 仅缩小：压扁到 100x100",
      run8({"width": 100, "height": 100, "keep_aspect": False,
             "scale_mode": "shrink_only"}) == (100, 100))
check("不保持比例 + 仅缩小：800x100 → 400x100",
      run8({"width": 800, "height": 100, "keep_aspect": False,
             "scale_mode": "shrink_only"}) == (400, 100))
check("不保持比例 + 仅放大：100x100 被拦 → 400x200",
      run8({"width": 100, "height": 100, "keep_aspect": False,
             "scale_mode": "enlarge_only"}) == (400, 200))
check("不保持比例 + 仅放大：800x100 → 800x200",
      run8({"width": 800, "height": 100, "keep_aspect": False,
             "scale_mode": "enlarge_only"}) == (800, 200))

# --- 3) 16bit ImageDoc 动作链与 8bit 一致 ------------------------------
if imagedoc.NUMPY_AVAILABLE:
    import numpy as np
    doc = imagedoc.ImageDoc(np.full((200, 400, 3), 0.5, dtype=np.float32))

    def run16(p):
        return imagedoc.apply_actions_imagedoc(
            doc, [{"type": "resize", "params": p}]).size

    cases = [
        ({"width": 800, "height": 800, "scale_mode": "shrink_only"}, (400, 200)),
        ({"width": 100, "height": 100, "scale_mode": "shrink_only"}, (100, 50)),
        ({"width": 100, "height": 100, "scale_mode": "enlarge_only"}, (400, 200)),
        ({"width": 800, "height": 800, "scale_mode": "enlarge_only"}, (800, 400)),
        ({"width": 100, "height": 100, "keep_aspect": False,
          "scale_mode": "shrink_only"}, (100, 100)),
        ({"width": 800, "height": 100, "keep_aspect": False,
          "scale_mode": "enlarge_only"}, (800, 200)),
    ]
    for p, expect in cases:
        check("16bit %s → %s" % (p, expect), run16(p) == expect,
              "got=%s" % (run16(p),))
else:
    check("numpy 可用（跳过 16bit 动作链测试）", True)

# --- 4) inline UI：保持比例下方的下拉框 --------------------------------
win = mw.MainWindow()
win._add_action_by_id("resize")
item = win.action_list.item(win.action_list.count() - 1)
row = win.action_list.itemWidget(item)
pw = row._param_widgets
data = lambda: item.data(Qt.UserRole)

check("有 scale_mode 控件", "scale_mode" in pw)
combo = pw["scale_mode"]
check("默认不限", combo.itemData(combo.currentIndex()) == "any")
check("下拉项为用户数据三选一",
      [combo.itemData(i) for i in range(combo.count())]
      == ["any", "shrink_only", "enlarge_only"])
check("默认参数 scale_mode=any 已落进 action dict",
      data()["params"]["scale_mode"] == "any")
grid = row.params_container.layout()
check("参数容器为 QGridLayout", isinstance(grid, QGridLayout))
check("保持比例位于扩大/缩小上方",
      isinstance(grid.itemAtPosition(2, 0).widget(), QCheckBox)
      and grid.itemAtPosition(3, 0).widget().text() == "扩大/缩小")

idx_shrink = combo.findData("shrink_only")
combo.setCurrentIndex(idx_shrink)
check("选仅缩小写回动作数据", data()["params"]["scale_mode"] == "shrink_only")
check("摘要标注「仅缩小」", "仅缩小" in row.summary_label.text(),
      repr(row.summary_label.text()))
combo.setCurrentIndex(combo.findData("enlarge_only"))
check("选仅放大写回动作数据", data()["params"]["scale_mode"] == "enlarge_only")
check("摘要标注「仅放大」", "仅放大" in row.summary_label.text(),
      repr(row.summary_label.text()))
combo.setCurrentIndex(combo.findData("any"))
check("选不限写回动作数据", data()["params"]["scale_mode"] == "any")
check("不限时摘要不额外标注", "仅放大" not in row.summary_label.text()
      and "仅缩小" not in row.summary_label.text())

row.action["params"]["scale_mode"] = "shrink_only"
row.sync_from_action()
check("sync_from_action 同步下拉框",
      combo.itemData(combo.currentIndex()) == "shrink_only")

# --- 5) 历史 ActionParamDialog 同步 ------------------------------------
dlg = mw.ActionParamDialog("resize", win)
dcombo = dlg._controls["scale_mode"][0]
check("对话框默认不限", dlg.get_params()["scale_mode"] == "any")
dcombo.setCurrentIndex(dcombo.findData("enlarge_only"))
check("对话框选仅放大生效", dlg.get_params()["scale_mode"] == "enlarge_only")

print("\n%d 项失败" % len(_fails))
sys.exit(1 if _fails else 0)
