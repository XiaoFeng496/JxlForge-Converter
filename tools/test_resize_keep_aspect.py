# -*- coding: utf-8 -*-
"""回归：调整大小动作的「自动」占位虚字与「保持比例」开关（8bit / 16bit / UI）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from jxlforge import imagedoc, main_window as mw, processor

app = QApplication.instance() or QApplication([])

_fails = []


def check(label, cond, extra=""):
    if not cond:
        _fails.append(label)
        print("[FAIL] %s %s" % (label, extra))
    else:
        print("[ OK ] %s" % label)


# --- 1) 默认参数 -------------------------------------------------------
check("resize 默认宽高为 0（自动）",
      processor.DEFAULT_PARAMS["resize"]["width"] == 0
      and processor.DEFAULT_PARAMS["resize"]["height"] == 0)
check("resize 默认保持比例", processor.DEFAULT_PARAMS["resize"]["keep_aspect"] is True)

# --- 2) 8bit 动作链 ----------------------------------------------------
src = Image.new("RGB", (400, 200), (120, 60, 30))


def run8(p):
    return processor.apply_actions(src, [{"type": "resize", "params": p}])


check("默认（无 keep_aspect 键）保持比例：contain 不压扁",
      run8({"width": 100, "height": 100}).size == (100, 50))
check("keep_aspect=True 保持比例",
      run8({"width": 100, "height": 100, "keep_aspect": True}).size == (100, 50))
check("keep_aspect=False 按输入精确尺寸压扁",
      run8({"width": 100, "height": 100, "keep_aspect": False}).size == (100, 100))
check("keep_aspect=False 也允许拉伸",
      run8({"width": 800, "height": 100, "keep_aspect": False}).size == (800, 100))
check("只给宽：仍按比例推算高",
      run8({"width": 100, "keep_aspect": False}).size == (100, 50))
check("只给高：仍按比例推算宽",
      run8({"height": 100, "keep_aspect": False}).size == (200, 100))
check("宽高均 0：原样返回",
      run8({"width": 0, "height": 0, "keep_aspect": False}).size == (400, 200))

# --- 3) 16bit ImageDoc 动作链 ------------------------------------------
if imagedoc.NUMPY_AVAILABLE:
    import numpy as np
    doc = imagedoc.ImageDoc(np.full((200, 400, 3), 0.5, dtype=np.float32))
    check("16bit 默认保持比例：contain 不压扁",
          imagedoc.apply_actions_imagedoc(
              doc, [{"type": "resize", "params": {"width": 100, "height": 100}}]
          ).size == (100, 50))
    check("16bit keep_aspect=False：按输入精确尺寸压扁",
          imagedoc.apply_actions_imagedoc(
              doc, [{"type": "resize", "params": {"width": 100, "height": 100,
                                                 "keep_aspect": False}}]
          ).size == (100, 100))
    check("16bit 只给宽仍按比例推算",
          imagedoc.apply_actions_imagedoc(
              doc, [{"type": "resize", "params": {"width": 100, "keep_aspect": False}}]
          ).size == (100, 50))
else:
    check("numpy 可用（跳过 16bit 动作链测试）", True)

# --- 4) inline UI：虚字占位 + 保持比例复选框 ---------------------------
win = mw.MainWindow()
win._add_action_by_id("resize")
item = win.action_list.item(win.action_list.count() - 1)
row = win.action_list.itemWidget(item)
pw = row._param_widgets
data = lambda: item.data(Qt.UserRole)

check("有 keep_aspect 控件", "keep_aspect" in pw)
check("保持比例默认勾选", pw["keep_aspect"].isChecked() is True)
check("宽占位字为「自动」", pw["width"].lineEdit().placeholderText() == "自动",
      repr(pw["width"].lineEdit().placeholderText()))
check("高占位字为「自动」", pw["height"].lineEdit().placeholderText() == "自动")
check("宽默认为空（显示虚字）", pw["width"].text() == "", repr(pw["width"].text()))
check("高默认为空（显示虚字）", pw["height"].text() == "", repr(pw["height"].text()))
check("默认参数 keep_aspect=True 已落进 action dict",
      data()["params"]["keep_aspect"] is True)

pw["width"].setValue(800)
check("手动键入宽后虚字消失", pw["width"].text() == "800", repr(pw["width"].text()))
check("键入宽写回动作数据", data()["params"]["width"] == 800)
pw["keep_aspect"].setChecked(False)
check("取消保持比例写回动作数据", data()["params"]["keep_aspect"] is False)
check("标题只显示动作名，不附带参数信息",
      row.summary_label.text() == "调整大小", repr(row.summary_label.text()))
pw["keep_aspect"].setChecked(True)
check("重新勾选保持比例写回 True", data()["params"]["keep_aspect"] is True)

# 同步外部 action 数据时复选框也跟着更新
row.action["params"]["keep_aspect"] = False
row.sync_from_action()
check("sync_from_action 同步复选框取消勾选", pw["keep_aspect"].isChecked() is False)

# --- 5) 键盘逐字符删除/键入（回归：删到空不得回滚成旧值） -------------
from PySide6.QtTest import QTest
sb = pw["width"]
sb.setValue(800)
sb.show()
QTest.qWaitForWindowExposed(sb)
sb.lineEdit().setFocus()
sb.lineEdit().end(False)
for _ in range(3):
    QTest.keyClick(sb.lineEdit(), Qt.Key_Backspace)
    app.processEvents()
check("逐字符退格 800→空串（不再删不掉）",
      sb.text() == "" and sb.value() == 0,
      "text=%r value=%r" % (sb.text(), sb.value()))
check("删空后虚字「自动」仍在", sb.lineEdit().placeholderText() == "自动")
check("删空后动作数据回到 0（自动）", data()["params"]["width"] == 0)
for ch in "640":
    QTest.keyClick(sb.lineEdit(), ord(ch))
    app.processEvents()
check("重新键入 640 生效", sb.text() == "640" and sb.value() == 640,
      "text=%r value=%r" % (sb.text(), sb.value()))
sb.close()

# --- 6) 历史 ActionParamDialog 同步 ------------------------------------
dlg = mw.ActionParamDialog("resize", win)
check("对话框宽占位字为「自动」",
      dlg._controls["width"][0].lineEdit().placeholderText() == "自动")
check("对话框高占位字为「自动」",
      dlg._controls["height"][0].lineEdit().placeholderText() == "自动")
check("对话框保持比例默认勾选", dlg._controls["keep_aspect"][0].isChecked() is True)

print("\n%d 项失败" % len(_fails))
sys.exit(1 if _fails else 0)
