# -*- coding: utf-8 -*-
"""回归：预览缩放百分比显示（双击预览窗口工具栏 + 动作页底部复选框行右侧）。"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel

from jxlforge import main_window as mw

app = QApplication.instance() or QApplication([])
_fails = []


def check(label, cond, extra=""):
    if not cond:
        _fails.append(label)
        print("[FAIL] %s %s" % (label, extra))
    else:
        print("[ OK ] %s" % label)


# --- 1) 百分比格式化 --------------------------------------------------
check("1.0 → 100%", mw._zoom_percent_text(1.0) == "100%")
check("0.5 → 50%", mw._zoom_percent_text(0.5) == "50%")
check("2.345 → 235%", mw._zoom_percent_text(2.345) == "235%")
check("极小值至少 1%", mw._zoom_percent_text(0.001) == "1%")

# --- 1b) 单次缩放倍率：滚轮 √2、按钮 √√2 ----------------------------
check("滚轮倍率为 √2", abs(mw.ZOOM_WHEEL_FACTOR - math.sqrt(2)) < 1e-12)
check("按钮倍率为 √√2",
      abs(mw.ZOOM_BUTTON_FACTOR - math.sqrt(math.sqrt(2))) < 1e-12)
check("滚轮两格正好 2×", abs(mw.ZOOM_WHEEL_FACTOR ** 2 - 2.0) < 1e-12)
check("按钮四击正好 2×", abs(mw.ZOOM_BUTTON_FACTOR ** 4 - 2.0) < 1e-12)

# --- 2) PreviewScroll 缩放信号 ---------------------------------------
img = QImage(800, 400, QImage.Format.Format_RGB888)
img.fill(Qt.white)
s = mw.PreviewScroll(None)
s.resize(400, 300)
s.set_pixmap(QPixmap.fromImage(img))
seen = []
s.zoom_changed.connect(seen.append)
s.zoom(mw.ZOOM_BUTTON_FACTOR)
check("zoom 发信号且值等于逻辑缩放",
      seen and abs(seen[-1] - s.transform().m11()) < 1e-6, str(seen))
s.zoom_to_actual()
check("zoom_to_actual → 100%",
      mw._zoom_percent_text(seen[-1]) == "100%", str(seen[-1]))
s.zoom(1 / mw.ZOOM_BUTTON_FACTOR)
check("缩小后信号值对应百分比",
      mw._zoom_percent_text(seen[-1]) == "84%", str(seen[-1]))

# 模拟 Windows 150% 缩放：_scale 单位是设备像素/源像素，1:1 必须是 _dpr()，
# 否则 1.0 / 1.5 ≈ 67%（用户实际遇到的 "按 1:1 得到 67%"）。
s_hidpi = mw.PreviewScroll(None)
s_hidpi.resize(400, 300)
s_hidpi._dpr = lambda: 1.5
s_hidpi.set_pixmap(QPixmap.fromImage(img))
s_hidpi.zoom_to_actual()
check("DPR=1.5 时 1:1 为 100%（非 67%）",
      abs(s_hidpi.transform().m11() - 1.0) < 1e-6
      and abs(s_hidpi._scale - 1.5) < 1e-6,
      "m11=%r _scale=%r" % (s_hidpi.transform().m11(), s_hidpi._scale))
for _ in range(30):
    s_hidpi.zoom(mw.ZOOM_BUTTON_FACTOR)
check("DPR=1.5 连续放大同样精确停在 1600%",
      mw._zoom_percent_text(s_hidpi.transform().m11()) == "1600%"
      and abs(s_hidpi._scale - 24.0) < 1e-6,
      "m11=%r _scale=%r" % (s_hidpi.transform().m11(), s_hidpi._scale))

# 实际滚轮事件走 √2（每次 wheelEvent 乘一次，不按 angleDelta 大小累加）
from PySide6.QtGui import QWheelEvent
_wheel_up = QWheelEvent(QPointF(100, 100), QPointF(100, 100),
                        QPoint(0, 0), QPoint(0, 120),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                        Qt.ScrollPhase.NoScrollPhase, False)
_wheel_down = QWheelEvent(QPointF(100, 100), QPointF(100, 100),
                          QPoint(0, 0), QPoint(0, -120),
                          Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                          Qt.ScrollPhase.NoScrollPhase, False)
s.zoom_to_actual()
QApplication.sendEvent(s, _wheel_up)
check("滚轮向上一次为 √2×",
      abs(s.transform().m11() - mw.ZOOM_WHEEL_FACTOR) < 1e-6,
      str(s.transform().m11()))
QApplication.sendEvent(s, _wheel_down)
check("滚轮向下一次回到 1×", abs(s.transform().m11() - 1.0) < 1e-6,
      str(s.transform().m11()))

# --- 2c) 手动缩放上限 1600% / 下限 2% --------------------------------
check("缩放上限常量为 16.0（1600%）", mw.PreviewScroll._ZOOM_MAX == 16.0)
s.zoom_to_actual()
for _ in range(30):
    s.zoom(mw.ZOOM_BUTTON_FACTOR)
check("连续放大精确停在 1600%（夹取而非整次丢弃）",
      mw._zoom_percent_text(seen[-1]) == "1600%"
      and abs(s.transform().m11() - 16.0) < 1e-6, str(seen[-1]))
s.zoom(mw.ZOOM_BUTTON_FACTOR)
check("到达上限后再放大不再变化", abs(s.transform().m11() - 16.0) < 1e-6)
for _ in range(60):
    s.zoom(1 / mw.ZOOM_BUTTON_FACTOR)
check("连续缩小精确停在 2%",
      mw._zoom_percent_text(seen[-1]) == "2%"
      and abs(s.transform().m11() - 0.02) < 1e-6, str(seen[-1]))
s.zoom_to_actual()

# --- 2d) 非刻度倍率（如 fit 结果）首次缩放先对准 √√2 刻度 ------------
s._zoom_to_scale(0.473 * s._dpr(), s._center_anchor())  # fit 常见任意倍率
check("起点 47.3% 不在刻度上", abs(s.transform().m11() - 0.473) < 1e-6)
s.zoom(mw.ZOOM_BUTTON_FACTOR)
check("首次放大吸附到 50%（2^-1），不额外乘步进",
      abs(s.transform().m11() - 0.5) < 1e-6, str(s.transform().m11()))
s.zoom(mw.ZOOM_BUTTON_FACTOR)
check("对准后再放大按 √√2 步进",
      abs(s.transform().m11() - 0.5 * mw.ZOOM_BUTTON_FACTOR) < 1e-6,
      str(s.transform().m11()))
s.zoom(mw.ZOOM_WHEEL_FACTOR)
check("随后滚轮按 √2 步进（跨 2 格）",
      abs(s.transform().m11() - 0.5 * mw.ZOOM_BUTTON_FACTOR
          * mw.ZOOM_WHEEL_FACTOR) < 1e-6,
      str(s.transform().m11()))
s._zoom_to_scale(0.473 * s._dpr(), s._center_anchor())
s.zoom(1 / mw.ZOOM_WHEEL_FACTOR)
check("首次缩小向下吸附到 42.04%（2^-5/4）",
      abs(s.transform().m11() - 2.0 ** (-5.0 / 4.0)) < 1e-6,
      str(s.transform().m11()))
s.zoom_to_actual()

# --- 3) 动作页「切换预览源后自动适应窗口」行右侧百分比 ---------------
win = mw.MainWindow()
pv = win.preview_view
badge = win.preview_zoom_label
pv.set_pixmap(QPixmap.fromImage(img))
check("动作页有缩放百分比标签", isinstance(badge, QLabel))
check("百分比不再浮动于预览区内部", badge.parent() is not pv)
right_layout = win.fit_on_source_change_check.parentWidget().layout()
sub_layouts = [right_layout.itemAt(i).layout()
               for i in range(right_layout.count())
               if right_layout.itemAt(i).layout() is not None]
row = next(l for l in sub_layouts
           if l.indexOf(win.fit_on_source_change_check) >= 0)
row_widgets = [row.itemAt(i).widget() for i in range(row.count())]
check("百分比与「切换预览源后自动适应窗口」同处一行",
      badge in row_widgets)
check("百分比位于复选框右侧且靠右对齐",
      row_widgets.index(badge) > row_widgets.index(win.fit_on_source_change_check)
      and bool(badge.alignment() & Qt.AlignRight))
check("初始显示 100%", badge.text() == "100%", repr(badge.text()))
pv.zoom(mw.ZOOM_BUTTON_FACTOR)
app.processEvents()
check("放大后百分比变为 119%", badge.text() == "119%", repr(badge.text()))
pv.zoom_to_actual()
check("1:1 后百分比回到 100%", badge.text() == "100%", repr(badge.text()))
win.zoom_in_button.click()
app.processEvents()
check("动作页点击「放大」按钮一次为 √√2×（119%）",
      badge.text() == "119%" and abs(pv.transform().m11() - mw.ZOOM_BUTTON_FACTOR) < 1e-6,
      repr(badge.text()))
win.show()
win.tabs.setCurrentIndex(win._actions_tab_index)
app.processEvents()
check("动作页无图时百分比隐藏", not badge.isVisible())
win._set_action_preview_visible(True)
app.processEvents()
check("预览视图显示图片后百分比可见", badge.isVisible())
win._set_action_preview_visible(False)
app.processEvents()
check("预览视图隐藏后百分比同步隐藏", not badge.isVisible())
win._set_action_preview_visible(True)
win._action_preview_busy = True
win._show_preview_loading()
app.processEvents()
check("加载中状态百分比隐藏", not badge.isVisible())
win._action_preview_busy = False

# --- 4) 输入页双击预览窗口的「适应窗口」右侧百分比 -------------------
dlg = mw.PreviewDialog("dummy.png", win)
root = dlg.layout()
bar = root.itemAt(0).layout()
check("工具栏是 QHBoxLayout", isinstance(bar, QHBoxLayout))
widgets = [bar.itemAt(i).widget() for i in range(bar.count())]
fit_idx = widgets.index(dlg.fit_button)
check("缩放百分比紧挨「适应窗口」右侧",
      fit_idx + 1 < len(widgets) and widgets[fit_idx + 1] is dlg.zoom_label)
check("未加载预览时百分比标签隐藏", not dlg.zoom_label.isVisibleTo(dlg))
dlg._on_preview_loaded(img)
check("加载后百分比标签显示且反映 fit 结果", dlg.zoom_label.isVisibleTo(dlg))
# fit 经 singleShot(0) 延迟，显式再 fit 一次确保数值落定
dlg._fit()
app.processEvents()
expect = mw._zoom_percent_text(dlg.scroll.transform().m11())
check("工具栏百分比与 scroll 逻辑缩放一致",
      dlg.zoom_label.text() == expect,
      "label=%r expect=%r" % (dlg.zoom_label.text(), expect))
dlg._zoom_actual()
check("1:1 后工具栏百分比为 100%", dlg.zoom_label.text() == "100%",
      repr(dlg.zoom_label.text()))
dlg.zoom_in_button.click()
check("双击预览窗口点击「放大 +」一次为 √√2×（119%）",
      dlg.zoom_label.text() == "119%"
      and abs(dlg.scroll.transform().m11() - mw.ZOOM_BUTTON_FACTOR) < 1e-6,
      repr(dlg.zoom_label.text()))
dlg._on_preview_failed("dummy.png")
check("加载失败时百分比标签隐藏", not dlg.zoom_label.isVisibleTo(dlg))

print("\n%d 项失败" % len(_fails))
sys.exit(1 if _fails else 0)
