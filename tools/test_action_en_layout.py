# -*- coding: utf-8 -*-
"""回归：英文界面动作参数标签翻译 + 默认窗口下长动作名不撑出横向滚动条。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from jxlforge import i18n, main_window as mw

QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, tempfile.mkdtemp())
i18n.set_language("en_US")
app = QApplication.instance() or QApplication([])
_fails = []


def check(label, cond, extra=""):
    if not cond:
        _fails.append(label)
        print("[FAIL] %s %s" % (label, extra))
    else:
        print("[ OK ] %s" % label)


def param_labels(wd):
    g = wd.params_container.layout()
    return [g.itemAtPosition(r, 0).widget().text()
            for r in range(g.rowCount())
            if g.itemAtPosition(r, 0) is not None]


win = mw.MainWindow()
win.resize(880, 640)
win.show()
app.processEvents()
win.tabs.setCurrentIndex(win._actions_tab_index)
app.processEvents()

# --- 1) 英文下 Crop / Exposure 的参数标签全部翻译 --------------------
win._add_action_by_id("crop")
win._add_action_by_id("exposure")
app.processEvents()
crop_wd = win.action_list.itemWidget(win.action_list.item(0))
exp_wd = win.action_list.itemWidget(win.action_list.item(1))
check("Crop 英文参数标签完整翻译",
      param_labels(crop_wd) == ["Left", "Top", "Width", "Height"],
      str(param_labels(crop_wd)))
check("Exposure 英文参数标签已翻译",
      param_labels(exp_wd) == ["Exposure"], str(param_labels(exp_wd)))

# --- 2) 英文默认窗口下 Shadows/Highlights 不撑出横向滚动条 -----------
win._add_action_by_id("shadow_highlight")
app.processEvents()
lst = win.action_list
sh_item = lst.item(2)
sh_wd = lst.itemWidget(sh_item)
check("横向滚动条策略为 AlwaysOff",
      lst.horizontalScrollBarPolicy() == __import__(
          "PySide6.QtCore", fromlist=["Qt"]).Qt.ScrollBarAlwaysOff)
check("默认窗口下无横向滚动条", not lst.horizontalScrollBar().isVisible(),
      "vp=%d minSH=%d" % (lst.viewport().width(),
                          sh_wd.minimumSizeHint().width()))
check("动作项宽度自适应视口",
      sh_item.sizeHint().width() == 0 and sh_wd.width() == lst.viewport().width())
check("长标题被省略号截断且 tooltip 保留全名",
      sh_wd.summary_label.text().endswith("…")
      and sh_wd.summary_label.toolTip() == "Shadows/Highlights",
      repr(sh_wd.summary_label.text()))

# 折叠/展开不能把 item.sizeHint 宽度撑回去
sh_wd.collapse_btn.click()
app.processEvents()
check("折叠后仍无横向滚动条", not lst.horizontalScrollBar().isVisible())
sh_wd.collapse_btn.click()
app.processEvents()
check("展开后仍无横向滚动条", not lst.horizontalScrollBar().isVisible())

# 窗口放大后标题自动展开，不再省略
win.resize(1400, 720)
app.processEvents()
check("窗口放大后标题恢复完整显示",
      sh_wd.summary_label.text() == "Shadows/Highlights",
      repr(sh_wd.summary_label.text()))
check("窗口放大后仍无横向滚动条", not lst.horizontalScrollBar().isVisible())

# --- 3) 繁体中文译文存在 --------------------------------------------
i18n.set_language("zh_TW")
check("繁体左/上译文可用",
      i18n.t("左") == "左" and i18n.t("上") == "上")

print("\n%d 项失败" % len(_fails))
sys.exit(1 if _fails else 0)
