# -*- coding: utf-8 -*-
"""回归测试：--container 显式开关、压缩级别行右对齐排版、
以及大一统「保留元数据 / 保留颜色配置」开关（UI + pipeline + 后端参数）。

覆盖：
  * --container 默认勾选并始终显式传 --container=1/0；_collect_advanced 不重复携带；
  * 速度/质量（压缩级别）与模式单选同行右对齐（stretch + 标签 + 下拉），且
    代理下拉框的最小尺寸不小于内部自绘控件，杜绝右侧被裁；
  * 保留元数据/保留颜色配置两个复选框：默认勾选、按格式能力禁用并改提示、
    预览命令随开关变化（WebP -metadata / AVIF --ignore-* / JXL -x strip=*）、
    持久化恢复；
  * pipeline：PNG/JPG/WebP 保留与剥离 ICC/EXIF/XMP（含 Pillow 回退、cjpegli
    注入/剥离与 cwebp 输出后按 RIFF 手工注入 EXIF/XMP）；JXL 编码 strip /
    allow_jpeg_reconstruction；JXL 源解码直出时的 PNG/JPEG 剥离；PNG 块级
    无损剥离；
  * 后端 build_args：jxl container/strip/allow_jpeg_reconstruction，
    avif --ignore-exif/xmp/icc。
"""
import io
import os
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QCoreApplication, QSettings

QSettings.setDefaultFormat(QSettings.IniFormat)
QCoreApplication.setOrganizationName("JxlForge")
QCoreApplication.setApplicationName("JxlForge-Converter-test-metadata-unified")
_SETTINGS_DIR = tempfile.mkdtemp(prefix="libjxl_test_metauni_")
QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, _SETTINGS_DIR)

from PIL import Image, PngImagePlugin  # noqa: E402

from jxlforge import pipeline, converter  # noqa: E402
from jxlforge.backends import avif_cli, jpegli_cli, jxl_cli, webp_cli  # noqa: E402
from jxlforge.main_window import MainWindow  # noqa: E402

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


def _pump():
    for _ in range(2):
        QApplication.instance().processEvents()


def fresh_window():
    w = MainWindow()
    w._env_refreshed = True
    return w


def clear_settings():
    s = QSettings()
    s.beginGroup("jxl_output")
    s.remove("")
    s.endGroup()


def select_format(w, target):
    for i in range(w.format_combo.count()):
        w.format_combo.setCurrentIndex(i)
        _pump()
        if w._current_output_format() == target:
            return True
    return False


clear_settings()
w = fresh_window()
select_format(w, "jxl")

# ---------------------------------------------------------------------------
# 1) --container：默认勾选，始终显式传 --container=1 / --container=0
# ---------------------------------------------------------------------------
_container_cb = w._adv_widgets["container"][0]
check("--container 默认勾选（启用容器）", _container_cb.isChecked())
check("默认命令预览显式包含 --container=1",
      "--container=1" in w.cmd_edit.text(), w.cmd_edit.text())

_collected = w._collect_advanced("lossy")
check("_collect_advanced 不转发 container（由编码路径显式取值）",
      "container" not in _collected, repr(_collected))

_container_cb.setChecked(False)
_pump()
check("取消勾选容器后命令预览显式包含 --container=0",
      "--container=0" in w.cmd_edit.text()
      and "--container=1" not in w.cmd_edit.text(), w.cmd_edit.text())
check("JXL 容器当前值方法返回 0", w._current_jxl_container() == 0)
_container_cb.setChecked(True)
_pump()
check("重新勾选容器后恢复 --container=1",
      w._current_jxl_container() == 1
      and "--container=1" in w.cmd_edit.text())

# _reset_advanced 应把 container 复位为默认勾选
_container_cb.setChecked(False)
_pump()
w._reset_advanced()
_pump()
check("_reset_advanced 将 container 复位为勾选",
      w._adv_widgets["container"][0].isChecked()
      and "--container=1" in w.cmd_edit.text())

# ---------------------------------------------------------------------------
# 2) 压缩级别（速度/质量权衡）与模式单选同行右对齐，且下拉框不再被代理裁切
# ---------------------------------------------------------------------------
_g = w.effort_combo.parentWidget()
_lay = _g.layout()
_row = None
for _i in range(_lay.count()):
    _sub = _lay.itemAt(_i).layout()
    if _sub is not None and _sub.indexOf(w.effort_combo) >= 0:
        _row = _sub
        break
check("压缩级别与模式单选同一行（不拆独立行）",
      _row is not None and _row.indexOf(w.lossy_radio) >= 0
      and _row.indexOf(w.lossless_radio) >= 0
      and _row.indexOf(w.lossless_jpeg_radio) >= 0
      and _row.indexOf(w.effort_label) >= 0,
      "" if _row is None else
      [type(_row.itemAt(i).widget()).__name__ if _row.itemAt(i).widget()
       else "stretch" for i in range(_row.count())])
check("同一行顺序 = 单选 + 弹簧 + 标签 + 下拉（右侧对齐）",
      _row is not None
      and _row.indexOf(w.effort_label) == _row.indexOf(w.effort_combo) - 1
      and any(_row.itemAt(i).spacerItem() is not None
              for i in range(_row.indexOf(w.effort_label))),
      "" if _row is None else
      [_row.indexOf(w.lossy_radio), _row.indexOf(w.effort_label),
       _row.indexOf(w.effort_combo)])
_cb = w.effort_combo
check("下拉框不再设超出 sizeHint 的硬最小宽度（避免代理按 sizeHint 布局后裁掉右边框）",
      _cb._active.minimumWidth() == 0
      and _cb.sizeHint().width() >= _cb._active.sizeHint().width()
      and _cb.minimumSizeHint().width() >= _cb._active.minimumSizeHint().width(),
      "%s %s activeMin=%s activeHint=%s" % (
          _cb.sizeHint(), _cb.minimumSizeHint(),
          _cb._active.minimumWidth(), _cb._active.sizeHint()))

# ---------------------------------------------------------------------------
# 3) 大一统「保留元数据 / 保留颜色配置」：默认值与按格式禁用
# ---------------------------------------------------------------------------
check("保留元数据/保留颜色配置默认勾选",
      w.keep_metadata_check.isChecked() and w.keep_icc_check.isChecked())

_caps_expect = {
    "jxl": (True, True),
    "png": (True, True),
    "jpg": (True, True),
    "webp": (True, True),
    "avif": (True, True),
    "bmp": (False, False),
}
for _fmt, (_meta_on, _icc_on) in _caps_expect.items():
    select_format(w, _fmt)
    check("格式 %s 开关可用性（元数据=%s, 颜色配置=%s）" % (_fmt, _meta_on, _icc_on),
          w.keep_metadata_check.isEnabled() is _meta_on
          and w.keep_icc_check.isEnabled() is _icc_on)
    if not _meta_on:
        check("格式 %s 元数据不支持提示说明原因" % _fmt,
              "不支持" in w.keep_metadata_check.toolTip())
    if not _icc_on:
        check("格式 %s 颜色配置不支持提示说明原因" % _fmt,
              "不支持" in w.keep_icc_check.toolTip())

# 自定义命令整体置灰时应一并禁用两个开关
select_format(w, "jxl")
w.custom_cmd_check.setChecked(True)
_pump()
check("自定义命令勾选后两个总开关一并置灰",
      not w.keep_metadata_check.isEnabled()
      and not w.keep_icc_check.isEnabled())
w.custom_cmd_check.setChecked(False)
_pump()
check("取消自定义命令后两个总开关恢复可用",
      w.keep_metadata_check.isEnabled() and w.keep_icc_check.isEnabled())

# ---------------------------------------------------------------------------
# 4) 预览命令随开关变化
# ---------------------------------------------------------------------------
select_format(w, "webp")
check("WebP 默认 -metadata icc（cwebp 仅支持保留颜色配置）",
      "-metadata icc" in w.cmd_edit.text(), w.cmd_edit.text())
w.keep_icc_check.setChecked(False)
_pump()
check("WebP 关闭颜色配置后 -metadata none",
      "-metadata none" in w.cmd_edit.text(), w.cmd_edit.text())
w.keep_icc_check.setChecked(True)
w.keep_metadata_check.setChecked(False)
_pump()
check("WebP 元数据开关不影响 -metadata（仍为 icc）",
      "-metadata icc" in w.cmd_edit.text(), w.cmd_edit.text())
w.keep_metadata_check.setChecked(True)

select_format(w, "avif")
check("AVIF 默认无 --ignore-* 参数",
      "--ignore-" not in w.cmd_edit.text(), w.cmd_edit.text())
w.keep_metadata_check.setChecked(False)
_pump()
check("AVIF 关闭元数据预览含 --ignore-exif 与 --ignore-xmp",
      "--ignore-exif" in w.cmd_edit.text()
      and "--ignore-xmp" in w.cmd_edit.text(), w.cmd_edit.text())
w.keep_metadata_check.setChecked(True)
w.keep_icc_check.setChecked(False)
_pump()
check("AVIF 关闭颜色配置预览含 --ignore-icc",
      "--ignore-icc" in w.cmd_edit.text(), w.cmd_edit.text())
w.keep_icc_check.setChecked(True)

select_format(w, "jxl")
w.keep_metadata_check.setChecked(False)
_pump()
check("JXL 关闭元数据预览含 -x strip=exif -x strip=xmp 且保留 --container=1",
      "-x strip=exif -x strip=xmp" in w.cmd_edit.text()
      and "--container=1" in w.cmd_edit.text(), w.cmd_edit.text())
w.lossless_jpeg_radio.setChecked(True)
_pump()
check("JXL 无损 JPEG 重编码关闭元数据时附 --allow_jpeg_reconstruction=0",
      "--allow_jpeg_reconstruction=0" in w.cmd_edit.text(),
      w.cmd_edit.text())
w.lossy_radio.setChecked(True)
w.keep_metadata_check.setChecked(True)
_pump()

# ---------------------------------------------------------------------------
# 5) 持久化：两个开关 + container 状态可恢复
# ---------------------------------------------------------------------------
w.keep_metadata_check.setChecked(False)
w.keep_icc_check.setChecked(False)
w._adv_widgets["container"][0].setChecked(False)
_pump()
w._save_jxl_output()
w2 = fresh_window()
select_format(w2, "jxl")
check("持久化恢复：保留元数据/颜色配置为未勾选",
      not w2.keep_metadata_check.isChecked()
      and not w2.keep_icc_check.isChecked())
check("持久化恢复：container 未勾选且预览为 --container=0",
      not w2._adv_widgets["container"][0].isChecked()
      and "--container=0" in (w2.cmd_edit.text() or ""),
      w2.cmd_edit.text())
check("持久化恢复：JXL 预览含 strip 参数",
      "-x strip=exif" in w2.cmd_edit.text(), w2.cmd_edit.text())
# 恢复默认并清理，避免影响后续测试
w2.keep_metadata_check.setChecked(True)
w2.keep_icc_check.setChecked(True)
w2._adv_widgets["container"][0].setChecked(True)
_pump()
w2._save_jxl_output()
clear_settings()

# ---------------------------------------------------------------------------
# 6) pipeline：元数据辅助函数 / PNG 块剥离 / 各格式真实文件写入
# ---------------------------------------------------------------------------
td = tempfile.mkdtemp(prefix="libjxl_metauni_")
_ICC = b"FAKE-ICC-PROFILE-BYTES"
_XMP = ("<x:xmpmeta xmlns:x='adobe:ns:meta/' "
        "xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'>"
        "<rdf:RDF/></x:xmpmeta>")


def _exif_bytes(make="MetaTest"):
    ex = Image.Exif()
    ex[271] = make
    return ex.tobytes()


def make_meta_png(path, icc=True, exif=True, xmp=True):
    im = Image.new("RGB", (16, 16), (12, 34, 56))
    pi = PngImagePlugin.PngInfo()
    if xmp:
        pi.add_itxt("XML:com.adobe.xmp", _XMP)
    kw = {"pnginfo": pi}
    if icc:
        kw["icc_profile"] = _ICC
    if exif:
        kw["exif"] = _exif_bytes()
    im.save(path, "PNG", **kw)


def read_meta(path):
    with Image.open(path) as im:
        m = pipeline._meta_from_info(im.info)
    return {k: bool(v) for k, v in m.items()}


src_png = os.path.join(td, "src.png")
make_meta_png(src_png)
check("测试源 PNG 同时具备 ICC/EXIF/XMP",
      read_meta(src_png) == {"icc": True, "exif": True, "xmp": True},
      repr(read_meta(src_png)))

for idx, (kw, exp) in enumerate([
    ({}, {"icc": True, "exif": True, "xmp": True}),
    ({"keep_icc": False}, {"icc": False, "exif": True, "xmp": True}),
    ({"keep_metadata": False}, {"icc": True, "exif": False, "xmp": False}),
    ({"keep_icc": False, "keep_metadata": False},
     {"icc": False, "exif": False, "xmp": False}),
]):
    out = os.path.join(td, "png_%d.png" % idx)
    r = pipeline.encode_source(src_png, out, [], target_opts=kw)
    check("PNG 输出元数据开关 %s" % kw,
          r.ok and read_meta(out) == exp,
          "%s %s" % (r, read_meta(out)))

# PNG 块级无损剥离（覆盖 iCCP / eXIf / iTXt XMP / Raw profile 文本块）
_strip_png = os.path.join(td, "raw_profile.png")
_im = Image.new("RGB", (8, 8), (200, 100, 50))
_pi = PngImagePlugin.PngInfo()
_pi.add_itxt("XML:com.adobe.xmp", _XMP)
_pi.add_text("Raw profile type exif",
             "exif\n42\n" + "00" * 42)
_im.save(_strip_png, "PNG", pnginfo=_pi, icc_profile=_ICC,
         exif=_exif_bytes())
_before = Image.open(_strip_png).convert("RGB").getpixel((0, 0))
_before_info = {k: True for k in Image.open(_strip_png).info
                if k in ("icc_profile", "exif", "xmp", "XML:com.adobe.xmp")
                or "raw profile" in str(k).lower()}
pipeline._strip_png_metadata(_strip_png, strip_icc=True, strip_metadata=True)
_after_im = Image.open(_strip_png)
_after_info = {k: True for k in _after_im.info
               if k in ("icc_profile", "exif", "xmp", "XML:com.adobe.xmp")
               or "raw profile" in str(k).lower()}
check("PNG 块级剥离清除 ICC/EXIF/XMP/Raw profile 且像素不变",
      bool(_before_info) and _after_info == {}
      and _after_im.convert("RGB").getpixel((0, 0)) == _before,
      "%s -> %s" % (_before_info, _after_info))

# JPEG：cjpegli 路径（注入 ICC/EXIF/XMP，关闭时剥离）
def _fake_cjpegli(png_path, out_path, **kw):
    Image.open(png_path).convert("RGB").save(out_path, "JPEG", quality=90)
    return True, "ok", "[JPEGLI, q90]"


for idx, (kw, exp) in enumerate([
    ({}, {"icc": True, "exif": True, "xmp": True}),
    ({"keep_icc": False}, {"icc": False, "exif": True, "xmp": True}),
    ({"keep_metadata": False}, {"icc": True, "exif": False, "xmp": False}),
    ({"keep_icc": False, "keep_metadata": False},
     {"icc": False, "exif": False, "xmp": False}),
]):
    out = os.path.join(td, "jpegli_%d.jpg" % idx)
    with mock.patch.object(jpegli_cli, "find_tool", return_value="cjpegli"), \
            mock.patch.object(jpegli_cli, "encode", side_effect=_fake_cjpegli):
        r = pipeline.encode_source(src_png, out, [], target_opts=kw)
    check("JPEG(cjpegli) 输出元数据开关 %s" % kw,
          r.ok and r.tag == "[JPEGLI, q90]" and read_meta(out) == exp,
          "%s %s" % (r, read_meta(out)))

# JPEG：Pillow 回退路径
for idx, (kw, exp) in enumerate([
    ({}, {"icc": True, "exif": True, "xmp": True}),
    ({"keep_icc": False}, {"icc": False, "exif": True, "xmp": True}),
    ({"keep_metadata": False}, {"icc": True, "exif": False, "xmp": False}),
]):
    out = os.path.join(td, "jpeg_pil_%d.jpg" % idx)
    with mock.patch.object(jpegli_cli, "find_tool", return_value=None):
        r = pipeline.encode_source(src_png, out, [], target_opts=kw)
    check("JPEG(Pillow 回退) 元数据开关 %s" % kw,
          r.ok and read_meta(out) == exp,
          "%s %s" % (r, read_meta(out)))

# WebP：cwebp 路径（-metadata 只按 ICC 推导；EXIF/XMP 由 pipeline 手工注入）
def _fake_cwebp(png_path, out_path, **kw):
    _calls.append((png_path, dict(kw)))
    # 模拟 Windows 版 cwebp：仅 -metadata icc/all 时写入 ICC，不写 EXIF/XMP
    with Image.open(png_path) as _src:
        _icc = (_src.info.get("icc_profile")
                if kw.get("metadata") in ("icc", "all") else None)
    _im = Image.open(png_path).convert("RGB")
    if _icc:
        _im.save(out_path, "WEBP", quality=90, icc_profile=_icc)
    else:
        _im.save(out_path, "WEBP", quality=90)
    return True, "ok", "[WebP, q90]"


_calls = []
for idx, (kw, mode, exp) in enumerate([
    ({}, "icc", {"icc": True, "exif": True, "xmp": True}),
    ({"keep_metadata": False}, "icc", {"icc": True, "exif": False, "xmp": False}),
    ({"keep_icc": False}, "none", {"icc": False, "exif": True, "xmp": True}),
    ({"keep_icc": False, "keep_metadata": False}, "none",
     {"icc": False, "exif": False, "xmp": False}),
]):
    _calls.clear()
    out = os.path.join(td, "cwebp_%d.webp" % idx)
    with mock.patch.object(webp_cli, "find_tool", return_value="cwebp"), \
            mock.patch.object(webp_cli, "encode", side_effect=_fake_cwebp):
        r = pipeline.encode_source(src_png, out, [], target_opts=kw)
    check("WebP `-metadata` 推导 %s → %s" % (kw, mode),
          r.ok and _calls and _calls[0][1].get("metadata") == mode,
          repr(_calls[0][1].get("metadata") if _calls else None))
    check("WebP cwebp 输出后按开关注入/剥离元数据 %s" % kw,
          r.ok and read_meta(out) == exp,
          "%s %s" % (r, read_meta(out)))

# WebP：Pillow 回退路径（直接写 ICC/EXIF/XMP）
for idx, (kw, exp) in enumerate([
    ({}, {"icc": True, "exif": True, "xmp": True}),
    ({"keep_metadata": False}, {"icc": True, "exif": False, "xmp": False}),
    ({"keep_icc": False}, {"icc": False, "exif": True, "xmp": True}),
    ({"keep_icc": False, "keep_metadata": False},
     {"icc": False, "exif": False, "xmp": False}),
]):
    out = os.path.join(td, "webp_pil_%d.webp" % idx)
    with mock.patch.object(webp_cli, "find_tool", return_value=None):
        r = pipeline.encode_source(src_png, out, [], target_opts=kw)
    check("WebP(Pillow 回退) 元数据开关 %s" % kw,
          r.ok and read_meta(out) == exp,
          "%s %s" % (r, read_meta(out)))

# WebP 手工注入：简单格式（无 VP8X）也能补建扩展头并保留像素
for _tag, _mode, _lossless in (("lossy", "RGB", False),
                               ("lossless_rgba", "RGBA", True)):
    _p = os.path.join(td, "webp_inject_%s.webp" % _tag)
    _color = (9, 8, 7, 6) if _mode == "RGBA" else (9, 8, 7)
    _im = Image.new(_mode, (13, 9), _color)
    _im.save(_p, "WEBP", quality=90, lossless=_lossless)
    _before_px = Image.open(_p).convert("RGBA").tobytes()
    pipeline._rewrite_webp_metadata(_p, exif=_exif_bytes("WInj"), xmp=_XMP)
    with Image.open(_p) as _r:
        _m = pipeline._meta_from_info(_r.info)
        _after_px = _r.convert("RGBA").tobytes()
        _size = _r.size
    _raw = open(_p, "rb").read()
    _flags = _raw[20] if _raw[12:16] == b"VP8X" else None
    check("WebP 简单格式注入 EXIF/XMP（%s）补建 VP8X 且像素不变" % _tag,
          bool(_m["exif"]) and bool(_m["xmp"])
          and _size == (13, 9) and _before_px == _after_px
          and _flags is not None
          and bool(_flags & 0x08) and bool(_flags & 0x04),
          "%s flags=%r" % (_m, _flags))

# AVIF：avifenc 路径（--ignore-* 透传 + 输入临时 PNG 清理）
_avif_calls = []


def _fake_avifenc(png_path, out_path, **kw):
    _avif_calls.append((png_path, dict(kw)))
    Image.open(png_path).convert("RGB").save(out_path, "PNG")
    return True, "ok", "[AVIF, q90]"


for idx, (kw, (ie, ix, ii)) in enumerate([
    ({}, (False, False, False)),
    ({"keep_metadata": False}, (True, True, False)),
    ({"keep_icc": False}, (False, False, True)),
]):
    _avif_calls.clear()
    out = os.path.join(td, "avif_%d.avif" % idx)
    with mock.patch.object(avif_cli, "find_tool", return_value="avifenc"), \
            mock.patch.object(avif_cli, "encode", side_effect=_fake_avifenc):
        r = pipeline.encode_source(src_png, out, [], target_opts=kw)
    ck = _avif_calls[0][1] if _avif_calls else {}
    check("AVIF --ignore-* 参数 %s" % kw,
          r.ok and ck.get("ignore_exif") is ie
          and ck.get("ignore_xmp") is ix and ck.get("ignore_icc") is ii,
          repr({k: ck.get(k) for k in
                ("ignore_exif", "ignore_xmp", "ignore_icc")}))

# ---------------------------------------------------------------------------
# 7) JXL 编码路径：strip / allow_jpeg_reconstruction / keep_icc 中转
# ---------------------------------------------------------------------------
_jxl_calls = []


def _fake_encode(src, dst, **kw):
    _jxl_calls.append((src, dict(kw)))
    return True, "ok", "[VarDCT, d1.000, effort: 4]"


out_jxl = os.path.join(td, "out.jxl")
with mock.patch.object(converter, "encode", side_effect=_fake_encode):
    _jxl_calls.clear()
    r = pipeline.encode_source(
        src_png, out_jxl, [],
        encode_kwargs={"effort": 4, "quality": 90, "container": 1},
        target_opts={})
check("JXL 默认保留元数据：不传 strip，container=1 显式传入",
      r.ok and _jxl_calls and "strip" not in _jxl_calls[0][1]
      and _jxl_calls[0][1].get("container") == 1,
      repr(_jxl_calls))

_jxl_calls.clear()
with mock.patch.object(converter, "encode", side_effect=_fake_encode):
    r = pipeline.encode_source(
        src_png, out_jxl, [],
        encode_kwargs={"effort": 4, "quality": 90, "container": 1},
        target_opts={"keep_metadata": False})
check("JXL 关闭元数据：strip=('exif','xmp') 传入 cjxl",
      r.ok and _jxl_calls
      and _jxl_calls[0][1].get("strip") == ("exif", "xmp")
      and _jxl_calls[0][1].get("container") == 1,
      repr(_jxl_calls))

check("JXL 无损 JPEG 重编码 + 关闭元数据附加 allow_jpeg_reconstruction=0",
      pipeline._jxl_encode_kwargs({"lossless_jpeg": True},
                                  {"keep_metadata": False})
      .get("allow_jpeg_reconstruction") == 0)

# keep_icc=False：经 Pillow 中转生成无 ICC 的临时 PNG 后再交给 cjxl
_kept_tmp = []
with mock.patch.object(converter, "encode", side_effect=_fake_encode):
    _jxl_calls.clear()
    r = pipeline.encode_source(
        src_png, out_jxl, _kept_tmp,
        encode_kwargs={"effort": 4, "container": 1},
        target_opts={"keep_icc": False})
_tmp_in = _jxl_calls[0][0] if _jxl_calls else ""
_tmp_meta = read_meta(_tmp_in) if _tmp_in and os.path.exists(_tmp_in) else {}
check("JXL 关闭颜色配置：中转 PNG 无 ICC 但保留 EXIF/XMP",
      r.ok and _jxl_calls and _tmp_meta == {
          "icc": False, "exif": True, "xmp": True},
      "%s %s" % (r, _tmp_meta))

# ---------------------------------------------------------------------------
# 8) JXL 源 → PNG / JPEG：直出与 repack 路径的元数据开关
# ---------------------------------------------------------------------------
def _fake_decode_to_png(src, out, **kw):
    make_meta_png(out)
    return True, "ok"


for idx, (kw, exp) in enumerate([
    ({}, {"icc": True, "exif": True, "xmp": True}),
    ({"keep_metadata": False}, {"icc": True, "exif": False, "xmp": False}),
    ({"keep_icc": False}, {"icc": False, "exif": True, "xmp": True}),
]):
    out = os.path.join(td, "jxl2png_%d.png" % idx)
    with mock.patch.object(converter, "decode", side_effect=_fake_decode_to_png):
        res = pipeline.convert_jxl_direct(
            os.path.join(td, "fake.jxl"), out, False, target_opts=kw)
    check("JXL→PNG（djxl 直出）元数据开关 %s" % kw,
          res.ok and res.path_taken == "djxl_decode"
          and read_meta(out) == exp,
          "%s %s" % (res, read_meta(out)))

# 带 PNG 压缩参数时走 Pillow repack，同样遵守开关
for idx, (kw, exp) in enumerate([
    ({"advanced": {"compress_level": 9}},
     {"icc": True, "exif": True, "xmp": True}),
    ({"advanced": {"compress_level": 9}, "keep_metadata": False},
     {"icc": True, "exif": False, "xmp": False}),
]):
    out = os.path.join(td, "jxl2png_repack_%d.png" % idx)
    with mock.patch.object(converter, "decode", side_effect=_fake_decode_to_png):
        res = pipeline.convert_jxl_direct(
            os.path.join(td, "fake.jxl"), out, False, target_opts=kw)
    check("JXL→PNG（压缩参数 repack）元数据开关 %s" % kw,
          res.ok and res.path_taken == "djxl_repack_png"
          and read_meta(out) == exp,
          "%s %s" % (res, read_meta(out)))


def _fake_decode_to_jpg(src, out, **kw):
    Image.open(src_png).convert("RGB").save(out, "JPEG", quality=92,
                                            icc_profile=_ICC,
                                            exif=_exif_bytes())
    return True, "ok"


for idx, (kw, exp) in enumerate([
    ({}, {"icc": True, "exif": True, "xmp": False}),
    ({"keep_metadata": False}, {"icc": True, "exif": False, "xmp": False}),
    ({"keep_icc": False}, {"icc": False, "exif": True, "xmp": False}),
]):
    out = os.path.join(td, "recon_%d.jpg" % idx)
    with mock.patch.object(converter, "is_lossless_jpeg_jxl", return_value=True), \
            mock.patch.object(converter, "decode", side_effect=_fake_decode_to_jpg):
        res = pipeline.convert_jxl_direct(
            os.path.join(td, "recon.jxl"), out, False, target_opts=kw)
    check("JXL→JPEG 无损重建路径元数据开关 %s" % kw,
          res.ok and res.path_taken == "djxl_recon_jpg"
          and read_meta(out) == exp,
          "%s %s" % (res, read_meta(out)))

# ---------------------------------------------------------------------------
# 9) 后端 build_args：jxl / avif 新参数
# ---------------------------------------------------------------------------
_jxl_args = jxl_cli.build_args(
    "in.png", "out.jxl", effort=4, container=0,
    strip=("exif", "xmp"), allow_jpeg_reconstruction=0)
check("jxl_cli.build_args 支持 --container=0 / -x strip=* / --allow_jpeg_reconstruction=0",
      "--container=0" in _jxl_args
      and "-x strip=exif" in " ".join(_jxl_args)
      and "-x strip=xmp" in " ".join(_jxl_args)
      and "--allow_jpeg_reconstruction=0" in _jxl_args, repr(_jxl_args))
check("jxl_cli.build_args 支持逗号分隔 strip 与 container=1",
      "-x strip=exif" in " ".join(jxl_cli.build_args(
          "in.png", "out.jxl", container=1, strip="exif,xmp"))
      and "--container=1" in jxl_cli.build_args(
          "in.png", "out.jxl", container=1))

_avif_default = avif_cli.build_args("in.png", "out.avif")
_avif_ignore = avif_cli.build_args(
    "in.png", "out.avif", ignore_exif=True, ignore_xmp=True, ignore_icc=True)
check("avif_cli.build_args 默认不含 --ignore-*",
      "--ignore-exif" not in _avif_default
      and "--ignore-xmp" not in _avif_default
      and "--ignore-icc" not in _avif_default)
check("avif_cli.build_args 支持 --ignore-exif/--ignore-xmp/--ignore-icc",
      "--ignore-exif" in _avif_ignore
      and "--ignore-xmp" in _avif_ignore
      and "--ignore-icc" in _avif_ignore, repr(_avif_ignore))

# converter.encode 透传 strip / allow_jpeg_reconstruction
with mock.patch.object(jxl_cli, "encode",
                       return_value=(True, "ok", "[tag]")) as _enc:
    converter.encode("a.png", "b.jxl", effort=3, container=0,
                     strip=("exif", "xmp"), allow_jpeg_reconstruction=0)
    _kw = _enc.call_args.kwargs
check("converter.encode 透传 strip / allow_jpeg_reconstruction / container",
      _kw.get("strip") == ("exif", "xmp")
      and _kw.get("allow_jpeg_reconstruction") == 0
      and _kw.get("container") == 0, repr(_kw))

print("\nTOTAL %d, FAIL %d" % (total, len(failures)))
sys.exit(1 if failures else 0)
