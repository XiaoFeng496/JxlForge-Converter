# -*- coding: utf-8 -*-
"""回归：预览缩放锯齿与拖动噪声闪烁（PreviewScroll 自绘视口）。

旧实现基于 QGraphicsView + QGraphicsPixmapItem(SmoothTransformation)：
1) 缩小完全靠 2×2 双线性、无面积平均 → 高分辨率图 fit 后 1px 棋盘格缩到 1/4
   仍保留 ~42 灰度标准差（严重锯齿/莫尔纹）；
2) 平移依赖 view 滚动，双线性采样相位随滚动逐像素变化 → 噪声图拖动时整幅图
   重新加权（实测相邻帧平均差 ~56 灰度），肉眼即“闪”；150% DPI 下步长 1.5
   设备像素更明显。

修复后的 PreviewScroll 自己按设备像素渲染：缩小用 QImage.scaled 平滑面积
平均并缓存在设备像素网格；平移只改整数设备像素偏移、1:1 拷贝显示位图；
放大/1:1 最近邻直绘源图（平移不变）。本测试在 DPR=1 与子进程 DPR=1.5
下都验证这两条不变量。
"""
import os
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QImage, QMouseEvent, QPixmap
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])

from jxlforge.main_window import PreviewScroll

fails = []


def check(cond, msg):
    if cond:
        print("PASS", msg)
    else:
        print("FAIL", msg)
        fails.append(msg)


def _checker_image(w, h):
    row_even = b"\xff\xff\xff\x00\x00\x00" * (w // 2)
    row_odd = b"\x00\x00\x00\xff\xff\xff" * (w // 2)
    data = b"".join(row_even if (y & 1) == 0 else row_odd for y in range(h))
    return QImage(data, w, h, w * 3, QImage.Format.Format_RGB888).copy()


def _noise_image(w, h):
    raw = os.urandom(w * h * 3)
    return QImage(raw, w, h, w * 3, QImage.Format.Format_RGB888).copy()


def _make_scroll(img, vw=600, vh=400):
    s = PreviewScroll(None)
    s.resize(vw, vh)
    s.set_pixmap(QPixmap.fromImage(img))
    s.show()
    for _ in range(5):
        app.processEvents()
    s.fit()
    for _ in range(3):
        app.processEvents()
    return s


def _drag(s, dx, dy):
    """对 PreviewScroll 发一轮真实左键拖拽（位移为逻辑像素）。"""
    p0 = QPointF(200, 150)
    p1 = QPointF(200 + dx, 150 + dy)
    lb = Qt.MouseButton.LeftButton
    nb = Qt.MouseButton.NoButton
    nm = Qt.KeyboardModifier.NoModifier
    QApplication.sendEvent(s, QMouseEvent(
        QEvent.Type.MouseButtonPress, p0, p0, lb, lb, nm))
    QApplication.sendEvent(s, QMouseEvent(
        QEvent.Type.MouseMove, p1, p1, nb, lb, nm))
    QApplication.sendEvent(s, QMouseEvent(
        QEvent.Type.MouseButtonRelease, p1, p1, lb, nb, nm))
    app.processEvents()


def _pan_stability(label, zoom_kind):
    noise = _noise_image(2400, 1600)
    s = _make_scroll(noise)
    if zoom_kind == "actual":
        s.zoom_to_actual()
    else:
        s.zoom(float(zoom_kind))
    app.processEvents()
    dpr = float(s.devicePixelRatioF())
    check(abs(s.transform().m11() * dpr - s._scale) < 1e-6,
          "%s: transform().m11() 与设备缩放一致" % label)
    dx = 4  # 逻辑像素；DPR 1.5 下 = 6 设备像素（整数），避免取整歧义
    shift = int(round(dx * dpr))
    a = s.grab().toImage()
    _drag(s, dx, 0)
    b = s.grab().toImage()
    off_tot = 0
    n = 0
    for y in range(30, a.height() - 30, 2):
        for x in range(30, a.width() - 30 - shift, 2):
            off_tot += abs(a.pixelColor(x, y).red()
                           - b.pixelColor(x + shift, y).red())
            n += 1
    mean_diff = off_tot / max(1, n)
    check(n > 100 and mean_diff == 0,
          "%s: 拖动 %d 逻辑像素后画面为精确 %d 设备像素平移（平均差 %.3f）"
          % (label, dx, shift, mean_diff))
    s.close()


def run_checks():
    dpr = float(app.primaryScreen().devicePixelRatio())
    print("devicePixelRatio =", dpr)

    # 1) 高分辨率缩小抗锯齿：1px 棋盘格 fit 后应为均匀中灰。
    chk = _checker_image(2400, 1600)
    s = _make_scroll(chk)
    frame = s.grab().toImage()
    vals = [frame.pixelColor(x, y).red()
            for y in range(100, frame.height() - 100, 7)
            for x in range(100, frame.width() - 100, 7)]
    mean = sum(vals) / len(vals)
    std = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5
    check(120 <= mean <= 135 and min(vals) >= 100 and max(vals) <= 155,
          "棋盘格 fit 后接近均匀中灰（均值 %.1f，旧实现均值 127 但标准差 42）"
          % mean)
    check(std < (1.0 if dpr == 1.0 else 12.0),
          "棋盘格 fit 后几乎无残余条纹（标准差 %.2f）" % std)
    s.close()

    # 2) 缩小态拖动（显示位图缓存 + 1:1 像素拷贝）不闪。
    _pan_stability("缩小态缩放平移", 2.0)
    # 3) 1:1 与放大态（最近邻直绘）拖动同样精确平移。
    _pan_stability("1:1 平移", "actual")
    _pan_stability("放大态平移", 4.0)
    return dpr


if __name__ == "__main__":
    dpr = run_checks()
    child = os.environ.get("JXLFORGE_PREVIEW_DPR_CHILD") == "1"
    if not child:
        # 真机常见 150% 缩放：用子进程强制 DPR=1.5 复测同一组不变量。
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["QT_SCALE_FACTOR"] = "1.5"
        env["JXLFORGE_PREVIEW_DPR_CHILD"] = "1"
        proc = subprocess.run([sys.executable, os.path.abspath(__file__)],
                              env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        child_ok = (proc.returncode == 0
                    and "devicePixelRatio = 1.5" in (proc.stdout or ""))
        if not child_ok:
            print("FAIL DPR=1.5 子进程检查失败:")
            print((proc.stdout or "")[-1500:])
            print((proc.stderr or "")[-800:])
            fails.append("DPR=1.5 child")
        else:
            print("PASS DPR=1.5 子进程全部检查通过")
    print()
    if fails:
        print("失败 %d 项：" % len(fails))
        for f in fails:
            print("  -", f)
        sys.exit(1)
    print("全部通过")
