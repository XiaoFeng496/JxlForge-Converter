# -*- coding: utf-8 -*-
"""回归测试：输出格式扩展为 JPEG / WebP / AVIF / BMP 后的路由与预览。

覆盖：
  * 输出格式下拉含 JPEG/WebP/AVIF/BMP，_build_output_path 返回对应扩展名；
  * JPEG 输出：JXL 输入先 djxl 解码成临时 PNG 再交 cjpegli 编码（.jpg 输出）；
    非 JXL 输入不再被跳过（统一走 Pillow → cjpegli），全部文件入队；
  * 预览按格式显示 cjpegli / cwebp / avifenc / cjxl 命令；
  * AVIF 位深下拉仅 AVIF 时可见，默认 8-bit，预览随位深变化；
  * 输出格式持久化；JPG 提示与切回 JXL 隐藏。

仅打桩 converter.decode / converter.encode / converter.run_command，不启动真实工具。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtCore import QCoreApplication, QSettings, QTimer

QSettings.setDefaultFormat(QSettings.IniFormat)
QCoreApplication.setOrganizationName("JxlForge")
QCoreApplication.setApplicationName("JxlForge-Converter-test-jpg")
# 隔离 QSettings：测试全程写入临时目录，避免污染真实 ini。
_tmp_settings_dir = tempfile.mkdtemp(prefix="libjxl_test_jpg_")
QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, _tmp_settings_dir)

from jxlforge import converter as conv_mod
from jxlforge import pipeline
from jxlforge.main_window import MainWindow

_app = QApplication.instance() or QApplication(sys.argv)


# Headless 测试用：自动点击任何 QMessageBox 的 AcceptRole 按钮（「继续」/「确定」），
# 避免阻塞式确认框在无交互环境下卡死 _on_convert。
_orig_msgbox_exec = QMessageBox.exec
def _auto_accept_exec(self):
    btn = None
    for b in self.buttons():
        if self.buttonRole(b) == QMessageBox.AcceptRole:
            btn = b
            break
    if btn is not None:
        QTimer.singleShot(0, btn.click)
    return _orig_msgbox_exec(self)
QMessageBox.exec = _auto_accept_exec


def fresh_window():
    """构造 MainWindow 并触发首帧，使断言环境与真实启动一致。"""
    w = MainWindow()
    w._env_refreshed = True
    w.show()
    for _ in range(3):
        QApplication.instance().processEvents()
    return w


failures = []
total = 0


def check(name, ok):
    global total
    total += 1
    if ok:
        print("PASS  " + name)
    else:
        print("FAIL  " + name)
        failures.append(name)


# ---------------------------------------------------------------------------
# 1. 下拉含各新格式，输出扩展名正确
# ---------------------------------------------------------------------------
w = fresh_window()
items = [w.format_combo.itemText(i) for i in range(w.format_combo.count())]
for label in ("JPEG (*.jpg)", "WebP (*.webp)", "AVIF (*.avif)", "BMP (*.bmp)"):
    check("输出格式下拉包含 %s" % label, label in items)

for label, ext in (("JPEG (*.jpg)", ".jpg"), ("WebP (*.webp)", ".webp"),
                   ("AVIF (*.avif)", ".avif"), ("BMP (*.bmp)", ".bmp"),
                   ("PNG (*.png)", ".png"), ("JPEG XL (*.jxl)", ".jxl")):
    w.format_combo.setCurrentText(label)
    check("输出 %s _build_output_path 返回 %s" % (label, ext),
          w._build_output_path("C:/x/photo.jxl").lower().endswith(ext))


# ---------------------------------------------------------------------------
# 2. JPG 输出：JXL 输入走 decode→临时 PNG→cjpegli；非 JXL 输入同样处理（不跳过）
# ---------------------------------------------------------------------------
_real_decode = conv_mod.decode
_real_encode = conv_mod.encode
_real_run = conv_mod.run_command
_decode_calls = []
_encode_calls = []
_run_calls = []


def _fake_decode(input_path, output_path, priority=conv_mod.DEFAULT_PRIORITY, **kw):
    _decode_calls.append((input_path, output_path))
    return True, "fake djxl ok", ""


def _fake_encode(input_path, output_path, **kwargs):
    _encode_calls.append((input_path, output_path))
    return True, "fake cjxl ok", ""


def _fake_run_command(args, priority=conv_mod.DEFAULT_PRIORITY, **kw):
    _run_calls.append(list(args))
    return True, "fake cli ok", ""


conv_mod.decode = _fake_decode
conv_mod.encode = _fake_encode
conv_mod.run_command = _fake_run_command
try:
    tmp = tempfile.mkdtemp()
    jxl_src = os.path.join(tmp, "a.jxl")
    with open(jxl_src, "wb") as f:
        f.write(b"\x00\x00\x00\x0cJXL \r\n\x87\n")
    # 非 JXL 输入需要能被 Pillow 打开的真实 PNG（走 Pillow → 临时 PNG → cjpegli）
    from PIL import Image
    png_src = os.path.join(tmp, "b.png")
    Image.new("RGB", (4, 4), (10, 20, 30)).save(png_src)

    w2 = fresh_window()
    w2.input_files = [jxl_src, png_src]
    w2.format_combo.setCurrentText("JPEG (*.jpg)")
    w2._on_convert()
    worker = w2._convert_worker
    if worker is not None:
        worker.wait(15000)
    for _ in range(50):
        QApplication.instance().processEvents()

    check("JPG 输出：JXL 输入走 converter.decode", len(_decode_calls) == 1)
    check("JPG 输出：decode 目标是临时 .png（随后交 cjpegli）",
          bool(_decode_calls)
          and _decode_calls[0][1].lower().endswith(".png"))
    check("JPG 输出：2 个文件全部入队（非 JXL 不再跳过）",
          worker is not None and len(getattr(worker, "jobs", [])) == 2)
    check("JPG 输出：2 次 cjpegli 编码且输出均为 .jpg",
          len(_run_calls) == 2
          and all(any(a == "cjpegli" or a.lower().endswith("cjpegli.exe")
                      for a in c) for c in _run_calls)
          and all(any(a.lower().endswith(".jpg") for a in c[:3])
                  for c in _run_calls))
    check("JPG 输出：未调用 cjxl encode", len(_encode_calls) == 0)
finally:
    conv_mod.decode = _real_decode
    conv_mod.encode = _real_encode
    conv_mod.run_command = _real_run


# ---------------------------------------------------------------------------
# 3. 预览命令随输出格式切换（含 AVIF 位深）
# ---------------------------------------------------------------------------
w3 = fresh_window()
tmp3 = tempfile.mkdtemp()
jxl_in = os.path.join(tmp3, "c.jxl")
open(jxl_in, "w").close()
w3.input_files = [jxl_in]

w3.format_combo.setCurrentText("JPEG (*.jpg)")
w3._update_cmd_preview()
check("选中 JPG 输出显示 cjpegli 命令（含 <输入>/<输出> 占位符）",
      "cjpegli" in w3.cmd_edit.text() and "-q 90" in w3.cmd_edit.text()
      and "<输入>" in w3.cmd_edit.text()
      and "<输出>" in w3.cmd_edit.text())

w3.input_files = []
w3._update_cmd_preview()
check("JPG 输出无输入时也显示 cjpegli 占位命令", "cjpegli" in w3.cmd_edit.text())
w3.input_files = [jxl_in]

w3.format_combo.setCurrentText("WebP (*.webp)")
check("切到 WebP 输出自动刷新为 cwebp 命令（无需点自定义命令）",
      "cwebp" in w3.cmd_edit.text() and "-q 90" in w3.cmd_edit.text()
      and "-o <输出>" in w3.cmd_edit.text())

w3.format_combo.setCurrentText("AVIF (*.avif)")
check("切到 AVIF 输出刷新为 avifenc -d 8 命令",
      "avifenc" in w3.cmd_edit.text() and "-d 8" in w3.cmd_edit.text())
w3.avif_depth_combo.setCurrentText("10-bit")
check("切 AVIF 位深到 10-bit 预览同步为 avifenc -d 10",
      "avifenc" in w3.cmd_edit.text() and "-d 10" in w3.cmd_edit.text())
w3.avif_depth_combo.setCurrentText("12-bit")
check("切 AVIF 位深到 12-bit 预览同步为 avifenc -d 12",
      "avifenc" in w3.cmd_edit.text() and "-d 12" in w3.cmd_edit.text())

w3.format_combo.setCurrentText("BMP (*.bmp)")
w3._update_cmd_preview()
check("BMP 输出预览不显示 cjpegli/cwebp/avifenc 命令",
      "cjpegli" not in w3.cmd_edit.text()
      and "cwebp" not in w3.cmd_edit.text()
      and "avifenc" not in w3.cmd_edit.text())

w3.format_combo.setCurrentText("JPEG XL (*.jxl)")
w3._update_cmd_preview()
check("切回 JXL 输出预览恢复 cjxl 编码命令", "cjxl" in w3.cmd_edit.text())


# ---------------------------------------------------------------------------
# 4. AVIF 位深控件可见性 / 持久化
# ---------------------------------------------------------------------------
for i in range(w3.tabs.count()):
    if w3.tabs.tabText(i) == "输出":
        w3.tabs.setCurrentIndex(i)
        break
w3.format_combo.setCurrentText("AVIF (*.avif)")
for _ in range(3):
    _app.processEvents()
# 位深控件已收进「高级参数」面板：展开后才可见，且须位于 AVIF 面板内
w3.adv_toggle.click()
for _ in range(3):
    _app.processEvents()
check("AVIF 输出且展开高级参数时位深控件可见",
      w3.avif_depth_combo.isVisible() is True
      and w3._adv_panels["avif"].isAncestorOf(w3.avif_depth_combo))
w3.lossless_radio.setChecked(True)
for _ in range(3):
    _app.processEvents()
check("AVIF 无损模式显示不建议使用提示",
      w3.avif_lossless_hint_label.isVisible() is True
      and "不建议" in w3.avif_lossless_hint_label.text()
      and "无损" in w3.avif_lossless_hint_label.text())
w3.lossy_radio.setChecked(True)
for _ in range(3):
    _app.processEvents()
check("AVIF 有损模式隐藏无损提示",
      w3.avif_lossless_hint_label.isVisible() is False)
w3.format_combo.setCurrentText("JPEG (*.jpg)")
for _ in range(3):
    _app.processEvents()
check("非 AVIF 输出时位深控件隐藏",
      w3.avif_depth_combo.isVisible() is False
      and w3.avif_lossless_hint_label.isVisible() is False)

w3.format_combo.setCurrentText("AVIF (*.avif)")
w3.avif_depth_combo.setCurrentText("10-bit")
w3._save_jxl_output()
w_restore = fresh_window()
check("输出格式持久化：恢复 AVIF (*.avif)",
      w_restore.format_combo.currentText() == "AVIF (*.avif)")
check("AVIF 位深持久化：恢复 10-bit",
      w_restore.avif_depth_combo.currentText() == "10-bit")


# ---------------------------------------------------------------------------
# 5. 输出格式持久化：默认 JXL，JPG 提示切换
# ---------------------------------------------------------------------------
_s = QSettings()
_s.beginGroup("jxl_output")
_s.remove("")
_s.endGroup()
w_def = fresh_window()
check("清空后输出格式默认 JPEG XL (*.jxl)",
      w_def.format_combo.currentText() == "JPEG XL (*.jxl)")

w4 = fresh_window()
w4.format_combo.setCurrentText("JPEG (*.jpg)")
w4._save_jxl_output()
w5 = fresh_window()
check("输出格式持久化：新实例恢复为 JPEG (*.jpg)",
      w5.format_combo.currentText() == "JPEG (*.jpg)")
for i in range(w5.tabs.count()):
    if w5.tabs.tabText(i) == "输出":
        w5.tabs.setCurrentIndex(i)
        break
for _ in range(3):
    _app.processEvents()
check("输出格式=JPG 时显示 JPEGLI 提示",
      w5.format_hint_label.isVisible() is True)
w5.format_combo.setCurrentText("JPEG XL (*.jxl)")
for _ in range(3):
    _app.processEvents()
check("切回 JXL 时隐藏该提示",
      w5.format_hint_label.isVisible() is False)


print("\nTOTAL %d, FAIL %d" % (total, len(failures)))
if failures:
    print("FAILED: " + ", ".join(failures))
    sys.exit(1)
