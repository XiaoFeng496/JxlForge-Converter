# -*- coding: utf-8 -*-
"""Benchmark JxlForge hot paths under the active Python interpreter.

Run with 3.12 and 3.14, then compare the JSON outputs. All QSettings access is
redirected to a temporary directory so the user's real ini is never touched.
"""
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PIL import Image
from PySide6.QtCore import QSettings, QSize
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QApplication, QListWidget

import numpy
import pi_heif
from jxlforge import converter, main_window as mw, processor

TMP = tempfile.mkdtemp(prefix="jxlbench_")
QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, TMP)
QSettings.setDefaultFormat(QSettings.IniFormat)


def bench(fn, repeats=10, warmup=2):
    for _ in range(warmup):
        fn()
    vals = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        fn()
        vals.append((time.perf_counter() - t0) * 1000.0)
    return {
        "median_ms": round(statistics.median(vals), 2),
        "min_ms": round(min(vals), 2),
        "n": repeats,
    }


def startup(fn, repeats=3):
    vals = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        fn()
        vals.append((time.perf_counter() - t0) * 1000.0)
    return {"median_ms": round(statistics.median(vals), 2), "min_ms": round(min(vals), 2), "n": repeats}


def run_cmd(code):
    r = subprocess.run([sys.executable, "-c", code], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-500:])


def main():
    result = {"python": sys.version.split()[0], "timings": {}}
    rng = random.Random(20261224)
    src = Image.frombytes("RGB", (1920, 1080), rng.randbytes(1920 * 1080 * 3))
    png = os.path.join(TMP, "noise.png")
    jpg = os.path.join(TMP, "noise.jpg")
    jxl = os.path.join(TMP, "noise.jxl")
    out_jxl = os.path.join(TMP, "out.jxl")
    src.save(png)
    src.save(jpg, quality=90)
    cjxl = converter.find_tool("cjxl")
    subprocess.run([cjxl, png, jxl, "-e", "7"], stdout=subprocess.PIPE,
                   stderr=subprocess.PIPE, check=True)

    actions = [
        {"type": "brightness", "params": {"factor": 1.08}, "enabled": True},
        {"type": "contrast", "params": {"factor": 1.10}, "enabled": True},
        {"type": "sharpen", "params": {"factor": 1.5}, "enabled": True},
        {"type": "watermark", "params": dict(processor.DEFAULT_PARAMS["watermark"]), "enabled": True},
    ]
    img = Image.open(png)
    img.load()
    rgba = img.convert("RGBA")
    qi = mw.MainWindow._pil_to_qimage(img)
    pil_img = Image.open(png)
    pil_img.load()

    def load_png():
        im = Image.open(png)
        im.load()

    def load_jpg():
        im = Image.open(jpg)
        im.load()

    def load_jxl():
        im = Image.open(mw._display_path(jxl))
        im.load()

    def to_qimage():
        return mw.MainWindow._pil_to_qimage(img)

    def from_qimage():
        return QPixmap.fromImage(qi)

    def apply_chain():
        return processor.apply_actions(img.copy(), actions)

    def resize_lanczos():
        return img.resize((960, 540), Image.LANCZOS)

    def worker_core(path, with_actions=True):
        loadable = mw._display_path(path)
        im = Image.open(loadable)
        im.load()
        w, h = im.size
        if max(w, h) > mw._PREVIEW_OOM_CAP:
            scale = mw._PREVIEW_OOM_CAP / float(max(w, h))
            im = im.resize((max(1, int(round(w * scale))),
                            max(1, int(round(h * scale)))), Image.LANCZOS)
        original_qi = mw.MainWindow._pil_to_qimage(im)
        if with_actions:
            processed = processor.apply_actions(im.copy(), actions)
            processed_qi = mw.MainWindow._pil_to_qimage(processed)
        else:
            processed_qi = original_qi
        return QPixmap.fromImage(original_qi), QPixmap.fromImage(processed_qi)

    def pure_python():
        total = 0
        d = {str(i): i for i in range(20000)}
        for k, v in d.items():
            total += (v * 7 + len(k)) % 97
        return sum(range(20000)) + total

    def encode_cjxl():
        subprocess.run([cjxl, png, out_jxl, "-e", "7"], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, check=True)

    t = result["timings"]
    # Cold-start imports (subprocess wall time, includes interpreter startup)
    t["startup_import_qt_pil_np"] = startup(
        lambda: run_cmd("import PySide6.QtWidgets, PIL.Image, numpy, pi_heif"))
    t["startup_import_app"] = startup(
        lambda: run_cmd("from jxlforge import main_window, processor, converter"))

    app = QApplication.instance() or QApplication([])

    # Warm Pillow / Qt codecs before timed loops
    load_png(); load_jpg(); load_jxl(); to_qimage(); from_qimage(); apply_chain()

    t["load_png_1920x1080"] = bench(load_png, 15)
    t["load_jpg_1920x1080"] = bench(load_jpg, 15)
    t["load_jxl_via_djxl"] = bench(load_jxl, 5, 1)
    t["pil_to_qimage"] = bench(to_qimage, 15)
    t["qpixmap_from_image"] = bench(from_qimage, 15)
    t["apply_actions_4chain"] = bench(apply_chain, 8)
    t["resize_lanczos_960x540"] = bench(resize_lanczos, 10)
    t["preview_worker_core_png"] = bench(lambda: worker_core(png, True), 8)
    t["preview_worker_core_png_no_actions"] = bench(lambda: worker_core(png, False), 8)
    t["preview_worker_core_jxl"] = bench(lambda: worker_core(jxl, True), 4, 1)

    # MainWindow construction
    t["mainwindow_construct"] = bench(lambda: mw.MainWindow(), 3, 1)

    # Real end-to-end UI preview refresh (includes 16ms drain timer quantization)
    win = mw.MainWindow()
    win.input_files = [png]
    win._refresh_preview_sources()
    for a in actions:
        win._insert_action_item(None, a, render_preview=False)

    def ui_refresh():
        win._render_action_preview(fit=False)
        deadline = time.perf_counter() + 15.0
        while time.perf_counter() < deadline:
            app.processEvents()
            if not win._action_preview_busy and win._preview_processed_pixmap is not None:
                return
            time.sleep(0.001)
        raise RuntimeError("preview did not finish")

    t["ui_preview_refresh_e2e"] = bench(ui_refresh, 8, 2)

    # Qt view scroll (same settings style as bench_autoscroll.py)
    lst = QListWidget()
    lst.setViewMode(QListWidget.IconMode)
    lst.setMovement(QListWidget.Snap)
    lst.setResizeMode(QListWidget.Adjust)
    lst.setUniformItemSizes(True)
    lst.setGridSize(QSize(122, 154))
    lst.setSpacing(0)
    lst.setSelectionMode(QListWidget.ExtendedSelection)
    for i in range(1200):
        lst.addItem("image_%05d.png" % i)
    lst.resize(800, 600)
    lst.show()
    app.processEvents()
    maxv = lst.verticalScrollBar().maximum()

    def scroll_steps():
        lst.verticalScrollBar().setValue(0)
        v = 0
        while v < maxv:
            v += 120
            lst.verticalScrollBar().setValue(min(v, maxv))
            app.processEvents()
    t["qt_list_scroll_1200"] = bench(scroll_steps, 3, 1)

    t["encode_cjxl_subprocess"] = bench(encode_cjxl, 3, 1)
    t["pure_python_dict_loop"] = bench(pure_python, 5, 1)

    result["versions"] = {
        "Pillow": __import__("PIL").__version__,
        "PySide6": __import__("PySide6").__version__,
        "numpy": numpy.__version__,
        "pi_heif": pi_heif.__version__,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
