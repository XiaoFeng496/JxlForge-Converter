# -*- coding: utf-8 -*-
"""自绘下拉框（CustomComboBox / NoFlickerPrototypeComboBox）键盘搜索回归。

原生 QComboBox（Fusion / Windows 样式）在闭合且获得焦点时，直接键入可打印
字符会按首字母/前缀跳到匹配项（按 W 跳到 WebP、按 A 跳到 AVIF）。本测试把
自绘实现与原生 QComboBox 并排跑同一组按键序列，逐步比对 currentIndex，
并校验信号时序、大小写、超时、前缀累积、环绕与无匹配时不动。
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QComboBox, QVBoxLayout, QWidget

from jxlforge import no_flicker_combo as nfc

# 与 main_window.format_combo 的选项一致（J 开头有两项，正好覆盖跳过当前项/环绕）
ITEMS = ["JPEG XL (*.jxl)", "PNG (*.png)", "JPEG (*.jpg)",
         "WebP (*.webp)", "AVIF (*.avif)", "BMP (*.bmp)"]
INTERVAL_MS = QApplication.keyboardInputInterval() if QApplication.instance() \
    else 400

app = QApplication([])
INTERVAL_MS = app.keyboardInputInterval()

fails = []


def check(cond, msg):
    if cond:
        print("PASS", msg)
    else:
        print("FAIL", msg)
        fails.append(msg)


def pause():
    """超过键盘搜索间隔，让下一次按键开启新搜索。"""
    import time
    time.sleep(INTERVAL_MS / 1000.0 + 0.12)


def send_text(widget, text):
    key = getattr(Qt.Key, "Key_" + text.upper(), Qt.Key.Key_unknown)
    ev = QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier, text)
    QApplication.sendEvent(widget, ev)
    app.processEvents()


win = QWidget()
lay = QVBoxLayout(win)
native = QComboBox()
native.addItems(ITEMS)
custom = nfc.NoFlickerPrototypeComboBox()
custom.addItems(ITEMS)
lay.addWidget(native)
lay.addWidget(custom)
win.show()
app.processEvents()

# ------------------------------------------------------------------ 逐步对照
# 每个元组：(按键文本, 是否先等超时, 期望索引)
SEQ = [
    ("w", True, 3),    # 按 W → WebP
    ("a", True, 4),    # 按 A → AVIF
    ("W", True, 3),    # 大写也匹配（忽略大小写）
    ("j", True, 0),    # 从 WebP 搜 j：跳过当前项、环绕到第 0 项 JPEG XL
    ("j", True, 2),    # 当前已是第 0 项：跳过当前 → 第 2 项 JPEG (*.jpg)
    ("p", True, 1),    # PNG
    ("b", True, 5),    # BMP
    ("z", True, 5),    # 无匹配：保持不动
    ("w", True, 3),    # 回到 WebP
    ("e", False, 3),   # 400ms 内累积前缀 "we"：仍是 WebP
    ("a", False, 3),   # "wea" 无匹配：不动
    ("a", True, 4),    # 超时后重新按 a：AVIF
]

sig_idx, sig_act, sig_txt = [], [], []
custom.currentIndexChanged.connect(sig_idx.append)
custom.activated.connect(sig_act.append)
custom.currentTextChanged.connect(sig_txt.append)

for ch, need_pause, expect in SEQ:
    if need_pause:
        pause()
    send_text(native, ch)
    send_text(custom, ch)
    n_idx, c_idx = native.currentIndex(), custom.currentIndex()
    check(n_idx == expect and c_idx == expect,
          "按键 %r 超时=%s：原生=%d 自绘=%d 期望=%d（%s）"
          % (ch, need_pause, n_idx, c_idx, expect, custom.currentText()))

# 信号：每次真正换项才发；无匹配 / 前缀累积未换项时不发
expect_idx = [s[2] for s in SEQ]
# 逐个比对：仅当期望索引与上一步不同才应有信号
changes = []
prev = 0
for _ch, _p, exp in SEQ:
    if exp != prev:
        changes.append(exp)
    prev = exp
check(sig_idx == changes, "currentIndexChanged 只在换项时发：%r vs %r"
      % (sig_idx, changes))
check(sig_act == changes, "activated 只在换项时发：%r vs %r"
      % (sig_act, changes))
check(len(sig_txt) == len(changes), "currentTextChanged 只在文本变化时发：%d 次"
      % len(sig_txt))

# ------------------------------------------------------------------ 状态隔离
# 组合框自己 setCurrentIndex 对齐后，下一次搜索从该位置起（等价原生）
pause()
native.setCurrentIndex(5)
custom.setCurrentIndex(5)
send_text(native, "j")
send_text(custom, "j")
check(native.currentIndex() == custom.currentIndex() == 0,
      "外部 setCurrentIndex(5) 后按 j：两边都环绕到 0（原生=%d 自绘=%d）"
      % (native.currentIndex(), custom.currentIndex()))

# 回车/空格/方向键等非打印键不应触发搜索
pause()
custom.setCurrentIndex(1)
send_text(custom, "\r")
check(custom.currentIndex() in (1, 2), "Enter 不当作搜索字符（当前=%d）"
      % custom.currentIndex())

# ------------------------------------------------------------------ 真实焦点路径
# 代理激活自绘实现时，焦点在内部控件上，真实按键应走搜索
from jxlforge import combo_switch


class _ProxyNative(QComboBox):
    pass


combo_switch.configure(_ProxyNative, nfc.NoFlickerPrototypeComboBox,
                       lambda: "native_noflicker_proto")
proxy = combo_switch.SwitchableComboBox()
proxy.addItems(ITEMS)
win2 = QWidget()
l2 = QVBoxLayout(win2)
l2.addWidget(proxy)
win2.show()
win2.activateWindow()
proxy.setFocus()
app.processEvents()
focus_w = QApplication.focusWidget()
check(isinstance(focus_w, nfc.NoFlickerPrototypeComboBox),
      "焦点经 focusProxy 落到自绘实现（%s）" % type(focus_w).__name__)
if focus_w is not None:
    pause()
    send_text(focus_w, "a")
    check(proxy.currentText() == "AVIF (*.avif)",
          "代理自绘档聚焦后按 A → AVIF（当前=%r）" % proxy.currentText())
    pause()
    send_text(focus_w, "w")
    check(proxy.currentText() == "WebP (*.webp)",
          "代理自绘档聚焦后按 W → WebP（当前=%r）" % proxy.currentText())

win.close()
win2.close()
app.processEvents()

print()
if fails:
    print("失败 %d 项" % len(fails))
    sys.exit(1)
print("全部通过")
