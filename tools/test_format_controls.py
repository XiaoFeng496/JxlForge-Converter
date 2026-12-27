# -*- coding: utf-8 -*-
"""回归测试：按输出格式区分能力（禁用不可用控件）、各格式高级参数面板、
「速度/质量权衡」随格式切换、AVIF 位深收进高级参数、自定义命令预填/占位符，
以及高级参数透传到目标编码器。

覆盖：
  * 模式单选 / 速度质量控件 / 质量 / 高级参数按格式×模式启用禁用；
  * PNG/BMP 固定无损且无外部编码命令；JPG 仅有损；WebP/AVIF 支持有损+无损；
  * 速度/质量控件：JXL --effort / WebP -m / AVIF -s / PNG compress_level；
  * WebP 无损默认 -m 6 -q 75（与 cwebp 裸默认一致），新增 -sharpness / -size；
  * JPG 新增 --xyb / --std_quant / --noadaptive_quantization / --fixed_code；
  * AVIF 位深位于高级参数面板内；AVIF 无损模式显示不建议提示；
  * 各格式独立高级参数面板随格式切换，切换格式记忆各自的编码模式；
  * 各格式高级参数与速度取值独立持久化/恢复；
  * PNG/BMP 预览无外部命令、勾选自定义命令清空并提示占位符；
  * ConvertWorker._target_opts 将 advanced 透传给非 JXL 目标；
  * pipeline 将 advanced 参数传给 cjpegli / cwebp / avifenc / Pillow PNG。
"""
import os
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication, QGroupBox, QCheckBox
from PySide6.QtCore import QCoreApplication, QSettings

QSettings.setDefaultFormat(QSettings.IniFormat)
QCoreApplication.setOrganizationName("JxlForge")
QCoreApplication.setApplicationName("JxlForge-Converter-test-format-controls")
QSettings.setPath(QSettings.IniFormat, QSettings.UserScope,
                  tempfile.mkdtemp(prefix="libjxl_test_fmtctl_"))

from jxlforge import pipeline
from jxlforge.backends import avif_cli, jpegli_cli, webp_cli
from jxlforge.main_window import MainWindow, ConvertWorker

_app = QApplication.instance() or QApplication(sys.argv)

total = 0
failures = []


def check(name, cond, detail=""):
    global total
    total += 1
    if cond:
        print("PASS  %s" % name)
    else:
        failures.append(name)
        print("FAIL  %s %s" % (name, detail))


def fresh_window():
    w = MainWindow()
    w._env_refreshed = True
    return w


def _pump():
    for _ in range(2):
        QApplication.instance().processEvents()


def clear_jxl_group():
    s = QSettings()
    s.beginGroup("jxl_output")
    s.remove("")
    s.endGroup()


clear_jxl_group()
w = fresh_window()

# ---------------------------------------------------------------------------
# 1) WebP：速度/质量控件切换为 -m，高级参数新增 -sharpness / -size
# ---------------------------------------------------------------------------
w.format_combo.setCurrentText("WebP (*.webp)")
_pump()
check("WebP 支持有损+无损、不支持 JPG 无损重编码",
      w.lossy_radio.isEnabled() and w.lossless_radio.isEnabled()
      and not w.lossless_jpeg_radio.isEnabled())
check("WebP 速度/质量控件切换为压缩方法 (-m) 且可用",
      "压缩方法 (-m)" in w.effort_label.text()
      and w.effort_combo.isEnabled() and w.effort_label.isEnabled())
check("WebP -m 范围 0..6 默认 4",
      [w.effort_combo.itemText(i) for i in range(w.effort_combo.count())]
      == [str(i) for i in range(7)]
      and w.effort_combo.currentText() == "4")
check("WebP 高级参数不再包含 method/metadata/target_size_kb，新增 exact/sharpness",
      list(w._adv_widgets.keys()) == ["preset", "alpha_q", "exact",
                                     "sharp_yuv", "filter_strength",
                                     "sharpness"])
check("WebP 有损模式质量可用", w.quality_spin.isEnabled())
check("WebP 有损预览包含 -q 90 与 -m 4",
      "-q 90" in w.cmd_edit.text() and "-m 4" in w.cmd_edit.text()
      and "-lossless" not in w.cmd_edit.text())
check("WebP 有损 advanced 携带 method=4",
      w._collect_advanced("lossy").get("method") == 4)

w.lossless_radio.setChecked(True)
_pump()
check("WebP 无损质量条改为「无损压缩强度 (-q)」，默认 75 且可用",
      w.quality_spin.isEnabled() and w.quality_label.isEnabled()
      and w.quality_spin.value() == 75
      and "无损压缩强度" in w.quality_label.text()
      and "不影响无损画质" in w.quality_slider.toolTip()
      and "默认 75" in w.quality_slider.toolTip())
check("WebP 无损 -m 默认 6",
      w.effort_combo.currentText() == "6")
check("WebP 无损预览包含 -lossless -m 6 -q 75 -exact",
      "-lossless -m 6 -q 75 -exact" in w.cmd_edit.text())
check("WebP 无损 advanced 携带 method=6 与 exact=True",
      w._collect_advanced("lossless").get("method") == 6
      and w._collect_advanced("lossless").get("exact") is True)
# 无损压缩强度可调：-q 随质量条变化，且与有损质量值互不干扰
w.quality_spin.setValue(60)
_pump()
check("WebP 无损压缩强度 60 -> 预览 -q 60",
      "-lossless -m 6 -q 60 -exact" in w.cmd_edit.text())
w._adv_widgets["exact"][0].setChecked(False)
_pump()
check("WebP 无损取消 -exact -> 预览去掉 -exact 且 advanced 携带 exact=False",
      "-exact" not in w.cmd_edit.text()
      and w._collect_advanced("lossless").get("exact") is False)
w._adv_widgets["exact"][0].setChecked(True)
w.quality_spin.setValue(75)
_pump()
for _k in ("preset", "sharp_yuv", "filter_strength", "sharpness"):
    check("WebP 无损模式禁用仅损参数 %s" % _k,
          not w._adv_widgets[_k][0].isEnabled())
for _k in ("alpha_q", "exact"):
    check("WebP 无损模式保留通用/专属参数 %s" % _k,
          w._adv_widgets[_k][0].isEnabled())

w.lossy_radio.setChecked(True)
w.effort_combo.setCurrentText("2")
_pump()
check("WebP 切回有损后质量恢复且记住 -m=2",
      w.quality_spin.isEnabled() and w.effort_combo.currentText() == "2"
      and "-m 2" in w.cmd_edit.text())
w.lossless_radio.setChecked(True)
_pump()
check("WebP 无损再次进入仍默认 6", w.effort_combo.currentText() == "6")
w.effort_combo.setCurrentText("5")
_pump()
check("WebP 无损可改 -m=5（仍保留 -q 75）",
      "-lossless -m 5 -q 75" in w.cmd_edit.text())
w.lossy_radio.setChecked(True)
_pump()

# 高级参数 sharpness + 编码模式「目标文件大小」影响预览
_c, _v, _ = w._adv_widgets["sharpness"]
_c.setChecked(True)
_v.setValue(6)
_pump()
check("WebP 预览包含 -sharpness 6", "-sharpness 6" in w.cmd_edit.text())
check("WebP advanced 携带 sharpness",
      w._collect_advanced("lossy").get("sharpness") == 6)
w.target_size_radio.setChecked(True)
w.target_size_spin.setValue(128)
_pump()
check("WebP 目标文件大小模式：隐藏质量条、显示输入框且无拖拽滑块",
      w.quality_label.isHidden() and w.quality_slider.isHidden()
      and w.quality_spin.isHidden()
      and not w.target_size_label.isHidden() and not w.target_size_spin.isHidden())
check("WebP 目标文件大小 128KB -> 预览 -size 131072 且 advanced 携带",
      "-size 131072" in w.cmd_edit.text()
      and w._collect_advanced("target_size").get("target_size_kb") == 128)
check("WebP 目标文件大小模式预览不含多余的 -q",
      "-q" not in w.cmd_edit.text().split())
w.lossy_radio.setChecked(True)
_pump()

# ---------------------------------------------------------------------------
# 2) JPG：仅无损模式不可用，速度控件置灰，新增 JPEGLI 高级参数
# ---------------------------------------------------------------------------
w.format_combo.setCurrentText("JPEG (*.jpg)")
_pump()
check("JPG 仅有损模式可用",
      w.lossy_radio.isEnabled() and not w.lossless_radio.isEnabled()
      and not w.lossless_jpeg_radio.isEnabled())
check("JPG 无速度/质量控件（置灰且标签为通用文案）",
      not w.effort_combo.isEnabled() and not w.effort_label.isEnabled()
      and w.effort_label.text() == "速度/质量权衡：")
check("JPG 有损模式质量可用", w.quality_spin.isEnabled()
      and w.quality_label.isEnabled())
check("JPG 高级参数键正确",
      list(w._adv_widgets.keys()) == [
          "chroma_subsampling", "progressive_level", "fixed_code",
          "xyb", "std_quant", "noadaptive_quantization"])
_c, _v, _ = w._adv_widgets["chroma_subsampling"]
_c.setChecked(True)
_v.setCurrentIndex(_v.findData("444"))
_c, _v, _ = w._adv_widgets["progressive_level"]
_c.setChecked(True)
_v.setValue(1)
_c, _v, _ = w._adv_widgets["xyb"]
_c.setChecked(True)
_c, _v, _ = w._adv_widgets["std_quant"]
_c.setChecked(True)
_c, _v, _ = w._adv_widgets["noadaptive_quantization"]
_c.setChecked(True)
_pump()
check("JPG 预览包含色度采样/渐进/XYB/标准量化/禁自适应量化",
      "--chroma_subsampling=444" in w.cmd_edit.text()
      and "-p 1" in w.cmd_edit.text()
      and "--xyb" in w.cmd_edit.text()
      and "--std_quant" in w.cmd_edit.text()
      and "--noadaptive_quantization" in w.cmd_edit.text())
_c, _v, _ = w._adv_widgets["fixed_code"]
_c.setChecked(True)
_pump()
check("JPG --fixed_code 自动强制 -p 0",
      "--fixed_code -p 0" in w.cmd_edit.text()
      and "-p 1" not in w.cmd_edit.text())
w._reset_advanced()
_pump()
check("JPG 重置高级参数清空预览附加项",
      "--xyb" not in w.cmd_edit.text()
      and "--fixed_code" not in w.cmd_edit.text())

# ---------------------------------------------------------------------------
# 3) AVIF：速度控件切换为 -s；位深收进高级参数；无损显示不建议提示
# ---------------------------------------------------------------------------
w.format_combo.setCurrentText("AVIF (*.avif)")
_pump()
check("AVIF 支持有损+无损、不支持 JPG 无损重编码",
      w.lossy_radio.isEnabled() and w.lossless_radio.isEnabled()
      and not w.lossless_jpeg_radio.isEnabled())
check("AVIF 速度/质量控件切换为编码速度 (-s) 且默认 6",
      "编码速度 (-s)" in w.effort_label.text()
      and w.effort_combo.isEnabled()
      and w.effort_combo.currentText() == "6"
      and [w.effort_combo.itemText(i) for i in range(w.effort_combo.count())]
      == [str(i) for i in range(11)])
check("AVIF 高级参数键正确（speed 已移出，位深在 AVIF 面板内）",
      list(w._adv_widgets.keys()) == ["subsampling", "yuv_range", "progressive"]
      and w._adv_panels["avif"].isAncestorOf(w.avif_depth_combo)
      and w._adv_panels["avif"].isAncestorOf(w.avif_depth_label))
check("AVIF 位深位于高级参数内容区（不再位于格式行）",
      w.adv_content.isAncestorOf(w.avif_depth_combo))
check("AVIF 有损不显示不建议无损提示",
      w.avif_lossless_hint_label.isHidden())
w.effort_combo.setCurrentText("3")
w.avif_depth_combo.setCurrentText("10-bit")
_pump()
check("AVIF 预览包含 -s 3 与 -d 10",
      "-s 3" in w.cmd_edit.text() and "-d 10" in w.cmd_edit.text())
check("AVIF advanced 携带 speed=3",
      w._collect_advanced("lossy").get("speed") == 3)

w.lossless_radio.setChecked(True)
_pump()
check("AVIF 无损显示「如非必要，不建议使用AVIF无损模式」",
      not w.avif_lossless_hint_label.isHidden()
      and w.avif_lossless_hint_label.text() == "如非必要，不建议使用AVIF无损模式")
check("AVIF 无损禁用质量", not w.quality_spin.isEnabled())
check("AVIF 无损仍可调编码速度 -s", w.effort_combo.isEnabled())
for _k in ("subsampling", "yuv_range"):
    check("AVIF 无损禁用仅损参数 %s" % _k,
          not w._adv_widgets[_k][0].isEnabled())
check("AVIF 无损保留通用参数 progressive",
      w._adv_widgets["progressive"][0].isEnabled())
check("AVIF 无损预览含 -l -s 3",
      "-l" in w.cmd_edit.text() and "-s 3" in w.cmd_edit.text())
w.lossy_radio.setChecked(True)
_pump()
check("AVIF 切回有损隐藏无损提示",
      w.avif_lossless_hint_label.isHidden())

# ---------------------------------------------------------------------------
# 4) PNG / BMP / JXL
# ---------------------------------------------------------------------------
w.format_combo.setCurrentText("PNG (*.png)")
_pump()
check("PNG 仅无损模式可用",
      w.lossless_radio.isEnabled() and w._current_encode_mode() == "lossless"
      and not w.lossy_radio.isEnabled()
      and not w.lossless_jpeg_radio.isEnabled())
check("PNG 速度/质量控件切换为压缩等级 (compress_level) 且可用",
      "压缩等级 (compress_level)" in w.effort_label.text()
      and w.effort_combo.isEnabled()
      and [w.effort_combo.itemText(i) for i in range(w.effort_combo.count())]
      == [str(i) for i in range(10)]
      and w.effort_combo.currentText() == "6")
check("PNG 禁用质量", not w.quality_spin.isEnabled())
check("PNG 高级参数仅保留 optimize",
      list(w._format_adv_widgets["png"].keys()) == ["optimize"]
      and w.reset_adv_button.isEnabled())
_c, _v, _ = w._adv_widgets["optimize"]
check("PNG optimize tooltip 说明强制等级 9 / Average 滤波 / 置灰",
      "compress_level=9" in _c.toolTip()
      and "Average" in _c.toolTip()
      and "不保证更小" in _c.toolTip()
      and "置灰" in _c.toolTip())
check("PNG 未启用 optimize 时压缩等级可用",
      w.effort_combo.isEnabled() and w.effort_label.isEnabled()
      and not w.effort_combo.toolTip())
w.effort_combo.setCurrentText("9")
_pump()
check("PNG advanced 携带 compress_level=9",
      w._collect_advanced("lossless").get("compress_level") == 9)
_c.setChecked(True)
_pump()
check("PNG advanced 携带 optimize=True 且压缩等级置灰",
      w._collect_advanced("lossless").get("optimize") is True
      and not w.effort_combo.isEnabled()
      and not w.effort_label.isEnabled()
      and "compress_level=9" in w.effort_combo.toolTip())
_c.setChecked(False)
_pump()
check("PNG 取消 optimize 后压缩等级恢复可用且提示清空",
      w.effort_combo.isEnabled() and w.effort_label.isEnabled()
      and not w.effort_combo.toolTip())

w.format_combo.setCurrentText("BMP (*.bmp)")
_pump()
check("BMP 仅无损且无速度控件/质量",
      w.lossless_radio.isEnabled() and not w.lossy_radio.isEnabled()
      and not w.effort_combo.isEnabled() and not w.quality_spin.isEnabled()
      and w.effort_label.text() == "速度/质量权衡：")
check("BMP 无高级参数且重置禁用",
      not w._format_adv_widgets["bmp"] and not w.reset_adv_button.isEnabled())

w.format_combo.setCurrentText("JPEG XL (*.jxl)")
_pump()
check("JXL 三种模式 / effort / 质量均可用",
      w.lossy_radio.isEnabled() and w.lossless_radio.isEnabled()
      and w.lossless_jpeg_radio.isEnabled() and w.effort_combo.isEnabled()
      and w.quality_spin.isEnabled()
      and "速度/质量权衡 (--effort)" in w.effort_label.text())
w.lossless_radio.setChecked(True)
_pump()
check("JXL 无损仍可调 effort", w.effort_combo.isEnabled())
check("JXL 无损禁用质量", not w.quality_spin.isEnabled())
check("JXL 无损禁用仅损参数 distance",
      not w._adv_widgets["distance"][0].isEnabled())
check("JXL advanced 不混入非 JXL 速度参数",
      "method" not in w._collect_advanced("lossless")
      and "speed" not in w._collect_advanced("lossless")
      and "compress_level" not in w._collect_advanced("lossless"))

# ---------------------------------------------------------------------------
# 5) 高级参数面板随格式切换，且各格式记忆自己的编码模式
# ---------------------------------------------------------------------------
w.format_combo.setCurrentText("JPEG (*.jpg)")
_pump()
check("仅 JPG 高级参数面板显示",
      not w._adv_panels["jpg"].isHidden()
      and all(w._adv_panels[f].isHidden() for f in w._adv_panels if f != "jpg"))
w.format_combo.setCurrentText("AVIF (*.avif)")
_pump()
w.lossless_radio.setChecked(True)
w.format_combo.setCurrentText("JPEG XL (*.jxl)")
_pump()
check("切回 JXL 恢复此前选择的无损模式",
      w._current_encode_mode() == "lossless")

# ---------------------------------------------------------------------------
# 6) 各格式高级参数与速度取值独立持久化
# ---------------------------------------------------------------------------
clear_jxl_group()

# JPG 高级参数
w.format_combo.setCurrentText("JPEG (*.jpg)")
_pump()
_c, _v, _ = w._adv_widgets["progressive_level"]
_c.setChecked(True)
_v.setValue(1)
_c, _v, _ = w._adv_widgets["xyb"]
_c.setChecked(True)

# WebP 有损：速度 5 + preset/目标文件大小/sharpness
w.format_combo.setCurrentText("WebP (*.webp)")
_pump()
if w._current_encode_mode() != "lossy":
    w.lossy_radio.setChecked(True)
    _pump()
w.effort_combo.setCurrentText("5")
_c, _v, _ = w._adv_widgets["preset"]
_c.setChecked(True)
_v.setCurrentIndex(_v.findData("photo"))
w.target_size_spin.setValue(256)
_c, _v, _ = w._adv_widgets["sharpness"]
_c.setChecked(True)
_v.setValue(4)
# WebP 无损：速度 3
w.lossless_radio.setChecked(True)
_pump()
w.effort_combo.setCurrentText("3")

# AVIF：速度 2 + 位深 12-bit
w.format_combo.setCurrentText("AVIF (*.avif)")
_pump()
w.effort_combo.setCurrentText("2")
w.avif_depth_combo.setCurrentText("12-bit")

# PNG：速度 9 + optimize
w.format_combo.setCurrentText("PNG (*.png)")
_pump()
w.effort_combo.setCurrentText("9")
_c, _v, _ = w._adv_widgets["optimize"]
_c.setChecked(True)

# JXL：速度 8
w.format_combo.setCurrentText("JPEG XL (*.jxl)")
_pump()
w.effort_combo.setCurrentText("8")
w._save_jxl_output()

w2 = fresh_window()
w2.format_combo.setCurrentText("JPEG (*.jpg)")
_pump()
check("持久化：JPG 高级参数恢复",
      w2._adv_widgets["progressive_level"][0].isChecked()
      and w2._adv_widgets["progressive_level"][1].value() == 1
      and w2._adv_widgets["xyb"][0].isChecked())
w2.format_combo.setCurrentText("WebP (*.webp)")
_pump()
check("持久化：WebP 有损 -m 恢复为 5",
      w2.effort_combo.currentText() == "5")
check("持久化：WebP 高级参数值恢复",
      w2._adv_widgets["preset"][0].isChecked()
      and w2._adv_widgets["preset"][1].currentData() == "photo"
      and w2.target_size_spin.value() == 256
      and w2._adv_widgets["sharpness"][0].isChecked()
      and w2._adv_widgets["sharpness"][1].value() == 4)
w2.lossless_radio.setChecked(True)
_pump()
check("持久化：WebP 无损 -m 恢复为 3", w2.effort_combo.currentText() == "3")
w2.format_combo.setCurrentText("AVIF (*.avif)")
_pump()
check("持久化：AVIF 编码速度恢复为 2 且位深 12-bit",
      w2.effort_combo.currentText() == "2"
      and w2.avif_depth_combo.currentText() == "12-bit")
w2.lossy_radio.setChecked(True)
_pump()
w2.format_combo.setCurrentText("PNG (*.png)")
_pump()
check("持久化：PNG compress_level 恢复为 9 且 optimize 勾选（等级置灰）",
      w2.effort_combo.currentText() == "9"
      and w2._adv_widgets["optimize"][0].isChecked()
      and not w2.effort_combo.isEnabled())
w2.format_combo.setCurrentText("JPEG XL (*.jxl)")
_pump()
check("持久化：JXL effort 恢复为 8", w2.effort_combo.currentText() == "8")
clear_jxl_group()

# ---------------------------------------------------------------------------
# 7) 自定义命令：有外部命令的格式预填；PNG/BMP 不预填并提示占位符
# ---------------------------------------------------------------------------
w3 = fresh_window()
w3.format_combo.setCurrentText("PNG (*.png)")
_pump()
check("PNG 预览说明无外部编码命令",
      "Pillow" in w3.cmd_edit.text()
      and "cjpegli" not in w3.cmd_edit.text()
      and "cwebp" not in w3.cmd_edit.text()
      and "avifenc" not in w3.cmd_edit.text())
w3.custom_cmd_check.setChecked(True)
_pump()
check("PNG 勾选自定义命令：不预填、清空编辑框",
      w3.cmd_edit.text() == "" and not w3.cmd_edit.isReadOnly())
check("PNG 自定义命令：placeholder 提示占位符",
      "输入" in w3.cmd_edit.placeholderText()
      and "输出" in w3.cmd_edit.placeholderText())
check("PNG 自定义命令：编码控件整体禁用",
      not w3.format_combo.isEnabled() and not w3.lossless_radio.isEnabled()
      and not w3.effort_combo.isEnabled() and not w3.avif_depth_combo.isEnabled())
w3.custom_cmd_check.setChecked(False)
_pump()
check("PNG 取消自定义命令：恢复只读预览与占位符",
      w3.cmd_edit.isReadOnly() and w3.format_combo.isEnabled()
      and "Pillow" in w3.cmd_edit.text())

w3.format_combo.setCurrentText("JPEG (*.jpg)")
_pump()
_c, _v, _ = w3._adv_widgets["xyb"]
_c.setChecked(True)
_pump()
w3.custom_cmd_check.setChecked(True)
_pump()
check("JPG 勾选自定义命令：预填 cjpegli 且包含已选高级参数",
      "cjpegli" in w3.cmd_edit.text() and "--xyb" in w3.cmd_edit.text()
      and not w3.cmd_edit.isReadOnly())
w3.custom_cmd_check.setChecked(False)
_pump()
w3._reset_advanced()

w3.format_combo.setCurrentText("WebP (*.webp)")
_pump()
w3.custom_cmd_check.setChecked(True)
_pump()
check("WebP 勾选自定义命令：预填 cwebp 且包含 -m 4",
      "cwebp" in w3.cmd_edit.text() and "-m 4" in w3.cmd_edit.text()
      and not w3.cmd_edit.isReadOnly())
w3.custom_cmd_check.setChecked(False)
_pump()

# ---------------------------------------------------------------------------
# 8) worker 目标参数透传 advanced
# ---------------------------------------------------------------------------
wk = ConvertWorker([], [], out_fmt="webp", quality=80,
                   advanced={"method": 5, "preset": "photo",
                             "sharpness": 3, "target_size_kb": 128})
check("worker._target_opts 透传 non-JXL advanced",
      wk._target_opts().get("advanced") == {
          "method": 5, "preset": "photo",
          "sharpness": 3, "target_size_kb": 128})
wkj = ConvertWorker([], [], out_fmt="jxl", advanced={"distance": 2.0})
check("worker._target_opts 不为 JXL 承载 advanced",
      wkj._target_opts().get("advanced") == {})

# ---------------------------------------------------------------------------
# 9) 后端 build_args & pipeline 透传
# ---------------------------------------------------------------------------
check("cjpegli build_args 支持 --xyb/--std_quant/--noadaptive_quantization",
      all(f in jpegli_cli.build_args(
          "in.png", "out.jpg", quality=80, xyb=True, std_quant=True,
          noadaptive_quantization=True)
          for f in ("--xyb", "--std_quant", "--noadaptive_quantization")))
check("cjpegli --fixed_code 强制 -p 0",
      jpegli_cli.build_args("in.png", "out.jpg", quality=80,
                            progressive=2, fixed_code=True)
      == ["cjpegli", "in.png", "out.jpg", "--quiet", "-q", "80",
          "--fixed_code", "-p", "0"])
check("cwebp build_args 支持 -sharpness 与 -size(KB→字节)",
      "-sharpness 5" in " ".join(webp_cli.build_args(
          "in.png", "out.webp", quality=80, sharpness=5,
          target_size_kb=128))
      and "-size 131072" in " ".join(webp_cli.build_args(
          "in.png", "out.webp", quality=80, target_size_kb=128)))
check("cwebp 目标大小模式不带多余 -q，普通有损仍带 -q",
      "-q" not in webp_cli.build_args(
          "in.png", "out.webp", quality=80, target_size_kb=128)
      and "-q" in webp_cli.build_args("in.png", "out.webp", quality=80))
check("cwebp 无损 build_args 仍为 -m 6 -q 75 且忽略 -size",
      "-lossless -m 6 -q 75" in " ".join(webp_cli.build_args(
          "in.png", "out.webp", lossless=True, target_size_kb=128))
      and "-size" not in " ".join(webp_cli.build_args(
          "in.png", "out.webp", lossless=True, target_size_kb=128)))

from PIL import Image  # noqa: E402

td = tempfile.mkdtemp(prefix="libjxl_fmtctl_")
src_png = os.path.join(td, "src.png")
Image.new("RGB", (8, 8), (10, 20, 30)).save(src_png)

opts = pipeline._target_options(None, {
    "quality": 77, "lossless": False, "avif_depth": 10, "priority": "normal",
    "advanced": {"chroma_subsampling": "444", "progressive_level": 1,
                 "fixed_code": True, "xyb": True, "std_quant": True,
                 "noadaptive_quantization": True},
})
with mock.patch.object(jpegli_cli, "find_tool", return_value="cjpegli"), \
        mock.patch.object(jpegli_cli, "encode",
                          return_value=(True, "ok", "[JPEGLI, q77]")) as enc:
    res = pipeline._encode_prepared_png(
        src_png, os.path.join(td, "out.jpg"), "jpg", opts)
    kw = enc.call_args.kwargs
check("pipeline → cjpegli 收到 advanced 参数",
      res.ok and kw.get("subsampling") == "444"
      and kw.get("progressive") == 1 and kw.get("fixed_code") is True
      and kw.get("xyb") is True and kw.get("std_quant") is True
      and kw.get("noadaptive_quantization") is True, repr(kw))

opts_w = pipeline._target_options(None, {
    "quality": 55, "lossless": False, "priority": "normal",
    "advanced": {"preset": "photo", "method": 5,
                 "alpha_q": 80, "sharp_yuv": True, "filter_strength": 40,
                 "sharpness": 3, "target_size_kb": 128, "exact": False},
})
with mock.patch.object(webp_cli, "find_tool", return_value="cwebp"), \
        mock.patch.object(webp_cli, "encode",
                          return_value=(True, "ok", "[WebP, q55]")) as enc:
    res = pipeline._encode_prepared_png(
        src_png, os.path.join(td, "out.webp"), "webp", opts_w)
    kw = enc.call_args.kwargs
check("pipeline → cwebp 收到 advanced 参数",
      res.ok and kw.get("preset") == "photo" and kw.get("method") == 5
      and kw.get("metadata") == "icc" and kw.get("alpha_q") == 80
      and kw.get("sharp_yuv") is True and kw.get("filter_strength") == 40
      and kw.get("sharpness") == 3 and kw.get("target_size_kb") == 128
      and kw.get("exact") is False,
      repr(kw))
opts_wl = pipeline._target_options(None, {
    "quality": 60, "lossless": True, "priority": "normal",
    "advanced": {"method": 6, "exact": True},
})
check("pipeline → cwebp 无损压缩强度与 -exact 透传",
      opts_wl["quality"] == 60 and opts_wl["lossless"] is True
      and opts_wl["advanced"].get("exact") is True)
check("cwebp 无损 build_args 按 quality 生成 -q 且按 exact 决定 -exact",
      "-lossless -m 6 -q 60 -exact" in " ".join(webp_cli.build_args(
          "in.png", "out.webp", lossless=True, quality=60, exact=True))
      and "-lossless -m 6 -q 60 -exact" not in " ".join(webp_cli.build_args(
          "in.png", "out.webp", lossless=True, quality=60, exact=False))
      and "-q 60" in " ".join(webp_cli.build_args(
          "in.png", "out.webp", lossless=True, quality=60, exact=False)))

opts_a = pipeline._target_options(None, {
    "quality": 60, "lossless": False, "avif_depth": 10, "priority": "normal",
    "advanced": {"speed": 3, "subsampling": "444",
                 "yuv_range": "full", "progressive": True},
})
with mock.patch.object(avif_cli, "find_tool", return_value="avifenc"), \
        mock.patch.object(avif_cli, "encode",
                          return_value=(True, "ok", "[AVIF, q60, 10bit]")) as enc:
    res = pipeline._encode_prepared_png(
        src_png, os.path.join(td, "out.avif"), "avif", opts_a)
    kw = enc.call_args.kwargs
check("pipeline → avifenc 收到 advanced 参数",
      res.ok and kw.get("speed") == 3 and kw.get("subsampling") == "444"
      and kw.get("yuv_range") == "full" and kw.get("progressive") is True,
      repr(kw))

check("PNG 压缩参数映射到 Pillow kwargs",
      pipeline._png_save_kwargs(
          {"advanced": {"compress_level": 9, "optimize": True}})
      == {"compress_level": 9, "optimize": True})

orig_save = Image.Image.save
_saved = []


def _capture_save(self, fp, format=None, **params):
    _saved.append((format, dict(params)))
    if format:
        return orig_save(self, fp, format=format, **params)
    return orig_save(self, fp, **params)


with mock.patch.object(Image.Image, "save", _capture_save):
    res = pipeline.encode_source(
        src_png, os.path.join(td, "out.png"), [],
        target_opts={"advanced": {"compress_level": 9, "optimize": True}})
check("pipeline → PNG 保存收到 compress_level/optimize",
      res.ok and any(fmt == "PNG" and params.get("compress_level") == 9
                     and params.get("optimize") is True
                     for fmt, params in _saved),
      repr(_saved))

# ---------------------------------------------------------------------------
# 10) 条件显隐：AVIF 位深位置、JPG 无损重编码仅 JXL 可见、
#     不支持压缩级别的格式隐藏、WebP 目标文件大小模式持久化恢复
# ---------------------------------------------------------------------------
wv = fresh_window()
_avif_gb = wv.avif_depth_combo.parentWidget()
while _avif_gb is not None and not isinstance(_avif_gb, QGroupBox):
    _avif_gb = _avif_gb.parentWidget()
check("AVIF 位深位于「AVIF 编码」分组框内",
      _avif_gb is not None and _avif_gb.title() == "AVIF 编码")
_webp_gbs = wv._adv_panels["webp"].findChildren(QGroupBox)
check("WebP 高级参数合并为左侧单个「WebP 编码」框（含 -exact，已删「WebP 质量」框）",
      [g.title() for g in _webp_gbs] == ["WebP 编码"]
      and len(_webp_gbs[0].findChildren(QCheckBox)) == 6)

_vis = {}
for _n in ("JPEG XL (*.jxl)", "PNG (*.png)", "JPEG (*.jpg)",
           "WebP (*.webp)", "AVIF (*.avif)", "BMP (*.bmp)"):
    wv.format_combo.setCurrentText(_n)
    _pump()
    _vis[_n] = (wv.lossless_jpeg_radio.isHidden(),
                wv.effort_combo.isHidden(),
                wv.target_size_radio.isHidden())
check("JPG 无损重编码仅 JXL 输出显示",
      not _vis["JPEG XL (*.jxl)"][0]
      and all(_vis[n][0] for n in _vis if n != "JPEG XL (*.jxl)"))
check("不支持压缩级别的 JPG/BMP 隐藏压缩级别控件",
      _vis["JPEG (*.jpg)"][1] and _vis["BMP (*.bmp)"][1]
      and all(not _vis[n][1] for n in _vis
              if n not in ("JPEG (*.jpg)", "BMP (*.bmp)")))
check("目标文件大小单选仅 WebP 显示",
      not _vis["WebP (*.webp)"][2]
      and all(_vis[n][2] for n in _vis if n != "WebP (*.webp)"))

wv.format_combo.setCurrentText("WebP (*.webp)")
_pump()
wv.target_size_radio.setChecked(True)
wv.target_size_spin.setValue(333)
_pump()
wv._save_jxl_output()
wv2 = fresh_window()
check("WebP 目标文件大小模式与数值持久化恢复",
      wv2.format_combo.currentText() == "WebP (*.webp)"
      and wv2._current_encode_mode() == "target_size"
      and wv2.target_size_spin.value() == 333
      and wv2.quality_slider.isHidden()
      and not wv2.target_size_spin.isHidden()
      and "-size 340992" in wv2.cmd_edit.text())

wv2.input_files = [src_png]
wv2._on_convert()
_chk = getattr(wv2, "_convert_worker", None)
check("WebP 目标文件大小模式转换不误判为 lossless_jpeg 且携带 target_size_kb",
      _chk is not None and not _chk.lossless_jpeg
      and _chk._target_opts().get("advanced", {}).get("target_size_kb") == 333)

wv2.lossless_radio.setChecked(True)
wv2.quality_spin.setValue(60)
wv2._adv_widgets["exact"][0].setChecked(False)
_pump()
wv2._save_jxl_output()
wv3 = fresh_window()
check("WebP 无损压缩强度与 -exact 取消勾选持久化恢复",
      wv3.format_combo.currentText() == "WebP (*.webp)"
      and wv3._current_encode_mode() == "lossless"
      and wv3.quality_spin.value() == 60
      and "无损压缩强度" in wv3.quality_label.text()
      and wv3.quality_spin.isEnabled()
      and wv3._adv_widgets["exact"][0].isChecked() is False
      and "-lossless -m 6 -q 60" in wv3.cmd_edit.text()
      and "-exact" not in wv3.cmd_edit.text())
wv3.input_files = [src_png]
wv3._on_convert()
_chk3 = getattr(wv3, "_convert_worker", None)
check("WebP 无损转换把无损压缩强度传给 cwebp 并尊重 -exact 关闭",
      _chk3 is not None and _chk3._target_opts().get("quality") == 60
      and _chk3._target_opts().get("lossless") is True
      and _chk3._target_opts().get("advanced", {}).get("exact") is False)

# 回收测试启动的后台转换线程，避免解释器退出时线程池报 RuntimeError。
for _win in (wv2, wv3):
    _cw = getattr(_win, "_convert_worker", None)
    if _cw is not None and _cw.isRunning():
        _cw.request_stop()
        _cw.wait(5000)

print("\nTOTAL %d, FAIL %d" % (total, len(failures)))
sys.exit(1 if failures else 0)
