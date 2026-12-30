# -*- coding: utf-8 -*-
"""PySide6 main window that mimics XnConvert's step-by-step workflow.

The UI is organized as five tabs (输入 / 动作 / 输出 / 状态 / 设置). The 状态 tab
hosts the run log and environment detection. A persistent bottom bar keeps the
「转换」,「停止」and 「关闭」buttons always visible, and the whole window accepts
file drops (switching to the 输入 tab and appending the dropped items on drop).

The 输入 tab adds a view switcher (small/normal/large thumbnails, list,
details) and a quick-filter bar (a drop-down button plus a text box) so the
user can preview the actual image content and filter the list.

Input ordering:
  * In the thumbnail (IconMode) and details (table) views, items are reordered
    by dragging them directly inside the widget (internal drag & drop). A blue
    insertion line is drawn in the *seam* between cells to preview where the
    item will land (the snap range is the whole viewport); the actual reorder
    is performed manually so no row/item is ever lost.
  * In the list (ListMode) view, dragging is NOT used for sorting; instead it
    rubber-band selects items (NoDragDrop). Other view modes keep drag-sort.

Every thumbnail sits inside a fixed-ratio box (a fixed grid cell) so the box
ratio never changes with the image aspect ratio or the file name length. The
thumbnail itself is always a square pixmap (letterboxed), which also keeps the
file name visible. Hovering an item shows image info; double-clicking opens a
centered preview dialog that supports wheel zoom and drag-to-pan.

All code identifiers (variables, functions, classes) and subprocess command
parameters are in English; all visible UI text (labels, buttons, status bar)
is in Chinese.
"""

import os
import math
import time
import json
import atexit
import shutil
import shlex
import tempfile
import threading
import queue
import warnings

# 移到回收站依赖 send2trash（Windows 上走 IFileOperation）；缺失时不阻断整个
# 程序启动，_move_to_recycle_bin 会给出清晰报错，调用方据此保留原文件。
try:
    import send2trash
except ImportError:
    send2trash = None

# 大图并发校准：应用内「一键校准」按钮与命令行校准脚本共用同一份逻辑/常量真源。
# calibrate 不回注 main_window（无循环依赖），仅导出常量与 run_calibration 等。
from . import calibrate
from . import power
from . import imagedoc
from . import pipeline
from . import i18n
from .backends import avif_cli, jpegli_cli, webp_cli
from . import no_flicker_combo
from . import combo_switch

from PySide6.QtCore import (
    QEvent,
    QPoint,
    QPointF,
    QRect,
    QSize,
    Qt,
    QUrl,
    QSettings,
    QTimer,
    QThread,
    QThreadPool,
    QRunnable,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QPalette,
    QFontMetrics,
    QValidator,
    QGuiApplication,
    QIcon,
    QImage,
    QImageReader,
    QPainter,
    QPixmap,
    QTransform,
    QWheelEvent,
    QCursor,
    QMouseEvent,
    QDesktopServices,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QSizePolicy,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGroupBox,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QProxyStyle,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyleFactory,
    QStyledItemDelegate,
    QStyleOptionButton,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QDoubleSpinBox,
    QFormLayout,
    QDialogButtonBox,
    QSpinBox,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from . import converter, processor, formats


# ----------------------------------------------------------------------
# Preview / thumbnail support for formats Qt cannot load natively
#
# Qt's built-in image readers (QImageReader / QPixmap) do NOT understand some
# modern containers (JPEG XL, AVIF) nor a few scientific / HDR formats
# (PFM / PAM / PGX). Those yield a null pixmap — no thumbnail and no
# double-click preview. We decode them to a temporary viewable file and let Qt
# read that instead:
#   * JXL  → 临时 PNG（djxl，已可用）
#   * AVIF → 临时 PNG（Pillow，已可用）
#   * PFM / PAM / PGX → 临时 PPM（jxlforge.formats 纯 Python 解码，0 新依赖）
# EXR 是浮点 HDR 格式，Qt/Pillow 均不原生支持且本机无 OpenEXR；它只解析头部
# 元数据用于预览展示，不做像素渲染（见 jxlforge.formats.parse_exr_header）。
# 解码出的临时文件按源路径缓存，重复缩略图 / 预览不再重复解码。
# ----------------------------------------------------------------------
_DECODE_TO_TEMP_EXTS = {".jxl", ".avif", ".pfm", ".pam", ".pgx", ".pbm", ".heic", ".heif", ".apng"}

# 编码侧「cjxl 原生读不了、必须由 Pillow 中转」的位图格式。cjxl 的读图器只认
# PNG/APNG/GIF/JPEG/EXR/PPM/PFM/PAM/PGX（与 JXL）；其余常见位图（BMP/TIFF/WebP/
# AVIF/ICO，以及 HEIC/HEIF 在装了 pi-heif 插件时）它读不了、必失败。把这些
# 格式显式短路到 Pillow 中转，避免每次都先白跑一次注定失败的 cjxl 子进程、也让
# 「该走 Pillow」的意图显式化。注意：EXR 不能进此集合——它是 cjxl 原生支持、且
# Pillow 读不了，必须留原生路径。HEIC/HEIF 额外需要 pi-heif，缺失时由
# _encode_source / _decode_to_temp_file 给出精准提示（见 _HEIF_EXTS）。
_PILLOW_TRANSIT_EXTS = set(pipeline.PILLOW_TRANSIT_EXTS)
_HEIF_EXTS = set(pipeline.HEIF_EXTS)


def _ensure_heif_opener():
    """注册 pi_heif opener（委托 pipeline.ensure_heif_opener，共享同一缓存）。"""
    return pipeline.ensure_heif_opener()


_DECODE_TEMP_CACHE = {}       # src_path -> 解码出的临时可显示文件（PNG/PPM）路径
# 线程安全锁：异步预览（_PreviewLoader）与后续缩略图线程池都可能在子线程里
# 读/写该缓存，必须加锁，否则会出现竞态（同一文件被并发解码两次、缓存写入错位）。
_DECODE_TEMP_CACHE_LOCK = threading.Lock()

# 预览解码策略：默认按「原生分辨率」解码（不再为 fit 而缩小），fit 到窗口时
# 永远是「从大到小缩」，清晰无糊。用户反馈 2560×1440 截图也糊，根因是旧逻辑按
# 「窗口 × DPR × 1.5」钳制解码上限（如窗口 1190 宽则解码上限仅 1785，原图被压小后
# fit 放大糊掉）。放开后一般截图/照片均原生解码，fit 始终清晰。
# 仅保留一个极端巨图的 OOM 保护上限：单边超过此值的超巨图（如拼接图 / 8K+）才
# 等比缩到此值以内，避免一次性解码吃光内存。正常图片（≤此值）一律原生解码。
_PREVIEW_OOM_CAP = 8192
# 「预览加载中…」提示的延迟显示阈值（毫秒）。
# 切换图片/改动作时，若当前已有预览图，先保持旧图不动 —— 不隐藏视图、不切
# 文字，避免「图消失 → 加载中文字 → 图回来」的三步跳变造成闪烁（与图片大小
# 无关，小图解码只要几毫秒却仍会完整跳变一次，故大图小图都闪）。
# 只有解码耗时超过此阈值（真·大图）才切到加载态，此时跳变一次是合理反馈。
_PREVIEW_LOADING_HINT_DELAY = 400
# 动作项（ActionItemWidget）行尾三个紧凑按钮的最大宽度（px）。
# 用固定值而非 sizeHint 自适应：自适应会让按钮按内容撑到 ~80px 过大；
# 固定值保持紧凑。英文简写 Up/Down/Del 在此宽度内可完整显示。
_ACTION_BTN_MAX_WIDTH = 50
# 「模糊」动作半径（像素）上限。高斯/方框是近似三趟 box 卷积，半径再大也
# 只有几十毫秒；中值滤波（MEDIAN）开销随核边长² 增长，且 Pillow 要求核边
# 长为奇数，故单独压到 9（processor._blur 里也按同样上限夹）。
# ⚠️ 上限别往大调：QDoubleSpinBox 的 sizeHint 按「能显示的最大值」算宽度，
# 250.00 会让模糊的参数框比同类（0.0–3.0，84px）宽出一截，排版对不齐。
_BLUR_MAX_RADIUS = 50.0
_BLUR_MEDIAN_MAX_RADIUS = 9.0
# 半径只需 1 位小数（步长 0.5）；默认 2 位会再撑宽一档。
_BLUR_RADIUS_DECIMALS = 1
# 动作参数区下拉框宽度的对齐基准（像素）。见 _build_param_widgets 末尾的
# 集中约束：每个 NoFlickerComboBox 的最大宽度钉到「同动作里最宽 SpinBox 的宽度」
# 与这个基准二者取大，确保下拉框不会因长标签（如「调整大小·算法」原标签长达
# 20+ 字符）把整列撑到 200+px，同时与同动作 SpinBox 等宽、视觉对齐。
# 84 对应典型的 0.0–3.0 浮点框 sizeHint，即用户夸过「显示正确」的阴影/高光宽度。
_PARAM_COMBO_REF_WIDTH = 84
_DECODE_TEMP_DIR = None

# 缩略图像素缓存（path, px) -> QImage 与悬停信息缓存 path -> str 都可能在
# 子线程（缩略图线程池 / 异步预览 worker）与 GUI 线程并发访问，各配一把锁。
_THUMB_IMG_LOCK = threading.Lock()      # 保护主窗口的 _thumb_cache（存 QImage）
_INFO_CACHE_LOCK = threading.Lock()     # 保护主窗口的 _info_cache

# 懒加载的像素尺寸缓存，供缩略图 / 悬停信息 / 转换调度分类复用。
# 模块级 + 锁：双队列调度器可能在子线程（ConvertWorker）内调用，需线程安全。
_DIMS_CACHE = {}             # path -> (width, height)，读取失败记为 (0, 0)
_DIMS_CACHE_LOCK = threading.Lock()


def _decode_temp_dir():
    global _DECODE_TEMP_DIR
    if _DECODE_TEMP_DIR is None:
        _DECODE_TEMP_DIR = tempfile.mkdtemp(prefix="jxlforge_decode_")
        atexit.register(_decode_cleanup_temp_dir)
    return _DECODE_TEMP_DIR


def _decode_cleanup_temp_dir():
    global _DECODE_TEMP_DIR
    if _DECODE_TEMP_DIR is not None:
        shutil.rmtree(_DECODE_TEMP_DIR, ignore_errors=True)
        _DECODE_TEMP_DIR = None


def _decode_to_temp_file(path):
    """Decode *path* to a temporary file Qt can load, returning that path.

    JXL 解码为临时 PNG（djxl）；AVIF 解码为临时 PNG（Pillow）；
    PFM / PAM / PGX 由 :mod:`jxlforge.formats` 纯 Python 解码为临时 PPM。
    EXR 不在此处处理（只解析头部元数据，见 :func:`formats.parse_exr_header`）。
    返回临时文件路径表示成功，``None`` 表示解码失败。
    """
    ext = os.path.splitext(path)[1].lower()
    if ext == ".jxl":
        fd, png = tempfile.mkstemp(suffix=".png", dir=_decode_temp_dir())
        os.close(fd)
        ok, _msg = converter.decode(path, png)
        if ok and os.path.isfile(png) and os.path.getsize(png) > 0:
            return png
        try:
            os.remove(png)
        except OSError:
            pass
        return None
    if ext in (".avif", ".apng"):
        if not processor.AVAILABLE:
            return None
        try:
            from PIL import Image
            fd, png = tempfile.mkstemp(suffix=".png", dir=_decode_temp_dir())
            os.close(fd)
            img = Image.open(path)
            icc = img.info.get("icc_profile")
            if icc:
                img.save(png, "PNG", icc_profile=icc)
            else:
                img.save(png, "PNG")
            if os.path.isfile(png) and os.path.getsize(png) > 0:
                return png
            try:
                os.remove(png)
            except OSError:
                pass
        except Exception:
            pass
        return None
    if ext in (".pfm", ".pam", ".pgx", ".pbm"):
        try:
            if ext == ".pfm":
                ppm = formats.pfm_to_ppm_bytes(path)
            elif ext == ".pam":
                ppm = formats.pam_to_ppm_bytes(path)
            elif ext == ".pbm":
                ppm = formats.pbm_to_ppm_bytes(path)
            else:
                ppm = formats.pgx_to_ppm_bytes(path)
            fd, tmp = tempfile.mkstemp(suffix=".ppm", dir=_decode_temp_dir())
            os.close(fd)
            with open(tmp, "wb") as f:
                f.write(ppm)
            if os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
                return tmp
            try:
                os.remove(tmp)
            except OSError:
                pass
        except Exception:
            pass
        return None
    if ext in (".heic", ".heif"):
        if not _ensure_heif_opener():
            return None
        if not processor.AVAILABLE:
            return None
        try:
            from PIL import Image
            fd, png = tempfile.mkstemp(suffix=".png", dir=_decode_temp_dir())
            os.close(fd)
            img = Image.open(path)
            icc = img.info.get("icc_profile")
            if icc:
                img.save(png, "PNG", icc_profile=icc)
            else:
                img.save(png, "PNG")
            if os.path.isfile(png) and os.path.getsize(png) > 0:
                return png
            try:
                os.remove(png)
            except OSError:
                pass
        except Exception:
            pass
        return None
    return None


def _display_path(path):
    """Return a path Qt can actually load for ``path``.

    For natively-supported formats this is ``path`` itself. For JXL/AVIF/PFM/
    PAM/PGX it decodes to a cached temporary file (PNG / PPM) and returns that
    path, or ``None`` if decoding failed. EXR is intentionally NOT decoded to
    pixels — its header metadata is surfaced via :func:`formats.parse_exr_header`
    instead. Callers treat ``None`` as "cannot display".
    """
    if not path.lower().endswith(tuple(_DECODE_TO_TEMP_EXTS)):
        return path
    with _DECODE_TEMP_CACHE_LOCK:
        cached = _DECODE_TEMP_CACHE.get(path)
    if cached is not None and os.path.isfile(cached):
        return cached
    try:
        decoded = _decode_to_temp_file(path)
        if decoded is not None:
            with _DECODE_TEMP_CACHE_LOCK:
                _DECODE_TEMP_CACHE[path] = decoded
            return decoded
    except Exception:
        pass
    return None


# Backwards-compatible alias (older tests / callers).
_jxl_display_path = _display_path


def get_image_dims(path):
    """返回图像的 ``(width, height)`` 像素尺寸（**不阻塞** GUI 线程）。

    原生格式只读取文件头（O(1)，不解码像素数据）。JXL / AVIF / PFM / PAM / PGX
    等需要解码才能知道尺寸；本函数**不**在调用线程里同步跑解码器——若此前
    预览 / 缩略图已解码过（命中 ``_DECODE_TEMP_CACHE``），则直接读已解码文件
    头（仍是 O(1)）；否则返回 ``(0, 0)``，由上层（``MainWindow._ensure_dims``）
    异步解码后回填 ``_DIMS_CACHE`` 并刷新 UI。这样拖入大图时主线程绝不会被
    ``djxl`` 子进程阻塞。EXR 仅解析头部即可得尺寸，同样不解码像素。

    任何失败均返回 ``(0, 0)`` 而非抛异常，调用方把零值视为「未知 / 非图像」。
    """
    with _DIMS_CACHE_LOCK:
        cached = _DIMS_CACHE.get(path)
    if cached is not None:
        return cached
    w = h = 0
    # 1) 原生格式：只读文件头，不解码像素。
    reader = QImageReader(path)
    if reader.canRead():
        size = reader.size()
        if size.isValid() and not size.isNull():
            w, h = size.width(), size.height()
    # 2) 需解码格式：先看是否已有解码好的临时文件（预览 / 缩略图可能已解过），
    #    有则直接读其头，仍然是 O(1) 不阻塞。
    if not (w and h):
        with _DECODE_TEMP_CACHE_LOCK:
            disp = _DECODE_TEMP_CACHE.get(path)
        if disp is not None and os.path.isfile(disp):
            r2 = QImageReader(disp)
            if r2.canRead():
                s2 = r2.size()
                if s2.isValid() and not s2.isNull():
                    w, h = s2.width(), s2.height()
    # 3) EXR 等只解析头部即得尺寸信息。
    if not (w and h):
        ext = os.path.splitext(path)[1].lower()
        if ext == ".exr":
            try:
                meta = formats.parse_exr_header(path)
                w = meta.get("width") or 0
                h = meta.get("height") or 0
            except Exception:
                pass
    result = (w, h)
    with _DIMS_CACHE_LOCK:
        _DIMS_CACHE[path] = result
    return result


IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".bmp", ".gif", ".tif",
    ".tiff", ".webp", ".ppm", ".pgm", ".jxl", ".avif",
    ".pfm", ".pam", ".pgx", ".exr", ".heic", ".heif", ".jpe", ".jfif", ".pbm", ".apng", ".ico",
}

# Extensions that denote a real JPEG bitstream. cjxl's --lossless_jpeg=1 can
# only re-encode an actual JPEG, so the JPG 无损重编码 mode must skip others.
JPEG_EXTENSIONS = {".jpg", ".jpeg", ".jpe", ".jfif"}


# ----------------------------------------------------------------------
# 双队列调度：按像素数把文件分类为大图 / 小图（见 docs/design-decisions.md）。
#
# 小图走并行池（每图均分一部分核心）；大图独占全部核心、逐个串行处理，
# 这样单张大图不会让其余 CPU 闲置、把整批拖慢。动态线程分配（按存活文件数
# 重分配核心）作为「搁置」方案记录在 docs/design-decisions.md。
# ----------------------------------------------------------------------
# 大图判定的相对阈值：文件像素数超过本批次中位数的该倍数即视为离群「大图」。
BIG_IMAGE_RATIO = 2.5


def estimate_floor_px(cores):
    """未校准时的保守启发式：speedup 达到 BIG_IMAGE_TARGET_SPEEDUP 的近似分辨率
    随核心数下降。低核（≤4）机器直接禁用大图专属判定（返回极大值），因为此时
    并行单线程本就是最优、独占满核收益不足。

    ``60.0 / cores`` 兆像素是经验线性近似（20 核→3MP、8 核→8MP、64 核→1MP，
    与实测 speedup 曲线同趋势）；校准脚本会写入更精确的值覆盖它。
    """
    if cores <= 4:
        return 10 ** 18
    mp = max(1, int(round(60.0 / cores)))
    return mp * 1000 * 1000


def read_big_image_floor_px(cores, scheme=None, ac=None, mode=None):
    """从 QSettings 读取已校准的大图像素地板；缺省时回退启发式估计值。

    scheme/ac/mode 给定时优先取该电源状态专属阈值（切换计划/插拔电/电源模式后
    自动套用已记录值）；任一为 None 时按当前实际电源状态自动补全。读取遵循
    「精确复合键 → 计划键 → 通用键」回退链（见 calibrate.read_stored_floor_px）。
    无记录则回退 estimate_floor_px(cores)。
    """
    cores = cores or (os.cpu_count() or 1)
    if scheme is None or ac is None or mode is None:
        try:
            cur_scheme, cur_ac, cur_mode = power.get_power_state()
        except Exception:
            cur_scheme = cur_ac = cur_mode = None
        if scheme is None:
            scheme = cur_scheme
        if ac is None:
            ac = cur_ac
        if mode is None:
            mode = cur_mode
    stored = calibrate.read_stored_floor_px(scheme=scheme, ac=ac, mode=mode)
    if stored is not None:
        return stored
    return estimate_floor_px(cores)


def _is_jpeg(path):
    """Whether *path* is a JPEG file, judged by its extension (case-insensitive)."""
    return os.path.splitext(path)[1].lower() in JPEG_EXTENSIONS


def _jpeg_recon_action(src, hard_skip):
    """对单个 JXL 输入，按 JPEG 输出可行性返回拦截动作（供 _on_convert 调用）。

    返回 ``'kept'``（保留：可无损重建，或虽不可重建但由 JPEGLI 重编码）/
    ``'skip'``（严格模式：仅保留可无损重建的 JXL，其余跳过）。
    无法判定（``None``）不算可无损重建，严格模式下同样跳过。
    调用方已先判定 ``out_fmt == "jpg"`` 且 ``not custom_cmd`` 且输入为 ``.jxl``，
    此处只负责单文件的可行性分支。
    """
    recon = converter.is_lossless_jpeg_jxl(src)
    if recon is True:
        return "kept"
    return "skip" if hard_skip else "kept"


def _move_to_recycle_bin(path):
    """将文件或目录移入系统回收站（**非永久删除**）。

    使用 ``send2trash`` 库（Windows 上走 ``IFileOperation``），是业界标准的跨平台
    「移到回收站」实现；其设计保证「无法移入回收站时抛异常，绝不回退为永久删除」，
    因此调用方可以安全地把异常当作「保留原文件」处理。本函数本身不捕获异常。
    """
    if send2trash is None:
        raise RuntimeError(
            i18n.t("未找到 send2trash 库，无法将文件移入回收站；请先安装：pip install send2trash")
        )
    send2trash.send2trash(path)


def _preserve_mtime(src, dst):
    """将 dst 的修改时间（及访问时间）设为与原文件 src 一致（跨平台 os.utime）。

    使用纳秒精度，避免大文件或接近的源/目标时间被截断为整数秒。
    失败抛异常，由调用方决定是否忽略（不计入转换失败）。
    """
    st = os.stat(src)
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))


def _preserve_ctime(src, dst):
    """将 dst 的创建时间设为与原文件 src 一致（仅 Windows；需 pywin32）。

    非 Windows 平台没有「创建时间」这一独立属性，直接返回（此选项在该平台无意义）。
    os.utime 无法修改创建时间，故 Windows 下必须用 win32file.SetFileTime。
    缺少 pywin32 时抛 RuntimeError，由调用方 try/except 容错（转换结果不受影响）。
    """
    import sys
    if sys.platform != "win32":
        return
    st = os.stat(src)
    try:
        import datetime as _dt
        import win32file
        import win32con
    except ImportError:
        raise RuntimeError(
            i18n.t("未安装 pywin32，无法保持创建时间；请先安装：pip install pywin32")
        )
    # pywintypes 会在运行时动态 import win32timezone（时区转换），源码里没有静态
    # 引用，PyInstaller 的静态分析抓不到 → 打包后抛 "No module named
    # 'win32timezone'"，导致保持创建时间静默失效。此处显式引入让打包能收集到它。
    # 单独 try + 静默忽略：该模块只是 pywintypes 的内部依赖，缺失时 SetFileTime
    # 仍可正常工作，不能因为"预热导入"把可选模块升级成硬性依赖、反过来判死功能。
    try:
        import win32timezone  # noqa: F401  (供 PyInstaller 收集，非直接使用)
    except ImportError:
        pass
    # 部分 pywin32 构建未在 win32con/win32file 暴露 FILE_WRITE_ATTRIBUTES
    # （访问掩码 0x100，仅需写属性的最小权限，无需写文件数据）。缺失时回退字面量，
    # 避免 AttributeError 导致「保持创建时间失败」频繁误报。
    FILE_WRITE_ATTRIBUTES = getattr(win32con, "FILE_WRITE_ATTRIBUTES", 0x100)
    # 用标准库 datetime（UTC 时区感知）构造创建时间：新版 pywin32 的
    # win32file.SetFileTime 内部会对时间参数调用 .astimezone()，而旧写法
    # pywintypes.Time(st.st_ctime) 返回的 pywintypes.datetime 没有该方法，
    # 会抛 "'pywintypes.datetime' object has no attribute 'astimezone'"。
    # 标准库 datetime 支持 .astimezone，可正常写入创建时间（FILETIME 以 UTC 计）。
    ctime = _dt.datetime.fromtimestamp(st.st_ctime, tz=_dt.timezone.utc)
    handle = win32file.CreateFile(
        dst,
        FILE_WRITE_ATTRIBUTES,
        win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE
        | win32file.FILE_SHARE_DELETE,
        None,
        win32file.OPEN_EXISTING,
        win32file.FILE_ATTRIBUTE_NORMAL,
        None,
    )
    try:
        win32file.SetFileTime(handle, ctime, None, None)
    finally:
        handle.Close()


# ----------------------------------------------------------------------
# Logging helpers for the 状态 (status) tab conversion report
# ----------------------------------------------------------------------
# 状态页日志分隔线：每次启动转换时输出在本批内容之前，用于区分不同批次。
_LOG_SEPARATOR = "─" * 72


def _format_datetime(timestamp):
    """Format a Unix timestamp as 'YYYY/M/D HH:MM' (no leading zeroes)."""
    lt = time.localtime(timestamp)
    return "%d/%d/%d %d:%02d" % (
        lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min
    )


def _format_bytes(num_bytes):
    """Human-readable byte size, e.g. '78.95 KB'. Always keeps two decimals."""
    n = float(num_bytes)
    if n < 1024.0:
        return "%.2f" % n + " B"
    if n < 1024.0 * 1024.0:
        return "%.2f" % (n / 1024.0) + " KB"
    if n < 1024.0 * 1024.0 * 1024.0:
        return "%.2f" % (n / (1024.0 * 1024.0)) + " MB"
    return "%.2f" % (n / (1024.0 * 1024.0 * 1024.0)) + " GB"


def _format_duration(seconds):
    """Format a duration in seconds as a short Chinese string.

    e.g. '12 秒' / '1 分 5 秒' / '2 时 3 分'. Invalid input returns '--'.
    """
    if seconds is None or seconds < 0:
        return "--"
    seconds = int(round(seconds))
    if seconds < 60:
        return i18n.t("%d 秒") % seconds
    minutes = seconds // 60
    secs = seconds % 60
    if minutes < 60:
        return i18n.t("%d 分 %d 秒") % (minutes, secs)
    hours = minutes // 60
    mins = minutes % 60
    return i18n.t("%d 时 %d 分") % (hours, mins)


def _safe_getsize(path):
    """Return the file size in bytes, or 0 if it cannot be read."""
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _format_size_change(in_bytes, out_bytes, tag=""):
    """Indented 'in -> out (±pct%)' summary line for a single file.

    ``tag`` is an optional bracketed encoding description (e.g.
    '[Modular, lossless]') showing how the file was encoded. The leading tab
    keeps the line indented under its '>>> [n/m]' header; the tag is separated
    by a fixed run of spaces (not a tab) so the gap stays uniform instead of
    jumping to the next tab stop with varying byte-size widths.
    """
    if in_bytes > 0:
        pct = (out_bytes - in_bytes) / in_bytes * 100.0
        pct_str = "%+d%%" % round(pct)
    else:
        pct_str = "--"
    line = "\t%s -> %s (%s)" % (
        _format_bytes(in_bytes), _format_bytes(out_bytes), pct_str
    )
    if tag:
        line += "        " + tag
    return line


# ── 输入页「查看」模式的规格：稳定英文 ID + 中文显示名 ──────────────
# 与处理器动作同一条铁律：存盘 / 查表用 ID，显示一律 t(label)。
VIEW_MODE_SPECS = [
    ("small_thumb", "小缩略图"),
    ("thumb", "缩略图"),
    ("large_thumb", "大缩略图"),
    ("list", "列表"),
    ("details", "详细信息"),
]
VIEW_MODE_IDS = [m[0] for m in VIEW_MODE_SPECS]
VIEW_MODE_LABELS = {m[0]: m[1] for m in VIEW_MODE_SPECS}
VIEW_MODE_ID_BY_LABEL = {m[1]: m[0] for m in VIEW_MODE_SPECS}
# 兼容旧引用：中文显示名列表（旧测试 / 抽取器依赖）。
VIEW_MODES = [m[1] for m in VIEW_MODE_SPECS]
DEFAULT_VIEW_MODE = "thumb"

# 旧中文视图模式 → 英文稳定 ID。⚠️ 冻结快照，不要用 VIEW_MODE_ID_BY_LABEL 代替：
# 显示名一旦改文案，派生反查表就映射不到旧 ini 里的中文值（会静默退回默认视图）。
# 只收 v1 落过盘的中文串，永不追加。详见 processor.LEGACY_ACTION_TYPE_MAP 的说明。
LEGACY_VIEW_MODE_MAP = {
    "小缩略图": "small_thumb",
    "缩略图": "thumb",
    "大缩略图": "large_thumb",
    "列表": "list",
    "详细信息": "details",
}

# Icon (thumbnail) size per view mode.
THUMB_SIZES = {
    "small_thumb": QSize(56, 56),
    "thumb": QSize(96, 96),
    "large_thumb": QSize(160, 160),
}

# Fixed grid cell per view mode so every image sits in a constant-ratio box
# aligned to a grid; the text area below is fixed and the name is elided, so
# the box ratio never changes with the file name length.
GRID_SIZES = {
    "small_thumb": QSize(74, 94),
    "thumb": QSize(122, 154),
    "large_thumb": QSize(196, 238),
}

# ── 输出文件冲突策略：稳定英文 ID + 中文显示名 ─────────────────────
ON_EXIST_SPECS = [
    ("overwrite", "替换"),
    ("ask", "询问"),
    ("skip", "跳过"),
    ("rename", "重命名"),
]
ON_EXIST_IDS = [s[0] for s in ON_EXIST_SPECS]
ON_EXIST_LABELS = {s[0]: s[1] for s in ON_EXIST_SPECS}
ON_EXIST_ID_BY_LABEL = {s[1]: s[0] for s in ON_EXIST_SPECS}
DEFAULT_ON_EXIST = "overwrite"

# 旧中文冲突策略 → 英文稳定 ID。⚠️ 冻结快照（理由同 LEGACY_VIEW_MODE_MAP）：
# 文案改名后，旧 ini 里的「重命名」必须仍然能映射到 rename。
LEGACY_ON_EXIST_MAP = {
    "替换": "overwrite",
    "询问": "ask",
    "跳过": "skip",
    "重命名": "rename",
}

# 各语言显示名 → ID 的反查表，**惰性构建**（导入期不读文件，失败也不影响启动）。
_ON_EXIST_ALIASES = None


def _on_exist_aliases():
    """把各语言的**显示名**也认出来（旧版本可能把 currentText 写进了 ini）。

    历史事故：某版本在 userData 缺失时保存的是界面文本，于是英文界面下 ini 里
    出现 "Rename"、繁中界面下出现「重新命名」。只认中文旧 ID 的加载逻辑会
    ``findData``/``findText`` 双双落空，**静默**退回第一项（替换）——用户看到
    「重命名悄悄变成替换」。这里把所有语言的译名都收进反查表。
    """
    global _ON_EXIST_ALIASES
    if _ON_EXIST_ALIASES is not None:
        return _ON_EXIST_ALIASES
    alias = {}
    try:
        for code in i18n.available_languages():
            table = i18n.translations(code)
            for eid, label in ON_EXIST_LABELS.items():
                shown = table.get(label)
                if isinstance(shown, str) and shown:
                    alias.setdefault(shown, eid)
    except Exception:  # noqa: BLE001 -- 配置修复不能因为读不到译文而阻断启动
        alias = {}
    _ON_EXIST_ALIASES = alias
    return alias


def _on_exist_id(value):
    """把 ini 里的历史值归一成英文稳定 ID；认不出返回 ``None``。

    依次尝试：当前英文 ID → v1 中文旧 ID → 任意语言的显示名。
    返回 None 表示「确实不认识」，由调用方回退默认值并**告警**，绝不静默改设置。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text in ON_EXIST_IDS:
        return text
    if text in LEGACY_ON_EXIST_MAP:
        return LEGACY_ON_EXIST_MAP[text]
    return _on_exist_aliases().get(text)

# Details-view ("详细信息") columns, Explorer-style. Each entry is:
#   (key, label, default_visible, default_width_px, alignment)
# The order here is the DEFAULT display order. The user can hide columns,
# reorder them by dragging the header, and resize them; the live configuration
# is tracked on the MainWindow (self._table_hidden / _table_widths / _table_sort).
# The header is built ONCE; afterwards Qt owns the live visual column order, so
# it survives view switches and reorders without any logical-index renumbering.
TABLE_COLUMNS = [
    ("name", "文件名", True, 200, Qt.AlignLeft | Qt.AlignVCenter),
    ("format", "格式", True, 64, Qt.AlignLeft | Qt.AlignVCenter),
    ("size", "大小", True, 92, Qt.AlignRight | Qt.AlignVCenter),
    ("modified", "修改日期", True, 140, Qt.AlignLeft | Qt.AlignVCenter),
    ("created", "创建日期", True, 140, Qt.AlignLeft | Qt.AlignVCenter),
    ("operated", "操作日期", False, 140, Qt.AlignLeft | Qt.AlignVCenter),
    ("resolution", "分辨率", True, 110, Qt.AlignLeft | Qt.AlignVCenter),
    ("ratio", "比率", True, 70, Qt.AlignLeft | Qt.AlignVCenter),
    ("path", "路径", True, 240, Qt.AlignLeft | Qt.AlignVCenter),
]
TABLE_COL_DEFAULTS = {
    key: (label, visible, width, align)
    for (key, label, visible, width, align) in TABLE_COLUMNS
}


DROP_COLOR = QColor(60, 140, 255)        # blue insertion line
WHEEL_SPEED = 4                          # thumbnail-view wheel scroll multiplier
THUMB_PAD = 8                            # safe-area margin inside each cell so
                                         # thumbnails never touch their neighbors
FIT_EXTRA_W = 6                          # extra viewport width (px) added when
                                         # fitting the 6x3 grid, so the 6th column
                                         # is fully visible despite DPI/scrollbar
                                         # rounding (prevents "looks like 5 columns")
FIT_EXTRA_H = 21                         # extra viewport height (px) added when
                                         # fitting the 6x3 grid, so the output page
                                         # (the tallest tab) shows in full without
                                         # clipping; even 1px less and it clips.
                                         # Baseline measured under 原生（Fusion框） / Fusion.
FIT_EXTRA_H_NATIVE = 6                   # native-theme bonus for FIT_EXTRA_H (px). Under the
                                         # native-drawn themes (原生 / 原生（NoFlicker框）) the
                                         # output page's GroupBox/checkbox controls render
                                         # taller (Windows native drawing), so 6 more px of
                                         # viewport height are needed to avoid a scrollbar on
                                         # 一键 6×3.
ROOT_MARGIN_LTR = 9                      # root layout left / top / right contents
                                         # margin (px); identical across themes.
ROOT_MARGIN_BOTTOM_NATIVE = 2            # root layout bottom contents margin (px)
                                         # under the native / 原生（NoFlicker框） themes.
ROOT_MARGIN_BOTTOM_FUSION = 3            # root layout bottom contents margin (px)
                                         # under Fusion; 1px larger than native to
                                         # compensate for Fusion's tighter frame.

# Fusion + 暗色下的配色微调（真机取色后指定）：
FUSION_DARK_WINDOW_BG = "#353535"        # 全局背景（QPalette::Window）。
                                         # Qt 默认是 #1E1E1E，偏黑，提亮到此值。
FUSION_DARK_TAB_PANE_BG = "#434343"      # tab 区域（QTabWidget 面板）背景。
                                         # Qt 默认是 #4B4B4B。
FUSION_DARK_TAB_PANE_BORDER = "#5a5a5a"  # 上面板的 1px 边框色（沿用原观感）。
                                         # ⚠️ 两个关键事实（真机 + offscreen 实测）：
                                         # 1. pane 色由 Fusion 风格**硬编码**，改
                                         #    QPalette::Window 后 tab bar / 窗口边缘
                                         #    跟着变（#353535），pane 却纹丝不动 ——
                                         #    只能靠样式表钉住；且 QSS 必须带 border，
                                         #    只写 background 会被 Qt 忽略。
                                         # 2. tabs.setStyleSheet 的 QSS 会传播进下拉
                                         #    的 popup view；offscreen 平台在「反复
                                         #    清/挂 QSS + 切主题」几轮后 view.setStyleSheet
                                         #    段错误（真机 windows 平台 8 轮交替稳定）。
                                         #    回归测试因此在 offscreen 上最多跑 2 轮
                                         #    完整 _apply_theme，深切换只在真机探针验。


def _is_dark_palette(pal=None):
    """Whether the given (default: application) palette is dark.

    以 ``QPalette::Window`` 的亮度判定，比查 ``styleHints().colorScheme()``
    更直接反映实际渲染结果（配色方案为「跟随系统」时尤其可靠）。
    """
    palette = pal if pal is not None else QApplication.palette()
    return palette.color(QPalette.Window).lightness() < 128


def _effective_scheme_key():
    """Resolve the effective light/dark scheme to a stable "light"/"dark" key.

    显式选了 light/dark 就用之；「跟随系统」则问 QStyleHints 实际解析结果
    （系统无偏好时 Unknown 回落 light）。
    """
    if _APP_COLOR_SCHEME == "dark":
        return "dark"
    if _APP_COLOR_SCHEME == "light":
        return "light"
    cs = QGuiApplication.styleHints().colorScheme()
    return "dark" if cs == Qt.ColorScheme.Dark else "light"


def _root_bottom_margin():
    """Root layout bottom contents margin (px).

    Fusion draws its frame ~1px tighter than the native themes, so under Fusion
    the bottom margin is 1px larger to keep the same visual gap above the bottom
    button bar. The native themes (原生 / 原生（NoFlicker框）) use the smaller value.
    """
    return ROOT_MARGIN_BOTTOM_FUSION if _APP_THEME == "fusion" else ROOT_MARGIN_BOTTOM_NATIVE


def _fit_extra_h():
    """Extra viewport height (px) for the 6x3 fit, theme-dependent.

    Baseline FIT_EXTRA_H (21) is the clearance measured under 原生（Fusion框） /
    Fusion. Under the native-drawn themes (原生 / 原生（NoFlicker框）) Windows-native
    control drawing makes the output page (the tallest tab) render ~6px taller,
    so we add FIT_EXTRA_H_NATIVE (6) to keep 一键 6×3 from popping a scrollbar.
    """
    if _APP_THEME in ("native", "native_noflicker_proto"):
        return FIT_EXTRA_H + FIT_EXTRA_H_NATIVE
    return FIT_EXTRA_H


THUMB_BATCH = 8                           # thumbnails decoded per timer tick when
                                         # (re)building the icon view, so the first
                                         # switch to a thumbnail mode stays responsive
                                         # instead of blocking on a synchronous
                                         # decode of every image
THUMB_PLACEHOLDER_BG = QColor(40, 40, 40) # thumbnail placeholder / letterbox fill
# Qt's built-in edge auto-scroll ("drag a selection past the page edge") is driven
# by an internal timer whose interval we could NOT change reliably across Qt builds
# (it is not QApplication.keyboardInputInterval() on Qt 6.11 -> the page just jumps
# ~6x/sec instead of gliding). So we disable Qt's auto-scroll and run our own
# high-frequency, interpolation-based auto-scroll that glides smoothly.
AUTO_SCROLL_INTERVAL = 16    # ms between auto-scroll ticks (~60 fps)
AUTO_SCROLL_MARGIN = 28      # px from top/bottom edge that starts auto-scrolling
AUTO_SCROLL_MAX_SPEED = 18   # px scrolled per tick at the very edge (smooth glide)


def _event_pos(event):
    """Return the event position as a QPoint (works for Qt6 position())."""
    pos = getattr(event, "position", None)
    if callable(pos):
        return pos().toPoint()
    return event.pos()


#: 会画出**圆角**边框、且边框由滚动区外层绘制的样式名（Windows 11 起才有）。
#: 只有这些样式需要「保住四角」，见 _frame_preserving_viewport 的说明。
ROUNDED_FRAME_STYLES = ("windows11",)


def _frame_preserving_viewport(view, preserve=None):
    """按需关掉 *子视口* 的自动底色，让外层圆角边框不被盖掉。

    背景（2026-10-30 真机实测，150% 缩放 + Windows 11 原生样式）：QListWidget /
    QListView / QTreeView 这类"带子视口"的控件，其 StyledPanel 圆角边框由滚动区
    自己绘制，但子 viewport 会先用 Base 色铺满自己的矩形，而 viewport 的矩形是
    从 contentsRect 算出来的、在 150% 下取整后正好压住四个角上那 1 逻辑像素宽的
    圆弧 —— 结果四个角被方方正正地"切掉"，看起来像缺了个口子。QPlainTextEdit /
    QTextEdit 没有独立子视口（内容与边框画在同一张画布上、边框后画），同样样式
    下四个角完好 —— 状态页日志框就是参照物。

    实测对照（同尺寸同位置，`tools/probe_frame_corner_cause.py`）：仅把 viewport 的
    ``autoFillBackground`` 关掉，四角像素就与 QPlainTextEdit 逐字节一致
    （角上 ``24 33 37 / 33 36 2d``、直边仍是 ``1e 26 38 2d``）。

    ⚠️ 只在**圆角边框样式**下才关：Fusion 的边框是自绘直角、不靠外层画圆角，关掉
    autofill 反而会让列表底下的窗口色（#353535）透上来顶替 Base（#2d2d2d），
    实测这是一处回归。故 ``preserve`` 默认按当前样式名判断。
    ⚠️ 不要改成"给 view 套 QSS border-radius"或"用 QFrame 包一层"：前者直边会从
    x=0 起画、边框色/粗细都与原生不一致（实测直边 ``38 2b 2d ...``）；后者
    viewport 依旧压在上面，四角照样缺（实测与基线一致）。
    """
    vp = view.viewport()
    if vp is None:
        return
    if preserve is None:
        preserve = QApplication.style().objectName() in ROUNDED_FRAME_STYLES
    vp.setAutoFillBackground(not preserve)


class InputListWidget(QListWidget):
    """Input list with thumbnail drag-sort (blue seam line) or list drag-select.

    In IconMode the widget reorders items by internal drag & drop. A blue
    insertion line is drawn in the seam to the left of the target cell. The
    reorder is computed manually from the selected rows and the insertion index
    so nothing is ever lost.

    In ListMode (set by the main window) drag & drop is disabled and dragging
    simply rubber-band selects items, so the names stay packed and selectable.

    External file drops (URLs) are always ignored here so the event propagates
    to the parent MainWindow, which appends the dropped files.
    """

    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setUniformItemSizes(True)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.ElideRight)
        self.setDropIndicatorShown(False)   # we draw our own blue seam line
        # Snap lets the items be drag-reordered; Static would block the drag
        # from even starting in IconMode. Adjust makes the grid reflow when the
        # window is resized instead of staying fixed at N columns.
        self.setMovement(QListWidget.Snap)
        self.setResizeMode(QListWidget.Adjust)
        self.setDragEnabled(True)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setSpacing(0)
        self.drop_index = -1   # insertion index (0..count); -1 = no indicator
        self._reordering = False  # True only while a real drag-reorder (QDrag)
                                  # is in progress; gates the blue seam line so
                                  # it never shows during rubber-band selection.
        # Let Qt bitblt the existing content when the view scrolls (rubber-band
        # auto-scroll, wheel, scrollbar) and only repaint the newly exposed
        # strip instead of clearing + repainting the whole viewport every frame.
        # This is the single biggest win for smooth edge auto-scroll with many
        # thumbnails; our delegate paints every cell opaque so there are no
        # leftover artifacts after the blit.
        vp = self.viewport()
        if vp is not None:
            vp.setAttribute(Qt.WA_StaticContents, True)
        # 子视口的自动底色会盖住父级圆角边框的四个角，见
        # _frame_preserving_viewport 的说明。
        _frame_preserving_viewport(self)
        # Replace Qt's built-in edge auto-scroll (which jumps ~6x/sec on this Qt
        # build) with our own smooth, interpolation-based scroller.
        self.setAutoScroll(False)
        self._auto_scroll_timer = QTimer(self)
        self._auto_scroll_timer.setInterval(AUTO_SCROLL_INTERVAL)
        self._auto_scroll_timer.timeout.connect(self._auto_scroll_tick)
        self._auto_scroll_speed = 0.0  # px per tick (signed); 0 == idle

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            if self.selectedIndexes():
                self.main_window._on_remove_selected()
                event.accept()
                return
        super().keyPressEvent(event)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        # While a rubber-band selection or drag-reorder is in progress, watch the
        # cursor distance to the top/bottom edge and drive our smooth auto-scroll
        # (Qt's built-in one jumps ~6x/sec on this Qt build).
        self._update_auto_scroll_target(_event_pos(event))

    def _update_auto_scroll_target(self, pos):
        """Set the auto-scroll speed from how close the cursor is to a viewport
        edge, and start/stop the smooth auto-scroll timer accordingly.

        The cursor does NOT have to stay inside the viewport: while a drag /
        selection is in progress Qt keeps delivering mouse-move events even when
        the pointer leaves the widget, so we also drive full-speed scrolling
        when the cursor is *outside* the viewport (top or bottom). Otherwise the
        auto-scroll would die the instant the cursor pushed past the edge -- the
        exact moment the user wants it to keep going.
        """
        vp = self.viewport()
        h = vp.height()
        y = pos.y()
        speed = 0.0
        if y < 0:
            # pointer left the viewport above the top edge -> keep scrolling up
            speed = -AUTO_SCROLL_MAX_SPEED
        elif y < AUTO_SCROLL_MARGIN:
            t = (AUTO_SCROLL_MARGIN - y) / AUTO_SCROLL_MARGIN
            speed = -AUTO_SCROLL_MAX_SPEED * t
        elif y > h:
            # pointer left the viewport below the bottom edge -> keep scrolling
            # down (this is where selection-by-drag wants to keep extending)
            speed = AUTO_SCROLL_MAX_SPEED
        elif y > h - AUTO_SCROLL_MARGIN:
            t = (y - (h - AUTO_SCROLL_MARGIN)) / AUTO_SCROLL_MARGIN
            speed = AUTO_SCROLL_MAX_SPEED * t
        self._auto_scroll_speed = speed
        if speed != 0 and not self._auto_scroll_timer.isActive():
            self._auto_scroll_timer.start()
        elif speed == 0 and self._auto_scroll_timer.isActive():
            self._auto_scroll_timer.stop()

    def _auto_scroll_tick(self):
        if self._auto_scroll_speed == 0:
            self._auto_scroll_timer.stop()
            return
        bar = self.verticalScrollBar()
        new = bar.value() + self._auto_scroll_speed
        new = max(bar.minimum(), min(new, bar.maximum()))
        if new == bar.value():
            return  # already at the boundary
        bar.setValue(new)
        # Keep the selection / drop indicator in sync with the scrolled content.
        # Re-run Qt's rubber-band selection with the unchanged cursor so items
        # scrolled under the band get (de)selected smoothly.
        local = self.viewport().mapFromGlobal(QCursor.pos())
        ev = QMouseEvent(QEvent.Type.MouseMove, local,
                         Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        self.mouseMoveEvent(ev)
        # Drag-reorder only: refresh the blue seam line against the scrolled
        # grid. Gated by _reordering so it never fires during a rubber-band
        # selection (which would draw a spurious seam at the cursor).
        if self._reordering:
            new_idx = self._insertion_index(local)
            if new_idx != self.drop_index:
                old = self.drop_index
                self.drop_index = new_idx
                self._update_drop_indicator(old)

    def mousePressEvent(self, event):
        # Pause thumbnail decoding while the user interacts (rubber-band
        # selection or drag-reorder): decoding on the main thread would make
        # the auto-scroll stutter badly at the page edges. Resumed on release.
        self.main_window._pause_thumb_batch()
        self._auto_scroll_timer.stop()
        self._auto_scroll_speed = 0.0
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self._auto_scroll_timer.stop()
        self._auto_scroll_speed = 0.0
        # Clear any stray blue reorder seam (it must never persist after the
        # button is released, regardless of which interaction just ended).
        if self.drop_index != -1:
            old = self.drop_index
            self.drop_index = -1
            self._update_drop_indicator(old)
        super().mouseReleaseEvent(event)
        self.main_window._resume_thumb_batch()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.ignore()          # external file -> let MainWindow handle it
        else:
            event.accept()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.ignore()
            return
        if self.dragDropMode() == QAbstractItemView.NoDragDrop:
            event.ignore()          # list mode: dragging selects, not reorders
            return
        event.setDropAction(Qt.MoveAction)
        event.accept()              # accept anywhere -> whole viewport is a drop zone
        self._reordering = True     # a real drag-reorder is in progress
        new = self._insertion_index(_event_pos(event))
        if new != self.drop_index:
            old = self.drop_index
            self.drop_index = new
            self._update_drop_indicator(old)

    def dragLeaveEvent(self, event):
        self._reordering = False
        self._update_drop_indicator(self.drop_index)
        self.drop_index = -1
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            event.ignore()          # external file -> let MainWindow handle it
            return
        if self.dragDropMode() == QAbstractItemView.NoDragDrop:
            event.ignore()
            return
        paths = list(self.main_window.input_files)
        rows = sorted({idx.row() for idx in self.selectedIndexes()})
        rows = [r for r in rows if 0 <= r < len(paths)]
        if rows:
            target = max(0, min(self.drop_index, len(paths)))
            new_order = self.main_window._reorder_paths(paths, rows, target)
            self.main_window.input_files = new_order
            self._update_drop_indicator(self.drop_index)
            self.drop_index = -1
            self._reordering = False
            self.main_window._refresh_list()
            self.main_window._refresh_table()
            self.main_window.statusBar().showMessage(
                i18n.t("已调整顺序，共 %d 个文件") % len(new_order)
            )
            # Safety net: a drag-reorder may swallow mouseReleaseEvent, so make
            # sure thumbnail decoding restarts (and auto-scroll is stopped) here
            # too.
            self.main_window._resume_thumb_batch()
            self._auto_scroll_timer.stop()
            self._auto_scroll_speed = 0.0
            event.accept()
            return
        event.ignore()

    def _insertion_index(self, pos):
        """Insertion seam index (0..count) for the thumbnail (IconMode) grid.

        The grid flows left-to-right and wraps by row, so "before/after" is
        decided by the cursor's horizontal position relative to the hovered
        cell's center -- NOT vertically (the old vertical rule drifted into the
        wrong row near row boundaries, making the seam at the *start* of a row
        unreachable). This lets you drop an item as the first cell of any row by
        hovering the left half of that row's first cell.
        """
        count = self.count()
        if count == 0:
            return 0
        idx = self.indexAt(pos)
        if not idx.isValid():
            # Off the grid: above the first row -> front; below/right -> end.
            first = self.visualRect(self.model().index(0, 0))
            return 0 if pos.y() < first.y() else count
        r = idx.row()
        rect = self.visualRect(idx)
        return r if pos.x() < rect.center().x() else r + 1

    def paintEvent(self, event):
        t0 = None
        if getattr(self.main_window, "_perf_enabled", False):
            t0 = time.perf_counter()
        super().paintEvent(event)
        self._draw_drop_indicator()
        if t0 is not None:
            self.main_window._perf_record_paint(
                (time.perf_counter() - t0) * 1000.0, self.state()
            )

    def _indicator_rect(self, index):
        """Bounding rect of the blue seam line for insertion `index`."""
        count = self.count()
        if index < 0 or count == 0:
            return None
        if self.viewMode() == QListWidget.IconMode:
            if index < count:
                rect = self.visualRect(self.model().index(index, 0))
                x = rect.x()
            else:
                rect = self.visualRect(self.model().index(count - 1, 0))
                x = rect.x() + rect.width()
            return QRect(x - 2, rect.y(), 4, rect.height())
        else:
            if index < count:
                rect = self.visualRect(self.model().index(index, 0))
                y = rect.y()
            else:
                rect = self.visualRect(self.model().index(count - 1, 0))
                y = rect.y() + rect.height()
            return QRect(rect.x(), y - 2, rect.width(), 4)

    def _update_drop_indicator(self, old_index):
        """Repaint only the indicator's seam (old + new) so dragging many items
        stays smooth instead of repainting the whole viewport every move."""
        for idx in (old_index, self.drop_index):
            r = self._indicator_rect(idx)
            if r is not None:
                self.viewport().update(r.adjusted(-2, -2, 2, 2))

    def _draw_drop_indicator(self):
        if self.drop_index < 0 or self.dragDropMode() == QAbstractItemView.NoDragDrop:
            return
        r = self._indicator_rect(self.drop_index)
        if r is None:
            return
        painter = QPainter(self.viewport())
        painter.fillRect(r, DROP_COLOR)
        painter.end()

    def wheelEvent(self, event):
        # Speed up vertical scrolling in the thumbnail (IconMode) view; the
        # default wheel step is too small. List mode keeps the native behavior.
        if self.viewMode() == QListWidget.IconMode and isinstance(event, QWheelEvent):
            delta = event.angleDelta().y()
            if delta != 0:
                self.verticalScrollBar().setValue(
                    self.verticalScrollBar().value() - delta * WHEEL_SPEED
                )
                event.accept()
                return
        super().wheelEvent(event)


class InputTableHeader(QHeaderView):
    """Horizontal header whose right-click opens the column menu.

    Overriding contextMenuEvent (rather than relying on the
    customContextMenuRequested signal) is the canonical, reliable way to pop a
    context menu on a QHeaderView -- the signal approach intermittently fails to
    fire on some Qt builds, which is why right-clicking the header did nothing.
    """

    def __init__(self, table, main_window):
        super().__init__(Qt.Horizontal, table)
        self.main_window = main_window

    def contextMenuEvent(self, event):
        self.main_window._on_table_header_context_menu(event.globalPos())
        event.accept()


class InputTableWidget(QTableWidget):
    """Details table that reorders whole rows by internal drag & drop.

    Each cell stores the file path in its UserRole so the order survives the
    move. The reorder is computed manually from the selected rows and the
    insertion index, which avoids Qt's internal-move quirk of dropping a row
    (and therefore a file) when only part of the row is selected.

    A blue insertion line is drawn in the seam above the target row.
    """

    def __init__(self, main_window):
        super().__init__(0, 0)
        self.main_window = main_window
        # Custom header so right-click reliably opens the column menu.
        header = InputTableHeader(self, main_window)
        self.setHorizontalHeader(header)
        # Explorer-style header: resizable + movable columns, clickable to sort
        # (custom sort handled by MainWindow), and a right-click menu to toggle
        # which columns are visible.
        header.setStretchLastSection(True)
        header.setSectionsMovable(True)
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setSortIndicatorShown(True)
        header.setHighlightSections(False)
        header.sectionClicked.connect(self.main_window._on_table_header_clicked)
        header.sectionResized.connect(self.main_window._on_table_section_resized)
        self.setTextElideMode(Qt.ElideRight)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setDropIndicatorShown(False)
        self.drop_index = -1

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.ignore()
        else:
            event.accept()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.ignore()
            return
        event.setDropAction(Qt.MoveAction)
        event.accept()
        new = self._insertion_index(_event_pos(event))
        if new != self.drop_index:
            old = self.drop_index
            self.drop_index = new
            self._update_drop_indicator(old)

    def dragLeaveEvent(self, event):
        self._update_drop_indicator(self.drop_index)
        self.drop_index = -1
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            event.ignore()
            return
        # Reorder based on the CURRENT DISPLAYED order, not on input_files
        # directly. Each cell stores its path in UserRole, so reading the
        # visible rows gives exactly what the user sees and drags -- correct
        # even when a sort is active (the old code used input_files, which
        # diverged from the displayed order once sorted and mis-placed files).
        displayed = []
        for r in range(self.rowCount()):
            it = self.item(r, 0)
            displayed.append(it.data(Qt.UserRole) if it is not None else None)
        rows = sorted({idx.row() for idx in self.selectedIndexes()})
        rows = [r for r in rows if 0 <= r < len(displayed)]
        if rows:
            target = max(0, min(self.drop_index, len(displayed)))
            new_order = self.main_window._reorder_paths(displayed, rows, target)
            self.main_window.input_files = new_order
            # A manual row reorder cancels any active sort: the rearranged order
            # is now the explicit custom order, so the header arrow clears.
            self.main_window._table_sort = None
            self._update_drop_indicator(self.drop_index)
            self.drop_index = -1
            self.main_window._refresh_table()
            self.main_window._refresh_list()
            self.main_window._save_table_layout()
            self.main_window.statusBar().showMessage(
                i18n.t("已调整顺序，共 %d 个文件") % len(new_order)
            )
            event.accept()
            return
        event.ignore()

    def _insertion_index(self, pos):
        n = self.rowCount()
        if n == 0:
            return 0
        idx = self.indexAt(pos)
        if not idx.isValid():
            first = self.visualRect(self.model().index(0, 0))
            return 0 if pos.y() < first.y() else n
        r = idx.row()
        rect = self.visualRect(idx)
        # Single-column vertical list: insert before the hovered row when the
        # cursor is above its vertical midpoint, after it otherwise.
        return r if pos.y() < rect.center().y() else r + 1

    def paintEvent(self, event):
        super().paintEvent(event)
        self._draw_drop_indicator()

    def _indicator_rect(self, index):
        n = self.rowCount()
        if index < 0 or n == 0:
            return None
        if index < n:
            rect = self.visualRect(self.model().index(index, 0))
            y = rect.y()
        else:
            rect = self.visualRect(self.model().index(n - 1, 0))
            y = rect.y() + rect.height()
        return QRect(rect.x(), y - 2, rect.width(), 4)

    def _update_drop_indicator(self, old_index):
        for idx in (old_index, self.drop_index):
            r = self._indicator_rect(idx)
            if r is not None:
                self.viewport().update(r.adjusted(-2, -2, 2, 2))

    def _draw_drop_indicator(self):
        r = self._indicator_rect(self.drop_index)
        if r is None:
            return
        painter = QPainter(self.viewport())
        painter.fillRect(r, DROP_COLOR)
        painter.end()


class PreviewScroll(QWidget):
    """Image preview viewport: wheel zooms and left-drag pans.

    zoom_changed(float): 逻辑缩放倍率变化（1.0 = 100%），供缩放百分比显示同步。

    ⚠️ 为什么不用 ``QGraphicsView`` + ``QGraphicsPixmapItem``（2026-12-28 重写）：
    旧实现用 view 矩阵变换缩放、由 ``QGraphicsPixmapItem`` 的 SmoothTransformation
    做双线性重采样，带来两桩用户可见的毛病：

    1. **高分辨率图缩小后锯齿/噪点**：``QGraphicsPixmapItem`` 的平滑只是 2×2
       邻域双线性，缩小 2 倍以上时大量源像素被跳过（没有 mipmap / 面积平均），
       噪点图与细线条出现锯齿、莫尔纹。
    2. **拖动平移时噪点图"闪"**：view 每平移 1 逻辑像素，双线性采样的相位就变
       一次，噪声图的每个像素都被重新加权 → 整幅噪点在拖动时持续闪动；高 DPI
       （150%）下滚动步长还对应 1.5 设备像素，小数偏移让相位抖动更明显。

    新实现自己掌握设备像素网格：

    * 缩放比例 ``_scale`` 以「设备像素 / 源图像素」存储；缩小（<1）时用
      ``QImage.scaled(SmoothTransformation)`` 做面积平均（Qt 的平滑缩小是
      带权平均，棋盘格缩到 1/4 输出均值 127、零方差），并按当前比例生成设备
      像素级的显示位图缓存；放大 / 1:1 直接最近邻画源图（保持硬像素）。
    * 平移只改整数**设备像素**偏移；绘制缓存位图时 1 图像像素 ↔ 1 设备像素
      原样拷贝，不做任何重采样 → 拖动时噪声稳定、不闪。
    * ``WA_OpaquePaintEvent`` + 每次整视口重绘，避免"先擦背景再画图"的闪烁。
    * 对外保留旧 API（set_pixmap / zoom / zoom_to_actual / fit / wheelEvent /
      transform / scale / resetTransform），主窗口与既有测试无需改调用方式。
      不再提供 QGraphicsView 的滚动条：拖动画布平移（与图片查看器一致），
      视口也不再被滚动条吃掉 16px。
    """

    _BG_COLOR = QColor(30, 30, 30)
    #: 缩小态显示位图缓存上限（像素数，约 128MB ARGB）；超过则退回最近邻直绘。
    _DISPLAY_MAX_PIXELS = 32_000_000
    #: 源图单边超过它时先做一级平滑缩小并缓存，避免每次缩放（滚轮）都从 8K 起算。
    _MIP_MAX_SIDE = 4096
    #: 手动缩放（按钮/滚轮）的逻辑倍率上下限：1600% / 2%。
    _ZOOM_MIN = 0.02
    _ZOOM_MAX = 16.0

    zoom_changed = Signal(float)

    def __init__(self, parent_dialog):
        super().__init__(parent_dialog)
        self.dialog = parent_dialog
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.WheelFocus)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._source = QImage()
        self._base_img = None
        self._display = None
        self._display_dirty = True
        #: 设备像素 / 源图像素。用「设备像素」做基准，拖动平移/绘制才能落在
        #: 整数设备像素上（150% 缩放下 1 逻辑像素 = 1.5 设备像素，不是整数）。
        self._scale = self._dpr()
        #: 显示位图左上角在视口 **设备像素** 坐标里的整数偏移。
        self._off_x = 0
        self._off_y = 0
        self._dragging = False
        self._drag_pos = QPointF()
        self._drag_off = (0, 0)
        self._fit_on_show = True
        self._fit_retries = 0

    # ------------------------------------------------------------ 基础工具
    def _dpr(self):
        return float(self.devicePixelRatioF()) or 1.0

    def viewport(self):
        """兼容旧 ``QGraphicsView.viewport()`` API：本控件本身就是绘制视口。"""
        return self

    def sizeHint(self):
        return QSize(480, 360)

    def _display_dims(self, scale=None):
        """当前缩放下的显示位图尺寸（设备像素，整数）。"""
        if self._source.isNull():
            return 0, 0
        if scale is None:
            scale = self._scale
        w = max(1, int(round(self._source.width() * scale)))
        h = max(1, int(round(self._source.height() * scale)))
        return w, h

    def _mark_display_dirty(self):
        self._display = None
        self._display_dirty = True

    def _downscaled_base(self):
        """源图超过 ``_MIP_MAX_SIDE`` 时生成并缓存一级平滑缩小底图。"""
        src = self._source
        if max(src.width(), src.height()) <= self._MIP_MAX_SIDE:
            return src
        if self._base_img is None:
            if src.width() >= src.height():
                w = self._MIP_MAX_SIDE
                h = max(1, int(round(
                    src.height() * self._MIP_MAX_SIDE / src.width())))
            else:
                h = self._MIP_MAX_SIDE
                w = max(1, int(round(
                    src.width() * self._MIP_MAX_SIDE / src.height())))
            self._base_img = src.scaled(
                w, h,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation)
        return self._base_img

    def _ensure_display(self):
        """按需重建缩小态的显示位图（高质量面积平均，设备像素 1:1）。"""
        if not self._display_dirty:
            return
        self._display_dirty = False
        self._display = None
        if self._source.isNull():
            return
        # 放大 / 1:1：不缓存大图（高倍放大可能几百 MB），直接最近邻画源图。
        if self._scale >= 1.0 - 1e-9:
            return
        disp_w, disp_h = self._display_dims()
        if disp_w * disp_h > self._DISPLAY_MAX_PIXELS:
            # 极端情形（8K 图缩到接近 1:1 但仍是缩小）：退回最近邻直绘防 OOM。
            return
        base = self._downscaled_base()
        if disp_w > base.width() or disp_h > base.height():
            # 目标比 mip 大（8K 图缩到 0.6~1.0 之间）→ 用源图保细节。
            base = self._source
        img = base.scaled(
            disp_w, disp_h,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation)
        # 标成当前 DPR：drawImage 时 1 图像像素 = 1 设备像素，不触发任何重采样。
        img.setDevicePixelRatio(self._dpr())
        self._display = img

    def _clamp_offset(self):
        """把偏移限制在合法范围：图小于视口→居中；图大于视口→不露空白边。"""
        if self._source.isNull():
            self._off_x = self._off_y = 0
            return
        rect = self.viewport().rect()
        if rect.width() <= 0 or rect.height() <= 0:
            return
        dpr = self._dpr()
        vp_w = int(round(rect.width() * dpr))
        vp_h = int(round(rect.height() * dpr))
        disp_w, disp_h = self._display_dims()
        if disp_w <= vp_w:
            self._off_x = (vp_w - disp_w) // 2
        else:
            self._off_x = max(vp_w - disp_w, min(0, self._off_x))
        if disp_h <= vp_h:
            self._off_y = (vp_h - disp_h) // 2
        else:
            self._off_y = max(vp_h - disp_h, min(0, self._off_y))

    def _center_offset(self):
        rect = self.viewport().rect()
        dpr = self._dpr()
        vp_w = int(round(rect.width() * dpr))
        vp_h = int(round(rect.height() * dpr))
        disp_w, disp_h = self._display_dims()
        self._off_x = (vp_w - disp_w) // 2
        self._off_y = (vp_h - disp_h) // 2
        self._clamp_offset()

    # ------------------------------------------------------------ 公开 API
    def set_pixmap(self, pixmap):
        if pixmap is None or pixmap.isNull():
            self._source = QImage()
        elif isinstance(pixmap, QPixmap):
            self._source = pixmap.toImage()
        else:
            self._source = QImage(pixmap)
        if not self._source.isNull():
            self._source.setDevicePixelRatio(1.0)
        self._base_img = None
        self._mark_display_dirty()
        self._clamp_offset()
        self.update()
        self._emit_zoom_changed()

    # 兼容旧 QGraphicsView 的变换 API（测试与调用点用 transform().m11() 读缩放）
    def transform(self):
        m = self._scale / self._dpr()
        t = QTransform()
        t.scale(m, m)
        return t

    def _emit_zoom_changed(self):
        """把当前逻辑缩放倍率（1.0 == 100%）同步给百分比显示。"""
        self.zoom_changed.emit(self.transform().m11())

    def resetTransform(self):
        self._scale = self._dpr()      # 逻辑 1:1（m11 == 1.0）
        self._mark_display_dirty()
        self._clamp_offset()
        self.update()
        self._emit_zoom_changed()

    def scale(self, sx, sy=None):
        """相对当前缩放再乘 ``sx``（对齐 QGraphicsView.scale 的调用语义）。"""
        self._scale *= sx
        self._mark_display_dirty()
        self._clamp_offset()
        self.update()
        self._emit_zoom_changed()

    def _zoom_to_scale(self, new_scale, anchor):
        old_scale = self._scale
        if old_scale <= 0 or new_scale <= 0:
            return
        dpr = self._dpr()
        ax = anchor.x() * dpr
        ay = anchor.y() * dpr
        # 锚点下的源图坐标在缩放前后保持不动（等价 AnchorUnderMouse）。
        u = (ax - self._off_x) / old_scale
        v = (ay - self._off_y) / old_scale
        self._scale = new_scale
        self._off_x = int(round(ax - u * new_scale))
        self._off_y = int(round(ay - v * new_scale))
        self._mark_display_dirty()
        self._clamp_offset()
        self.update()
        self._emit_zoom_changed()

    def _center_anchor(self):
        r = self.viewport().rect()
        return QPointF(r.width() / 2.0, r.height() / 2.0)

    @classmethod
    def _snap_to_zoom_grid(cls, cur, factor):
        """不在 √√2 刻度网格上时，返回首次缩放应吸附到的刻度倍率，否则 None。

        刻度为 2^(k/4)：按钮每次 ±1 格（√√2），滚轮 ±2 格（√2），
        两套步进共享同一网格，混用也不会错位。``fit()`` 常落在任意倍率
        （如 47.3%），此时首次放大/缩小先对齐到「不小于 / 不大于当前倍率」
        的最近刻度，不额外乘一次 factor；之后每次才按倍率步进。
        """
        k = math.log2(cur) * 4.0
        if abs(k - round(k)) < 1e-6:
            return None
        snapped_k = math.ceil(k) if factor > 1 else math.floor(k)
        return min(cls._ZOOM_MAX, max(cls._ZOOM_MIN, 2.0 ** (snapped_k / 4.0)))

    def zoom(self, factor, anchor=None):
        if factor <= 0:
            return
        cur = self._scale / self._dpr()
        snapped = self._snap_to_zoom_grid(cur, factor)
        if snapped is not None:
            target = snapped
        else:
            # 夹到 [2%, 1600%] 而非「越界即整次忽略」，这样滚轮/按钮能精确停在
            # 1600%（不会因为接近上限的一步越过 16 被丢弃而永远够不到上限）。
            target = min(self._ZOOM_MAX, max(self._ZOOM_MIN, cur * factor))
        if abs(target - cur) < 1e-9:
            return
        if anchor is None:
            anchor = self._center_anchor()
        self._zoom_to_scale(target * self._dpr(), anchor)

    def zoom_to_actual(self):
        """Reset zoom to 100% (1 source pixel == 1 logical pixel).

        ``_scale`` 的单位是「设备像素 / 源像素」，而对外逻辑倍率是
        ``_scale / _dpr()``（见 ``transform()``）。所以 1:1 必须设成
        ``_dpr()`` 而非 1.0；否则在 150% 缩放下会落到 1/1.5 ≈ 67%。
        """
        if self._source.isNull():
            return
        self._zoom_to_scale(self._dpr(), self._center_anchor())

    def fit(self):
        if self._source.isNull() or not self.isVisible():
            return
        vp = self.viewport()
        rect = vp.rect()
        if rect.width() <= 0 or rect.height() <= 0:
            # 几何尚未就绪（刚 setVisible / 布局未落定）→ 下一拍再试。
            retries = getattr(self, "_fit_retries", 0)
            if retries < 8:
                self._fit_retries = retries + 1
                QTimer.singleShot(0, self.fit)
            return
        self._fit_retries = 0
        pw = self._source.width()
        ph = self._source.height()
        if pw <= 0 or ph <= 0:
            return
        dpr = self._dpr()
        # 逻辑缩放 s = min(vp_w/pw, vp_h/ph)；_scale 是设备像素/源像素。
        s = min(rect.width() / pw, rect.height() / ph)
        scale = s * dpr
        # 四舍五入后若显示位图比视口多 1px，微调避免裁掉一条边（无滚动条可滚）。
        vp_w = int(round(rect.width() * dpr))
        vp_h = int(round(rect.height() * dpr))
        disp_w, disp_h = self._display_dims(scale)
        if disp_w > vp_w or disp_h > vp_h:
            scale = min(vp_w / pw, vp_h / ph)
        # 与旧实现保持同一调用序：先 resetTransform 再从 1:1 乘 scale，
        # 重复调用 fit 结果一致（测试按 resetTransform 调用做断言）。
        self.resetTransform()
        self.scale(scale / dpr, scale / dpr)
        self._center_offset()
        self._fit_on_show = False
        self.update()

    # ------------------------------------------------------------ 事件
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self._BG_COLOR)
        if not self._source.isNull():
            self._ensure_display()
            dpr = self._dpr()
            if self._display is not None:
                # 显示位图已按当前 DPR 生成、1 像素 = 1 设备像素：整数设备偏移
                # 绘制是精确平移拷贝，不触发重采样 → 拖动零闪烁。
                painter.drawImage(
                    QPointF(self._off_x / dpr, self._off_y / dpr),
                    self._display)
            else:
                # 无缓存（放大 / 1:1 / 超上限极端缩小）→ 最近邻直绘源图。
                # 设备坐标映射：x_dev = off_x + u * disp_w / src_w；平移只改
                # 整数 off_x，最近邻取样网格整体平移（平移不变），同样不闪。
                disp_w, disp_h = self._display_dims()
                painter.save()
                painter.translate(self._off_x / dpr, self._off_y / dpr)
                painter.scale(
                    disp_w / (self._source.width() * dpr),
                    disp_h / (self._source.height() * dpr))
                painter.setRenderHint(
                    QPainter.RenderHint.SmoothPixmapTransform, False)
                painter.drawImage(0, 0, self._source)
                painter.restore()
        painter.end()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._clamp_offset()
        self.update()

    def wheelEvent(self, event):
        # Zoom around the cursor; never scroll the view.
        factor = ZOOM_WHEEL_FACTOR if event.angleDelta().y() > 0 else 1 / ZOOM_WHEEL_FACTOR
        self.zoom(factor, event.position())
        event.accept()

    def mousePressEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and not self._source.isNull()):
            self._dragging = True
            self._drag_pos = event.position()
            self._drag_off = (self._off_x, self._off_y)
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (self._dragging
                and event.buttons() & Qt.MouseButton.LeftButton):
            delta = event.position() - self._drag_pos
            dpr = self._dpr()
            # 只落整数设备像素：拖动过程绝不出现半像素偏移（半像素会导致
            # 任何重绘都重新采样一次 → 噪点图闪）。
            self._off_x = self._drag_off[0] + int(round(delta.x() * dpr))
            self._off_y = self._drag_off[1] + int(round(delta.y() * dpr))
            self._clamp_offset()
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self._fit_on_show:
            # 延迟到下一事件循环再 fit：setVisible 触发的布局重算（resize）是异步
            # 的，立即 fit 会拿到 0/旧的视口尺寸，把图片缩得过小。
            QTimer.singleShot(0, self.fit)


# 预览单次缩放倍率：滚轮 √2（两格 = 2×），按钮 √√2（四击 = 2×）。
ZOOM_WHEEL_FACTOR = math.sqrt(2.0)
ZOOM_BUTTON_FACTOR = math.sqrt(math.sqrt(2.0))


def _zoom_percent_text(logical_scale):
    """逻辑缩放倍率 → 百分比显示（1.0 → "100%"），最小显示 1%。"""
    return "%d%%" % max(1, int(round(float(logical_scale) * 100)))


class _PreviewLoader(QThread):
    """在 GUI 线程之外解码预览图，避免双击预览大图时主线程卡顿。

    之前 ``PreviewDialog.__init__`` 直接在 GUI 线程里 ``_display_path``（JXL 走
    djxl 子进程、AVIF 走 Pillow，皆为同步阻塞）+ ``QPixmap(path)``（整图全分辨率
    解码），大图会冻结事件循环，表现为「顿一下 / 短暂无响应」。

    本 worker 把解码放到后台线程，并向 GUI 线程回传 ``QImage``（**不是**
    ``QPixmap``——QPixmap 必须留在 GUI 线程，跨线程创建会崩溃）。解码分辨率按
    预览可视区（窗口尺寸 × DPR）上限钳制：预览本就 fit-to-window，解 8k 原图纯属
    浪费算力与内存，按显示尺寸解码即可。
    """

    loaded = Signal(QImage)
    failed = Signal(str)

    def __init__(self, path, max_w, max_h):
        super().__init__()
        self.path = path
        self.max_w = max(1, int(max_w))
        self.max_h = max(1, int(max_h))

    def run(self):
        try:
            display = _display_path(self.path)
            if display is None:
                self.failed.emit(self.path)
                return
            reader = QImageReader(display)
            size = reader.size()
            w = size.width() if size.isValid() else 0
            h = size.height() if size.isValid() else 0
            if w > 0 and h > 0 and (w > self.max_w or h > self.max_h):
                scale = min(self.max_w / w, self.max_h / h)
                reader.setScaledSize(
                    QSize(max(1, int(w * scale)), max(1, int(h * scale)))
                )
            img = reader.read()
            if img.isNull():
                self.failed.emit(self.path)
                return
            self.loaded.emit(img)
        except Exception:
            self.failed.emit(self.path)


class PreviewDialog(QDialog):
    """Centered image preview with wheel zoom and drag-to-pan."""

    def __init__(self, path, parent=None):
        super().__init__(parent)
        self.path = path
        self._closed = False
        self._loader = None      # 后台解码线程（异步预览时）
        self._center = None      # 当前中央控件（占位 / 预览 / 错误）
        self.scroll = None
        # EXR 是浮点 HDR，不渲染像素，只解析并展示头部元数据（纯头部读取，很快，
        # 保持同步即可）。其余格式改为异步加载：先放「加载中」占位，由 _PreviewLoader
        # 在子线程解码，完成后在 GUI 线程把 QImage 转 QPixmap 并替换占位。这样双击
        # 大图不再冻结事件循环（顿一下 / 短暂无响应）。
        is_exr = path.lower().endswith(".exr")

        name = os.path.basename(path)
        self.setWindowTitle(i18n.t("预览：%s") % name)

        # Do not grow larger than the parent (main) window.
        if parent is not None:
            pw, ph = parent.width(), parent.height()
            w = min(int(pw * 0.85), pw)
            h = min(int(ph * 0.85), ph)
            self.resize(w, h)
            self.move(
                parent.x() + (pw - w) // 2,
                parent.y() + (ph - h) // 2,
            )

        root = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.zoom_in_button = QPushButton(i18n.t("放大 +"))
        self.zoom_out_button = QPushButton(i18n.t("缩小 -"))
        self.zoom_actual_button = QPushButton("1:1")
        self.fit_button = QPushButton(i18n.t("适应窗口"))
        self.zoom_label = QLabel("100%")
        self.zoom_label.setMinimumWidth(48)
        self.zoom_label.setAlignment(Qt.AlignCenter)
        self.zoom_label.setToolTip(i18n.t("当前预览缩放比例"))
        self.close_button = QPushButton(i18n.t("关闭"))
        bar.addWidget(self.zoom_in_button)
        bar.addWidget(self.zoom_out_button)
        bar.addWidget(self.zoom_actual_button)
        bar.addWidget(self.fit_button)
        bar.addWidget(self.zoom_label)
        bar.addStretch(1)
        bar.addWidget(self.close_button)
        root.addLayout(bar)

        if is_exr:
            # EXR 是浮点 HDR 格式，不渲染像素；仅解析并展示头部元数据。
            try:
                meta = formats.parse_exr_header(path)
                msg = QLabel(formats.exr_metadata_text(meta))
            except Exception as exc:
                msg = QLabel(i18n.t("无法解析 EXR 头部：%s") % exc)
            msg.setAlignment(Qt.AlignTop)
            msg.setWordWrap(True)
            # 等宽字体更易读元数据
            font = msg.font()
            font.setFamily("Consolas, Menlo, monospace")
            msg.setFont(font)
            self._set_center(msg)
        else:
            loading = QLabel(i18n.t("正在加载预览…"))
            loading.setAlignment(Qt.AlignCenter)
            loading.setWordWrap(True)
            self._set_center(loading)
            self._start_loader(path)

        # 无渲染对象（EXR 元数据 / 加载失败）时隐藏缩放按钮。
        if self.scroll is None:
            self.zoom_in_button.hide()
            self.zoom_out_button.hide()
            self.zoom_actual_button.hide()
            self.fit_button.hide()
            self.zoom_label.hide()

        self.zoom_in_button.clicked.connect(lambda: self._zoom(ZOOM_BUTTON_FACTOR))
        self.zoom_out_button.clicked.connect(lambda: self._zoom(1 / ZOOM_BUTTON_FACTOR))
        self.zoom_actual_button.clicked.connect(self._zoom_actual)
        self.fit_button.clicked.connect(self._fit)
        self.close_button.clicked.connect(self.close)

    def _on_zoom_changed(self, logical_scale):
        self.zoom_label.setText(_zoom_percent_text(logical_scale))

    # ------------------------------------------------------------------
    # 异步预览加载
    # ------------------------------------------------------------------
    def _set_center(self, widget):
        """替换中央区域（工具栏之下）的控件，旧控件延迟销毁。"""
        if self._center is not None:
            self.layout().removeWidget(self._center)
            self._center.deleteLater()
        self._center = widget
        self.layout().addWidget(widget, stretch=1)

    def _start_loader(self, path):
        """启动后台解码线程；默认按原生分辨率解码，仅超大图做 OOM 保护。

        解码不再为 fit 而缩小：一般截图 / 照片（单边 ≤ ``_PREVIEW_OOM_CAP``）一律
        原生解码，fit 到窗口时永远是「从大到小缩」，清晰无糊。单边超过
        ``_PREVIEW_OOM_CAP`` 的超巨图（8K+ / 拼接图）才等比缩到此值以内，避免
        一次性解码吃光内存。
        """
        # 传入 OOM 保护上限作为唯一钳制：worker 仅在原图单边超过它时才缩放，
        # 否则按原生分辨率解码。
        max_w = max_h = _PREVIEW_OOM_CAP
        loader = _PreviewLoader(path, max_w, max_h)
        loader.loaded.connect(self._on_preview_loaded)
        loader.failed.connect(self._on_preview_failed)
        loader.finished.connect(loader.deleteLater)
        self._loader = loader
        loader.start()

    def _on_preview_loaded(self, img):
        if self._closed:
            return
        pix = QPixmap.fromImage(img)
        self.scroll = PreviewScroll(self)
        self.scroll.set_pixmap(pix)
        self._set_center(self.scroll)
        # 显式延迟一拍 fit：_set_center 把 scroll 加入布局，dialog 尺寸此时才最终
        # 落定；若立即 fit 会拿到 0 / 旧的 viewport 而缩得偏小（scroll.showEvent
        # 里的 singleShot 也可能在 dialog 布局完成前触发）。fit() 内部对
        # viewport<=0 有重试兜底，双保险确保用最终尺寸 fit。
        QTimer.singleShot(0, self.scroll.fit)
        self.scroll.zoom_changed.connect(self._on_zoom_changed)
        self._on_zoom_changed(self.scroll.transform().m11())
        self.zoom_in_button.show()
        self.zoom_out_button.show()
        self.zoom_actual_button.show()
        self.fit_button.show()
        self.zoom_label.show()

    def _on_preview_failed(self, path):
        if self._closed:
            return
        self.scroll = None
        msg = QLabel(self._preview_error_message(path))
        msg.setAlignment(Qt.AlignCenter)
        msg.setWordWrap(True)
        self._set_center(msg)
        self.zoom_in_button.hide()
        self.zoom_out_button.hide()
        self.zoom_actual_button.hide()
        self.fit_button.hide()
        self.zoom_label.hide()

    def closeEvent(self, event):
        # 关闭时若后台解码仍在跑，置标志并请求线程退出；线程结束后自清理。
        self._closed = True
        if self._loader is not None:
            self._loader.quit()
        super().closeEvent(event)

    @staticmethod
    def _preview_error_message(path):
        """Return a user-friendly failure message for the preview dialog.

        JXL files need djxl; when libjxl is not on PATH we surface a specific
        hint instead of the generic "cannot load" text.
        """
        name = os.path.basename(path)
        if path.lower().endswith(".jxl"):
            if converter.find_tool("djxl") is None:
                return (
                    i18n.t("无法预览 JXL 文件：未检测到 libjxl 的 djxl 工具。\n\n"
                    "请确认 libjxl 已正确安装，并将其所在目录加入系统的 PATH 环境变量。")
                )
            return (
                i18n.t("无法加载 JXL 图片：%s\n\n"
                "djxl 解码失败，文件可能损坏或不受支持。") % name
            )
        return i18n.t("无法加载图片：%s") % name

    def _zoom(self, factor):
        if self.scroll is not None:
            self.scroll.zoom(factor)

    def _fit(self):
        if self.scroll is not None:
            self.scroll.fit()

    def _zoom_actual(self):
        if self.scroll is not None:
            self.scroll.zoom_to_actual()


class _AutoSizeSpinBox(QSpinBox):
    """0 显示为空白、让 QLineEdit 的「自动」占位虚字透出的整数参数框。

    - 覆盖 textFromValue：0 → ""，让内部 lineEdit 的占位虚字显现
      （QSpinBox.setSpecialValueText("") 会被 Qt 视为「未设置」，0 仍显示 "0"）。
    - 覆盖 validate：空串视为合法，否则 QSpinBox 的 interpretText() 会把删空的
      文本回滚成旧数值，表现为「输入数字后删不掉」。
    - 覆盖 valueFromText：空串 → 0（自动）。
    仍继承 QSpinBox，setValue/value/sizeHint 及既有布局约定全部不变。
    """

    def textFromValue(self, value):
        return "" if value == 0 else str(value)

    def valueFromText(self, text):
        return 0 if not str(text).strip() else super().valueFromText(text)

    def validate(self, text, pos):
        if not str(text).strip():
            return QValidator.State.Acceptable, text, pos
        return super().validate(text, pos)


class _ElidableSummaryLabel(QLabel):
    """动作标题：窄面板下右侧省略号 + tooltip 全名，绝不撑出横向滚动条。

    英文 "Shadows/Highlights" 等长动作名在默认窗口的紧凑动作列表里放不下；
    QLabel 即使 wordWrap=True 仍以最长单词作为 minimumSizeHint，把
    QListWidget 撑出横向滚动条。这里用 Ignored 水平策略让布局可任意压缩，
    并在 resizeEvent 中做 elideText，保持单行高度不换行。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._full_text = ""

    def setText(self, text):
        self._full_text = str(text)
        self.setToolTip(self._full_text)
        super().setText(self._full_text)
        self._elide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()

    def _elide(self):
        if not self._full_text:
            return
        fm = QFontMetrics(self.font())
        elided = fm.elidedText(self._full_text, Qt.ElideRight,
                               max(1, self.width()))
        if elided != self.text():
            super().setText(elided)


class ActionItemWidget(QWidget):
    """动作列表项的 widget：折叠按钮 + 勾选框 + 摘要 + inline 参数 + 紧凑按钮。

    布局（2 行）：
        行 1: [▾ 折叠] [☑ 启用] [摘要 stretch] [上移] [下移] [移除]
        行 2: QGridLayout(2 列: label, widget) 装 inline 参数（按 type 动态生成）
              —— 折叠时整行隐藏
    参数变化调 ``on_change(item, key, value)`` 通知 MainWindow，
    主线程用 250ms 防抖触发预览刷新。折叠状态存 ``action._collapsed`` 跨会话恢复。

    历史上试过 FlowLayout（按可用宽度自动换行），但 PySide6 中 Python 派生
    QLayout 的 setGeometry 不会被 C++ 端 dispatch，导致 _do_layout 从不执行。
    改为 QGridLayout(2 列) 后稳定可靠：label 列固定宽度、widget 列 stretch=1
    占满剩余；多参数时自动换行（每行一对 label + widget）。
    """

    def __init__(self, action=None, on_change=None, parent=None):
        super().__init__(parent)
        self.item = None
        self.action = dict(action) if isinstance(action, dict) else {}
        self.on_change = on_change
        self._block_change = False
        self._param_widgets = {}
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 4, 8, 4)
        root.setSpacing(3)
        # 第 1 行：折叠 + 勾选 + 摘要(stretch) + 三个紧凑按钮
        top_row = QHBoxLayout()
        top_row.setSpacing(4)
        # 折叠按钮：模仿 QComboBox 下拉按钮样式（正方形 + ▼ 向下箭头）。
        # ⚠️ 不要 setCheckable(True)：checkable 按钮点击后会保持「已按下」状态
        # （原生变蓝、Fusion 颜色变深），用户要求只转箭头方向、不呈现按下态。
        # 改为非 checkable + 自己用 clicked 维护 self._collapsed 状态。
        self.collapse_btn = QToolButton()
        self.collapse_btn.setArrowType(Qt.DownArrow)
        self.collapse_btn.setFixedSize(20, 20)
        self.collapse_btn.setToolTip(i18n.t("折叠/展开参数"))
        self._collapsed = False  # 折叠按钮为非 checkable，状态自己维护
        # ⚠️ 用 AlignVCenter 而非 AlignTop：AlignTop 会把 20px 的小控件贴到
        # 行顶，而旁边的文字/勾选框基线偏下 → 视觉上「上漂」（原生下折叠
        # 按钮上漂、Fusion 下勾选框上漂，都是同一根因）。垂直居中统一对齐。
        top_row.addWidget(self.collapse_btn, 0, Qt.AlignVCenter)
        self.enable_check = QCheckBox()
        self.enable_check.setChecked(bool(self.action.get("enabled", True)))
        self.enable_check.setToolTip(
            i18n.t("取消勾选可临时停用该动作（参数保留，不会被应用）"))
        top_row.addWidget(self.enable_check, 0, Qt.AlignVCenter)
        self.summary_label = _ElidableSummaryLabel()
        if self.action:
            self.summary_label.setText(self._summary_text())
        top_row.addWidget(self.summary_label, stretch=1)
        # 三个紧凑按钮（与标题同行，不另起一行）
        # 用户要求：高度用默认（QPushButton 标准高度），宽度紧凑。
        # 最大宽度用固定常量 _ACTION_BTN_MAX_WIDTH（不按 sizeHint 自适应，否则按钮过大）；
        # 英文「Move up / Move down / Remove」在紧凑面板里会被截断，已简化为
        # 「Up / Down / Del」，在该固定宽度内可完整显示。
        self.up_button = QPushButton(i18n.t("上移"))
        self.down_button = QPushButton(i18n.t("下移"))
        self.remove_button = QPushButton(i18n.t("移除"))
        for b in (self.up_button, self.down_button, self.remove_button):
            b.setMaximumWidth(_ACTION_BTN_MAX_WIDTH)
            top_row.addWidget(b)
        root.addLayout(top_row)
        # 第 2 行：inline 参数（可折叠）
        # 用 QGridLayout(2 列: label, widget)：
        # PySide6 中 Python 派生的 QLayout 子类的 setGeometry 不会被 C++ 端
        # 调到（_do_layout 从不执行）。QGridLayout 是 Qt 原生实现，cascade 稳。
        # widget 列 stretch=1：数值参数行是「参数名 | 拖拽条(撑满中间) |
        # 数字框(右)」，拖拽条要占满参数名与数字框之间的全部剩余空间，所以控件
        # 列必须可拉伸。下拉参数行里该列虽被拉宽，但下拉框用 AlignLeft + 末尾
        # setMaximumWidth 钉到同动作 SpinBox 宽，只靠左显示、不顶满
        # （见 _build_param_widgets 末尾集中约束）。
        self.params_container = QWidget()
        if self.action:
            param_layout = QGridLayout(self.params_container)
            param_layout.setContentsMargins(0, 0, 0, 0)
            param_layout.setHorizontalSpacing(8)
            param_layout.setVerticalSpacing(4)
            param_layout.setColumnStretch(0, 0)  # label 列：内容宽度
            param_layout.setColumnStretch(1, 1)  # 控件列：可拉伸，拖拽条撑满中间
            self._next_param_row = 0
            self._param_widgets = self._build_param_widgets(param_layout)
            if self._param_widgets:
                root.addWidget(self.params_container)
                self.collapse_btn.clicked.connect(self._on_collapse_clicked)
                # 同步初始折叠状态（默认展开；用户上次折叠过则仍折叠）
                if self.action.get("_collapsed", False):
                    self._set_collapsed(True)

    def _set_collapsed(self, collapsed):
        """切换折叠状态：只转箭头方向，按钮不保持「已按下」外观。"""
        self._collapsed = bool(collapsed)
        self.collapse_btn.setArrowType(
            Qt.RightArrow if self._collapsed else Qt.DownArrow)
        self.params_container.setVisible(not self._collapsed)
        if self.item is not None:
            # 宽度交给 QListWidget 视口，只更新折叠后的高度
            self.item.setSizeHint(QSize(0, self.sizeHint().height()))

    def _on_collapse_clicked(self):
        """折叠按钮点击：翻转折叠状态（非 checkable，按钮点击后自动弹起）。"""
        collapsed = not getattr(self, "_collapsed", False)
        self._set_collapsed(collapsed)
        # 持久化 UI 状态到 action dict（_collapsed=True 表示折叠）
        if self.item is not None:
            data = self.item.data(Qt.UserRole)
            if isinstance(data, dict):
                data["_collapsed"] = collapsed
                self.item.setData(Qt.UserRole, data)

    def _on_collapse_toggled(self, checked):
        """兼容旧接口（toggled 语义，按钮曾为 checkable）：
        checked=True=展开，=False=折叠。新流程走 _on_collapse_clicked。"""
        self._set_collapsed(not checked)

    def _summary_text(self):
        """用 MainWindow._action_summary 派生摘要文本（保留作为类型指示）。"""
        from jxlforge import main_window as _mw
        try:
            return _mw.MainWindow._action_summary(None, self.action)
        except Exception:
            # 兜底也走 t()：直接返回原始 ID 会让英文界面冒出中文。
            return i18n.t(self.action.get("type", ""))

    def _add_param(self, grid, label, widget, no_slider=False):
        """Add 'label: widget' as a row in a QGridLayout (label=左, widget=右)。

        数值参数（QSpinBox / QDoubleSpinBox）：
        - 普通数值（强度/角度/透明度/截断/曝光/阴影高光/饱和度等）：行内嵌
          「拖拽条(撑满中间) + 数字框(右)」——拖拽条放参数名与数字框中间，
          数字框在条右边（用户 2026-09-09 要求）。拖拽条与数字框双向同步，
          互不触发循环回调。
        - 像素类参数（宽/高/裁剪左·上·宽·高/模糊半径/字号）：``no_slider=True``
          不给拖拽条——像素数值拖滑块没有意义，且 0–100000 的量程拖拽根本不精确。
          此时数字框用 HBox + 右侧 spacer 占位，保持自然宽度、靠左显示，不拉伸
          成整列宽（否则与带滑块的参数观感不一致）。

        下拉参数（NoFlickerComboBox）：靠左、宽度自适应（不顶满该列），宽度由
        _build_param_widgets 末尾集中 setMaximumWidth 钉到同动作 SpinBox 宽，
        长标签也不会撑爆整列。

        文本参数（QLineEdit）：原样放置。
        """
        lbl = QLabel(label)
        lbl.setStyleSheet("color: gray;")
        row = self._next_param_row
        self._next_param_row += 1
        grid.addWidget(lbl, row, 0)
        if not no_slider and isinstance(widget, (QSpinBox, QDoubleSpinBox)):
            slider = self._make_param_slider(widget)
            self._param_sliders[widget] = slider
            ctrl = QWidget()
            hb = QHBoxLayout(ctrl)
            hb.setContentsMargins(0, 0, 0, 0)
            hb.setSpacing(6)
            hb.addWidget(slider, 1)     # stretch=1：拖拽条撑满参数名与数字框之间
            hb.addWidget(widget, 0)     # stretch=0：数字框自然宽、居右
            grid.addWidget(ctrl, row, 1)
        elif no_slider and isinstance(widget, (QSpinBox, QDoubleSpinBox)):
            # 像素类参数不带拖拽条：用 HBox + 右侧 spacer 吃掉 stretch 列的剩余
            # 空间，使数字框保持自然宽度并靠左，不拉伸成整列宽。
            ctrl = QWidget()
            hb = QHBoxLayout(ctrl)
            hb.setContentsMargins(0, 0, 0, 0)
            hb.setSpacing(6)
            hb.addWidget(widget, 0)     # stretch=0：自然宽、靠左
            hb.addStretch(1)            # 吃掉剩余空间
            grid.addWidget(ctrl, row, 1)
        elif isinstance(widget, NoFlickerComboBox):
            # 靠左 + 垂直居中：控件列虽被拉宽（供拖拽条撑满），下拉框仍贴左显示、
            # 右侧留白，宽度由末尾 cap 限制，做到「不顶满、自适应」。
            grid.addWidget(widget, row, 1, Qt.AlignLeft | Qt.AlignVCenter)
        elif isinstance(widget, QCheckBox):
            # 参数行内的布尔选项（如「保持比例」）：贴左，不随控件列拉伸。
            grid.addWidget(widget, row, 1, Qt.AlignLeft | Qt.AlignVCenter)
        else:
            grid.addWidget(widget, row, 1)

    def _make_param_slider(self, sb):
        """给数值框配一个水平拖拽条，返回已与 sb 双向绑定的 QSlider。

        - 整数框（QSpinBox）：滑块范围直接等于框的 [min, max]。
        - 浮点框（QDoubleSpinBox）：滑块按框的 singleStep 离散化
          （0..n，n=round((max-min)/step)），值 = min + 滑块位置*step。
        - 双向同步用 blockSignals 防循环：拖滑块→改框（框信号被屏蔽）；改框→
          拖滑块（滑块信号被屏蔽）。初始位置按框当前值对齐。
        """
        slider = QSlider(Qt.Horizontal)
        slider.setSingleStep(1)
        if isinstance(sb, QDoubleSpinBox):
            lo, hi, step = sb.minimum(), sb.maximum(), sb.singleStep()
            n = max(1, int(round((hi - lo) / step)))
            slider.setRange(0, n)
        else:
            slider.setRange(int(sb.minimum()), int(sb.maximum()))
        slider.valueChanged.connect(
            lambda sv, _sb=sb, _sl=slider: self._slider_to_spin(_sb, _sl, sv))
        sb.valueChanged.connect(
            lambda v, _sb=sb, _sl=slider: self._spin_to_slider(_sb, _sl, v))
        self._spin_to_slider(sb, slider, sb.value())
        return slider

    def _slider_to_spin(self, sb, slider, sv):
        """滑块位置 → 数值框值。

        不屏蔽 sb 信号：sb.valueChanged 会触发参数回写（``_emit``）→ 实时预览，
        这正是用户要求的「拖拽条也要实时预览」。``_spin_to_slider`` 再把滑块位置
        同步回来（同值 → 不再 emit），不会形成回环。
        """
        if isinstance(sb, QDoubleSpinBox):
            lo, step = sb.minimum(), sb.singleStep()
            val = lo + sv * step
        else:
            val = sv
        # 注意：这里不 blockSignals —— 让 sb.valueChanged → _emit 触发预览刷新。
        sb.setValue(val)

    def _spin_to_slider(self, sb, slider, v):
        """数值框值 → 滑块位置（屏蔽滑块信号，避免回环）；值越界时夹到合法范围。"""
        if isinstance(sb, QDoubleSpinBox):
            lo, step = sb.minimum(), sb.singleStep()
            sv = int(round((v - lo) / step))
        else:
            sv = int(v)
        sv = max(slider.minimum(), min(slider.maximum(), sv))
        slider.blockSignals(True)
        try:
            slider.setValue(sv)
        finally:
            slider.blockSignals(False)

    def _range_slider_to_spin(self, sb, slider):
        """数值框量程变化时（如模糊切中值收紧半径上限）同步滑块量程与位置。"""
        if isinstance(sb, QDoubleSpinBox):
            lo, hi, step = sb.minimum(), sb.maximum(), sb.singleStep()
            n = max(1, int(round((hi - lo) / step)))
            slider.setRange(0, n)
        else:
            slider.setRange(int(sb.minimum()), int(sb.maximum()))
        self._spin_to_slider(sb, slider, sb.value())

    def _emit(self, key, value):
        if self._block_change:
            return
        if self.on_change is not None and self.item is not None:
            self.on_change(self.item, key, value)

    def _build_param_widgets(self, layout):
        """按 action type 在 layout 上挂 inline 参数控件，返回 {key: widget}。"""
        p = self.action.get("params", {}) or {}
        atype = self.action.get("type", "")
        widgets = {}
        self._param_sliders = {}
        if atype == "resize":
            w = _AutoSizeSpinBox()
            w.setRange(0, 100000)
            w.setValue(int(p.get("width", 0) or 0))
            # 0 值显示为空串，让内部 lineEdit 的灰色占位字「自动」透出（虚字）；
            # 手动键入数值后占位字自动消失。保留 QSpinBox 子类，兼容既有数值测试与
            # _add_param 的等宽布局约定。
            w.lineEdit().setPlaceholderText(i18n.t("自动"))
            w.valueChanged.connect(lambda v, k="width": self._emit(k, v))
            self._add_param(layout, i18n.t("宽"), w, no_slider=True)
            widgets["width"] = w
            h = _AutoSizeSpinBox()
            h.setRange(0, 100000)
            h.setValue(int(p.get("height", 0) or 0))
            h.lineEdit().setPlaceholderText(i18n.t("自动"))
            h.valueChanged.connect(lambda v, k="height": self._emit(k, v))
            self._add_param(layout, i18n.t("高"), h, no_slider=True)
            widgets["height"] = h
            keep = QCheckBox(i18n.t("保持比例"))
            keep.setChecked(bool(p.get("keep_aspect", True)))
            keep.toggled.connect(lambda v, k="keep_aspect": self._emit(k, v))
            layout.addWidget(keep, self._next_param_row, 0, 1, 2,
                             Qt.AlignLeft | Qt.AlignVCenter)
            self._next_param_row += 1
            widgets["keep_aspect"] = keep
            mode = NoFlickerComboBox()
            for key, lab in processor.RESIZE_SCALE_MODES:
                mode.addItem(i18n.t(lab), userData=key)
            cur_mode = p.get("scale_mode", "any") or "any"
            midx = next((i for i, (k, _) in enumerate(processor.RESIZE_SCALE_MODES)
                         if k == cur_mode), 0)
            mode.setCurrentIndex(midx)
            mode.currentIndexChanged.connect(
                lambda i, c=mode: self._emit("scale_mode", c.itemData(i)))
            mode.setToolTip(i18n.t(
                "缩放限制：不限 / 仅缩小（输出不超过原图）/ 仅放大（输出不小于原图）。"))
            self._add_param(layout, i18n.t("扩大/缩小"), mode)
            widgets["scale_mode"] = mode
            algo = NoFlickerComboBox()
            for key, lab in processor.RESIZE_ALGORITHMS:
                algo.addItem(i18n.t(lab), userData=key)
            cur = p.get("algorithm", "LANCZOS")
            idx = next((i for i, (k, _) in enumerate(processor.RESIZE_ALGORITHMS)
                        if k == cur), 0)
            algo.setCurrentIndex(idx)
            algo.currentIndexChanged.connect(
                lambda i, c=algo: self._emit("algorithm", c.itemData(i)))
            algo.setToolTip(i18n.t(
                "重采样算法：Lanczos3 最平滑（默认），Lanczos1/2 更柔和、"
                "Lanczos4 更锐利但边缘振铃更明显；Bicubic（双三次）/Bilinear（双线性）"
                "适合通用缩放，Box（方框）最快，Hamming（汉明）/Nearest（最近邻）"
                "适合缩小或保留硬边缘。"))
            self._add_param(layout, i18n.t("算法"), algo)
            widgets["algorithm"] = algo
        elif atype == "rotate":
            a = QSpinBox()
            a.setRange(-360, 360)
            a.setValue(int(p.get("angle", 90) or 90))
            a.setSuffix(" °")
            a.valueChanged.connect(lambda v, k="angle": self._emit(k, v))
            self._add_param(layout, i18n.t("角度"), a)
            widgets["angle"] = a
        elif atype == "watermark":
            t = QLineEdit(p.get("text", "Sample") or "Sample")
            t.editingFinished.connect(lambda k="text", w=t: self._emit(k, w.text()))
            self._add_param(layout, i18n.t("文字"), t)
            widgets["text"] = t
            fs = QSpinBox()
            fs.setRange(8, 400)
            fs.setValue(int(p.get("font_size", 32) or 32))
            fs.valueChanged.connect(lambda v, k="font_size": self._emit(k, v))
            self._add_param(layout, i18n.t("字号"), fs, no_slider=True)
            widgets["font_size"] = fs
            op = QSpinBox()
            op.setRange(0, 255)
            op.setValue(int(p.get("opacity", 128) or 128))
            op.valueChanged.connect(lambda v, k="opacity": self._emit(k, v))
            self._add_param(layout, i18n.t("透明度"), op)
            widgets["opacity"] = op
            pos = NoFlickerComboBox()
            # 显示名与内部 ID 分离：显示 t(位置)，userData 存原始中文位置，
            # 回写 action params 时用 currentData()，英文界面下也不会存成英文。
            for _pid in processor.WATERMARK_POSITION_IDS:
                pos.addItem(i18n.t(processor.WATERMARK_POSITION_LABELS[_pid]), _pid)
            _pi = pos.findData(p.get("position", "bottom_right"))
            if _pi >= 0:
                pos.setCurrentIndex(_pi)
            pos.currentIndexChanged.connect(
                lambda _idx, k="position": self._emit(k, pos.currentData()))
            self._add_param(layout, i18n.t("位置"), pos)
            widgets["position"] = pos
            col = NoFlickerComboBox()
            # 显示名与内部 ID 分离：显示 t(颜色)，userData 存 white/black 英文 ID，
            # 回写 action params 时用 currentData()，英文/繁中界面下也不会存成英文。
            for _cid, _clab in (("white", "白色"), ("black", "黑色")):
                col.addItem(i18n.t(_clab), _cid)
            _ci = col.findData(p.get("color", "white"))
            if _ci >= 0:
                col.setCurrentIndex(_ci)
            col.currentIndexChanged.connect(
                lambda _idx, k="color": self._emit(k, col.itemData(_idx)))
            self._add_param(layout, i18n.t("颜色"), col)
            widgets["color"] = col
        elif atype == "brightness":
            # 旧版「亮度/对比度」已拆成两个独立动作（processor.migrate_legacy_actions
            # 负责升级老配置），这里只处理新的单参数形式。
            b = QDoubleSpinBox()
            b.setRange(0.0, 3.0)
            b.setSingleStep(0.1)
            _bv = p.get("factor", None)
            b.setValue(1.0 if _bv is None else float(_bv))
            b.setToolTip(i18n.t("1.0=不变，<1.0 变暗，>1.0 变亮"))
            b.valueChanged.connect(lambda v, k="factor": self._emit(k, v))
            self._add_param(layout, i18n.t("强度"), b)
            widgets["factor"] = b
        elif atype == "contrast":
            c = QDoubleSpinBox()
            c.setRange(0.0, 3.0)
            c.setSingleStep(0.1)
            _cv = p.get("factor", None)
            c.setValue(1.0 if _cv is None else float(_cv))
            c.setToolTip(i18n.t("1.0=不变，<1.0 降低对比，>1.0 提高对比"))
            c.valueChanged.connect(lambda v, k="factor": self._emit(k, v))
            self._add_param(layout, i18n.t("强度"), c)
            widgets["factor"] = c
        elif atype == "sharpen":
            f = QDoubleSpinBox()
            f.setRange(0.0, 5.0)
            f.setSingleStep(0.1)
            f.setValue(float(p.get("factor", 1.5) or 1.5))
            f.valueChanged.connect(lambda v, k="factor": self._emit(k, v))
            self._add_param(layout, i18n.t("强度"), f)
            widgets["factor"] = f
        elif atype == "crop":
            for label, key in (
                (i18n.t("左"), "left"), (i18n.t("上"), "top"),
                (i18n.t("宽"), "width"), (i18n.t("高"), "height"),
            ):
                sp = QSpinBox()
                sp.setRange(0, 100000)
                sp.setValue(int(p.get(key, 0) or 0))
                sp.valueChanged.connect(lambda v, k=key: self._emit(k, v))
                self._add_param(layout, label, sp, no_slider=True)
                widgets[key] = sp
        elif atype == "normalize":
            co = QSpinBox()
            co.setRange(0, 50)
            co.setValue(int(p.get("cutoff", 0) or 0))
            co.setToolTip(i18n.t("截掉直方图两端各 N‰ 的极值像素后再拉满（0=纯规格化）"))
            co.valueChanged.connect(lambda v, k="cutoff": self._emit(k, v))
            self._add_param(layout, i18n.t("截断"), co)
            widgets["cutoff"] = co
        elif atype == "exposure":
            ev = QDoubleSpinBox()
            ev.setRange(-3.0, 3.0)
            ev.setSingleStep(0.1)
            ev.setValue(float(p.get("ev", 0.0) or 0.0))
            ev.setSuffix(" EV")
            ev.setToolTip(i18n.t("+1 EV = 亮度翻倍，-1 EV = 减半；0=不变"))
            ev.valueChanged.connect(lambda v, k="ev": self._emit(k, v))
            self._add_param(layout, i18n.t("曝光"), ev)
            widgets["ev"] = ev
        elif atype == "shadow_highlight":
            s = QDoubleSpinBox()
            s.setRange(0.0, 2.0)
            s.setSingleStep(0.05)
            s.setValue(float(p.get("shadow", 1.0) or 1.0))
            s.setToolTip(i18n.t(">1 提亮阴影，<1 压暗阴影；1.0=不变"))
            s.valueChanged.connect(lambda v, k="shadow": self._emit(k, v))
            self._add_param(layout, i18n.t("阴影"), s)
            widgets["shadow"] = s
            h = QDoubleSpinBox()
            h.setRange(0.0, 2.0)
            h.setSingleStep(0.05)
            h.setValue(float(p.get("highlight", 1.0) or 1.0))
            h.setToolTip(i18n.t(">1 提亮高光，<1 压暗高光；1.0=不变"))
            h.valueChanged.connect(lambda v, k="highlight": self._emit(k, v))
            self._add_param(layout, i18n.t("高光"), h)
            widgets["highlight"] = h
        elif atype == "saturation":
            f = QDoubleSpinBox()
            f.setRange(0.0, 3.0)
            f.setSingleStep(0.05)
            # ⚠️ 不能用 ``p.get(k) or 1.0``：0.0（完全去色）是合法取值，
            # 会被 ``or`` 判假而回退成 1.0，用户设的去色就失效了。
            _sv = p.get("factor", None)
            f.setValue(1.0 if _sv is None else float(_sv))
            f.setToolTip(i18n.t("1.0=不变，0.0=完全去色（灰度），>1.0 更浓"))
            f.valueChanged.connect(lambda v, k="factor": self._emit(k, v))
            self._add_param(layout, i18n.t("强度"), f)
            widgets["factor"] = f
        elif atype == "vibrance":
            f = QDoubleSpinBox()
            f.setRange(0.0, 2.0)
            f.setSingleStep(0.05)
            _vv = p.get("factor", None)
            f.setValue(1.0 if _vv is None else float(_vv))
            f.setToolTip(i18n.t("只强化低饱和像素，已饱和像素几乎不变；1.0=不变"))
            f.valueChanged.connect(lambda v, k="factor": self._emit(k, v))
            self._add_param(layout, i18n.t("强度"), f)
            widgets["factor"] = f
        elif atype == "blur":
            rad = QDoubleSpinBox()
            rad.setRange(0.0, _BLUR_MAX_RADIUS)
            rad.setDecimals(_BLUR_RADIUS_DECIMALS)
            rad.setSingleStep(0.5)
            _rv = p.get("radius", None)
            rad.setValue(2.0 if _rv is None else float(_rv))
            rad.setToolTip(i18n.t("模糊半径（像素）；0=不处理"))
            rad.valueChanged.connect(lambda v, k="radius": self._emit(k, v))
            self._add_param(layout, i18n.t("半径"), rad, no_slider=True)
            widgets["radius"] = rad

            method = NoFlickerComboBox()
            # 与「调整大小」的算法下拉同构：显示译文，userData 存英文 ID，
            # 回写 action params 时用 currentData()，英文界面不会存成英文。
            for _bid, _blab in processor.BLUR_METHODS:
                method.addItem(i18n.t(_blab), _bid)
            _bi = method.findData(p.get("method", "GAUSSIAN"))
            if _bi >= 0:
                method.setCurrentIndex(_bi)
            method.setToolTip(i18n.t("高斯最自然，方框最快，中值保边沿（可去噪点）"))

            def _sync_radius_range(_idx=0, _c=method, _s=rad):
                """中值时把半径上限收紧到 9（见 _BLUR_MEDIAN_MAX_RADIUS）。

                不做这个同步的话，用户设 50 切到中值后实际只按 9 处理，
                界面却仍显示 50——数字与结果对不上，是最容易困惑的一类 bug。
                """
                is_median = _c.itemData(_idx) == "MEDIAN"
                _s.setMaximum(_BLUR_MEDIAN_MAX_RADIUS if is_median
                              else _BLUR_MAX_RADIUS)
                if is_median and _s.value() > _BLUR_MEDIAN_MAX_RADIUS:
                    _s.setValue(_BLUR_MEDIAN_MAX_RADIUS)
                # 半径量程变化（50↔9）后，同步拖拽条量程与位置，否则滑块会停在原
                # 量程外/无法拖到新上限。滑块在 _add_param 时按 _s 存入 _param_sliders。
                _sl = self._param_sliders.get(_s)
                if _sl is not None:
                    self._range_slider_to_spin(_s, _sl)

            method.currentIndexChanged.connect(
                lambda i, k="method", c=method: self._emit(k, c.itemData(i)))
            method.currentIndexChanged.connect(_sync_radius_range)
            # 构造期也要跑一次：从配置/ini 载入的 method 可能是中值，此时
            # 上限必须同步收紧（构造完成后 item 才挂上，setValue 无法回写）。
            _sync_radius_range(method.currentIndex())
            self._add_param(layout, i18n.t("算法"), method)
            widgets["method"] = method

        # ── 统一约束下拉框宽度，尽量与同动作的 SpinBox 对齐 ──
        # 根因：下拉项标签过长（如「调整大小·算法」原标签 "LANCZOS (高质量, 默认)"
        # 长达 20+ 字符）会把整列撑到 234px，比同动作 SpinBox(108) 宽一倍，
        # 用户报「带下拉框的动作都会撑宽」。这里把每个 NoFlickerComboBox 的
        # 最大宽度钉到「同动作里最宽的 SpinBox 宽度」与基准宽度二者取大，同时
        # **不得小于下拉自身 sizeHint**（sizeHint 已含最长选项文字 + 边框 + 箭头；
        # 否则如 Lanczos3 需要 126px 却被 cap 到 108px，文字/箭头被截断/裁边）。
        # 下拉框按 Preferred 策略会撑满该列 → 与 SpinBox 等宽，且绝不超出。
        # 基准 _PARAM_COMBO_REF_WIDTH=84 对应典型的 0–3.0 浮点框。
        # ⚠️ 用 setMaximumWidth（硬上界），不是 setMinimumWidth（只会撑大拦不住
        # 长标签）——之前踩过 setMinimumWidth 拦不住长标签的坑。
        _spin_max = 0
        for _w in widgets.values():
            if isinstance(_w, (QSpinBox, QDoubleSpinBox)):
                _spin_max = max(_spin_max, _w.sizeHint().width())
        _ref = max(_spin_max, _PARAM_COMBO_REF_WIDTH)
        for _w in widgets.values():
            if isinstance(_w, NoFlickerComboBox):
                # sizeHint 在 win11 样式下已含边框/箭头/最长项文字；低于它
                # 就会把内容裁掉（文字显示不全或右边框缺失）。
                _w.setMaximumWidth(max(_ref, _w.sizeHint().width()))
        return widgets

    def sync_from_action(self):
        """外部更新 action 数据后，同步各 inline 控件显示（避免循环回调）。"""
        p = self.action.get("params", {}) or {}
        self._block_change = True
        try:
            for key, widget in self._param_widgets.items():
                if key not in p:
                    continue
                v = p[key]
                if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                    widget.setValue(v)
                elif isinstance(widget, QLineEdit):
                    widget.setText(str(v))
                elif isinstance(widget, QCheckBox):
                    widget.setChecked(bool(v))
                elif isinstance(widget, NoFlickerComboBox):
                    if widget.itemData(widget.currentIndex()) is not None:
                        # resize algo combo: 用 userData 匹配
                        for i in range(widget.count()):
                            if widget.itemData(i) == v:
                                widget.setCurrentIndex(i)
                                break
                    else:
                        widget.setCurrentText(str(v))
            self.enable_check.setChecked(bool(self.action.get("enabled", True)))
            self.summary_label.setText(self._summary_text())
        finally:
            self._block_change = False


class ActionListWidget(QListWidget):
    """Action list; Delete/Backspace removes the selected action items."""

    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        # 动作项的宽度完全交给视口（item.sizeHint 只给高度），英文长动作名
        # （如 Shadows/Highlights）不应把列表撑出左右滚动条。
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # 同 InputListWidget：保住圆角边框的四个角。
        _frame_preserving_viewport(self)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            if self.selectedIndexes():
                self.main_window._on_remove_selected_actions()
                event.accept()
                return
        super().keyPressEvent(event)


class ThumbnailDelegate(QStyledItemDelegate):
    """Draws each thumbnail item inside a fixed-ratio frame.

    The frame size is taken from the list widget's gridSize, so every item box
    is identical and grid-aligned regardless of the image aspect ratio or the
    file name length. The square (letterboxed) icon is centered in the top
    area and the file name is drawn in a fixed bottom band so it is always
    visible. This is what keeps the box ratio constant (the original bug where
    the ratio followed the last dropped image is gone because the icon is
    always square and the frame is always the grid size).
    """

    NAME_BAND = 22   # height reserved for the file name, in pixels

    def __init__(self, parent=None):
        super().__init__(parent)
        # Cached font metrics + elided names so painting dozens of visible
        # items per frame stays cheap. The font never changes at runtime, and
        # the elided text only depends on the file name and the available width
        # (both constant within one view mode).
        self._fm = None
        self._elide_cache = {}

    def sizeHint(self, option, index):
        view = self.parent()
        if isinstance(view, QListWidget):
            gs = view.gridSize()
            if gs.isValid() and gs.width() > 0 and gs.height() > 0:
                return gs
        return super().sizeHint(option, index)

    def paint(self, painter, option, index):
        painter.save()
        rect = option.rect
        if option.state & QStyle.State_Selected:
            painter.fillRect(rect, option.palette.highlight())
        icon = index.data(Qt.DecorationRole)
        name = index.data(Qt.DisplayRole)
        icon_box = QRect(
            rect.x(), rect.y(), rect.width(), rect.height() - self.NAME_BAND
        )
        view = self.parent()
        # Draw the icon at exactly its native resolution with a safe-area margin
        # (THUMB_PAD) on every side, so two neighboring thumbnails never touch.
        # The drawn size matches what _make_thumbnail rendered (same formula),
        # so it is never upscaled and never blurry.
        gs = view.gridSize()
        if gs.isValid() and gs.width() > 0 and gs.height() > 0:
            draw = min(gs.width(), gs.height() - self.NAME_BAND) - 2 * THUMB_PAD
        else:
            draw = view.iconSize().width() - 2 * THUMB_PAD
        if draw <= 0:
            draw = view.iconSize().width()
        # The decoration is a ready-made QPixmap (rendered at draw*dpr) stored
        # directly in DecorationRole -- draw it 1:1. Going through QIcon.pixmap()
        # would re-render the thumbnail whenever the requested size disagreed
        # with the cached one (a DPR mismatch), which made rubber-band auto-scroll
        # stutter. We still tolerate a QIcon fallback for safety.
        pix = None
        if isinstance(icon, QPixmap) and not icon.isNull():
            pix = icon
        elif icon is not None and not icon.isNull() and hasattr(icon, "pixmap"):
            dpr = max(1.0, float(view.devicePixelRatio()))
            tmp = icon.pixmap(int(round(draw * dpr)), int(round(draw * dpr)))
            if tmp.isNull():
                tmp = icon.pixmap(draw, draw)
            pix = tmp
        if pix is not None and not pix.isNull() and draw > 0:
            x = rect.x() + (rect.width() - draw) // 2
            y = rect.y() + (icon_box.height() - draw) // 2
            painter.drawPixmap(x, y, draw, draw, pix)
        name_rect = QRect(
            rect.x(), rect.y() + rect.height() - self.NAME_BAND,
            rect.width(), self.NAME_BAND,
        )
        if self._fm is None:
            self._fm = QFontMetrics(painter.font())
        avail = name_rect.width() - 6
        cache_key = (name, avail)
        elided = self._elide_cache.get(cache_key)
        if elided is None:
            elided = self._fm.elidedText(name or "", Qt.ElideRight, avail)
            self._elide_cache[cache_key] = elided
        painter.drawText(name_rect, Qt.AlignHCenter | Qt.AlignVCenter, elided)
        painter.restore()


# A single Fusion style instance, shared by every combobox / popup so they
# render with Qt's own (non-native, non-DWM-animated) engine. On Windows 10/11
# the native combobox popup gets a DWM slide/fade entrance animation that
# flickers; Fusion-drawn popups are painted immediately and do not animate.
_FUSION_STYLE = None  # 留作占位历史变量；_fusion_style() 现在每次创建新风格。


def _fusion_style():
    """返回一个 Fusion 风格的**新**实例。

    注意：曾经用作模块级单例 (``_FUSION_STYLE``)，但 ``QApplication.setStyle``
    会在被调用时接管新风格的 C++ 所有权并可能作废旧风格——而 NoFlickerComboBox
    仍持有旧风格的 Python 引用，导致后续 ``setStyle(dead_ref)`` 报
    ``Internal C++ object already deleted``。改为每次创建新风格（成本极低）：
    与 ``_apply_app_style`` 里「A fresh style is created each call so re-applying
    the same QStyle instance never collides on ownership」同款做法。
    """
    return QStyleFactory.create("Fusion")


# ----------------------------------------------------------------------
# 按钮绘制内缩：复现 PySide6 6.11.1 版 windows11 样式插件的按钮外观
# ----------------------------------------------------------------------
# 背景（2026-10-30 实测定位）：PySide6 自带的 qmodernwindowsstyle 插件从
# **6.11.2** 起，把圆角药丸改成「几乎填满整个按钮矩形」（四周只留 1 物理像素）；
# 6.11.1 及更早是「四周内缩约 2 逻辑像素的实边框」。
# v0.3.0 那个发行包因构建机混合安装，PyInstaller 收进了 **6.11.1** 版插件，所以
# 它的按钮看起来小一圈、按钮之间更松；环境升到 6.11.3 后按钮"变大了一点点"：
#   药丸 116×45 → 119×49（物理像素，150% 缩放），按钮间隙 15px → 11px，
#   而按钮槽位始终是 121×51 —— 槽位没变，只有绘制矩形变了。
# 这里**不动控件几何**（槽位、点击区域、布局间距一律不变），只在绘制时把按钮
# 矩形向内收 BUTTON_DRAW_INSET，把旧观感原样复现回来。
# 只用于原生主题：Fusion 主题从来没有这个插件的差别，内缩只会让它的按钮凭空变小。
# 取值 1（逻辑像素）：150% 缩放下 1 逻辑 = 1.5 物理，四周合计收 3 物理像素，
# 正好把药丸从 119×49 收回 116×46、按钮间隙从 11px 撑回 14px（旧包 116×45 / 15px，
# 视觉上的一致度在 1px 以内）。实测 2 会收过头（113×43 / 17px）。
BUTTON_DRAW_INSET = 1

# 只有显式带上这个动态属性的按钮才内缩（见 _InsetPushButtonStyle）。
# 目前只给底部三个按钮（转换 / 停止 / 关闭）挂——用户要的是「只有这三个和
# v0.3.0 一致」，页面里的其它按钮保持 6.11.3 的默认观感。
BUTTON_INSET_PROPERTY = "jxlButtonDrawInset"


class _InsetPushButtonStyle(QProxyStyle):
    """把「带 opt-in 属性」的 QPushButton 的绘制矩形向内收 BUTTON_DRAW_INSET。

    用动态属性而不是控件级 setStyle：控件级 setStyle 会把该按钮钉死在某个
    style 实例上，切主题（原生 ↔ Fusion）时得逐个重设，而且和 _apply_app_style
    「每次新建 style」的既有约定冲突；属性方案只影响绘制分支，style 生命周期不变。

    只拦顶层 ``CE_PushButton``：交给 base style 之后，base 内部还会回调
    ``drawControl(CE_PushButtonBevel)`` / ``(CE_PushButtonLabel)``，这些嵌套调用
    拿到的已经是内缩后的 option，必须原样透传，否则会二次内缩（``_insetting``
    标志负责挡住）。

    尺寸保护：矩形小于 2*inset+4 时不做内缩，免得图标按钮被压没。
    """

    def __init__(self, base):
        # ⚠️ 必须在 super().__init__ 之前取名字：QProxyStyle 接管 base 的 C++
        # 所有权后，base 的 Python 包装就失效了（再访问报 "Internal C++ object
        # already deleted"）。
        name = base.objectName() if base is not None else ""
        super().__init__(base)
        self._insetting = False
        # 让 QApplication.style().objectName() 仍报 base 的名字（如 "windows11"）：
        # 测试和诊断脚本用它判断当前样式，报成空串会误导。
        if name:
            self.setObjectName(name)

    def drawControl(self, element, opt, painter, widget=None):
        if (element == QStyle.CE_PushButton
                and not self._insetting
                and widget is not None
                and widget.property(BUTTON_INSET_PROPERTY)
                and isinstance(opt, QStyleOptionButton)):
            r = opt.rect
            if (r.width() > 2 * BUTTON_DRAW_INSET + 4
                    and r.height() > 2 * BUTTON_DRAW_INSET + 4):
                self._insetting = True
                try:
                    shrunk = QStyleOptionButton(opt)
                    shrunk.rect = r.adjusted(
                        BUTTON_DRAW_INSET, BUTTON_DRAW_INSET,
                        -BUTTON_DRAW_INSET, -BUTTON_DRAW_INSET)
                    super().drawControl(element, shrunk, painter, widget)
                finally:
                    self._insetting = False
                return
        super().drawControl(element, opt, painter, widget)




# Application-wide theme. One of:
#   "native_noflicker" - mostly native; only the flickering dropdown popups
#                        (NoFlickerComboBox + folder-history menu) use the
#                        Fusion style to dodge the Windows DWM popup flicker.
#   "native_noflicker_proto"
#                      - like "native_noflicker", but the dropdowns are the
#                        self-drawn NoFlicker prototype widgets instead of
#                        native QComboBox + Fusion popups.
#   "native"           - fully native; no Fusion anywhere (dropdowns may flicker).
#   "fusion"           - the entire application uses the Fusion style.
# Default is "native_noflicker_proto" (the self-drawn NoFlicker dropdowns).
# 单独成常量：_APP_THEME 是运行时可变的全局状态，默认值不能被它带跑。
DEFAULT_THEME = "native_noflicker_proto"
_APP_THEME = DEFAULT_THEME
_THEME_ORDER = ("native_noflicker_proto", "native_noflicker", "native", "fusion")
_THEME_LABELS = {
    "native_noflicker": "原生（Fusion框）",
    "native": "原生",
    "fusion": "Fusion",
    "native_noflicker_proto": "原生（NoFlicker框）",
}


def app_theme():
    """Return the active theme key."""
    return _APP_THEME


def set_app_theme(theme):
    """Set the active theme key (ignored if not a known value)."""
    global _APP_THEME
    if theme in _THEME_ORDER:
        _APP_THEME = theme


def dropdowns_use_fusion():
    """Whether the flickering dropdown popups should be individually styled
    with Fusion. True for native_noflicker (default) and fusion; False for the
    pure-native 'native' theme."""
    return _APP_THEME in ("native_noflicker", "native_noflicker_proto", "fusion")


# Application-wide color scheme (light/dark). One of:
#   "follow_system" - follows the OS / style hints color scheme (default).
#   "light"         - force a light palette.
#   "dark"          - force a dark palette.
# The change is applied via QStyleHints.setColorScheme(), the Qt 6.6+ API that
# notifies the active style to repaint with light/dark colours. The existing
# QEvent.PaletteChange handler already refreshes the custom-folder popup and
# re-syncs the Inactive palette group, so a switch propagates everywhere.
_APP_COLOR_SCHEME = "follow_system"
_COLOR_SCHEME_ORDER = ("follow_system", "light", "dark")
_COLOR_SCHEME_LABELS = {
    "follow_system": "跟随系统",
    "light": "亮色",
    "dark": "暗色",
}
_QT_COLOR_SCHEMES = {
    "follow_system": Qt.ColorScheme.Unknown,
    "light": Qt.ColorScheme.Light,
    "dark": Qt.ColorScheme.Dark,
}

# 界面语言。**加语言不需要改这里**：丢一个 <code>.json 进 jxlforge/i18n/
# 就会自动出现在下拉里，显示名取该文件里的 _language_name 元信息键。
# 语言名用自称名（English / 日本語）而非当前语言的译文，否则英文界面上
# 会显示成 "Japanese"，反而认不出来。
# 下拉在「已收录语言」基础上，额外包含两类哨兵项（不参与 i18n/ 目录派生，
# 故单独放在 _LANGUAGE_COMBO_ORDER 里，_LANGUAGE_ORDER 仍严格等于
# i18n.language_order() 以保住 test_i18n_add_language 的「不写死清单」契约）：
#   - "follow_system"（跟随系统，默认选中）：启动 / 切语言时按系统 UI 语言选，
#     系统语言不在已有语言里则回落 English。
#   - "zh_TW"（繁體中文）：已实现翻译；下拉固定显示自称名，不随界面语言翻译。
_LANGUAGE_DEFAULT = "follow_system"
_LANGUAGE_ORDER = tuple(i18n.language_order())
# 繁體中文(zh_TW) 固定置于「简体中文」下方（不论它是否已实现、是否在
# _LANGUAGE_ORDER 里都只出现一次）：先从真实语言清单移除 zh_TW，再插到 zh_CN 之后。
_real = list(_LANGUAGE_ORDER)
if "zh_TW" in _real:
    _real.remove("zh_TW")
try:
    _real.insert(_real.index("zh_CN") + 1, "zh_TW")
except ValueError:
    _real.append("zh_TW")
_LANGUAGE_COMBO_ORDER = ("follow_system",) + tuple(_real)
_LANGUAGE_LABELS = {
    "follow_system": "跟随系统",
    "zh_TW": "繁體中文",
}
_LANGUAGE_LABELS.update({code: i18n.language_name(code) for code in _LANGUAGE_ORDER})


def app_color_scheme():
    """Return the active color scheme key."""
    return _APP_COLOR_SCHEME


def set_app_color_scheme(scheme):
    """Set the active color scheme key (ignored if not a known value) and
    push it to ``QStyleHints`` so the style repaints immediately."""
    global _APP_COLOR_SCHEME
    if scheme in _COLOR_SCHEME_ORDER:
        _APP_COLOR_SCHEME = scheme
        QGuiApplication.styleHints().setColorScheme(_QT_COLOR_SCHEMES[scheme])


class NativeNoFlickerComboBox(QComboBox):
    """QComboBox that does not flicker on Windows 10/11. The dropdown popup
    is shown frameless: a frameless (caption-less) top-level window is exempt
    from the DWM slide/fade entrance animation that otherwise flickers. A solid
    background is forced on the popup container so no black flash appears, and
    the Fusion style is applied for clean, native-free rendering.

    This is the **native Fusion-popup** implementation, used by the
    ``原生（Fusion框）`` / ``native`` / ``fusion`` themes. The ``原生（NoFlicker框）``
    theme (``native_noflicker_proto``) instead uses the self-drawn
    :class:`no_flicker_combo.NoFlickerPrototypeComboBox` via the
    :class:`combo_switch.SwitchableComboBox` proxy, which ``NoFlickerComboBox``
    now aliases. See the module-level wiring near the bottom of this file.
    """

    #: Stylesheet applied to the popup container while it is rendered by Fusion
    #: (solid background so the area around the list never flashes black).
    _POPUP_QSS_FUSION = (
        "QFrame { background: palette(base); "
        "border: 1px solid palette(mid); }"
    )

    #: Stylesheet applied to the popup *view* when the dropdown is drawn by the
    #: Fusion style (themes "fusion" and "native_noflicker"). The 1px frame
    #: belongs here because the container is forced frameless, so nothing else
    #: draws an outline around the list.
    _VIEW_QSS_FUSION = (
        "QAbstractItemView { border: 1px solid palette(mid); "
        "background: palette(base); }"
    )
    #: Stylesheet applied to the popup view when the dropdown is left to the
    #: Windows native style (theme "native" — ``dropdowns_use_fusion()`` False).
    #:
    #: ⚠️ No border here: the native style keeps the container's own frame and
    #: draws a rounded one around the popup, so a 1px border on the view stacks
    #: with it and shows up as a visible double border (rounded outer frame +
    #: square inner frame). Only the solid background is kept, so the area still
    #: never flashes through to a default colour.
    #:
    #: Note "原生（Fusion框）" is *not* covered here despite its name: it keeps the
    #: native window chrome but draws its dropdowns with Fusion, so it uses
    #: ``_VIEW_QSS_FUSION``.
    _VIEW_QSS_NATIVE = "QAbstractItemView { background: palette(base); }"

    def __init__(self, parent=None):
        super().__init__(parent)
        # Popup-container bookkeeping. The container (a frameless-able top-level
        # window that owns the view) is only created the first time the popup is
        # shown, so its original window flags must be snapshotted at that moment
        # to be able to restore them later.
        self._popup_container = None
        self._popup_orig_flags = None
        self._popup_styled_for = None  # last applied dropdowns_use_fusion() value
        # ``_apply_fusion_style`` sets the view stylesheet, and it has to follow
        # the same Fusion/native split as the container (see the two constants
        # above). Setting it unconditionally with a border here is what produced
        # the double border under the native style.
        self._apply_fusion_style()

    def _popup_container_widget(self):
        """Return the popup's own top-level container, or ``None`` if the popup
        has never been shown (before that the view still lives inside the main
        window, so ``view.window()`` is the main window, not a popup).

        Caches the container and snapshots its original window flags on the
        first sighting.

        ⚠️ Also returns ``None`` when the container has just been torn down.
        Qt 6 ``deleteLater`` s the popup container in ``QComboBox.hidePopup()``,
        which leaves the view as an orphan top-level window — ``view.window()``
        then returns the *view itself*. Treating that QListView as the container
        and calling window-flag / stylesheet setters on it rebuilds the list's
        native window for no reason. Qt re-creates a fresh container on the next
        ``showPopup()``, so the cached state is dropped and re-snapshotted then.
        """
        view = self.view()
        if view is None:
            return None
        container = view.window()
        if container is None or container is self.window():
            # The popup has never been opened: the view still lives inside the
            # main window, so there is no popup container to style.
            return None
        if container is view:
            self._popup_container = None
            self._popup_orig_flags = None
            self._popup_styled_for = None
            return None
        if self._popup_container is not container:
            self._popup_container = container
            self._popup_orig_flags = container.windowFlags()
            self._popup_styled_for = None
        return container

    def _apply_popup_container_style(self):
        """Apply — or revert — the frameless + solid-background treatment that
        suppresses the Windows DWM popup animation.

        This is a *state machine*, not a one-shot: it is idempotent and can be
        re-run at any time (theme switch, palette change). Under the pure-native
        theme the container is restored to exactly the flags it was created with
        and its Fusion stylesheet is cleared, so a popup that was previously
        shown under a Fusion-ish theme is not left stuck frameless/borderless.

        The window flags are only touched when they actually differ, and always
        through ``overrideWindowFlags`` rather than ``setWindowFlags``:
        ``setWindowFlags`` destroys and recreates the underlying native window,
        which drops the mouse grab the combobox holds while its popup is open —
        and it does so even when the container is merely hidden, so "hidden" is
        not a safe excuse. ``overrideWindowFlags`` only mutates the widget's
        internal flag state, so the new flags take effect on the next native
        window show without disturbing any grab.

        Note that on Qt 6 the flags half is usually a no-op:
        ``QComboBoxPrivateContainer`` is *already* created with
        ``FramelessWindowHint | NoDropShadowWindowHint``, so the Fusion branch
        computes ``base_flags`` unchanged. What actually suppresses the black
        flash is the solid background stylesheet, not the flags.
        """
        container = self._popup_container_widget()
        if container is None:
            return
        use_fusion = dropdowns_use_fusion()
        if self._popup_styled_for != use_fusion:
            self._popup_styled_for = use_fusion
            base_flags = (
                self._popup_orig_flags
                if self._popup_orig_flags is not None
                else container.windowFlags()
            )
            if use_fusion:
                desired = base_flags | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint
                qss = self._POPUP_QSS_FUSION
            else:
                desired = base_flags
                qss = ""
            if container.windowFlags() != desired:
                # overrideWindowFlags — no native window rebuild, so no grab is
                # lost and no geometry has to be saved and restored.
                container.overrideWindowFlags(desired)
            if container.styleSheet() != qss:
                container.setStyleSheet(qss)
        # Always resnap the palette: a freshly created container (first ever
        # ``showPopup()`` after process start, or the very first popup after a
        # ``_popup_container`` was reset) inherits a stale, style-default palette
        # that has nothing to do with the user's current colour scheme.
        self._resnap_popup_palette()

    def _apply_fusion_style(self):
        """Re-apply the active theme to this combobox *and* its popup.

        Safe to call at any time (construction, theme switch, palette change).

        Three pieces of state are refreshed:

        * The combobox's own style — Fusion for the no-flicker themes, the
          application-wide style otherwise.
        * The popup view's *stylesheet*, which follows the same Fusion/native
          split as the container: Fusion needs the 1px frame drawn on the view,
          the native style must not draw one (see ``_VIEW_QSS_NATIVE``).
        * The popup view's palette, pinned to the application-wide **Active**
          group. Qt treats the popup as a separate top-level window and feeds it
          the Inactive group, which under the native Windows style paints the
          current-row selection indicator (the thin vertical bar) black instead
          of the active blue highlight.

        Because that palette is a *snapshot*, every caller that changes the
        palette (colour-scheme switch, system light/dark switch) must re-run
        this method — see ``MainWindow._refresh_combo_styles``.
        """
        fusion = _fusion_style()
        use_fusion = dropdowns_use_fusion()
        if fusion is not None and use_fusion:
            self.setStyle(fusion)
        else:
            # Inherit the application-wide style so the widget reflects the
            # current theme (native, or global Fusion) instead of staying Fusion.
            self.setStyle(QApplication.style())
        # Refresh the view stylesheet from the *current* theme. It is set here
        # rather than once in ``__init__`` because it differs between the two
        # styles, and because ``setStyle`` above repolishes the view.
        view = self.view()
        if view is not None:
            view_qss = self._VIEW_QSS_FUSION if use_fusion else self._VIEW_QSS_NATIVE
            if view.styleSheet() != view_qss:
                view.setStyleSheet(view_qss)
        self._resnap_popup_palette()
        # Bring an already-created popup container in line with the new theme:
        # without this, a popup opened under one style keeps the old style's
        # flags/stylesheet until the app is restarted.
        self._apply_popup_container_style()

    def _resnap_popup_palette(self):
        """Refresh the cached application-wide palette on every popup piece
        (view + its viewport + the top-level container, when present) and
        force a repaint.

        Why this is needed beyond ``view.setPalette(QApplication.palette())``:
        Qt does not automatically notify a *detached* popup of palette
        changes. ``view.setPalette`` only updates the list widget itself;
        its ``viewport()`` (the actual paint surface) and the top-level
        popup container (a plain ``QFrame``) inherit the previously
        rendered colours until they are repolished and repainted. Without
        these extra ``setPalette + update`` calls, a colour-scheme switch
        updates the data (``QApplication.palette()``) but the already-built
        popup keeps painting with the stale theme — the user must toggle
        the control style and back to force a rebuild.
        """
        view = self.view()
        if view is not None:
            active = QApplication.palette()
            view.setPalette(active)
            vp = view.viewport()
            if vp is not None:
                vp.setPalette(active)
            # Re-polish so cached style colours (hover / selected item)
            # are re-read from the just-installed palette.
            try:
                view.style().polish(view)
            except Exception:
                pass
            view.update()
            if vp is not None:
                vp.update()
            # If the popup is open RIGHT NOW (detached top-level window), a
            # queued ``update()`` may not land before paint: the popup sits
            # on its own event-loop / paint cycle and the cached frame stays
            # stale. ``viewport().repaint()`` forces a synchronous redraw of
            # the item surface and is the cheapest way to make an open
            # dropdown follow the new colour scheme without rebuilding it.
            if view.isVisible() and vp is not None:
                vp.repaint()
        container = self._popup_container
        if container is not None:
            try:
                container.style().polish(container)
            except Exception:
                pass
            container.setPalette(QApplication.palette())
            container.update()
            if container.isVisible():
                container.repaint()


    def showPopup(self):
        super().showPopup()
        self._apply_popup_container_style()


class HistoryRowWidget(QWidget):
    """One row inside the custom-folder history menu: a clickable path label
    plus a per-row "✕" delete button. Clicking the label selects the folder;
    clicking "✕" deletes that history entry (the menu stays open)."""

    selected = Signal(str)
    deleteRequested = Signal(int)

    def __init__(self, path, row, parent=None):
        super().__init__(parent)
        # A plain QWidget does NOT paint its Stylesheet background unless this
        # attribute is set, so the hover highlight would never show. Enabling
        # it makes the hover feedback visible.
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._row = row
        self._hover = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 3, 6, 3)
        layout.setSpacing(8)
        label = QPushButton(path)
        label.setFlat(True)
        label.clicked.connect(lambda: self.selected.emit(path))
        del_btn = QToolButton()
        del_btn.setText("✕")
        del_btn.setFixedSize(22, 22)
        del_btn.setToolTip(i18n.t("删除该历史记录"))
        del_btn.clicked.connect(lambda: self.deleteRequested.emit(self._row))
        layout.addWidget(label, stretch=1)
        layout.addWidget(del_btn)
        # Hover highlighting runs on THIS row's own Enter/Leave event filter
        # (installed on the row and both children). Enter/Leave fire reliably
        # on boundary crossings, unlike the old menu-level MouseMove filter,
        # which only updated while the cursor sat on a mouse-tracking widget
        # and therefore froze ("felt sticky") the instant it crossed onto a
        # child that did not track the mouse. As a belt-and-suspenders backup
        # the menu keeps a mouse-move filter too, and we enable mouse tracking
        # on the children so that backup keeps firing across the whole row.
        for w in (self, label, del_btn):
            w.installEventFilter(self)
            w.setMouseTracking(True)
        self._apply_style(False)

    def _apply_style(self, hovered):
        # Concrete colours from the live palette (never the QSS palette(...) role,
        # which here resolves inverted and does not re-resolve on theme switch).
        pal = QApplication.palette()
        if hovered:
            bg = pal.color(QPalette.Highlight).name()
            fg = pal.color(QPalette.HighlightedText).name()
        else:
            bg = "transparent"
            fg = pal.color(QPalette.Text).name()
        # Define every property on the row's own stylesheet so it cascades to
        # the child QPushButton / QToolButton (they have no own stylesheet).
        self.setStyleSheet(
            "HistoryRowWidget { background: %s; }"
            "QPushButton { text-align: left; border: none; padding: 2px 0; "
            "background: transparent; color: %s; }"
            "QToolButton { border: none; background: transparent; color: %s; }"
            % (bg, fg, fg)
        )

    def set_hover(self, on):
        """Highlight (or clear) this row."""
        if on == self._hover:
            return
        self._hover = on
        self._apply_style(on)

    def set_row(self, row):
        """Re-number this row's logical index after another row is deleted
        in place (so its delete signal keeps pointing at the right entry)."""
        self._row = row

    def eventFilter(self, obj, event):
        etype = event.type()
        if etype == QEvent.Enter:
            self.set_hover(True)
        elif etype == QEvent.Leave:
            # Moving from the row onto one of its own children fires Leave on
            # the row, but the cursor is still inside the row's bounds -- only
            # clear when the pointer truly left the row.
            if not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
                self.set_hover(False)
        return super().eventFilter(obj, event)


class FolderMenu(QMenu):
    """QMenu that lists folder-history rows (HistoryRowWidget). It installs a
    menu-level event filter so hover highlighting works on the custom row
    widgets: QWidgetAction children inside a QMenu do not reliably get their
    own hover / mouse events, but events of ALL descendants propagate to a
    filter installed on the menu itself."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.installEventFilter(self)

    def _rows(self):
        rows = []
        for action in self.actions():
            w = action.defaultWidget()
            if isinstance(w, HistoryRowWidget):
                rows.append(w)
        return rows

    def eventFilter(self, obj, event):
        etype = event.type()
        if etype == QEvent.MouseMove:
            self._update_hover()
        elif etype == QEvent.Leave:
            for r in self._rows():
                r.set_hover(False)
        return super().eventFilter(obj, event)

    def _update_hover(self):
        # Use real hit-testing instead of manual geometry math: find the actual
        # widget under the cursor and walk up to the HistoryRowWidget it
        # belongs to. This avoids the off-by-one row offset that resulted from
        # comparing each row's rect() against mapFromGlobal() (the row widgets'
        # effective positions inside the menu's QWidgetAction container did not
        # line up with their own rect()).
        w = QApplication.widgetAt(QCursor.pos())
        target = None
        while w is not None:
            if isinstance(w, HistoryRowWidget):
                target = w
                break
            w = w.parent()
        for r in self._rows():
            r.set_hover(r is target)


# ---------------------------------------------------------------------------
# 高级参数 schema（数据驱动构建输出标签的「高级参数」折叠分组）。
# 每项描述一个 cjxl 调优旋钮：
#   key     -> converter.encode / build_args 的参数名
#   flag    -> cjxl 命令行标志（仅用于展示）
#   label   -> 复选框文字
#   kind    -> double | int | choice | switch | bool_value
#              switch/bool_value 无独立值控件（勾选即生效）；
#              double/int/choice 需额外的值控件（未勾选则不传递该参数）。
#   default -> 值控件默认值（复选框一律默认不勾选，即不传该参数）
#   group   -> 所属子组（质量精细 / 编码策略 / 保真合成 / 容器输出）
#   modes   -> 该参数在哪些编码模式下可用（用于按模式置灰）
# 仅收录此前对 cjxl v0.13.0 实跑验证「接受」的参数；orientation 等被拒参数不暴露。
# ---------------------------------------------------------------------------

# 本机逻辑核心数（含超线程），用作 --num_threads 的上限。按机器读取而非写死，
# 免得在核心数更少的机器上暴露永远用不到的档位。
_LOGICAL_CORES = os.cpu_count() or 1

# ---- 「停用大图双队列（仅建议 effort10 下启用）」的并行进程上限 -------------
# effort 10 下 libjxl 会禁用 chunked encoding（见 libjxl 官方 doc/encode_effort.md：
# “e10 = e9 + global MA tree / more thorough adaptive quantization, **disables
# chunked encoding**”），单张图能吃到的并行线程数很低，实测 2560x1440 跑 e10
# 时 CPU 基本没跑满。此时「大图独占全部核心 + 逐张串行」反而把空闲核心白放着，
# 整批进一个并行池（多进程并发）才是唯一能把 CPU 吃满的办法。
#
# 进程数不必开到核心数那么多：cap 个进程 × (核心数 // cap) 线程恰好约等于「CPU
# 核心使用数」预算，且内存占用只有开满时的 1/(核心数/cap)。实测 2560x1440 跑 e10
# 单进程约 550MB，开满 20 核即 20 份 ≈ 11GB，开 4 份 ≈ 2.2GB —— 后者更稳。
DEFAULT_FLAT_POOL_CAP = 4
FLAT_POOL_CAP_CHOICES = (1, 2, 3, 4, 6, 8, 12, 16)

# --num_threads 的三个特殊档位说明（cjxl v0.13 与 djxl 语义一致，见
# ``cjxl -v -v --help`` / ``djxl -v -v --help``）。
_NUM_THREADS_TIP = (
    "每文件分配给 cjxl 的 worker 线程数。默认 -1，与 cjxl 不传该参数时的行为一致。\n"
    "  -1 = 交给 cjxl 按机器自动决定（等于吃满全部核心，故同时只跑 1 个进程）；\n"
    "   0 = 禁用多线程（单线程编码，此时会改为多进程并行）；\n"
    " 1..%d = 指定线程数，并行进程数按「CPU 核心使用数」预算自动收缩，避免超订。"
)

_ADVANCED_SCHEMA = [
    # 质量精细（仅「有损」模式有意义）
    {"key": "distance", "flag": "-d", "label": "Butteraugli 距离 (-d)",
     "kind": "double", "default": 1.0, "min": 0.0, "max": 25.0, "step": 0.1,
     "group": "质量精细", "modes": ("lossy",),
     "tip": "-d：Butteraugli 距离，控制有损质量；值越小越接近原图，0.0 即无损。"},
    {"key": "progressive", "flag": "--progressive", "label": "渐进式解码 (--progressive)",
     "kind": "switch", "default": False,
     "group": "质量精细", "modes": ("lossy",),
     "tip": "--progressive：允许先显示模糊整体、再逐步变清晰（渐进式解码）。"},
    {"key": "faster_decoding", "flag": "--faster_decoding", "label": "加速解码档位 (--faster_decoding)",
     "kind": "int", "default": 0, "min": 0, "max": 4,
     "group": "质量精细", "modes": ("lossy",),
     "tip": "--faster_decoding 0–4：档位越高解码越快，文件体积略增。"},
    # 编码策略（全部模式可用）
    {"key": "modular", "flag": "--modular", "label": "Modular 模式 (--modular)",
     "kind": "bool_value", "default": False, "value": 1,
     "group": "编码策略", "modes": ("lossy", "lossless", "lossless_jpeg"),
     "tip": "--modular：改用 Modular 模式编码，适合线条图 / 截图 / 调色板图。"},
    # 取值区间 -1..逻辑核心数：-1/0 是 libjxl 的特殊档位（见 _NUM_THREADS_TIP），
    # 上限按机器读取。default 取 -1（机器自动决定），与 cjxl 不传该参数时的默认
    # 行为保持一致；不写死正整数，免得在核心数更少/更多的机器上口径不一致。
    {"key": "num_threads", "flag": "--num_threads", "label": "线程数 (--num_threads)",
     "kind": "int", "default": -1,
     "min": -1, "max": _LOGICAL_CORES, "tip": _NUM_THREADS_TIP,
     "group": "编码策略", "modes": ("lossy", "lossless", "lossless_jpeg")},
    {"key": "brotli_effort", "flag": "--brotli_effort", "label": "Brotli 压缩强度 (--brotli_effort)",
     "kind": "int", "default": 9, "min": 0, "max": 11,
     "group": "编码策略", "modes": ("lossy", "lossless", "lossless_jpeg"),
     "tip": "--brotli_effort 0–11：压缩强度，越高文件越小、编码越慢。"},
    # 保真合成（有损 / 无损可用；JPG 无损重编码会绕过，故置灰）
    {"key": "epf", "flag": "--epf", "label": "边缘滤波强度 (--epf)",
     "kind": "int", "default": 3, "min": 0, "max": 3,
     "group": "保真合成", "modes": ("lossy", "lossless"),
     "tip": "--epf 0–3：边缘保持滤波强度，越低越锐利。"},
    {"key": "noise", "flag": "--noise", "label": "噪声合成 (--noise)",
     "kind": "int", "default": 0, "min": 0, "max": 16,
     "group": "保真合成", "modes": ("lossy", "lossless"),
     "tip": "--noise 0–16：合成胶片噪点，数值越大噪点越强。"},
    {"key": "resampling", "flag": "--resampling", "label": "色度重采样 (--resampling)",
     "kind": "choice", "default": -1,
     "choices": [(-1, "-1 默认"), (1, "1 八倍"), (2, "2 四倍"), (4, "4 两倍"), (8, "8 无")],
     "group": "保真合成", "modes": ("lossy", "lossless"),
     "tip": "--resampling：色度通道下采样倍率，1/2/4/8 对应 8/4/2/1 倍。"},
    # 容器输出（全部模式可用）
    {"key": "container", "flag": "--container", "label": "JXL 容器 (--container)",
     "kind": "bool_value", "default": False, "value": 1,
     "default_checked": True, "persist_key": "container_v2",
     "tip": "「--container」：勾选启用 JXL 容器（可存放 Exif、XMP 等元数据）；"
            "取消勾选使用 --container=0 输出纯码流，Exif/XMP 将不保留"
            "（ICC 颜色配置仍保存在图像码流中）。",
     "group": "容器输出", "modes": ("lossy", "lossless", "lossless_jpeg")},
    {"key": "codestream_level", "flag": "--codestream_level", "label": "码流等级 (--codestream_level)",
     "kind": "int", "default": 5, "min": 0, "max": 10,
     "group": "容器输出", "modes": ("lossy", "lossless", "lossless_jpeg"),
     "tip": "--codestream_level 0–10：码流兼容等级，越高支持越新特性。"},
]

# ---- 各输出格式的高级参数（随输出格式自动切换；控件全部默认不勾选）----
_ADVANCED_SCHEMA_JPG = [
    {"key": "chroma_subsampling", "label": "色度采样 (--chroma_subsampling)",
     "kind": "choice", "default": "",
     "choices": [("", "自动"), ("444", "444 (4:4:4)"), ("440", "440"),
                 ("422", "422 (4:2:2)"), ("420", "420 (4:2:0)")],
     "group": "JPEGLI 选项", "modes": ("lossy",),
     "tip": "--chroma_subsampling：JPEG 色度下采样方式；自动由 JPEGLI 按图像决定。"},
    {"key": "progressive_level", "label": "渐进扫描层数 (-p)",
     "kind": "int", "default": 2, "min": 0, "max": 2,
     "group": "JPEGLI 选项", "modes": ("lossy",),
     "tip": "-p 0–2：渐进式 JPEG 的扫描层数（0=顺序编码，数值越大渐进越平滑）。"},
    {"key": "fixed_code", "label": "禁用哈夫曼优化 (--fixed_code，需 -p 0)",
     "kind": "switch", "default": False,
     "group": "JPEGLI 选项", "modes": ("lossy",),
     "tip": "关闭哈夫曼表优化；必须配合 -p 0（顺序编码），勾选后自动使用 -p 0。"},
    {"key": "xyb", "label": "转换为 XYB 色彩空间 (--xyb)",
     "kind": "switch", "default": False,
     "group": "JPEGLI 选项", "modes": ("lossy",),
     "tip": "--xyb：先将像素转换为 XYB 色彩空间再编码（JPEGLI 特性）。"},
    {"key": "std_quant", "label": "标准量化表 (--std_quant)",
     "kind": "switch", "default": False,
     "group": "JPEGLI 选项", "modes": ("lossy",),
     "tip": "--std_quant：使用 JPEG 标准 Annex K 量化表，而非 JPEGLI 自适应量化表。"},
    {"key": "noadaptive_quantization", "label": "禁用自适应量化 (--noadaptive_quantization)",
     "kind": "switch", "default": False,
     "group": "JPEGLI 选项", "modes": ("lossy",),
     "tip": "--noadaptive_quantization：关闭自适应量化。"},
]

_ADVANCED_SCHEMA_WEBP = [
    {"key": "preset", "label": "编码预设 (-preset)",
     "kind": "choice", "default": "default",
     "choices": [("default", "默认 (default)"), ("photo", "照片 (photo)"),
                 ("picture", "图片 (picture)"), ("drawing", "绘画 (drawing)"),
                 ("icon", "图标 (icon)"), ("text", "文本 (text)")],
     "group": "WebP 编码", "modes": ("lossy",),
     "tip": "-preset：按场景预设一组压缩参数（必须最先应用，覆盖其它默认值）。"},
    {"key": "alpha_q", "label": "透明度压缩质量 (-alpha_q)",
     "kind": "int", "default": 100, "min": 0, "max": 100,
     "group": "WebP 编码", "modes": ("lossy", "lossless"),
     "tip": "-alpha_q 0–100：透明通道的压缩质量（100=最高质量）。"},
    {"key": "exact", "label": "保留透明区 RGB (-exact)",
     "kind": "switch", "default_checked": True,
     "group": "WebP 编码", "modes": ("lossless",),
     "tip": "-exact：无损模式下保留完全透明像素中不可见的 RGB 值"
     "（体积可能略增）；取消勾选可减小文件。"},
    {"key": "sharp_yuv", "label": "高精度 RGB→YUV (-sharp_yuv)",
     "kind": "switch", "default": False,
     "group": "WebP 编码", "modes": ("lossy",),
     "tip": "-sharp_yuv：使用更精确（也略慢）的 RGB→YUV 转换，改善文字/边缘彩色。"},
    {"key": "filter_strength", "label": "滤波强度 (-f)",
     "kind": "int", "default": 60, "min": 0, "max": 100,
     "group": "WebP 编码", "modes": ("lossy",),
     "tip": "-f 0–100：循环滤波强度，越高越平滑（默认 60）。"},
    {"key": "sharpness", "label": "滤镜锐度 (-sharpness)",
     "kind": "int", "default": 0, "min": 0, "max": 7,
     "group": "WebP 编码", "modes": ("lossy",),
     "tip": "-sharpness 0–7：滤波锐度，0 最锐利、7 最柔和（默认 0）。"},
]

_ADVANCED_SCHEMA_AVIF = [
    {"key": "subsampling", "label": "色度采样 (-y)",
     "kind": "choice", "default": "",
     "choices": [("", "自动"), ("444", "444 (4:4:4)"), ("422", "422 (4:2:2)"),
                 ("420", "420 (4:2:0)"), ("400", "400 (4:0:0)")],
     "group": "AVIF 编码", "modes": ("lossy",),
     "tip": "-y：输出 YUV 采样格式；自动按输入类型选择（灰度→400，其余→444/420）。"},
    {"key": "yuv_range", "label": "YUV 范围 (-r)",
     "kind": "choice", "default": "",
     "choices": [("", "自动"), ("full", "Full"), ("limited", "Limited")],
     "group": "AVIF 编码", "modes": ("lossy",),
     "tip": "-r：YUV 取值范围的标记（full / limited）；自动使用编码器默认。"},
    {"key": "progressive", "label": "分层渐进 (--progressive)",
     "kind": "switch", "default": False,
     "group": "AVIF 编码", "modes": ("lossy", "lossless"),
     "tip": "--progressive：自动设置支持渐进渲染的参数（分层编码）。"},
]

_ADVANCED_SCHEMA_PNG = [
    {"key": "optimize", "label": "优化压缩 (optimize)",
     "kind": "switch", "default": False,
     "group": "PNG 压缩", "modes": ("lossless",),
     "tip": "optimize：强制按 compress_level=9 编码，并额外启用 Average 行滤波参与逐行自适应筛选；多数图片输出与压缩等级 9 相同，少数图片可能不同（体积不保证更小），勾选后压缩等级置灰失效。"},
]

# 输出格式 → 高级参数 schema。JXL 沿用原 _ADVANCED_SCHEMA（旧测试/持久化键兼容）。
_ADVANCED_SCHEMAS = {
    "jxl": _ADVANCED_SCHEMA,
    "jpg": _ADVANCED_SCHEMA_JPG,
    "webp": _ADVANCED_SCHEMA_WEBP,
    "avif": _ADVANCED_SCHEMA_AVIF,
    "png": _ADVANCED_SCHEMA_PNG,
    "bmp": [],
}

# 各输出格式可用的编码能力：用于禁用不适用的模式/按钮（如 JPEG 不支持无损档、
# 非 JXL 无法用 JPG 无损重编码、PNG/BMP 固定无损且无外部编码命令）。
_FORMAT_CAPS = {
    "jxl": {"modes": ("lossy", "lossless", "lossless_jpeg"),
            "speed": True, "quality": True, "has_command": True,
            "metadata": True, "icc": True, "preferred_mode": "lossy"},
    "jpg": {"modes": ("lossy",), "speed": False, "quality": True,
            "has_command": True, "metadata": True, "icc": True,
            "preferred_mode": "lossy"},
    "webp": {"modes": ("lossy", "lossless", "target_size"), "speed": True,
             "quality": True, "has_command": True, "metadata": True, "icc": True,
             "preferred_mode": "lossy"},
    "avif": {"modes": ("lossy", "lossless"), "speed": True, "quality": True,
             "has_command": True, "metadata": True, "icc": True,
             "preferred_mode": "lossy"},
    "png": {"modes": ("lossless",), "speed": True, "quality": False,
            "has_command": False, "metadata": True, "icc": True,
            "preferred_mode": "lossless"},
    "bmp": {"modes": ("lossless",), "speed": False, "quality": False,
            "has_command": False, "metadata": False, "icc": False,
            "preferred_mode": "lossless"},
}

# 「速度/质量权衡」控件随输出格式切换为对应的压缩级别参数：
#   JXL -> --effort（1..9，解锁后 1..10）；WebP -> -m（0..6）；
#   AVIF -> -s（0..10）；PNG -> compress_level（0..9）；
#   JPG/BMP 无此参数（控件置灰）。
# WebP 的默认可选值按编码模式区分：无损默认 -m 6（-q 默认 75，与 cwebp 裸默认一致）。
_SPEED_SPECS = {
    "jxl": {"label": "速度/质量权衡 (--effort)：", "min": 1, "max": 9,
            "effort_max": 10, "default": 7,
            "modes": ("lossy", "lossless", "lossless_jpeg")},
    "webp": {"label": "压缩方法 (-m)：", "min": 0, "max": 6,
             "defaults": {"lossy": 4, "lossless": 6},
             "modes": ("lossy", "lossless", "target_size")},
    "avif": {"label": "编码速度 (-s)：", "min": 0, "max": 10, "default": 6,
             "modes": ("lossy", "lossless")},
    "png": {"label": "压缩等级 (compress_level)：", "min": 0, "max": 9,
            "default": 6, "modes": ("lossless",)},
    "jpg": {"label": "速度/质量权衡：", "min": None, "max": None,
            "modes": ()},
    "bmp": {"label": "速度/质量权衡：", "min": None, "max": None,
            "modes": ()},
}


def _default_speed_memory():
    """各输出格式（WebP 按模式区分）「速度/质量权衡」的初始值表。"""
    mem = {}
    for fmt, spec in _SPEED_SPECS.items():
        if spec.get("min") is None:
            continue
        if "defaults" in spec:
            for mode, val in spec["defaults"].items():
                mem[fmt + ":" + mode] = int(val)
        else:
            mem[fmt] = int(spec["default"])
    return mem


# 记忆键 → QSettings(jxl_output) 持久化键；JXL 的 effort 仍沿用旧键名。
_SPEED_PERSIST_KEYS = (
    ("webp:lossy", "speed_webp_lossy"),
    ("webp:lossless", "speed_webp_lossless"),
    ("avif", "speed_avif"),
    ("png", "speed_png"),
)


def _adv_num_threads(adv_threads_enabled, advanced):
    """Resolve the user's explicit ``--num_threads`` value, or ``None``.

    返回 ``-1`` / ``0`` / ``N>=1``；未启用高级参数、未设定或值非法时返回
    ``None``（调用方据此走自动调度）。语义与 libjxl 一致（cjxl v0.13 与 djxl
    的 ``-v -v --help`` 均确认）：

      * ``-1`` — 交给工具按机器自动决定（会吃满全部逻辑核心）
      * ``0``  — 禁用多线程（单线程）
      * ``N``  — 用 N 个 worker 线程

    其余负数（如 -5）无定义，按非法处理。``bool`` 需排除：它是 ``int`` 子类，
    ``isinstance(True, int)`` 为真，会让 ``True`` 被当成 1 个线程。
    """
    if not adv_threads_enabled:
        return None
    value = (advanced or {}).get("num_threads")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value in (-1, 0):
        return value
    return value if value >= 1 else None


class MainWindow(QMainWindow):
    """Main application window (XnConvert-style four tabs)."""

    # 首次启动、尚未校准时，等窗口完全展示后再自动跑一次校准的延迟（毫秒）。
    CALIBRATION_DELAY_MS = 2000

    def __init__(self, initial_paths=None):
        super().__init__()
        # 品牌名不参与翻译：任何语言下都显示同一个名字，因此不走 i18n.t()。
        self.setWindowTitle("JxlForge Converter")
        # 应用图标：源码态与打包态共用同一份 assets/app.ico（按 __file__ 定位，
        # 打包后落在 _internal/jxlforge/assets/）；缺失时不阻断启动。
        _icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "assets", "app.ico")
        if os.path.isfile(_icon_path):
            self.setWindowIcon(QIcon(_icon_path))
        self.resize(880, 640)

        # Windows animates menus into view (slide / fade). That entrance effect
        # is the same one the combo boxes go frameless to escape: it delays the
        # popup and can flicker. Turning it off app-wide makes every menu --
        # including the custom-folder history list -- appear instantly.
        QApplication.setEffectEnabled(Qt.UIEffect.UI_AnimateMenu, False)
        QApplication.setEffectEnabled(Qt.UIEffect.UI_FadeMenu, False)

        # Capture the native style name BEFORE any setStyle() call so it can be
        # restored for the "native" / "native_noflicker" themes.
        self._native_style_name = QApplication.style().objectName()
        # ⚠️ 关键：必须在任何 setPalette / setStyle 之前捕获两套方案快照。
        # 真机探针（tools/probe_palette_scheme_freeze.py）证实：一旦显式
        # QApplication.setPalette()，QStyleHints::setColorScheme() 就不再刷新
        # 应用调色板（切 Light 后 Window 仍停在旧值）——本类为了 Fusion 的
        # Accent/Window 覆盖和原生主题还原恰恰必须显式设调色板，所以方案
        # 明暗切换不能指望 Qt 自动重建，得自己持有亮/暗快照、切换时重建。
        self._last_effective_scheme = None   # changeEvent 重建用的去重标记
        self._capture_scheme_palettes()
        # Also capture the original system palette. The Fusion theme overrides
        # QPalette.Accent to black; when switching back to a native theme we
        # must restore this original palette instead of using standardPalette(),
        # which can return a generic/beige palette and break native colors.
        self._original_app_palette = QApplication.palette()

        self.input_files = []   # list of absolute file paths
        # 每个输入文件对应的「根目录」：用于「保留文件夹结构」时计算相对路径。
        # 值为该文件被添加时所属文件夹（添加文件夹则为其本身，添加单文件则为其父目录）；
        # 缺失时回退到 os.path.dirname(src)。
        self.input_roots = {}
        # 启动参数传入的文件/文件夹（拖到 exe / 「打开方式」/ 命令行传参）：
        # 在首次 showEvent 时自动加入输入。用一次性标志保证只处理一次。
        self._launch_paths = list(initial_paths) if initial_paths else []
        self._launch_paths_consumed = False
        self._convert_worker = None  # background conversion thread (or None)
        self._stop_requested = False  # True while a user-initiated stop is pending
        self._thumb_cache = {}  # (path, px) -> QImage  (线程安全；主线程 fromImage 成 QPixmap)
        self._info_cache = {}   # path -> tooltip text  (avoid re-reading files)
        self._placeholder_cache = {}  # size -> placeholder QPixmap
        # 缩略图异步解码（Phase 2）：解码在子线程线程池内完成，GUI 线程只做回填。
        self._thumb_pool = None          # QThreadPool（懒加载）
        self._thumb_timer = None         # 投递节拍器：每 tick 向线程池投一批 worker
        self._thumb_queue = []           # 待投递任务：(path, box_square, px)
        self._thumb_items = {}           # 当前列表有效映射：path -> QListWidgetItem
        self._thumb_epoch = 0            # 每次重建列表自增，作废在途 worker 的过期结果
        self._thumb_paused = False       # 拖拽/框选进行中：暂停投递新 worker
        self._thumb_inflight = 0         # 已投递、尚未回填的 worker 数
        self._thumb_results = queue.Queue()  # 子线程 -> 主线程 的结果队列
        self._thumb_drain_timer = None   # 主线程抽取结果队列的节拍器
        # 尺寸异步预取（Phase 3）：get_image_dims 不再同步解码，需解码的大图
        # 由 _DimsWorker 在子线程取尺寸，回填 _DIMS_CACHE 后刷新可见 item 的
        # tooltip 与分辨率列，彻底消除拖入大图时的主线程阻塞。
        self._dims_inflight = set()
        self._dims_queue = queue.Queue()  # 子线程 -> 主线程：解码完成的 path
        self._dims_drain_timer = None
        self._sized = False     # resize-to-fit (6x3) once, on first show
        self._env_refreshed = False  # _refresh_environment done once, after show
        self._calib_worker = None    # 后台校准线程（或 None）
        self._auto_calibrate_enabled = False  # 由 __main__ 在真实启动时置 True
        self._calib_auto_checked = False      # 首次 show 已决策是否自动校准
        self._last_seen_state = None     # 上次见到的完整电源状态三元组（轮询比对用）
        self._power_poll_timer = None     # 电源方案轮询定时器（真实启动时创建）
        self._menu_warmed = False  # folder-history popup pre-warm DONE
        self._warm_fallback_scheduled = False  # idle fallback timer armed
        # Cached window "chrome" (title bar + borders + tab bar + status bar +
        # input-tab padding) measured once on first show when the input tab is
        # visible. Constant regardless of window size, so the 6x3 fit uses it
        # instead of measuring the (possibly hidden / zero-sized) viewport.
        self._fit_frame_w = None
        self._fit_frame_h = None

        # Details-view ("详细信息") column configuration (Explorer-style):
        #   _table_hidden  -> list of HIDDEN column keys
        #   _table_sort    -> (key, ascending: bool) or None (view-only sort)
        #   _table_widths  -> key -> column width in px (persisted across rebuilds)
        #   _table_added   -> path -> timestamp when first added (操作日期)
        #   _file_meta     -> path -> lazily computed metadata cache
        #   _table_header_built -> header is built exactly once; afterwards Qt
        #                         owns the visual column order / hidden / widths.
        self._table_hidden = [
            key for (key, _l, visible, _w, _a) in TABLE_COLUMNS if not visible
        ]
        self._table_sort = None
        self._table_widths = {
            key: width for (key, _l, _v, width, _a) in TABLE_COLUMNS
        }
        self._table_added = {}
        self._file_meta = {}
        self._table_header_built = False
        # Ordered list of column keys as the user last arranged them (visual
        # order). Empty until a saved layout is loaded or the user drags a
        # header. Consumed by _build_table_header to restore the column order.
        self._table_saved_order = []

        # Restore any previously persisted column layout (widths / visibility /
        # order / sort) so "what I set in the GUI" survives a restart.
        self._load_table_layout()
        # Restore the persisted window geometry (size + position). If a saved
        # geometry exists we skip the 6x3 fit on first show so the window comes
        # back exactly where the user left it; otherwise showEvent fits + centres
        # it as the default startup.
        if self._load_geometry():
            self._sized = True
        # Performance telemetry (toggled with F9). Off by default; when on, the
        # input-list paintEvent records per-frame paint time and the FPS while a
        # rubber-band / drag is active, surfaced in the status bar so we can see
        # on the real machine where the cost actually is (headless can't render
        # thumbnails, so this is our only way to measure paint cost).
        self._perf_enabled = False
        self._perf_paints = []
        self._perf_fps = 0.0
        self._perf_drag_last = 0.0
        self._perf_status_t = 0.0
        # 输出格式切换状态：记录上一格式与各格式各自的编码模式，切换时恢复可用模式
        #（如 PNG/BMP 固定无损、JPEG 固定有损，切回 JXL 时还原此前选择的模式）。
        self._last_output_fmt = "jxl"
        self._fmt_mode_memory = {}
        self._adv_loading = False
        # 「速度/质量权衡」控件随输出格式切换到对应参数（JXL effort / WebP -m /
        # AVIF -s / PNG compress_level），各格式（WebP 按模式区分）独立记忆取值。
        self._speed_memory = _default_speed_memory()
        self._speed_context = None
        # 质量条取值记忆：默认上下文（各格式有损）90，WebP 无损「无损压缩强度」
        # 独立为 75（与 cwebp -q 裸默认值一致）。
        self._quality_memory = {"default": 90, "webp_lossless": 75}
        self._quality_context = None
        # Output-location / filename persistence state.
        self._folder_history = []      # historical custom output folders (most recent first)
        self._output_loading = False   # guard to suppress saves while restoring
        self._conversion_loading = False  # guard for CPU-priority restore
        self._view_loading = True      # suppress view-mode saves during build + restore
        self._theme_loading = False    # suppress theme saves during build / restore
        self._init_theme()             # apply persisted theme (default 原生（NoFlicker框）) before UI build
        self._build_ui()
        # UI 建好后补一次 tab 面板配色覆盖（_init_theme 早于 UI 构建，当时
        # self.tabs 尚不存在，Fusion + 暗色的 pane 覆盖只能在这里挂上）。
        self._apply_tab_pane_style()
        # 关键设置（输出标签 / 输出位置 / 转换优先级）必须在首帧前就绪，否则首帧
        # 画的是不完整的输出/设置标签。经验测：把它们延后到 show 之后（singleShot）
        # 只会把这段 QSettings 读取+控件填充的耗时暴露在「show→首帧」的白屏窗口里，
        # 反而加长白屏。故默认在 __init__ 同步加载——窗口 show 时即完整，白屏最短；
        # 而纯 I/O（检测 cjxl/djxl、窗口尺寸拟合、菜单预热）仍留在 showEvent 之后
        # 延迟，不阻塞首屏。LIBJXL_NO_DEFER=1 可恢复旧的全延迟行为用于量化对比。
        if os.environ.get("LIBJXL_NO_DEFER") == "1":
            # 对比用：旧全延迟行为，关键设置留到 showEvent 之后才加载
            self._settings_loaded = False
        else:
            # 默认：关键设置在 __init__ 同步加载，窗口 show 时即完整
            # 注意：先恢复转换设置（含「启用高级参数」），让输出页 effort 可选
            # 范围（1..9 / 1..10）就绪后，再恢复 JXL 输出设置里的 effort 值，
            # 否则启用高级参数时持久化的 effort=10 会因组合框尚无该项而被丢弃。
            self._load_conversion_settings()
            self._load_jxl_output()
            self._load_output_settings()
            self._load_actions_setting()
            self._settings_loaded = True
        self._bench_enabled = os.environ.get("LIBJXL_BENCH") == "1"
        self._bench_done = False
        self._bench_show_ts = None
        self._app_start = None  # 由 __main__ 在 show 前写入（进程启动时刻）
        # Restore the persisted Input-tab "查看" view mode (after the input
        # tab is built and the default view applied during build).
        self._load_view_mode()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            # 转换进行中：ESC 不做任何操作，避免误触退出或中断正在运行的任务。
            if self._convert_worker is not None and self._convert_worker.isRunning():
                event.accept()
                return
            self.close()
            event.accept()
            return
        if event.key() == Qt.Key_F9:
            self._perf_enabled = not self._perf_enabled
            if self._perf_enabled:
                self._perf_paints = []
                self._perf_fps = 0.0
                self._perf_drag_last = 0.0
                self._perf_status_t = 0.0
                self.statusBar().showMessage(
                    i18n.t("性能监测已开启（F9 关闭）：请在缩略图视图下框选并拖到边缘触发自动翻页")
                )
            else:
                self.statusBar().showMessage(i18n.t("性能监测已关闭"))
            event.accept()
            return
        super().keyPressEvent(event)

    def _perf_record_paint(self, dt_ms, state):
        # dt_ms: paintEvent duration in milliseconds. state: the list widget's
        # current interaction state (NoState when idle, Selecting/Dragging while
        # a rubber-band or reorder is in progress).
        self._perf_paints.append(dt_ms)
        if len(self._perf_paints) > 60:
            self._perf_paints.pop(0)
        now = time.perf_counter()
        if state != QAbstractItemView.State.NoState:
            if self._perf_drag_last > 0:
                interval = now - self._perf_drag_last
                if interval > 0:
                    self._perf_fps = 1.0 / interval
            self._perf_drag_last = now
        else:
            self._perf_drag_last = 0.0
        if now - self._perf_status_t > 0.25:
            self._perf_status_t = now
            if self._perf_paints:
                avg = sum(self._perf_paints) / len(self._perf_paints)
                peak = max(self._perf_paints)
            else:
                avg = peak = 0.0
            self.statusBar().showMessage(
                i18n.t("性能监测 绘制 %.2f ms/帧 (峰值 %.2f) | 拖拽中 FPS %.0f")
                % (avg, peak, self._perf_fps)
            )

    def showEvent(self, event):
        super().showEvent(event)
        # On first show, resize + center the window so its thumbnail viewport
        # holds exactly 6 columns x 3 rows of the default "缩略图" grid, and the
        # window sits in the middle of the screen.
        if not self._sized:
            self._sized = True
            # Defer until after the initial layout so the viewport/frame sizes
            # are final and the centering math is correct.
            QTimer.singleShot(0, self._fit_window_to_grid)
        else:
            # A saved geometry was restored, so we don't re-fit — but we still
            # cache the window chrome once while the input tab (the default
            # current tab on first show) is visible, so the "一键 6×3 排版"
            # button stays correct even when clicked from another tab.
            QTimer.singleShot(0, self._cache_window_frame)
        # 启动参数传入的文件/文件夹：首次展示时自动加入输入列表（拖到 exe /
        # 「打开方式」/ 命令行传参启动都走这条路径）。一次性标志保证只处理一次。
        if not self._launch_paths_consumed:
            self._launch_paths_consumed = True
            if self._launch_paths:
                self._add_from_local_paths(self._launch_paths, source="launch")
                self._launch_paths = []
        # Detect cjxl/djxl + write the env log/status line OFF the startup
        # critical path: it is pure I/O + log/status text, the window does not
        # need it to paint its first frame. Running it after show() (deferred
        # one event-loop turn) shaves its cost off the open-to-visible time.
        if not self._env_refreshed:
            self._env_refreshed = True
            QTimer.singleShot(0, self._refresh_environment)
        # 首次启动（且真实运行，非 headless 测试）：启动电源方案轮询、检查 CPU 是否
        # 更换（更换则清空旧阈值，当作首次启动重校准）、未校准则自动跑一次。
        if self._auto_calibrate_enabled and not self._calib_auto_checked:
            self._calib_auto_checked = True
            self._start_power_poll()
            self._check_cpu_signature()  # 换硬件会清空旧数据，使下方 has_calibration 为假
            if calibrate.has_calibration():
                self._refresh_calib_value_label()
            else:
                QTimer.singleShot(self.CALIBRATION_DELAY_MS, self._auto_calibrate)
        # Restore the output / output-location / conversion-priority settings
        # OFF the startup critical path. These only touch output/settings-tab
        # widgets, which are not visible on the first-painted input tab, so
        # deferring them past the first frame causes no visible flicker while
        # shaving their QSettings reads + widget fills off the open-to-visible
        # time.
        if not self._settings_loaded:
            self._settings_loaded = True
            if os.environ.get("LIBJXL_NO_DEFER") == "1":
                # 对比用：旧全延迟行为，首帧后才加载关键设置
                QTimer.singleShot(0, self._deferred_load_settings)
        if self._bench_enabled:
            self._bench_show_ts = time.perf_counter()
        # Warm the folder-history popup OFF the startup critical path. The
        # one-off native-popup creation (HWND + drop shadow + style polish) is
        # what used to make the first click stutter -- and what moving it to
        # "right after show" turned into a startup stutter. Instead we trigger
        # it on first hover of the dropdown arrow (idle, just before a likely
        # click, via the button's Enter event filter), with a delayed idle
        # fallback so it still happens even if the user never hovers. Startup
        # itself stays instant: the cost never lands on the open/show path.
        if not self._menu_warmed and not self._warm_fallback_scheduled:
            self._warm_fallback_scheduled = True
            # Short idle fallback for the no-hover case (e.g. keyboard open):
            # well after the window has painted, so it never reads as startup.
            QTimer.singleShot(600, self._maybe_prewarm)

    def paintEvent(self, event):
        """白屏基准测试：记录 show -> 首帧的时长并打印（仅 LIBJXL_BENCH=1）。

        这段时长即 DWM 本机擦除白帧持续的可观测代理：窗口可见到 Qt 画出
        第一帧之间，用户看到的就是白屏。
        """
        super().paintEvent(event)
        if self._bench_enabled and not self._bench_done:
            self._bench_done = True
            now = time.perf_counter()
            show_ts = self._bench_show_ts or now
            start = self._app_start or show_ts
            if os.environ.get("LIBJXL_NO_DEFER") == "1":
                mode = "全延迟(旧V1)"
            else:
                mode = "同步关键设置(默认)"
            print(
                f"[bench] 模式={mode} "
                f"| 启动→首帧={now - start:.3f}s | 白屏(show→首帧)={now - show_ts:.3f}s",
                flush=True,
            )

    def _deferred_load_settings(self):
        """首屏之后恢复输出标签 / 输出位置 / 转换优先级的持久化设置。

        这三者只写输出标签与设置标签的控件，首屏默认显示输入标签，用户
        看不到任何跳变，因此延后到窗口首帧之后执行不会造成可见闪烁，却能把
        这部分 QSettings 读取 + 控件填充从启动关键路径上移走，缩短白屏到
        首帧的时长。
        """
        self._load_conversion_settings()
        self._load_jxl_output()
        self._load_output_settings()
        self._load_actions_setting()
        # 「切换预览源后自动适应窗口」勾选状态（默认启用）。
        self._load_fit_on_source_change()
        # 恢复完动作列表后再统一刷一次标题计数：无动作 / 无输入时也要显示
        # 「输入 [0个]」「动作 [0/0]」，而不是光秃秃的「输入」「动作」。
        self._update_tab_titles()

    def _warm_now(self):
        """Warm the popup right now, exactly once.

        Builds the native popup off-screen synchronously. Called from the
        drop-down arrow's hover-Enter so the work lands on the hover moment
        (a barely-noticeable hitch while the cursor sits on the button) rather
        than on the click itself -- the click then opens an already-built
        popup and feels instant even if the user rushes the button straight
        after launch."""
        if self._menu_warmed:
            return
        self._menu_warmed = True
        self._prewarm_folder_menu()

    def _maybe_prewarm(self):
        """Idle-fallback gate for the one-off popup warm-up.

        Used only when the user never hovers the arrow (e.g. keyboard-driven
        open). Defers one event-loop turn so the triggering timer callback
        returns before we build the native popup window."""
        if self._menu_warmed:
            return
        QTimer.singleShot(0, self._warm_now)

    def eventFilter(self, obj, event):
        # Warm the folder-history popup the instant the cursor ENTERS the
        # dropdown arrow -- synchronously, before the click. This keeps the
        # first click fast even if the user rushes the button straight after
        # launch, without paying the cost at application startup.
        if obj is self.custom_folder_dropdown and event.type() == QEvent.Enter:
            self._warm_now()
        return super().eventFilter(obj, event)

    def _prewarm_folder_menu(self):
        """Make the FIRST click on the custom-folder arrow as fast as the rest.

        The first time a QMenu is shown, Qt/Windows has to style-polish the
        menu and every row widget, parse their style sheets, run the layout,
        create the native popup window (HWND + drop shadow) and allocate its
        backing store. All of that landed on the first click, which is why it
        felt sluggish once and was instant afterwards. We run the same work
        here -- triggered on first hover of the drop-down arrow (or, if the
        user never hovers, by a 1.5 s idle fallback) -- so the cost is paid
        during a natural pre-click idle moment and NOT at application startup.
        Nothing is ever put on screen: WA_DontShowOnScreen suppresses the
        mapping, so the show/hide pair only triggers the polish and layout,
        and winId() then creates the native popup up front.
        """
        menu = getattr(self, "folder_menu", None)
        if menu is None:
            return
        try:
            menu.setAttribute(Qt.WA_DontShowOnScreen, True)
            try:
                menu.show()
                menu.hide()
            finally:
                menu.setAttribute(Qt.WA_DontShowOnScreen, False)
            menu.ensurePolished()
            menu.adjustSize()
            menu.winId()
        except Exception:
            # A warm-up must never break the UI: worst case the first popup is
            # simply as slow as it used to be.
            pass

    def _cache_window_frame(self):
        """Measure and cache the window chrome (frame) once, using the input
        list's viewport while it is visible. The chrome is constant regardless
        of window size, so the 6x3 fit can rely on this cached value instead of
        re-measuring a hidden/zero-sized viewport later."""
        vp = self.input_list.viewport()
        if vp is not None and vp.width() > 0 and vp.height() > 0:
            self._fit_frame_w = self.width() - vp.width()
            self._fit_frame_h = self.height() - vp.height()

    def _fit_window_to_grid(self, center=True):
        """Resize the window so its thumbnail viewport holds exactly 6x3 of the
        default "缩略图" grid.

        ``center=True`` (default-startup behaviour, also used on first show)
        moves the window to the centre of the primary screen. ``center=False``
        keeps the current position and only changes the size — this is what the
        "一键 6×3 排版" button wants ("restore the default startup size" without
        relocating the window).
        """
        COLS, ROWS = 6, 3
        grid = GRID_SIZES.get(DEFAULT_VIEW_MODE, QSize(122, 154))
        lst = self.input_list
        vp = lst.viewport()
        if vp is None:
            return
        # The window chrome INSIDE the client area (tab widget + bottom bar +
        # margins) is a CONSTANT that does NOT depend on the window size. It was
        # cached once at first show (input tab visible) via _cache_window_frame,
        # and the very first fit call below also seeds it. CRITICALLY: never
        # re-measure it here against the *current* (already-fitted) window — that
        # would create a feedback loop that grows w/h on every click.
        if self._fit_frame_w is None or self._fit_frame_w <= 0 \
                or self._fit_frame_h is None or self._fit_frame_h <= 0:
            # Seed just-in-time, but ONLY if the viewport is currently visible
            # (non-zero). If it's hidden (another tab active) we have no reliable
            # value, so bail and keep the existing geometry instead of guessing.
            if vp.width() > 0 and vp.height() > 0:
                self._fit_frame_w = self.width() - vp.width()
                self._fit_frame_h = self.height() - vp.height()
            else:
                # The view isn't laid out yet. This happens when run() calls
                # app.processEvents() right after show(): the QTimer.singleShot(0)
                # that triggers this fit fires INSIDE that processEvents(), BEFORE
                # the first real layout/paint, so the viewport is still 0x0. Don't
                # bail permanently (that would strand the window at the wrong
                # size) -- retry on the next event-loop turn, where the view is
                # sized, so we still land on the correct 6x3. Cap retries so a
                # never-sized view can't loop forever.
                self._fit_retry = getattr(self, "_fit_retry", 0) + 1
                if self._fit_retry <= 30:
                    QTimer.singleShot(0, lambda: self._fit_window_to_grid(center))
                return
        frame_w = self._fit_frame_w
        frame_h = self._fit_frame_h
        # Reserve the scrollbar thickness so the 6x3 grid stays visible even
        # after files are added and a scrollbar appears (otherwise the scrollbar
        # gutter would eat one column and we'd only fit 5).
        # clamp the reserved scrollbar thickness to a sane minimum in case
        # sizeHint() returns 0 (some styles) — otherwise the gutter would eat
        # the last column even after we add FIT_EXTRA_W.
        sbw = max(lst.verticalScrollBar().sizeHint().width(), 17)
        sbh = max(lst.horizontalScrollBar().sizeHint().height(), 17)
        vp_w = COLS * grid.width() + sbw + FIT_EXTRA_W
        vp_h = ROWS * grid.height() + sbh + _fit_extra_h()
        w = max(self.minimumWidth(), vp_w + frame_w)    # target CLIENT width
        h = max(self.minimumHeight(), vp_h + frame_h)   # target CLIENT height

        # COORDINATE-SPACE DISAMBIGUATION (this is what killed the "drift up"
        # bug): On Windows, x()/y()/frameGeometry()/move() work in the OUTER
        # frame space (including the title bar + borders), while geometry()/
        # width()/height()/resize()/setGeometry() work in the INNER client space.
        # Feeding frame coords into setGeometry() (which expects client coords)
        # made the window creep up and left by the decoration thickness on every
        # call. So we resize() (client) and move() (frame) SEPARATELY, and
        # convert sizes via the current frame surplus so centring/clamping is
        # pixel-accurate in the outer space.
        fg = self.frameGeometry()
        surplus_w = fg.width() - self.width()
        surplus_h = fg.height() - self.height()
        outer_w = w + surplus_w
        outer_h = h + surplus_h

        screen = QApplication.primaryScreen()
        if center and screen is not None:
            sg = screen.availableGeometry()
            x = sg.x() + max(0, (sg.width() - outer_w) // 2)
            y = sg.y() + max(0, (sg.height() - outer_h) // 2)
        else:
            # "一键 6×3 排版": keep the current FRAME position (move() uses frame
            # coords), only resize. If the 6x3 window would spill off the screen,
            # clamp it inside the usable area so the OS never re-floats it (which
            # would drift it upward on repeated clicks). Clamping a fixed target
            # is deterministic, so it converges instead of accumulating.
            x, y = self.x(), self.y()
            if screen is not None:
                sg = screen.availableGeometry()
                x = max(sg.x(), min(x, sg.x() + max(0, sg.width() - outer_w)))
                y = max(sg.y(), min(y, sg.y() + max(0, sg.height() - outer_h)))
        # resize() (client size) first, then move() (frame position) — never
        # setGeometry(), whose mixed coordinate spaces caused the drift.
        self.resize(w, h)
        # Pin the window's MINIMUM size to exactly the 6x3 target so the user
        # cannot shrink it smaller than the grid (which would clip columns and
        # defeat the "一键 6×3 排版" intent). This is what the
        # `max(self.minimumWidth(), …)` floor at the top of this method assumes
        # is already in place on subsequent fits; without it the floor was
        # always 0 and the minimum was never pinned.
        self.setMinimumSize(w, h)
        self.move(x, y)

    # ------------------------------------------------------------------
    # UI construction (all visible strings are Chinese)
    # ------------------------------------------------------------------
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        # 根布局左/上/右边距统一为 ROOT_MARGIN_LTR(9px)；底边距按主题区分：
        # 原生（含原生无闪烁）用 2px，Fusion 用 3px（Fusion 边框更紧，多 1px 校正）。
        root.setContentsMargins(
            ROOT_MARGIN_LTR, ROOT_MARGIN_LTR, ROOT_MARGIN_LTR,
            _root_bottom_margin())

        self.tabs = QTabWidget()
        self.input_tab = self._build_input_tab()
        # 记录索引，供 _update_tab_titles 按索引刷新标题上的数量统计。
        self._input_tab_index = self.tabs.addTab(self.input_tab, i18n.t("输入"))
        self._actions_tab_index = self.tabs.addTab(self._build_actions_tab(), i18n.t("动作"))
        self.output_tab = self._build_output_tab()
        self.tabs.addTab(self.output_tab, i18n.t("输出"))
        self.status_tab = self._build_status_tab()
        self.tabs.addTab(self.status_tab, i18n.t("状态"))
        self.settings_tab = self._build_settings_tab()
        self.tabs.addTab(self.settings_tab, i18n.t("设置"))
        # 「关于」放最后：纯展示页，无配置、不持久化，排在设置之后符合使用动线。
        self.about_tab = self._build_about_tab()
        self.tabs.addTab(self.about_tab, i18n.t("关于"))
        root.addWidget(self.tabs, stretch=1)

        # Persistent bottom bar: 转换 (left) + 停止 + 关闭 (right).
        bottom = QHBoxLayout()
        self.convert_button = QPushButton(i18n.t("转换"))
        self.convert_button.setMinimumHeight(34)
        self.convert_button.clicked.connect(self._on_convert)
        self.stop_button = QPushButton(i18n.t("停止"))
        self.stop_button.setMinimumHeight(34)
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self._on_convert_stop)
        self.close_button = QPushButton(i18n.t("关闭"))
        self.close_button.setMinimumHeight(34)
        self.close_button.clicked.connect(self.close)
        # 底部三个按钮挂上「绘制内缩」标记：只有它们复现 v0.3.0（6.11.1 样式插件）
        # 的药丸尺寸，页面内其它按钮保持当前 Qt 的默认观感。
        # 见 _InsetPushButtonStyle / BUTTON_DRAW_INSET 的说明。
        for button in (self.convert_button, self.stop_button, self.close_button):
            button.setProperty(BUTTON_INSET_PROPERTY, True)
        bottom.addWidget(self.convert_button)
        bottom.addWidget(self.stop_button)
        bottom.addStretch(1)
        bottom.addWidget(self.close_button)
        root.addLayout(bottom, stretch=0)

        self.statusBar().showMessage(i18n.t("就绪"))
        self.setAcceptDrops(True)

        # Radio buttons and checkboxes keep their selected (blue) colour even
        # when the window loses focus (see _sync_inactive_palette).
        self._sync_inactive_palette()

    def _build_input_tab(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)

        toolbar = QHBoxLayout()
        self.add_files_button = QPushButton(i18n.t("添加文件"))
        self.add_folder_button = QPushButton(i18n.t("添加文件夹"))
        self.remove_button = QPushButton(i18n.t("移除"))
        self.clear_button = QPushButton(i18n.t("清空"))
        for button in (
            self.add_files_button, self.add_folder_button,
            self.remove_button, self.clear_button,
        ):
            toolbar.addWidget(button)
        toolbar.addStretch(1)

        # Filter bar: drop-down button (left) + text box "快速过滤" (right).
        self.filter_button = QToolButton()
        self.filter_button.setText(i18n.t("过滤"))
        filter_menu = QMenu(self.filter_button)
        filter_menu.addAction(
            i18n.t("移除已过滤的"), lambda: self._on_remove_filtered("filtered")
        )
        filter_menu.addAction(
            i18n.t("移除未过滤的"), lambda: self._on_remove_filtered("unfiltered")
        )
        self.filter_button.setMenu(filter_menu)
        self.filter_button.setPopupMode(QToolButton.InstantPopup)
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText(i18n.t("快速过滤"))
        self.filter_edit.setFixedWidth(150)
        self.filter_edit.textChanged.connect(self._apply_filter)
        toolbar.addWidget(self.filter_button)
        toolbar.addWidget(self.filter_edit)

        # View switcher (rightmost of the toolbar).
        # Use a QToolButton + QMenu instead of QComboBox: QComboBox's popup has
        # an intermittent first-click race on Windows (the first pick is
        # sometimes swallowed until a second click), so the view appeared to
        # need two clicks to switch. QMenu.triggered fires reliably on every
        # menu-item click, eliminating that race entirely.
        self.view_button = QToolButton()
        toolbar.addWidget(QLabel(i18n.t("查看：")))
        self.view_button.setText(i18n.t(VIEW_MODE_LABELS[DEFAULT_VIEW_MODE]))
        self.view_button.setPopupMode(QToolButton.InstantPopup)
        self.view_menu = QMenu(self.view_button)
        for _mid in VIEW_MODE_IDS:
            # 菜单项显示译文，回调传**英文稳定 ID** —— 持久化、GRID_SIZES
            # 查表、"list"/"details" 分支判断全部依赖 ID，不能被翻译影响。
            act = self.view_menu.addAction(i18n.t(VIEW_MODE_LABELS[_mid]))
            act.setData(_mid)
            act.triggered.connect(
                lambda _checked=False, m=_mid: self._on_view_changed(m)
            )
        self.view_button.setMenu(self.view_menu)
        toolbar.addWidget(self.view_button)

        layout.addLayout(toolbar)

        # Body: a stacked widget holding the details table and the list/thumb view.
        self.input_stack = QStackedWidget()
        self.input_table = InputTableWidget(self)
        self.input_list = InputListWidget(self)
        self.list_delegate = ThumbnailDelegate(self.input_list)
        self.input_list.setItemDelegate(self.list_delegate)
        self.input_stack.addWidget(self.input_table)
        self.input_stack.addWidget(self.input_list)
        layout.addWidget(self.input_stack, stretch=1)

        self.add_files_button.clicked.connect(self._on_add_files)
        self.add_folder_button.clicked.connect(self._on_add_folder)
        self.remove_button.clicked.connect(self._on_remove_selected)
        self.clear_button.clicked.connect(self._on_clear_inputs)

        # Double-click opens a preview.
        self.input_list.itemDoubleClicked.connect(
            lambda item: self._open_preview(item.data(Qt.UserRole))
        )
        self.input_table.itemDoubleClicked.connect(
            lambda item: self._open_preview(item.data(Qt.UserRole))
        )
        # Apply the default view (thumb). Other signal connections are set up
        # below, so call the handler explicitly now that the list/stack widgets
        # are built.
        self._on_view_changed(DEFAULT_VIEW_MODE)
        return widget

    def _build_actions_tab(self):
        self.actions_tab = widget = QWidget()
        layout = QVBoxLayout(widget)
        splitter = QSplitter(Qt.Horizontal)

        # --- Left: action controls + ordered action list -----------------
        left = QWidget()
        left_layout = QVBoxLayout(left)

        toolbar = QHBoxLayout()
        # 动作类型选择不用下拉框：点「添加动作 ▶」弹出下拉列表，在列表里点
        # 某一项即添加该动作。工具栏只剩「添加动作 ▶ / 清空」两个按钮，省掉
        # 下拉框占用的宽度（英文译文比中文长，原下拉是动作页向右挤压的来源
        # 之一），同时少一次「先选类型、再点添加」的操作。
        # 按钮文案与 ► 之间留一个空格，避免文字与三角贴死。
        #
        # 菜单是持久对象（而非点击时临时构造）：与 view_menu 同构，便于直接
        # 取 actions() 检查，也避免每次点击重建。
        #
        # 菜单项显示译文 t(label)、userData 存**英文稳定 ID** ——
        # 显示名与 ID 完全分离：英文界面下显示 "Resize"，action dict 与
        # 配置文件里存 "resize"，processor.apply_actions 按 ID 分派。
        self.add_action_menu = QMenu(self)
        # 按类别分组展示（processor.ACTION_GROUPS）：组标题用 addSection。
        # 组内存的是英文稳定 ID，显示名现查 ACTION_LABELS —— 所以改文案不用动分组表。
        # ⚠️ addSection 生成的是一个 isSeparator()==True 的 QAction，遍历
        # menu.actions() 取类型时要过滤掉（见 test_i18n_id_separation）。
        for _gname, _gids in processor.ACTION_GROUPS:
            self.add_action_menu.addSection(i18n.t(_gname))
            for _aid in _gids:
                _act = self.add_action_menu.addAction(
                    i18n.t(processor.ACTION_LABELS[_aid]))
                _act.setData(_aid)
                _act.triggered.connect(
                    lambda _checked=False, _a=_aid: self._add_action_by_id(_a)
                )
        self.add_action_button = QPushButton(i18n.t("添加动作") + " \u25b6")
        self.clear_action_button = QPushButton(i18n.t("清空"))
        toolbar.addWidget(self.add_action_button)
        toolbar.addWidget(self.clear_action_button)
        toolbar.addStretch(1)
        left_layout.addLayout(toolbar)

        # Each action is a two-row item (summary + 上移/下移/移除 buttons),
        # built via setItemWidget so the buttons live on the item itself.
        # Delete/Backspace removes the selected action items.
        self.action_list = ActionListWidget(self)
        left_layout.addWidget(self.action_list, stretch=1)
        splitter.addWidget(left)

        # --- Right: live preview of the added actions --------------------
        right = QGroupBox(i18n.t("预览"))
        right_layout = QVBoxLayout(right)

        src_row = QHBoxLayout()
        src_row.addWidget(QLabel(i18n.t("预览源：")))
        self.preview_source_combo = NoFlickerComboBox()
        self.preview_source_combo.setMinimumWidth(160)
        src_row.addWidget(self.preview_source_combo, stretch=1)
        right_layout.addLayout(src_row)

        # Preview toolbar: zoom in / out, 1:1, fit-to-window, toggle original.
        #
        # 横向策略用 Preferred 而非 Ignored：Ignored 会让 5 个按钮【均分】宽度，
        # 于是任何超过均分值的按钮都被裁切——即使整行还有富余空间（实测 en_US
        # 下需求 478 / 可用 568，却因均分成 105 而把 Zoom out 与 Original 各裁掉
        # 5px）。Preferred 让按钮先按 sizeHint 取到需要的宽度，剩余的富余空间
        # 再均摊，观感仍是填满整行，但不会裁切。
        # 面板变窄时 Preferred 同样会收缩（实测窗口 620 仍不溢出），不引入
        # 溢出风险。
        pbar = QHBoxLayout()
        self.zoom_in_button = QPushButton(i18n.t("放大"))
        self.zoom_out_button = QPushButton(i18n.t("缩小"))
        self.zoom_actual_button = QPushButton("1:1")
        self.zoom_fit_button = QPushButton(i18n.t("适应窗口"))
        self.show_original_button = QPushButton(i18n.t("显示原图"))
        for b in (
            self.zoom_in_button, self.zoom_out_button, self.zoom_actual_button,
            self.zoom_fit_button, self.show_original_button,
        ):
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            pbar.addWidget(b)
        # 英文译文比中文长，窄面板下按钮文字会被裁切，故这两个按钮用了缩短文案
        # （Fit / Original），被压缩掉的含义由 tooltip 承载：
        # - 适应窗口 → Fit：缩放语义，与 1:1 并列，无歧义
        # - 显示原图 → Original：它是「按住预览、松开恢复」，不是切换开关；
        #   缩短后丢掉了这个动词感，靠 tooltip 补回
        self.zoom_fit_button.setToolTip(i18n.t("缩放到适应窗口"))
        self.show_original_button.setToolTip(i18n.t("按住显示原图，松开回到处理后的结果"))
        right_layout.addLayout(pbar)

        self.preview_view = PreviewScroll(self)
        right_layout.addWidget(self.preview_view, stretch=1)

        self.preview_msg = QLabel(
            i18n.t("请先在「输入」标签添加图片，\n再在此处预览动作效果。")
        )
        self.preview_msg.setAlignment(Qt.AlignCenter)
        # 错误信息可能很长（含 PIL 抛出的完整文件路径），必须约束它的尺寸
        # 策略和最大高度，否则 QLabel 会强制把整个主窗体撑得过高/过宽。
        # Preferred × Maximum 让它可以水平伸缩但垂直方向不抢空间；
        # setMaximumHeight 给一个硬上限，超过该高度就触发竖向滚动条。
        self.preview_msg.setWordWrap(True)
        self.preview_msg.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.preview_msg.setMaximumHeight(120)
        # 把 preview_msg 包进一个带上下 stretch 的容器，让它垂直居中于预览区；
        # 否则在 QVBoxLayout 里它会和底部的 hint 一起被推到顶部（"往上飘"）。
        # 容器自身用 stretch=1 占满中间区域，并在下方 4 处显隐切换点手动同步
        # 可见性——它与 preview_view 互斥，避免抢 stretch 空间。
        self.preview_msg_container = QWidget()
        msg_container_layout = QVBoxLayout(self.preview_msg_container)
        msg_container_layout.setContentsMargins(0, 0, 0, 0)
        msg_container_layout.addStretch(1)
        msg_container_layout.addWidget(self.preview_msg)
        msg_container_layout.addStretch(1)
        right_layout.addWidget(self.preview_msg_container, stretch=1)

        # 「切换预览源后自动适应窗口」复选框：控制切换预览源时是否 fit 到窗口。
        # 取消勾选后，切源沿用当前缩放位置（便于对比多张图的同一局部）。
        # 默认启用（保留「切换预览源后自动适应窗口」的既有行为）。
        self.fit_on_source_change_check = QCheckBox(i18n.t("切换预览源后自动适应窗口"))
        # 不设样式：保留与默认 QCheckBox 一致的外观（颜色/字号同系统控件）
        self.fit_on_source_change_check.setToolTip(
            i18n.t("取消勾选后，切换预览源时沿用当前缩放位置，不被重置到适应窗口。")
        )
        # 用持久化值初始化勾选态（控件刚创建、下方 toggled 尚未连接，
        # 不会触发保存）。此前放在 __init 早期的 _load_fit_on_source_change()
        # 因复选框尚未创建而整段空过（getattr 返回 None 直接返回），导致保存值
        # 永远读不回来、启动被强制勾选——故改在这里（控件就绪后）加载。
        self._load_fit_on_source_change()
        # 勾选状态即时持久化（toggled 首参是 checked，无需 _checked 守卫）。
        self.fit_on_source_change_check.toggled.connect(
            lambda _checked: self._save_fit_on_source_change())
        # 「切换预览源后自动适应窗口」与当前缩放百分比同占底部一行：
        # 复选框靠左，百分比靠右（与输入页双击预览窗口的百分比一致）。
        source_row = QHBoxLayout()
        source_row.addWidget(self.fit_on_source_change_check)
        source_row.addStretch(1)
        self.preview_zoom_label = QLabel(
            _zoom_percent_text(self.preview_view.transform().m11()))
        self.preview_zoom_label.setMinimumWidth(48)
        self.preview_zoom_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.preview_zoom_label.setToolTip(i18n.t("当前预览缩放比例"))
        source_row.addWidget(self.preview_zoom_label)
        right_layout.addLayout(source_row)
        self.preview_view.zoom_changed.connect(self._on_preview_zoom_changed)

        splitter.addWidget(right)
        # 默认左右 1:1 均分。setStretchFactor 只在各 widget 的 size hint 之外
        # 分配「额外空间」，初始分割由 widget 的最小尺寸主导；故用延后的
        # setSizes 在 splitter 拿到真实宽度后强制 1:1 起步。
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setChildrenCollapsible(False)

        def _init_action_splitter():
            total = splitter.width()
            left = total // 2
            splitter.setSizes([left, total - left])
        QTimer.singleShot(0, _init_action_splitter)

        layout.addWidget(splitter, stretch=1)

        # Preview state (toggled by the 显示原图 button) and initial visibility:
        # no input yet, so the message is shown instead of the (empty) canvas.
        self._preview_mode = "processed"
        self._preview_original_pixmap = None
        self._preview_processed_pixmap = None
        self._set_action_preview_visible(False)
        self.preview_zoom_label.setVisible(False)
        # 动作页预览异步状态：解码（djxl/Pillow）+ apply_actions 全部在子线程
        # 完成，主线程只做 QPixmap.fromImage 回填，杜绝大图切换标签/选源时 GUI
        # 冻结（与输入页缩略图/尺寸卡顿同源）。epoch 令牌丢弃过期结果。
        self._action_preview_epoch = 0
        self._action_preview_queue = queue.Queue()
        self._action_preview_drain = None
        self._action_preview_busy = False
        # 延迟显示「预览加载中…」的定时器（见 _PREVIEW_LOADING_HINT_DELAY）。
        self._preview_loading_timer = None
        # 布局刚发生变化（预览视图由隐藏转可见）时为 True：此时 viewport 尺寸
        # 待重算，fit 必须推迟一拍；布局未变时 viewport 稳定，可同步 fit 以
        # 避免「新图 + 上一张的 transform」中间帧被绘制出来（切图闪烁次因）。
        self._preview_fit_deferred = False
        # inline 参数控件变化时的防抖：拖动 spinbox 时每个值都重渲染会卡，
        # 250ms 内的连续变化合并为一次预览刷新。
        self._param_change_timer = None

        self.zoom_in_button.clicked.connect(
            lambda: self.preview_view.zoom(ZOOM_BUTTON_FACTOR))
        self.zoom_out_button.clicked.connect(
            lambda: self.preview_view.zoom(1 / ZOOM_BUTTON_FACTOR))
        self.zoom_actual_button.clicked.connect(self._preview_actual)
        self.zoom_fit_button.clicked.connect(self.preview_view.fit)
        # Press-and-hold: press to peek the original (un-processed) image,
        # release to return to the processed (action-applied) result. This is
        # more intuitive than a click-toggle for a quick before/after glance.
        self.show_original_button.pressed.connect(self._preview_show_original)
        self.show_original_button.released.connect(self._preview_show_processed)

        self.add_action_button.clicked.connect(self._open_add_action_menu)
        self.clear_action_button.clicked.connect(self._on_clear_actions)
        # ⚠️ currentIndexChanged 会带 index(int) 实参；_render_action_preview
        # 的 fit 参数会把它接住 —— 切到 index=0（向上切到第一项）时
        # fit=0 → bool(0)=False → 不 fit；切到 index>0 才 fit。这正是
        # 「向上切不自动适应窗口、向下切会」的根因。用 lambda 吞掉 index。
        # fit 值改由「切换预览源后自动适应窗口」复选框决定（默认启用）。
        self.preview_source_combo.currentIndexChanged.connect(
            lambda _index=0: self._render_action_preview(
                fit=self._fit_on_source_change())
        )
        # Refresh the preview whenever the user jumps back to this tab (so it
        # also picks up input files added while on another tab).
        self.tabs.currentChanged.connect(self._on_tab_changed)
        return widget

    def _build_output_tab(self):
        # 整页包进 QScrollArea：高级参数展开时只出现滚动条，主窗口尺寸不被撑大。
        # 关键：滚动区/内容容器/分组框全部保持透明，直接透出 QTabWidget 的面板
        # 底色——与其它标签页一致，且自动跟随系统深浅色主题（不写死任何颜色、
        # 不强制 palette 角色，避免"切换主题后输出页不变色"的冻结 bug）。
        widget = QWidget()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        # 横向滚动条改为「按需出现」：原先 AlwaysOff 会让超宽内容的右侧被
        # 直接截断且无法滚动查看。英文译文比中文长 30~60%，在默认 880 宽的
        # 窗口下极易超宽。AsNeeded 保证正常宽度下不出现滚动条（观感不变），
        # 只有真的放不下时才出现，用作永不截断的兜底。
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setAutoFillBackground(False)
        scroll.viewport().setAutoFillBackground(False)
        self.output_scroll = scroll
        inner = QWidget()
        inner.setAutoFillBackground(False)
        layout = QVBoxLayout(inner)

        fmt_row = QHBoxLayout()
        fmt_row.addWidget(QLabel(i18n.t("输出格式：")))
        # NoFlickerComboBox：普通 QComboBox 行为（框更大、支持鼠标滚轮），
        # 但下拉弹窗去掉 Windows DWM 入场动画，避免展开时闪烁。
        self.format_combo = NoFlickerComboBox()
        self.format_combo.addItems(
            ["JPEG XL (*.jxl)", "PNG (*.png)", "JPEG (*.jpg)",
             "WebP (*.webp)", "AVIF (*.avif)", "BMP (*.bmp)"]
        )
        fmt_row.addWidget(self.format_combo)
        # 选择 JPEG 输出时，在下拉框右侧提醒：JXL 无损重建优先，其余输入用 JPEGLI。
        self.format_hint_label = QLabel(i18n.t("JXL 无损重建优先，其余输入以 JPEGLI 编码"))
        self.format_hint_label.setVisible(False)
        self.format_hint_label.setStyleSheet("color: #888; font-size: 11px;")
        fmt_row.addWidget(self.format_hint_label)
        # 选择 AVIF 输出且为无损模式时，在格式右侧提示不建议使用无损。
        self.avif_lossless_hint_label = QLabel(i18n.t("如非必要，不建议使用AVIF无损模式"))
        self.avif_lossless_hint_label.setVisible(False)
        self.avif_lossless_hint_label.setStyleSheet("color: #888; font-size: 11px;")
        fmt_row.addWidget(self.avif_lossless_hint_label)
        # 切换输出格式时立即刷新命令预览/提示/各格式专属高级参数与控件可用性。
        self.format_combo.currentTextChanged.connect(
            lambda _=None: self._on_output_format_changed()
        )
        fmt_row.addStretch(1)
        layout.addLayout(fmt_row)

        # ---- 编码参数（按当前输出格式启用对应控件；不适用项自动置灰）----
        enc_group = QGroupBox(i18n.t("编码参数"))
        enc_group.setAutoFillBackground(False)
        enc_layout = QVBoxLayout(enc_group)

        # 编码模式：有损 / 无损 / JPG 无损重编码（互斥单选）。
        # effort（--effort，1-9，默认 7）三种模式通用，放在本行右侧。
        #
        # 宽度：JPG 单选不再把「--lossless_jpeg=1」写进按钮文字（该标志原样
        # 传给 cjxl，用户无需看到），改为鼠标悬停时的 tooltip。英文译文比中文
        # 长 30~60%，去掉这 20 个字符后本行才能容纳 effort。
        # 兜底见下方 QScrollArea：横向滚动条为 AsNeeded，真放不下时可滚动查看。
        mode_row = QHBoxLayout()
        self.encode_mode_label = QLabel(i18n.t("编码模式："))
        mode_row.addWidget(self.encode_mode_label)
        self.lossy_radio = QRadioButton(i18n.t("有损"))
        self.lossless_radio = QRadioButton(i18n.t("无损"))
        self.lossless_jpeg_radio = QRadioButton(i18n.t("JPG 无损重编码"))
        # 命令行标志保持字面（与 COMMAND_TEMPLATE 同理），不进字典、不翻译。
        self.lossless_jpeg_radio.setToolTip("--lossless_jpeg=1")
        # WebP 专属模式：选中后下方质量条换成「目标文件大小 (KB, -size)」输入框。
        self.target_size_radio = QRadioButton(i18n.t("目标文件大小"))
        self.lossy_radio.setChecked(True)
        self.encode_mode_group = QButtonGroup(self)
        self.encode_mode_group.addButton(self.lossy_radio)
        self.encode_mode_group.addButton(self.lossless_radio)
        self.encode_mode_group.addButton(self.lossless_jpeg_radio)
        self.encode_mode_group.addButton(self.target_size_radio)
        mode_row.addWidget(self.lossy_radio)
        mode_row.addWidget(self.lossless_radio)
        mode_row.addWidget(self.lossless_jpeg_radio)
        mode_row.addWidget(self.target_size_radio)
        mode_row.addStretch(1)
        # 速度/质量权衡（压缩级别）与编码模式同一行右对齐：随格式切换为
        # --effort / -m / -s / compress_level。此前「右侧被裁掉一截」的根因是
        # 自绘下拉原型固定设了 minimumWidth(60)，而 Windows 11 样式下其
        # sizeHint 只有 54：SwitchableComboBox 代理按 54px 布局，内部控件按
        # 60px 绘制，右边框/圆角被代理矩形裁掉。已移除该硬下限（sizeHint 才是
        # 样式算出的完整宽度），与是否单独成行无关，故保持与模式单选同一行。
        self.effort_label = QLabel(i18n.t("速度/质量权衡 (--effort)："))
        mode_row.addWidget(self.effort_label)
        self.effort_combo = NoFlickerComboBox()
        self.effort_combo.addItems([str(i) for i in range(1, 10)])
        self.effort_combo.setCurrentText("7")
        mode_row.addWidget(self.effort_combo)
        enc_layout.addLayout(mode_row)

        # 质量滑块（--quality，0-100，默认 90）：仅「有损」模式可用。
        # 右侧用 QSpinBox 显示数值，支持键盘输入与鼠标上下箭头微调。
        qual_row = QHBoxLayout()
        self.quality_label = QLabel(i18n.t("质量 (--quality)："))
        qual_row.addWidget(self.quality_label)
        self.quality_slider = QSlider(Qt.Horizontal)
        self.quality_slider.setRange(0, 100)
        self.quality_slider.setValue(90)
        self.quality_spin = QSpinBox()
        self.quality_spin.setRange(0, 100)
        self.quality_spin.setValue(90)
        self.quality_slider.valueChanged.connect(self.quality_spin.setValue)
        self.quality_spin.valueChanged.connect(self.quality_slider.setValue)
        qual_row.addWidget(self.quality_slider, stretch=1)
        qual_row.addWidget(self.quality_spin)
        # 保持与原先一致的 addLayout(qual_row)：不要套 QWidget 容器。
        # 容器默认带 (9,9,9,9) 内边距，且会改变 enc_layout 对行高/宽度的分配
        # （质量条缩进、滑块被拉长、行高变大）。显隐直接作用于子控件即可。
        enc_layout.addLayout(qual_row)

        # WebP「目标文件大小」模式：替换上方质量条，只有输入框、不显示拖拽条。
        target_size_row = QHBoxLayout()
        self.target_size_label = QLabel(i18n.t("目标文件大小 (KB, -size)："))
        target_size_row.addWidget(self.target_size_label)
        self.target_size_spin = QSpinBox()
        self.target_size_spin.setRange(1, 1048576)
        self.target_size_spin.setValue(128)
        self.target_size_spin.setToolTip(i18n.t(
            "-size：目标文件大小（单位 KB）；cwebp 会朝该大小调节压缩，仅支持有损模式。"))
        target_size_row.addWidget(self.target_size_spin)
        target_size_row.addStretch(1)
        enc_layout.addLayout(target_size_row)

        # ---- 高级参数（可折叠分组，默认收起；基础参数一律不动）----
        self._build_advanced_ui(enc_layout)

        # 切换模式：非「有损」时禁用质量控件，但保留其显示值，以便切回时沿用。
        # Use each radio's toggled signal (fires on both user clicks and
        # programmatic setChecked) so the enable/disable state is always correct.
        self.lossy_radio.toggled.connect(
            lambda _=None: self._on_encode_mode_changed()
        )
        self.lossless_radio.toggled.connect(
            lambda _=None: self._on_encode_mode_changed()
        )
        self.lossless_jpeg_radio.toggled.connect(
            lambda _=None: self._on_encode_mode_changed()
        )
        self.target_size_radio.toggled.connect(
            lambda _=None: self._on_encode_mode_changed()
        )
        self.target_size_spin.valueChanged.connect(
            lambda _=None: (self._save_jxl_output(), self._update_cmd_preview())
        )
        # Persist any manual change to quality / effort immediately, and keep
        # the command preview (when not in custom-command mode) in sync.
        self.quality_spin.valueChanged.connect(
            lambda _=None: (self._save_jxl_output(), self._update_cmd_preview())
        )
        self.effort_combo.currentTextChanged.connect(self._on_speed_changed)
        layout.addWidget(enc_group)

        dest_group = QGroupBox(i18n.t("输出位置"))
        dest_group.setAutoFillBackground(False)
        dest_layout = QVBoxLayout(dest_group)
        self.same_folder_radio = QRadioButton(i18n.t("原文件夹"))
        self.custom_folder_radio = QRadioButton(i18n.t("文件夹"))
        self.same_folder_radio.setChecked(True)
        self.dest_group = QButtonGroup(self)
        self.dest_group.addButton(self.same_folder_radio)
        self.dest_group.addButton(self.custom_folder_radio)
        dest_layout.addWidget(self.same_folder_radio)

        custom_row = QHBoxLayout()
        # Editable field + a dropdown arrow that opens a QMenu listing the
        # folder history with a per-row "✕" delete. The edit and the arrow are
        # laid out with no gap and share one rounded border so they look like a
        # single QComboBox. The list itself is a plain QMenu (Fusion-styled, no
        # Windows popup animation / flicker) opened manually on click and
        # anchored to the field's bottom-left (see _open_folder_menu) — using
        # setMenu() would render the button as a split button (double arrow)
        # and override our positioning.
        self._folder_history = []
        self.custom_folder_edit = QLineEdit()
        self.custom_folder_edit.setPlaceholderText(
            i18n.t("选择或输入自定义输出文件夹，下拉可查看历史路径")
        )
        self.custom_folder_edit.setEnabled(False)
        self.folder_menu = FolderMenu(self)
        self._apply_theme_to_folder_menu()
        self.custom_folder_dropdown = QToolButton()
        self.custom_folder_dropdown.setArrowType(Qt.DownArrow)
        self.custom_folder_dropdown.setFixedWidth(22)
        self.custom_folder_dropdown.setEnabled(False)
        self.custom_folder_dropdown.clicked.connect(self._open_folder_menu)
        # Warm the popup on first hover (see MainWindow.eventFilter), so the
        # one-off native-window creation happens just before a likely click
        # rather than during application startup.
        self.custom_folder_dropdown.setMouseTracking(True)
        self.custom_folder_dropdown.installEventFilter(self)
        # Equal height: stretch both to the row height so the arrow button
        # lines up with the editable field (native controls otherwise pick
        # their own heights and look misaligned).
        self.custom_folder_edit.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        self.custom_folder_dropdown.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self._rebuild_folder_menu()
        # 浏览按钮改为紧凑省略号「…」小方块，与旁边的「自定义文件夹下拉箭头」
        # 按钮（custom_folder_dropdown，宽 22）做成等宽按钮对。宽度直接对齐下拉
        # 按钮（Fixed 策略 + 同宽），标准省略号 U+2026 仅约 12px，22px 内完整显示。
        # 用 QToolButton 而非 QPushButton：旁边下拉箭头本就是 QToolButton，二者同型
        # 才能保证 22px 在 Fusion 与原生下都完整显示「…」不裁切——QPushButton 的
        # 原生内容内边距比 QToolButton 大，22px 下原生会轻微裁切。文字失去「浏览」
        # 语义，补 tooltip 说明用途；setToolButtonStyle(TextOnly) 确保纯文字显示。
        browse_text = "\u2026"
        self.browse_folder_button = QToolButton()
        self.browse_folder_button.setText(browse_text)
        self.browse_folder_button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.browse_folder_button.setEnabled(False)
        self.browse_folder_button.setToolTip(i18n.t("浏览文件夹..."))
        self.browse_folder_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        self.browse_folder_button.setFixedWidth(self.custom_folder_dropdown.width())
        # Native controls: a plain QLineEdit next to a plain QToolButton arrow.
        # No custom border / container / stylesheet -- the pair follows the
        # system light/dark theme automatically (no white-on-white, no inverted
        # colours). They sit with NO gap (setSpacing(0)) so they read as one
        # unit, like a native combo box; the arrow is simply a native button
        # attached to the field. The menu opens on click -- NOT via setMenu(),
        # which would render a split "double-arrow" button. A small gap is kept
        # before the separate "浏览..." button.
        custom_row.setSpacing(0)
        custom_row.addWidget(self.custom_folder_edit, stretch=1)
        custom_row.addWidget(self.custom_folder_dropdown)
        custom_row.addSpacing(6)
        custom_row.addWidget(self.browse_folder_button)
        # 把输入框上移到「自定义文件夹」单选按钮同一行：左侧只占按钮自身宽度
        # （shortened），输入框右侧（箭头 + 6px 间隙 + 浏览按钮）布局与间隙保持原样。
        custom_line = QHBoxLayout()
        custom_line.setSpacing(8)
        custom_line.addWidget(self.custom_folder_radio)
        custom_line.addLayout(custom_row, stretch=1)
        dest_layout.addLayout(custom_line)

        self.custom_folder_radio.toggled.connect(
            lambda checked: (
                self.custom_folder_edit.setEnabled(checked),
                self.custom_folder_dropdown.setEnabled(checked),
                self.browse_folder_button.setEnabled(checked),
                self._update_structure_checkbox_state(),
            )
        )
        self.browse_folder_button.clicked.connect(self._on_browse_folder)
        self.custom_folder_edit.textChanged.connect(
            lambda _=None: self._on_custom_folder_changed()
        )
        # 输出位置 + 文件名 水平并排：文件名区域移到输出位置框右侧，
        # 输出位置框不再占满整行（向左压缩），为右侧文件名区域腾出空间。
        dest_name_row = QHBoxLayout()
        dest_name_row.setSpacing(12)
        dest_name_row.addWidget(dest_group, stretch=1)

        name_group = QGroupBox(i18n.t("文件名"))
        name_group.setAutoFillBackground(False)
        # 文件名区域只需紧凑容纳「保持原文件名 / 添加后缀：_converted」两行，
        # 不抢占输出位置框的水平空间。
        name_group.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        name_layout = QVBoxLayout(name_group)
        self.keep_name_radio = QRadioButton(i18n.t("保持原文件名"))
        self.add_suffix_radio = QRadioButton(i18n.t("添加后缀："))
        self.keep_name_radio.setChecked(True)
        self.name_group = QButtonGroup(self)
        self.name_group.addButton(self.keep_name_radio)
        self.name_group.addButton(self.add_suffix_radio)

        suffix_row = QHBoxLayout()
        suffix_row.addWidget(self.add_suffix_radio)
        self.suffix_edit = QLineEdit("_converted")
        self.suffix_edit.setEnabled(False)
        suffix_row.addWidget(self.suffix_edit)
        suffix_row.addStretch(1)

        name_layout.addWidget(self.keep_name_radio)
        name_layout.addLayout(suffix_row)
        self.add_suffix_radio.toggled.connect(
            lambda checked: self.suffix_edit.setEnabled(checked)
        )
        # 文件名区域加入水平并排行（位于输出位置框右侧），不 stretch，
        # 仅按自身内容宽度显示，剩余空间全给输出位置框。
        dest_name_row.addWidget(name_group)
        layout.addLayout(dest_name_row)

        # ---- 选项（输出文件已存在时的冲突策略）----
        options_group = QGroupBox(i18n.t("选项"))
        options_group.setAutoFillBackground(False)
        options_layout = QVBoxLayout(options_group)
        exist_row = QHBoxLayout()
        exist_row.addWidget(QLabel(i18n.t("当输出文件已经存在时：")))
        # NoFlickerComboBox：与输出格式下拉保持一致（框更大、支持滚轮），
        # 下拉弹窗去掉 Windows DWM 入场动画避免闪烁。
        self.on_exist_combo = NoFlickerComboBox()
        # 与动作类型同构：显示 t(策略)，userData 存**英文稳定 ID**。
        # 持久化与转换时的分支判断都读 currentData()，英文界面下不会把
        # "Overwrite" 当成策略存进 ini（否则下次启动 findData 落空、策略丢默认）。
        for _eid in ON_EXIST_IDS:
            self.on_exist_combo.addItem(i18n.t(ON_EXIST_LABELS[_eid]), _eid)
        _ei = self.on_exist_combo.findData(DEFAULT_ON_EXIST)
        if _ei >= 0:
            self.on_exist_combo.setCurrentIndex(_ei)
        exist_row.addWidget(self.on_exist_combo)
        exist_row.addStretch(1)
        options_layout.addLayout(exist_row)
        # 切换冲突策略时立即持久化（与 _save_jxl_output 同一约定）。
        self.on_exist_combo.currentTextChanged.connect(
            lambda _=None: self._save_jxl_output()
        )
        # 第 2 行起「选项」区分左右两列：左列放较长的选项及其子项（拿走剩余宽度），
        # 右列放 4 个时间/元数据开关（每行 1 个，按内容自适应宽度）。
        # spacing 须与 options_layout/done_layout 一致（6px）：QBoxLayout.addLayout
        # 会把父布局 spacing 传播给尚未显式设 spacing 的子布局，设成 12 会让
        # 两列内部行距翻倍。
        opt_columns = QHBoxLayout()
        opt_columns.setSpacing(6)
        opt_left = QVBoxLayout()
        opt_right = QVBoxLayout()

        # 「编码结果更大时丢弃输出」：对所有输出格式生效。勾选后，
        # 当输出字节数 ≥ 原文件时，丢弃该无用输出、保留原文件；否则照常保留输出。
        # 默认不勾选。
        self.discard_if_larger_check = QCheckBox(i18n.t("编码结果更大时丢弃输出"))
        self.discard_if_larger_check.setToolTip(
            i18n.t("勾选后，当输出文件不小于原文件时，丢弃该输出并保留原文件"
            "（转换无收益）。对所有输出格式生效。")
        )
        self.discard_if_larger_check.toggled.connect(
            lambda _=None: self._save_jxl_output()
        )
        opt_left.addWidget(self.discard_if_larger_check)

        # 「保留文件夹结构」+ 子选项「保留上级目录」：仅「自定义文件夹」输出模式生效
        # （「原文件夹」模式下输出本就落在源文件各自所在目录，结构天然保留，无需此选项）。
        # 勾选后，输出文件按源文件相对「根」的子路径镜像到自定义文件夹；
        # 子选项额外把根上移一级，使被添加文件夹本身成为输出下的顶层段。默认均不勾选。
        self.structure_check = QCheckBox(i18n.t("保留文件夹结构"))
        self.structure_check.setToolTip(
            i18n.t("勾选后，输出文件将按源文件原有的文件夹层级，镜像到自定义输出文件夹中"
            "（而非全部拍平到同一目录）。仅「文件夹」输出模式生效；选「原文件夹」时自动禁用。")
        )
        self.structure_check.toggled.connect(
            lambda _=None: (
                self._save_jxl_output(),
                self._update_structure_checkbox_state(),
            )
        )
        opt_left.addWidget(self.structure_check)

        _parent_row = QHBoxLayout()
        _parent_row.addSpacing(20)  # 视觉缩进，表明其为「保留文件夹结构」的子选项
        self.parent_check = QCheckBox(i18n.t("保留上级目录"))
        self.parent_check.setToolTip(
            i18n.t("勾选后，被添加的文件夹本身也会作为一层目录出现在输出中"
            "（例如拖入「照片」文件夹，输出为 输出目录/照片/图片）。"
            "仅「保留文件夹结构」已勾选且为「文件夹」输出模式时生效。")
        )
        self.parent_check.toggled.connect(
            lambda _=None: self._save_jxl_output()
        )
        _parent_row.addWidget(self.parent_check)
        opt_left.addLayout(_parent_row)

        # 「保持原创建时间」/「保持原修改时间」：勾选后，成功转换的输出文件
        # 将继承原文件的对应时间戳（而非使用转换当天的当前时间）。默认不勾选。
        # 两项语义成对，在右列各占一行。
        self.preserve_ctime_check = QCheckBox(i18n.t("保持原创建时间"))
        self.preserve_ctime_check.setToolTip(
            i18n.t("勾选后，成功转换的输出文件将保留原文件的创建时间"
            "（仅 Windows 有效，需 pywin32；其他平台无创建时间概念，自动忽略）。")
        )
        self.preserve_ctime_check.toggled.connect(
            lambda _=None: self._save_jxl_output()
        )
        opt_right.addWidget(self.preserve_ctime_check)

        self.preserve_mtime_check = QCheckBox(i18n.t("保持原修改时间"))
        self.preserve_mtime_check.setToolTip(
            i18n.t("勾选后，成功转换的输出文件将保留原文件的修改时间"
            "（文件管理器中显示的「修改日期」与原文件一致）。")
        )
        self.preserve_mtime_check.toggled.connect(
            lambda _=None: self._save_jxl_output()
        )
        opt_right.addWidget(self.preserve_mtime_check)

        # 大一统「保留元数据 / 保留颜色配置」开关（类似 XnConvert，对所有格式生效）：
        # 默认均勾选，尽量保留输入的 EXIF/XMP 等元数据与 ICC 颜色配置；
        # 不支持的格式由 _refresh_encoding_controls 自动禁用并说明。
        self.keep_metadata_check = QCheckBox(i18n.t("保留元数据"))
        self.keep_metadata_check.setChecked(True)
        self.keep_metadata_check.setToolTip(i18n.t(
            "勾选后尽量保留输入的 EXIF/XMP 等元数据；取消勾选则从输出剥离元数据。"))
        self.keep_metadata_check.toggled.connect(self._on_keep_meta_icc_changed)
        opt_right.addWidget(self.keep_metadata_check)

        self.keep_icc_check = QCheckBox(i18n.t("保留颜色配置"))
        self.keep_icc_check.setChecked(True)
        self.keep_icc_check.setToolTip(i18n.t(
            "勾选后尽量保留输入的 ICC 颜色配置；取消勾选则剥离颜色配置"
            "（按目标格式默认色彩空间解释）。"))
        self.keep_icc_check.toggled.connect(self._on_keep_meta_icc_changed)
        opt_right.addWidget(self.keep_icc_check)

        # 「删除原文件」：勾选后，转换成功的原文件在批处理结束后移入回收站，
        # 失败的源文件保持不变。默认不勾选（保守，避免误删）。
        self.delete_original_check = QCheckBox(i18n.t("删除原文件"))
        self.delete_original_check.setToolTip(
            i18n.t("勾选后，成功转换的原文件将在转换结束后移入系统回收站；"
            "转换失败的文件不会被删除。")
        )
        self.delete_original_check.toggled.connect(
            lambda _=None: self._save_jxl_output()
        )
        opt_left.addWidget(self.delete_original_check)

        # 第 1 行的「当输出文件已经存在时：」独占整行，第 2 行起左右分列。
        # 两列 stretch 均为 1（1:1 按比例放置）：窗口放大时两列同步按比例伸展，
        # 右列从整行中点起、不会贴到最右边框，中间也不会出现一大片空白。
        opt_columns.addLayout(opt_left, 1)
        opt_columns.addLayout(opt_right, 1)
        options_layout.addLayout(opt_columns)

        # ---- 转换完毕之后的后处理动作 ----
        # 与「选项」组水平并排：利用「选项」组原本独占整行时在右侧留下的空白，
        # 避免整页过宽或另起一行。
        done_group = QGroupBox(i18n.t("转换完毕之后"))
        done_group.setAutoFillBackground(False)
        done_layout = QVBoxLayout(done_group)
        self.open_explorer_check = QCheckBox(i18n.t("打开资源管理器"))
        self.open_explorer_check.setToolTip(
            i18n.t("转换全部完成后，自动打开输出文件夹（资源管理器窗口）。")
        )
        self.open_explorer_check.toggled.connect(
            lambda _=None: self._save_jxl_output()
        )
        done_layout.addWidget(self.open_explorer_check)

        self.clear_input_check = QCheckBox(i18n.t('清除"输入"文件'))
        self.clear_input_check.setToolTip(
            i18n.t("转换全部完成后，清空输入列表中的文件（不会删除磁盘上的原始文件）。")
        )
        self.clear_input_check.toggled.connect(
            lambda _=None: self._save_jxl_output()
        )
        done_layout.addWidget(self.clear_input_check)

        self.beep_check = QCheckBox(i18n.t("过程结束时发出提示音"))
        self.beep_check.setToolTip(
            i18n.t("转换全部完成后播放一声提示音，便于离开电脑时也能知晓任务结束。")
        )
        self.beep_check.toggled.connect(
            lambda _=None: self._save_jxl_output()
        )
        done_layout.addWidget(self.beep_check)

        self.exit_after_check = QCheckBox(i18n.t("转换完毕之后退出"))
        self.exit_after_check.setToolTip(
            i18n.t("转换全部完成后自动退出本程序。")
        )
        self.exit_after_check.toggled.connect(
            lambda _=None: self._save_jxl_output()
        )
        done_layout.addWidget(self.exit_after_check)
        # 末尾 addStretch(1)：把 4 个复选框全部顶到顶部，剩余垂直空间全部沉底，
        # 强制「从上到下自然排列、不做垂直均分」（分组框被撑高时也不会被拉散）。
        done_layout.addStretch(1)

        # 「选项」组与「转换完毕之后」组左右各占一半（1:1 均分整行宽度）：
        # 不让「选项」组 stretch 独占剩余宽度，以免其内部两列间距被拉长。
        # 「转换完毕之后」组内的复选框已在 done_layout 末尾 addStretch 顶到顶部，
        # 自上而下自然排列，分组框被撑高时也绝不均分。
        options_done_row = QHBoxLayout()
        options_done_row.setSpacing(12)
        options_done_row.addWidget(options_group, 1)
        options_done_row.addWidget(done_group, 1)
        layout.addLayout(options_done_row)

        layout.addStretch(1)
        # Note: 开始转换 按钮已移至窗口底部常驻栏，此处不再放置。
        scroll.setWidget(inner)
        # QScrollArea.setWidget() 会把内容 widget 的 autoFillBackground 强制打开
        # （默认填 Base 角色），从而盖住透明、造成输出页变色。这里在 setWidget
        # 之后再关掉它，让整条透明链透出 QTabWidget 面板色、并跟随主题。
        inner.setAutoFillBackground(False)
        outer = QVBoxLayout(widget)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        return widget

    # ------------------------------------------------------------------
    # 输出标签：高级参数（可折叠分组 + 命令预览 + 重置）
    # ------------------------------------------------------------------
    def _build_advanced_ui(self, enc_layout):
        """构建「高级参数」折叠分组（各输出格式一套 schema，随格式自动切换）。

        每个输出格式各自构建一组控件（互不干扰、切换格式保留已填值），控件由模块级
        ``_ADVANCED_SCHEMAS`` 数据驱动生成，默认全部不勾选。折叠用独立箭头按钮控制
        ``adv_content`` 显隐（而非 checkable QGroupBox，避免与按模式置灰逻辑冲突）。
        """
        self.adv_group = QGroupBox(i18n.t("高级参数"))
        adv_outer = QVBoxLayout(self.adv_group)

        header_row = QHBoxLayout()
        self.adv_toggle = QToolButton()
        self.adv_toggle.setArrowType(Qt.RightArrow)
        self.adv_toggle.setAutoRaise(True)
        self.adv_toggle.setFixedWidth(22)
        self.adv_toggle.clicked.connect(self._toggle_advanced)
        self.adv_summary = QLabel(i18n.t("已设置 0 项"))
        self.reset_adv_button = QPushButton(i18n.t("重置高级参数"))
        self.reset_adv_button.clicked.connect(self._reset_advanced)
        header_row.addWidget(self.adv_toggle)
        header_row.addWidget(self.adv_summary)
        header_row.addStretch(1)
        header_row.addWidget(self.reset_adv_button)
        adv_outer.addLayout(header_row)

        self.adv_content = QWidget()
        self._adv_content_layout = QVBoxLayout(self.adv_content)
        self._adv_content_layout.setContentsMargins(0, 0, 0, 0)

        # 为每个输出格式建一块独立面板（只显示当前格式那块），互不改写其它格式的值。
        self._format_adv_widgets = {}  # fmt -> {key: (check, val_w, schema)}
        self._adv_panels = {}          # fmt -> QWidget
        for fmt, schema in _ADVANCED_SCHEMAS.items():
            panel = QWidget()
            panel.setAutoFillBackground(False)
            pl = QVBoxLayout(panel)
            pl.setContentsMargins(0, 0, 0, 0)
            self._format_adv_widgets[fmt] = self._build_schema_widgets(
                schema, pl, fmt=fmt)
            self._adv_panels[fmt] = panel
            self._adv_content_layout.addWidget(panel)
            panel.setVisible(False)

        fmt0 = self._current_output_format()
        for f, panel in self._adv_panels.items():
            panel.setVisible(f == fmt0)
        self._adv_widgets = self._format_adv_widgets.get(fmt0, {})

        self.adv_content.setVisible(False)
        adv_outer.addWidget(self.adv_content)
        enc_layout.addWidget(self.adv_group)

        # 命令预览 / 自定义命令：未勾选=只读实时预览；勾选=可编辑自定义命令。
        cmd_row = QHBoxLayout()
        self.custom_cmd_check = QCheckBox(i18n.t("自定义命令："))
        self.custom_cmd_check.toggled.connect(self._on_custom_cmd_toggled)
        cmd_row.addWidget(self.custom_cmd_check)
        self.cmd_edit = QLineEdit()
        self._cmd_placeholder_default = i18n.t("cjxl <输入> <输出> -e 7 ...")
        self.cmd_edit.setPlaceholderText(self._cmd_placeholder_default)
        mono = self.cmd_edit.font()
        mono.setFamily("Consolas")
        self.cmd_edit.setFont(mono)
        self.cmd_edit.setReadOnly(True)  # 默认只读，等同命令预览
        cmd_row.addWidget(self.cmd_edit, stretch=1)
        enc_layout.addLayout(cmd_row)

        self._refresh_speed_control()
        self._update_adv_summary()
        self._update_cmd_preview()

    def _build_schema_widgets(self, schema, parent_layout, fmt=None):
        """按 schema 生成一块格式面板的控件，返回 key -> (check, val_w, schema)。"""
        widgets = {}
        if not schema:
            note = QLabel(i18n.t("该输出格式没有可调高级参数。"))
            note.setStyleSheet("color: #888; font-size: 11px;")
            parent_layout.addWidget(note)
            return widgets
        groups = []
        for s in schema:
            if s["group"] not in groups:
                groups.append(s["group"])
        grid = QGridLayout()
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        sub_layouts = {}
        for i, sg in enumerate(groups):
            sb = QGroupBox(i18n.t(sg))
            sb.setAutoFillBackground(False)
            sub_layouts[sg] = QVBoxLayout(sb)
            if fmt == "avif" and sg == "AVIF 编码":
                # AVIF 输出位深放在「AVIF 编码」框内顶部，随面板切换显隐，
                # 无需勾选任何复选框即生效（16-bit 源最高只能到 12-bit）。
                depth_row = QHBoxLayout()
                self.avif_depth_label = QLabel(i18n.t("AVIF 位深："))
                self.avif_depth_combo = NoFlickerComboBox()
                self.avif_depth_combo.addItems(["8-bit", "10-bit", "12-bit"])
                self.avif_depth_combo.setCurrentIndex(0)
                self.avif_depth_combo.setToolTip(i18n.t(
                    "仅输出 AVIF 时生效：8-bit 兼容性最好；10/12-bit 可承载高位深（HDR）数据，"
                    "但 16-bit 源最高只能到 12-bit。"))
                self.avif_depth_combo.currentTextChanged.connect(
                    lambda _=None: (self._save_jxl_output(), self._update_cmd_preview())
                )
                depth_row.addWidget(self.avif_depth_label)
                depth_row.addWidget(self.avif_depth_combo)
                depth_row.addStretch(1)
                sub_layouts[sg].addLayout(depth_row)
            grid.addWidget(sb, i // 2, i % 2)
        for s in schema:
            row = QHBoxLayout()
            check = QCheckBox(i18n.t(s["label"]))
            check.setChecked(bool(s.get("default_checked", False)))
            tip = s.get("tip")
            rendered_tip = None
            if tip:
                rendered_tip = i18n.t(tip)
                if "%d" in rendered_tip:
                    rendered_tip %= _LOGICAL_CORES
                check.setToolTip(rendered_tip)
            row.addWidget(check)
            val_w = None
            if s["kind"] == "double":
                val_w = QDoubleSpinBox()
                val_w.setRange(s["min"], s["max"])
                val_w.setSingleStep(s["step"])
                val_w.setValue(s["default"])
                row.addWidget(val_w)
            elif s["kind"] == "int":
                val_w = QSpinBox()
                val_w.setRange(s["min"], s["max"])
                val_w.setValue(s["default"])
                row.addWidget(val_w)
            elif s["kind"] == "choice":
                val_w = NoFlickerComboBox()
                for v, t in s["choices"]:
                    val_w.addItem(i18n.t(t), v)
                idx = val_w.findData(s["default"])
                if idx >= 0:
                    val_w.setCurrentIndex(idx)
                row.addWidget(val_w)
            if val_w is not None and rendered_tip:
                val_w.setToolTip(rendered_tip)
            sub_layouts[s["group"]].addLayout(row)
            widgets[s["key"]] = (check, val_w, s)
            if val_w is not None:
                val_w.setEnabled(False)
                check.toggled.connect(
                    lambda checked, c=check, vw=val_w:
                    vw.setEnabled(checked and c.isEnabled())
                )
            check.toggled.connect(self._on_any_adv_changed)
            if val_w is not None:
                if isinstance(val_w, QDoubleSpinBox):
                    val_w.valueChanged.connect(self._on_any_adv_changed)
                elif isinstance(val_w, QSpinBox):
                    val_w.valueChanged.connect(self._on_any_adv_changed)
                else:
                    val_w.currentIndexChanged.connect(self._on_any_adv_changed)
        parent_layout.addLayout(grid)
        return widgets

    def _current_adv_schema(self):
        """当前输出格式对应的高级参数 schema。"""
        return _ADVANCED_SCHEMAS.get(self._current_output_format(), _ADVANCED_SCHEMA)

    def _switch_adv_panel(self, fmt):
        """切换显示指定输出格式的高级参数面板，并更新 _adv_widgets 指向。"""
        for f, panel in getattr(self, "_adv_panels", {}).items():
            panel.setVisible(f == fmt)
        if fmt in getattr(self, "_format_adv_widgets", {}):
            self._adv_widgets = self._format_adv_widgets[fmt]

    def _toggle_advanced(self):
        """展开/收起高级参数内容区，并同步箭头方向。"""
        visible = not self.adv_content.isVisible()
        self.adv_content.setVisible(visible)
        self.adv_toggle.setArrowType(
            Qt.DownArrow if visible else Qt.RightArrow
        )

    def _adv_value(self, s, widgets=None):
        """读取某高级参数值控件的当前值（double/int/choice）。"""
        w = widgets if widgets is not None else self._adv_widgets
        val_w = w[s["key"]][1]
        if s["kind"] == "choice":
            return val_w.currentData()
        return val_w.value()

    def _collect_advanced(self, mode):
        """收集当前格式、当前模式下『已勾选』的高级参数，返回 dict。

        JXL 输出时键名与 converter.encode 一致（含 distance，由 _on_convert 取用）；
        非 JXL 输出时键名与各目标后端 build_args 参数一致，由 worker 透传到
        pipeline 的目标编码器。当前模式不可用（被置灰）的参数一律跳过。
        """
        adv = {}
        for s in self._current_adv_schema():
            if mode not in s["modes"]:
                continue
            if s["key"] == "container":
                # 容器开关始终显式传 0/1（由 _current_jxl_container 提供），
                # 不受「勾选才收集」的高级参数约定限制。
                continue
            check, val_w, _ = self._adv_widgets[s["key"]]
            if not check.isEnabled() or not check.isChecked():
                continue
            if s["kind"] == "switch":
                adv[s["key"]] = True
            elif s["kind"] == "bool_value":
                adv[s["key"]] = s["value"]
            else:
                adv[s["key"]] = self._adv_value(s)
        # 「速度/质量权衡」控件当前值映射到对应目标后端参数名；JXL 的 effort
        # 由 ConvertWorker 独立携带，不放进 advanced。
        fmt = self._current_output_format()
        speed = self._current_speed_value()
        if speed is not None:
            if fmt == "webp":
                adv["method"] = speed
            elif fmt == "avif":
                adv["speed"] = speed
            elif fmt == "png":
                adv["compress_level"] = speed
        # WebP「目标文件大小」模式：从主参数区输入框收集 -size 参数。
        if fmt == "webp" and mode == "target_size":
            adv["target_size_kb"] = self.target_size_spin.value()
        # WebP 无损：-exact 是「勾选即传、不勾即不传」的开关，必须显式携带
        # False，否则后端默认 True 会让取消勾选无效。
        if fmt == "webp" and mode == "lossless":
            adv["exact"] = self._adv_widgets["exact"][0].isChecked()
        return adv

    def _on_any_adv_changed(self, *_):
        if getattr(self, "_jxl_loading", False) or getattr(self, "_adv_loading", False):
            return
        if self._current_output_format() == "png":
            # optimize 勾选会置灰/恢复「压缩等级」控件
            self._refresh_encoding_controls()
        self._update_adv_summary()
        self._update_cmd_preview()

    def _update_adv_summary(self):
        """更新折叠分组标题中的『已设置 N 项』摘要（只统计当前格式可用项）。"""
        mode = self._current_encode_mode()
        n = 0
        for s in self._current_adv_schema():
            if mode not in s["modes"] or s["key"] == "container":
                continue
            check, _, _ = self._adv_widgets[s["key"]]
            if check.isEnabled() and check.isChecked():
                n += 1
        self.adv_summary.setText(i18n.t("已设置 %d 项") % n)

    def _update_cmd_preview(self, force=False):
        """根据当前输出格式/编码模式/高级参数刷新底部命令预览（路径用占位符）。

        当「自定义命令」被勾选且非强制（force=False）时，不覆盖用户在
        输入框中已编辑的命令文本。force=True 用于在勾选瞬间预填当前生成的
        命令，方便用户在此基础上修改。
        """
        if self.custom_cmd_check.isChecked() and not force:
            return
        fmt = self._current_output_format()
        mode = self._current_encode_mode()
        _kmc = getattr(self, "keep_metadata_check", None)
        keep_meta = True if _kmc is None else _kmc.isChecked()
        _kic = getattr(self, "keep_icc_check", None)
        keep_icc = True if _kic is None else _kic.isChecked()
        lang_now = i18n.current_language()
        inp_now = "<input>" if lang_now == "en_US" else "<输入>"
        out_now = "<output>" if lang_now == "en_US" else "<输出>"
        if fmt == "jpg":
            # 一般输入走 cjpegli；能无损重建原图的 JXL 会自动改用 djxl 还原。
            adv = self._collect_advanced(mode)
            args = jpegli_cli.build_args(
                inp_now, out_now, quality=self.quality_spin.value(),
                subsampling=adv.get("chroma_subsampling"),
                progressive=adv.get("progressive_level"),
                xyb=bool(adv.get("xyb", False)),
                std_quant=bool(adv.get("std_quant", False)),
                noadaptive_quantization=bool(
                    adv.get("noadaptive_quantization", False)),
                fixed_code=bool(adv.get("fixed_code", False)),
            )
            self.cmd_edit.setText(" ".join(args))
            return
        if fmt == "webp":
            adv = self._collect_advanced(mode)
            args = webp_cli.build_args(
                inp_now, out_now, quality=self.quality_spin.value(),
                lossless=(mode == "lossless"),
                preset=adv.get("preset"), method=adv.get("method"),
                metadata=self._webp_metadata_mode(),
                alpha_q=adv.get("alpha_q"),
                sharp_yuv=bool(adv.get("sharp_yuv", False)),
                filter_strength=adv.get("filter_strength"),
                sharpness=adv.get("sharpness"),
                target_size_kb=adv.get("target_size_kb"),
                exact=bool(adv.get("exact", True)),
            )
            self.cmd_edit.setText(" ".join(args))
            return
        if fmt == "avif":
            adv = self._collect_advanced(mode)
            args = avif_cli.build_args(
                inp_now, out_now, quality=self.quality_spin.value(),
                lossless=(mode == "lossless"),
                depth=self._current_avif_depth(),
                speed=adv.get("speed"),
                subsampling=adv.get("subsampling"),
                yuv_range=adv.get("yuv_range"),
                progressive=bool(adv.get("progressive", False)),
                ignore_exif=not keep_meta,
                ignore_xmp=not keep_meta,
                ignore_icc=not keep_icc,
            )
            self.cmd_edit.setText(" ".join(args))
            return
        if fmt == "png":
            self.cmd_edit.setText(i18n.t(
                "PNG 输出：JXL 输入由 djxl 解码，其他输入由 Pillow 保存（无外部编码命令）"))
            return
        if fmt == "bmp":
            self.cmd_edit.setText(i18n.t(
                "BMP 输出：由 Pillow 直接保存（无外部编码命令）"))
            return
        effort = int(self.effort_combo.currentText())
        if mode == "lossy":
            distance, quality, lj = None, self.quality_spin.value(), False
        elif mode == "lossless":
            distance, quality, lj = 0, None, False
        else:  # lossless_jpeg
            distance, quality, lj = None, None, True
        adv = dict(self._collect_advanced(mode))
        if "distance" in adv:
            # 显式 -d 距离覆盖 --quality（两者互斥）。
            distance = adv.pop("distance")
            quality = None
        lj_flag = None
        if lj:
            lj_flag = 1
        elif quality is not None and self.input_files:
            if any(converter.is_jpeg(p) for p in self.input_files):
                lj_flag = 0
        adv["container"] = self._current_jxl_container()
        jxl_extra = {}
        if not keep_meta:
            jxl_extra["strip"] = ("exif", "xmp")
            if lj_flag:
                jxl_extra["allow_jpeg_reconstruction"] = 0
        args = converter.build_args(
            inp_now, out_now, effort=effort, distance=distance,
            quality=quality, lossless_jpeg=lj_flag, **adv, **jxl_extra,
        )
        self.cmd_edit.setText(" ".join(args))

    def _on_custom_cmd_toggled(self, checked):
        """勾选「自定义命令」时在只读预览与可编辑自定义命令之间切换；
        勾选后同时整体置灰输出页全部编码参数控件——这些参数已被用户的
        自定义命令取代，继续可调节既无意义也易引起歧义。"""
        if checked:
            # 有外部编码命令的格式预填当前生成的命令；PNG/BMP 无外部命令，
            # 清空输入框让用户直接填写自己的命令（不预填说明性伪命令）。
            if _FORMAT_CAPS.get(self._current_output_format(), {}).get(
                    "has_command", True):
                self._update_cmd_preview(force=True)
            else:
                self.cmd_edit.clear()
            self.cmd_edit.setPlaceholderText(
                i18n.t("输入自定义命令（须包含 <输入> 和 <输出>）"))
            self.cmd_edit.setReadOnly(False)
            self.cmd_edit.selectAll()
            self.cmd_edit.setFocus()
            self._set_encoding_controls_disabled()
        else:
            self.cmd_edit.setPlaceholderText(self._cmd_placeholder_default)
            self.cmd_edit.setReadOnly(True)
            self._restore_encoding_controls_enabled()
            self._update_cmd_preview()
        self._save_jxl_output()

    def _set_encoding_controls_disabled(self):
        """勾选『自定义命令』后调用：整体置灰输出页全部编码参数控件。"""
        self.format_combo.setEnabled(False)
        self.encode_mode_label.setEnabled(False)
        self.effort_label.setEnabled(False)
        self.quality_label.setEnabled(False)
        self.lossy_radio.setEnabled(False)
        self.lossless_radio.setEnabled(False)
        self.lossless_jpeg_radio.setEnabled(False)
        self.target_size_radio.setEnabled(False)
        self.effort_combo.setEnabled(False)
        self.quality_slider.setEnabled(False)
        self.quality_spin.setEnabled(False)
        self.target_size_label.setEnabled(False)
        self.target_size_spin.setEnabled(False)
        if hasattr(self, "avif_depth_combo"):
            self.avif_depth_label.setEnabled(False)
            self.avif_depth_combo.setEnabled(False)
        for widgets in getattr(self, "_format_adv_widgets", {}).values():
            for check, val_w, _ in widgets.values():
                check.setEnabled(False)
                if val_w is not None:
                    val_w.setEnabled(False)
        for _cb in (getattr(self, "keep_metadata_check", None),
                    getattr(self, "keep_icc_check", None)):
            if _cb is not None:
                _cb.setEnabled(False)
        self.adv_threads_toggle.setEnabled(False)
        self.adv_num_threads_toggle.setEnabled(False)
        self.adv_effort10_toggle.setEnabled(False)
        self.jpeg_hard_skip_check.setEnabled(False)
        self.decode_threads_check.setEnabled(False)
        reset_btn = getattr(self, "reset_adv_button", None)
        if reset_btn is not None:
            reset_btn.setEnabled(False)

    def _restore_encoding_controls_enabled(self):
        """取消『自定义命令』后：恢复格式/开关可用性，再按格式与模式重建细分态。"""
        self.format_combo.setEnabled(True)
        self.encode_mode_label.setEnabled(True)
        self.effort_label.setEnabled(True)
        self.quality_label.setEnabled(True)
        self.lossy_radio.setEnabled(True)
        self.lossless_radio.setEnabled(True)
        self.lossless_jpeg_radio.setEnabled(True)
        self.target_size_radio.setEnabled(True)
        self.effort_combo.setEnabled(True)
        if hasattr(self, "avif_depth_combo"):
            self.avif_depth_label.setEnabled(True)
            self.avif_depth_combo.setEnabled(True)
        self.adv_threads_toggle.setEnabled(True)
        reset_btn = getattr(self, "reset_adv_button", None)
        if reset_btn is not None:
            reset_btn.setEnabled(True)
        # 按当前格式重建格式相关可用态（模式/effort/质量/高级参数/重置按钮）。
        self._refresh_encoding_controls()
        # 高级参数母开关/子项的可用性。
        self._apply_adv_threads_state(self.adv_threads_toggle.isChecked())

    def _lock_ui_for_convert(self):
        """转换进行中调用：仅禁用『改动会影响转换』的控件，其余保持可交互。

        锁定原则：job 配置在转换开始时已冻结，出于防呆仍锁定确实作用于转换的控件，
        但不再「整页一刀切」，以免把明显与转换无关的展示/外观/布局项也锁死：

        - 输入 / 动作 / 输出 三页整页均为转换参数 → 整页锁定；
        - 设置页只锁定「转换进程」「大图并发校准」「高级参数」三个分组框
          （CPU 优先级 / CPU 核心数 / 一键校准 / 全部高级参数都直接作用于转换调度），
          其余「常规」（主题 / 控件样式 / 语言）、「窗口布局」（一键居中 / 6×3）、
          「选项」（退出保存动作列表）与转换无关 → 保持可用；
        - 关于页纯展示 + 复制诊断信息，与转换无关 → 整页保持可用；
        - 状态页始终可用（看进度）。

        底部「停止」按钮由调用方另行控制，不在此处处理。
        """
        for w in (self.input_tab, self.actions_tab, self.output_tab):
            w.setEnabled(False)
        # 设置页：仅锁定确实作用于转换进程的分组框，其余保持可交互。
        for w in getattr(self, "_settings_convert_lock_widgets", ()):
            w.setEnabled(False)

    def _unlock_ui_after_convert(self):
        """转换结束后调用：恢复被锁定的控件，并重建各页细分 enabled 态
        （与转换开始前保持一致）。"""
        # 输入 / 动作 / 输出 三页整体恢复可交互。
        for w in (self.input_tab, self.actions_tab, self.output_tab):
            w.setEnabled(True)
        # 设置页：先恢复三个分组框本身可用，再按高级参数母开关重建子项细分态
        # （母开关关闭时子项须仍置灰，与转换前一致）。
        for w in getattr(self, "_settings_convert_lock_widgets", ()):
            w.setEnabled(True)
        if getattr(self, "adv_threads_toggle", None) is not None:
            self._apply_adv_threads_state(self.adv_threads_toggle.isChecked())
        # 输出页编码控件可能原本就因『自定义命令』而禁用，需按当前开关重建，
        # 不能无脑全部启用（否则自定义命令模式下编码参数会错误地变可用）。
        if getattr(self, "custom_cmd_check", None) is not None \
                and self.custom_cmd_check.isChecked():
            self._set_encoding_controls_disabled()
        else:
            self._restore_encoding_controls_enabled()

    def _reset_advanced(self):
        """将当前输出格式的高级参数复位为默认（不勾选、值回默认、不传递）。"""
        for s in self._current_adv_schema():
            check, val_w, _ = self._adv_widgets[s["key"]]
            check.setChecked(bool(s.get("default_checked", False)))
            if val_w is not None:
                if s["kind"] == "choice":
                    idx = val_w.findData(s["default"])
                    if idx >= 0:
                        val_w.setCurrentIndex(idx)
                else:
                    val_w.setValue(s["default"])
                val_w.setEnabled(False)
        self._update_adv_summary()
        self._update_cmd_preview()
        self._save_jxl_output()

    def _save_advanced(self, settings):
        """持久化所有输出格式高级参数的『勾选状态 + 值』到已打开的 jxl_output 组。

        JXL 沿用历史键名 ``adv_<key>_on/_val``（兼容旧 ini）；其余格式用
        ``adv_<fmt>_<key>_on/_val``，互不冲突且切换格式后各自恢复。
        """
        for fmt, schema in _ADVANCED_SCHEMAS.items():
            widgets = getattr(self, "_format_adv_widgets", {}).get(fmt, {})
            prefix = "" if fmt == "jxl" else fmt + "_"
            for s in schema:
                key = s["key"]
                if key not in widgets:
                    continue
                check, val_w, _ = widgets[key]
                pkey = s.get("persist_key", key)
                settings.setValue("adv_%s%s_on" % (prefix, pkey), check.isChecked())
                if val_w is not None:
                    settings.setValue("adv_%s%s_val" % (prefix, pkey),
                                      self._adv_value(s, widgets))

    def _load_advanced(self, settings):
        """从 jxl_output 组恢复所有输出格式的高级参数（须已建好控件）。"""
        self._adv_loading = True
        try:
            for fmt, schema in _ADVANCED_SCHEMAS.items():
                widgets = getattr(self, "_format_adv_widgets", {}).get(fmt, {})
                prefix = "" if fmt == "jxl" else fmt + "_"
                for s in schema:
                    key = s["key"]
                    if key not in widgets:
                        continue
                    check, val_w, _ = widgets[key]
                    pkey = s.get("persist_key", key)
                    on = settings.value("adv_%s%s_on" % (prefix, pkey),
                                        bool(s.get("default_checked", False)))
                    check.setChecked(on in (True, 1, "1", "true", "True", "TRUE"))
                    if val_w is not None:
                        raw = settings.value("adv_%s%s_val" % (prefix, pkey),
                                             s["default"])
                        try:
                            val = type(s["default"])(raw)
                        except (TypeError, ValueError):
                            val = s["default"]
                        if s["kind"] == "choice":
                            idx = val_w.findData(val)
                            if idx < 0:
                                idx = val_w.findData(raw)
                            if idx >= 0:
                                val_w.setCurrentIndex(idx)
                        else:
                            try:
                                val_w.setValue(val)
                            except (TypeError, ValueError):
                                val_w.setValue(s["default"])
                        val_w.setEnabled(check.isEnabled() and check.isChecked())
        finally:
            self._adv_loading = False
        self._update_adv_summary()
        self._update_cmd_preview()

    def _build_status_tab(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)

        layout.addWidget(QLabel(i18n.t("运行日志与环境信息：")))
        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        layout.addWidget(self.log_edit, stretch=1)

        # 进度条 + 当前进度 / 预计剩余时间（位于日志框下方）
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        # 原生样式下 QProgressBar 又细又不会把百分比居中；强制用 Fusion 样式
        # 绘制进度条（厚度与居中均对齐 Fusion，沿用当前 palette 不破坏深色模式），
        # 与下拉框用 Fusion 规避闪烁的做法一致。Fusion 主题下本就是 Fusion，无副作用。
        self.progress_bar.setStyle(_fusion_style())
        # Fusion 样式下窗口失焦会把进度条填充色暗化/变黑；把 Inactive 组
        # 同步成 Active 组规避（复用 _sync_inactive_palette 的同一逻辑）。
        # 这里先调一次，保证构建阶段即生效，_apply_theme/系统主题切换时也会再调。
        self._sync_inactive_palette()
        layout.addWidget(self.progress_bar)

        progress_row = QHBoxLayout()
        self.progress_label = QLabel(i18n.t("当前进度：0 / 0 文件"))
        self.eta_label = QLabel(i18n.t("预计剩余：--"))
        progress_row.addWidget(self.progress_label)
        progress_row.addStretch(1)
        progress_row.addWidget(self.eta_label)
        layout.addLayout(progress_row)
        return widget

    def _build_settings_tab(self):
        widget = QWidget()
        # 整页包进 QScrollArea（与输出页一致）：选项增多导致超高时只出现滚动条，
        # 主窗口尺寸不被撑大；透明链透出 QTabWidget 面板色、自动跟随系统深浅主题。
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        # 横向滚动条改为「按需出现」：原先 AlwaysOff 会让超宽内容的右侧被
        # 直接截断且无法滚动查看。英文译文比中文长 30~60%，在默认 880 宽的
        # 窗口下极易超宽。AsNeeded 保证正常宽度下不出现滚动条（观感不变），
        # 只有真的放不下时才出现，用作永不截断的兜底。
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setAutoFillBackground(False)
        scroll.viewport().setAutoFillBackground(False)
        inner = QWidget()
        inner.setAutoFillBackground(False)
        layout = QVBoxLayout(inner)
        layout.setSpacing(10)
        # 2 列网格排布各分组框（两两并排），消除单列时每个框右侧的大片留白；
        # 「高级参数」保持原样、全宽置于最下方，其上方新增「选项」区。
        grid = QGridLayout()
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setSpacing(10)

        # 各分区统一用分组框（QGroupBox）框起，紧凑内边距，避免框显得过大。
        def _section(title):
            g = QGroupBox(title)
            inner = QVBoxLayout(g)
            inner.setContentsMargins(10, 6, 10, 6)
            inner.setSpacing(8)
            return g, inner

        # 左侧标签不强制最小宽度，下拉框紧贴标签文字（不强行对齐成一列）。
        # container 可以是 QBoxLayout（纵向追加一行），也可以是 QGridLayout
        # （按 row/col 落位，用于某个分组内部再做双列排布）。
        # colspan 仅在 QGridLayout 下生效：让本行 [label + combo] 跨多列，避免长
        # 选项的下拉框在 1:1 拉伸下被同列其它短项挤压。
        def _label_row(container, label_text, combo, tip="", row=0, col=0,
                       colspan=1):
            row_layout = QHBoxLayout()
            row_layout.setSpacing(8)
            lab = QLabel(label_text)
            if tip:
                lab.setToolTip(tip)
                combo.setToolTip(tip)
            row_layout.addWidget(lab)
            row_layout.addWidget(combo)
            row_layout.addStretch(1)
            if isinstance(container, QGridLayout):
                container.addLayout(row_layout, row, col, 1, colspan)
            else:
                container.addLayout(row_layout)

        # ---- 窗口布局 ----
        win_group, win_inner = _section(i18n.t("窗口布局"))
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_center = QPushButton(i18n.t("一键居中"))
        btn_center.setToolTip(i18n.t("将窗口移动到屏幕中央（不改变窗口大小）"))
        btn_center.clicked.connect(self._on_center_window)
        btn_fit = QPushButton(i18n.t("一键 6×3 排版"))
        btn_fit.setToolTip(i18n.t("将窗口恢复为默认的 6 列 × 3 行尺寸（不改变位置）"))
        btn_fit.clicked.connect(self._on_fit_window)
        btn_row.addWidget(btn_center)
        btn_row.addWidget(btn_fit)
        btn_row.addStretch(1)
        win_inner.addLayout(btn_row)

        hint = QLabel(i18n.t("窗口的大小与位置会自动保存，下次打开时原样恢复。"))
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #888; font-size: 11px;")
        win_inner.addWidget(hint)
        grid.addWidget(win_group, 0, 1)

        # ---- 常规 ----
        # 分组内部用 2×2 网格，但行高分布不均：顶行 主题 / 语言（两个短项并排），
        # 底行 控件样式 跨两列独占（其选项「原生（NoFlicker框）」最长，不跨列会被
        # 1:1 拉伸和上方短项互相挤压，出现重叠）。
        theme_group, theme_inner = _section(i18n.t("常规"))
        theme_grid = QGridLayout()
        theme_grid.setColumnStretch(0, 1)
        theme_grid.setColumnStretch(1, 1)
        theme_grid.setSpacing(8)
        theme_inner.addLayout(theme_grid)
        # 主题（颜色方案）— 亮 / 暗 / 跟随系统
        color_tip = (
            i18n.t("跟随系统：自动跟随 Windows 当前是浅色还是深色模式（默认）。\n"
            "亮色：始终使用浅色外观。\n"
            "暗色：始终使用深色外观。")
        )
        self.color_scheme_combo = NoFlickerComboBox()
        for key in _COLOR_SCHEME_ORDER:
            self.color_scheme_combo.addItem(i18n.t(_COLOR_SCHEME_LABELS[key]), key)
        self._set_combo_min_width(self.color_scheme_combo, cap=True)
        self._color_scheme_loading = True
        self.color_scheme_combo.setCurrentIndex(
            self.color_scheme_combo.findData(app_color_scheme())
        )
        self._color_scheme_loading = False
        self.color_scheme_combo.currentIndexChanged.connect(
            self._on_color_scheme_changed
        )
        _label_row(theme_grid, i18n.t("主题"), self.color_scheme_combo, color_tip,
                   row=0, col=0)
        # 控件样式（原"界面主题"）
        style_tip = (
            i18n.t(
                "原生（NoFlicker框）：界面保持系统原生外观，下拉菜单为自绘控件，"
                "彻底消除弹出动画闪烁（默认）。\n"
                "原生（Fusion框）：大部分界面保持系统原生外观，仅会闪烁的下拉菜单"
                "单独使用 Fusion 样式以消除 Windows 弹出动画闪烁。\n"
                "原生：完全使用系统原生外观，下拉菜单可能出现轻微闪烁。\n"
                "Fusion：整套界面使用 Qt 自带的 Fusion 样式。")
        )
        self.theme_combo = NoFlickerComboBox()
        for key in _THEME_ORDER:
            self.theme_combo.addItem(i18n.t(_THEME_LABELS[key]), key)
        self._set_combo_min_width(self.theme_combo, cap=True)
        self._theme_loading = True
        self.theme_combo.setCurrentIndex(self.theme_combo.findData(app_theme()))
        self._theme_loading = False
        self.theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        _label_row(theme_grid, i18n.t("控件样式"), self.theme_combo, style_tip,
                   row=1, col=0, colspan=2)
        # 语言（跟随系统 / 简体中文 / 繁體中文 / English）：选中后重启程序生效，
        # 界面文本在窗口构建时取定（实时刷新成本高且易漏）。
        lang_tip = (
            i18n.t("选择界面显示语言，切换后需重启程序生效。\n"
            "跟随系统：按 Windows 显示语言自动选择（默认）。")
        )
        self.language_combo = NoFlickerComboBox()
        for key in _LANGUAGE_COMBO_ORDER:
            label = _LANGUAGE_LABELS[key]
            # 只有「跟随系统」是功能描述，随界面语言翻译；
            # 真实语言项（含已实现翻译的繁體中文）固定显示自称名
            # （如 English / 简体中文 / 繁體中文），否则英文界面会出现
            # "Traditional Chinese" 之类让人认不出的译文。
            if key == "follow_system":
                label = i18n.t(label)
            self.language_combo.addItem(label, key)
        self._set_combo_min_width(self.language_combo, cap=True)
        # 回显「保存的偏好」，而非当前已加载的有效语言：默认（从未保存过）回退
        # 到 follow_system；若保存的是 follow_system，界面仍显示「跟随系统」，
        # 实际生效语言由 __main__ 在下次启动时解析（随系统 / 回落 English）。
        _settings = QSettings()
        _settings.beginGroup("appearance")
        _pref = _settings.value("language", _LANGUAGE_DEFAULT)
        _settings.endGroup()
        if _pref not in _LANGUAGE_COMBO_ORDER:
            _pref = _LANGUAGE_DEFAULT
        self.language_combo.setCurrentIndex(self.language_combo.findData(_pref))
        # 立即持久化 + 提示重启。语言本身要等下次启动才由 __main__ 应用。
        self.language_combo.currentIndexChanged.connect(
            self._on_language_combo_changed)
        _label_row(theme_grid, i18n.t("语言"), self.language_combo, lang_tip,
                   row=0, col=1)

        # 本区下拉的最小宽度是按"构建时的样式"量出来的。切到「原生」后，Windows
        # 原生样式的箭头按钮与边框内边距都比 Fusion 宽，同一个最小宽度留给文字的
        # 空间就变少：窗口宽时看不出来，收到最窄时布局按这个偏小的旧下限压缩，
        # 文字被裁切。全局 _apply_theme 只重算它自己那份名单（控件样式 / CPU
        # 优先级 / CPU 核心 / effort），「主题」与「语言」不在其中，故在本区补一次。
        # 挂在 theme_combo 上、晚于 _on_theme_changed 连接，触发时样式已切换完毕。
        def _remeasure_regular_combos(_index):
            # 切到「原生」后，Windows 原生样式的箭头/边框更宽，若不限制宽度，
            # 下拉框会随原生样式变宽把页面顶向右。这里保持 AdjustToContents 让
            # 闭合框随当前项文字收缩，同时把 maximumWidth 按「当前样式下最长项」
            # 重新量一遍，作为不顶宽页面的上限；弹出列表仍按最宽项完整展开。
            for combo in (self.color_scheme_combo, self.language_combo):
                # ⚠️ 量宽度时要临时把索引切到最长项再切回原项；这两个 setCurrentIndex
                # 会触发 currentIndexChanged，从而误弹「语言已切换」/「颜色方案已切换」
                # 提示（bug：切控件样式却报语言已切换）。量宽度期间一律屏蔽信号。
                combo.blockSignals(True)
                try:
                    old_idx = combo.currentIndex()
                    longest_idx = 0
                    longest_len = 0
                    for i in range(combo.count()):
                        text_len = len(combo.itemText(i))
                        if text_len > longest_len:
                            longest_len = text_len
                            longest_idx = i
                    combo.setCurrentIndex(longest_idx)
                    combo.updateGeometry()
                    cap = combo.sizeHint().width() + 8
                    combo.setMaximumWidth(cap)
                    combo.setCurrentIndex(old_idx)
                finally:
                    combo.blockSignals(False)

        self.theme_combo.currentIndexChanged.connect(_remeasure_regular_combos)
        grid.addWidget(theme_group, 0, 0)

        # ---- 转换进程 ----
        proc_group, proc_inner = _section(i18n.t("转换进程"))
        cpu_tip = (
            i18n.t("设置 cjxl / djxl 转换进程的 CPU 优先级（默认低于正常，"
            "减少对前台操作的影响）。")
        )
        self.cpu_priority_combo = NoFlickerComboBox()
        for key, label in (
            ("idle", i18n.t("空闲")),
            ("below_normal", i18n.t("低于正常")),
            ("normal", i18n.t("正常")),
            ("above_normal", i18n.t("高于正常")),
            ("high", i18n.t("高")),
        ):
            self.cpu_priority_combo.addItem(label, key)
        self._set_combo_min_width(self.cpu_priority_combo)
        self.cpu_priority_combo.setCurrentIndex(
            self.cpu_priority_combo.findData(converter.DEFAULT_PRIORITY)
        )
        self.cpu_priority_combo.currentIndexChanged.connect(
            self._on_cpu_priority_changed
        )
        _label_row(proc_inner, i18n.t("CPU 优先级"), self.cpu_priority_combo, cpu_tip)

        cores_tip = (
            i18n.t("转换时并行使用的 CPU 核心数，决定同时转换的文件数（多文件时）"
            "或单个大文件的线程数（单文件时）。「自动」等于本机逻辑核心数。")
        )
        self.cpu_cores_combo = NoFlickerComboBox()
        self.cpu_cores_combo.setToolTip(cores_tip)
        self.cpu_cores_combo.addItem(i18n.t("自动"), "auto")
        max_cores = os.cpu_count() or 1
        for n in range(1, max_cores + 1):
            self.cpu_cores_combo.addItem(str(n), n)
        self._set_combo_min_width(self.cpu_cores_combo)
        self.cpu_cores_combo.setCurrentIndex(self.cpu_cores_combo.findData("auto"))
        self.cpu_cores_combo.currentIndexChanged.connect(self._on_cpu_cores_changed)
        _label_row(proc_inner, i18n.t("CPU 核心使用数"), self.cpu_cores_combo, cores_tip)
        grid.addWidget(proc_group, 1, 0)

        # ---- 大图并发校准（一键傻瓜式，独立于「高级参数」） ----
        # 双队列调度器按「大图」判定把超大图独占满核、其余小图并行。判定阈值需按
        # 本机 CPU 校准。这里提供一键按钮：自动生成测试图、测 cjxl 多线程加速比、
        # 把像素阈值写入设置，全程无需用户配置任何参数。故刻意放在高级参数之外。
        # 用 _section 保持与其他分区一致的内边距，框体更紧凑。
        calib_group, calib_layout = _section(i18n.t("大图并发校准"))
        calib_layout.setSpacing(6)

        calib_tip = (
            i18n.t("双队列调度器会根据「大图」判定把超大图独占满核、其余小图并行，"
            "从而充分利用 CPU。判定阈值需按本机 CPU 能力校准：\n"
            "点击此按钮将自动生成若干测试图、测量 cjxl 在不同分辨率下的多线程"
            "加速比，并把适合本机的像素阈值写入设置——无需任何参数配置。\n"
            "首次启动时若尚未校准，会自动运行一次。")
        )
        self.calib_button = QPushButton(i18n.t("一键校准大图阈值（按本机 CPU）"))
        self.calib_button.setToolTip(calib_tip)
        self.calib_button.clicked.connect(self._on_calibrate_clicked)
        # 左对齐、保持自然宽度，避免撑满整行显得过大（与工具栏按钮一致）。
        btn_row = QHBoxLayout()
        btn_row.addWidget(self.calib_button)
        btn_row.addStretch(1)
        calib_layout.addLayout(btn_row)

        # 当前已校准阈值展示（随自动/手动校准刷新）。
        self.calib_value_label = QLabel()
        self.calib_value_label.setWordWrap(True)
        self.calib_value_label.setStyleSheet("color: #888; font-size: 11px;")
        calib_layout.addWidget(self.calib_value_label)
        self._refresh_calib_value_label()

        grid.addWidget(calib_group, 1, 1)
        # 4 个区已入网格，先加入外层垂直布局（保持其在「选项」「高级参数」之上）。
        layout.addLayout(grid)

        # ---- 选项（零散开关区；位于高级参数上方） ----
        options_group, options_inner = _section(i18n.t("选项"))

        # 「退出时保存动作列表」：勾选后退出应用会序列化当前动作标签页的动作列表
        # 到 QSettings，下次启动自动恢复；关闭则退出时不保存（已存数据会被清除）。
        self.save_actions_on_exit_check = QCheckBox(i18n.t("退出时保存动作列表"))
        self.save_actions_on_exit_check.setToolTip(
            i18n.t("开启后，退出程序时会记住「动作」标签页里当前的动作列表，下次启动自动恢复；\n"
            "关闭则该列表不持久化（每次启动恢复到空）。")
        )
        self.save_actions_on_exit_check.setChecked(False)
        self.save_actions_on_exit_check.toggled.connect(self._save_actions_setting)
        options_inner.addWidget(self.save_actions_on_exit_check)

        layout.addWidget(options_group)
        self.options_group = options_group

        # ---- 高级参数区域（母开关 + 逐项子开关，子项默认禁用） ----
        # 「启用高级参数」仅作为母开关：勾选时解锁下方子项按钮，取消时全部置灰。
        # 每个子项是否真正生效由各自勾选决定（见 _on_adv_*_toggled）。
        adv_params_group = QGroupBox(i18n.t("高级参数"))
        adv_params_layout = QVBoxLayout(adv_params_group)
        adv_params_layout.setSpacing(6)

        adv_threads_tip = (
            i18n.t("母开关：勾选以解锁下方各项高级参数，可逐项单独开启；"
            "取消勾选则全部恢复默认行为。"
            "\n（首次勾选会弹出注意事项，可在弹窗中勾选「不再提醒」。）")
        )
        self.adv_threads_toggle = QCheckBox(i18n.t("启用高级参数"))
        self.adv_threads_toggle.setToolTip(adv_threads_tip)
        self.adv_threads_toggle.setChecked(False)
        self.adv_threads_toggle.toggled.connect(self._on_adv_threads_toggled)
        adv_params_layout.addWidget(self.adv_threads_toggle)

        # 子项 1：手动设置每文件线程数（--num_threads）。默认禁用（母开关关闭时置灰）。
        self.adv_num_threads_toggle = QCheckBox(i18n.t("手动设置每文件线程数 (--num_threads)"))
        self.adv_num_threads_toggle.setToolTip(
            i18n.t("开启后，输出页「线程数 (--num_threads)」行可手动填写；"
            "并行进程数 = CPU 核心使用数 ÷ 每文件线程数。")
        )
        self.adv_num_threads_toggle.setChecked(False)
        self.adv_num_threads_toggle.setEnabled(False)
        self.adv_num_threads_toggle.toggled.connect(self._on_adv_num_threads_toggled)
        adv_params_layout.addWidget(self.adv_num_threads_toggle)

        # 子项 2：停用大图双队列（整批进一个并行池）。默认禁用（母开关关闭时置灰）。
        # 仅建议 effort 10 下启用：该档位会禁用 libjxl 的 chunked encoding，
        # 单图并行度低，原来的「大图独占满核 + 逐张串行」会闲置大量核心。
        self.adv_disable_dual_queue_toggle = QCheckBox(
            i18n.t("停用大图双队列（仅建议 effort10 下启用）")
        )
        self.adv_disable_dual_queue_toggle.setToolTip(
            i18n.t("勾选后不再按像素数区分大图 / 小图，整批进入同一个并行池并发转换"
            "（进程数见下方「并行进程上限」）。\n"
            "libjxl 在 e10 会禁用 chunked encoding，单图并行度低，只有多图并发才能"
            "吃满 CPU；e10 以下则相反，留着双队列更快。")
        )
        self.adv_disable_dual_queue_toggle.setChecked(False)
        self.adv_disable_dual_queue_toggle.setEnabled(False)
        self.adv_disable_dual_queue_toggle.toggled.connect(
            self._on_adv_disable_dual_queue_toggled
        )
        adv_params_layout.addWidget(self.adv_disable_dual_queue_toggle)

        # 子项 2 的子选项：并行进程上限。默认禁用（母开关关闭时置灰）。
        flat_cap_layout = QHBoxLayout()
        # 缩进一层，视觉上从属于上一行子项，表明它只在子项 2 勾选时才有意义。
        flat_cap_layout.setContentsMargins(24, 0, 0, 0)
        flat_cap_layout.addWidget(QLabel(i18n.t("并行进程上限：")))
        self.adv_flat_pool_cap_combo = NoFlickerComboBox()
        self.adv_flat_pool_cap_combo.setToolTip(
            i18n.t("同时运行的 cjxl 进程数上限；每图线程数 = 核心使用数 ÷ 本上限，"
            "总线程仍约等于核心数。\n默认 4，内存吃紧（转 4K 以上）时先调低到 2 或 3。")
        )
        for cap in FLAT_POOL_CAP_CHOICES:
            self.adv_flat_pool_cap_combo.addItem(str(cap), int(cap))
        self._set_combo_min_width(self.adv_flat_pool_cap_combo)
        self.adv_flat_pool_cap_combo.setCurrentIndex(
            self.adv_flat_pool_cap_combo.findData(DEFAULT_FLAT_POOL_CAP)
        )
        self.adv_flat_pool_cap_combo.setEnabled(False)
        self.adv_flat_pool_cap_combo.currentIndexChanged.connect(
            self._on_adv_flat_pool_cap_changed
        )
        flat_cap_layout.addWidget(self.adv_flat_pool_cap_combo)
        flat_cap_layout.addStretch(1)
        adv_params_layout.addLayout(flat_cap_layout)

        # 子项 3：解锁 effort 第 10 档。默认禁用（母开关关闭时置灰）。
        self.adv_effort10_toggle = QCheckBox(i18n.t("解锁 effort 第 10 档（最慢、质量最高）"))
        self.adv_effort10_toggle.setToolTip(
            i18n.t("开启后，输出页「速度/质量权衡 (--effort)」可选范围由 1–9 扩展到 1–10"
            "（第 10 档最慢、质量最高）。")
        )
        self.adv_effort10_toggle.setChecked(False)
        self.adv_effort10_toggle.setEnabled(False)
        self.adv_effort10_toggle.toggled.connect(self._on_adv_effort10_toggled)
        adv_params_layout.addWidget(self.adv_effort10_toggle)

        # 子项（母开关关闭时一并置灰，且生效以母开关开启为前提）：
        # JPEG 输出时是否严格只保留可无损重建的 JXL。
        # 关闭（默认）：不可重建者解码后由 JPEGLI 重编码为 JPG，不弹确认；
        # 开启：跳过所有无法比特级还原（或无法判定）的 JXL，并在状态页列出。
        self.jpeg_hard_skip_check = QCheckBox(
            i18n.t("JPEG 输出：仅保留可无损重建的 JXL")
        )
        self.jpeg_hard_skip_check.setToolTip(
            i18n.t("勾选后，JPEG 输出只处理能由 djxl 比特级还原为原 JPG 的 JXL，"
            "其余文件跳过并在状态页列出。\n"
            "不勾选（默认）：无法还原的 JXL 解码后由 JPEGLI 重新编码为 JPG；"
            "可还原者仍优先比特级重建。")
        )
        self.jpeg_hard_skip_check.setChecked(False)
        self.jpeg_hard_skip_check.toggled.connect(self._on_jpeg_hard_skip_toggled)
        adv_params_layout.addWidget(self.jpeg_hard_skip_check)

        # 子项：解码侧线程控制。默认关闭——实测限制 djxl 线程数会让解码变慢
        # （解码的并行度远低于编码），故仅在用户需要精确控制 CPU 负载时才开。
        self.decode_threads_check = QCheckBox(i18n.t("解码侧也限制线程（djxl --num_threads）"))
        self.decode_threads_check.setToolTip(
            i18n.t("默认关闭：djxl 解码时不传 --num_threads，由它自己按机器决定（吃满核心，最快）。\n"
            "开启后：每个 djxl 进程按当前每文件线程预算限制线程数，使「CPU 核心使用数」"
            "在解码路径同样生效，可精确控制 CPU 负载。\n"
            "⚠️ 注意：启用后解码速度可能略有下降。20 核机实测多文件批量解码约慢 7%~13%"
            "——解码的线程收益本就远小于编码（满核 vs 单线程约 1.2x，编码是 2.3x），"
            "限制线程换不回等价的进程级并行。\n"
            "仅建议在需要精确控制 CPU 负载时开启（如转换时需同时跑其他重负载任务）。")
        )
        self.decode_threads_check.setChecked(False)
        self.decode_threads_check.toggled.connect(self._on_decode_threads_toggled)
        adv_params_layout.addWidget(self.decode_threads_check)

        # 保留原始扩展名：输出命名选项（非 cjxl 参数），独立于此「高级参数」母开关，
        # 始终可用、不随母开关置灰（它不是 cjxl 专家参数，只是输出文件命名行为）。
        # 默认关闭；开启后输出文件沿用输入扩展名。持久化复用 _save_jxl_output。
        self.preserve_ext_check = QCheckBox(i18n.t("保留原始扩展名"))
        self.preserve_ext_check.setToolTip(
            i18n.t("开启后输出文件使用与输入相同的扩展名；关闭时用输出格式推导扩展名"
            "（如 .jxl / .png / .jpg）。若与「原文件夹 + 源文件带扩展名」组合导致"
            "输出路径等于输入，将跳过该文件以免覆盖源文件。")
        )
        self.preserve_ext_check.setChecked(False)
        self.preserve_ext_check.toggled.connect(self._save_jxl_output)
        adv_params_layout.addWidget(self.preserve_ext_check)

        self.adv_params_group = adv_params_group
        # 转换锁收口：设置页里「确实作用于转换进程」的三个分组框在转换进行中锁定；
        # 其余（常规 / 窗口布局 / 选项）与转换无关，转换时仍可调。详见
        # _lock_ui_for_convert / _unlock_ui_after_convert。
        self.proc_group = proc_group
        self.calib_group = calib_group
        self._settings_convert_lock_widgets = (proc_group, calib_group, adv_params_group)
        layout.addWidget(adv_params_group)

        layout.addStretch(1)
        scroll.setWidget(inner)
        inner.setAutoFillBackground(False)
        outer = QVBoxLayout(widget)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        return widget

    def _link_html(self, url, text):
        """富文本链接 HTML：把当前 ``QPalette::Link`` 的颜色显式写进 ``span``。

        ⚠️ 为什么要显式着色（实测结论，与 PySide6 版本无关）：
        QLabel 的富文本锚点在**首帧**就把 ``QApplication.palette()`` 的 Link
        色固化进内部的 QTextDocument，之后明暗切换**不会**重新解析——实测暗色
        启动再切亮色时，背景已变浅、app palette 的 Link 也已更新成深蓝，但网址
        仍渲染成暗色那支淡青蓝（对比度仅 1.21:1，近乎隐形）。
        另外 ``setPalette(Link=...)`` 对富文本锚点**完全无效**：锚点取的是
        QApplication 的 Link，不看控件 palette。
        因此改为显式写死当前 Link 色，并在方案 / 主题切换后用**新颜色**重新
        setText。注意：``setText`` 传入**相同**字符串会被 Qt 短路（不重建文档），
        这也是「切换后重设文本无效」的根因——颜色变化刚好让内容不同，得以重建。
        """
        color = QApplication.palette().color(QPalette.Link).name()
        # 用 span 包一层：Qt 的富文本解析器对 <a style="..."> 的支持不稳，
        # 对 <span style="color:..."> 是稳定支持的。
        return '<a href="%s"><span style="color: %s;">%s</span></a>' % (
            url, color, text)

    def _refresh_about_link(self):
        """重建关于页网址的富文本，使锚点颜色跟随当前明暗方案。

        需在 palette 已更新之后调用（方案切换 / 主题切换 / 系统明暗切换）。
        """
        label = getattr(self, "_about_home_label", None)
        url = getattr(self, "_about_project_url", None)
        text = getattr(self, "_about_project_host", None)
        if label is None or not url or not text:
            return
        label.setText(self._link_html(url, text))

    def _build_about_tab(self):
        """构建「关于 / 系统信息」页：版本快照、第三方许可、诊断信息复制。

        内容在构建时探测一次后即为静态（引擎与解释器版本在运行期不变；界面
        语言切换同样按既有约定重启生效），因此不像设置页那样注册进
        ``_apply_theme`` —— 控件继承 palette，亮/暗色自动跟随，无需额外处理。

        ⚠️ 唯一的例外是网址链接：富文本锚点的颜色在首帧固化、不随明暗切换
        重解析（详见 ``_link_html`` 注释），所以本页只把网址这一项挂进
        ``_refresh_about_link()``，由方案 / 主题 / 系统明暗三条切换路径调用。
        """
        import platform
        import sys as _sys

        from jxlforge import __version__ as app_version
        from PySide6 import __version__ as pyside6_version
        from PySide6.QtCore import __version__ as qt_version

        # Pillow 属「有则用、无则降级」的可选依赖（见 processor.AVAILABLE）：
        # 探测不到只把该行标成「未检测到」，不让整页构建失败。
        try:
            from PIL import Image
            pillow_version = Image.__version__
        except Exception:
            pillow_version = i18n.t("未检测到")
        missing = i18n.t("未检测到")
        cjxl_path = converter.find_tool("cjxl")
        djxl_path = converter.find_tool("djxl")
        cjxl_version = converter.get_cjxl_version() or missing
        djxl_version = converter.get_djxl_version() or missing
        # 新输出格式的官方 CLI（JPEG/WebP/AVIF）与高位深动作链依赖的 numpy：
        # 同样在构建时探测一次。cjpegli 没有版本输出入口（-h 首行是用法），
        # 只显示「已找到 / 未检测到」；cwebp / avifenc 可读到版本号。
        from . import imagedoc as _im
        from .backends import avif_cli, jpegli_cli, webp_cli
        numpy_ok = bool(getattr(_im, "NUMPY_AVAILABLE", False))
        numpy_raw = getattr(_im.np, "__version__", None) if numpy_ok else None
        numpy_version = numpy_raw if numpy_ok else missing
        cjpegli_path = jpegli_cli.find_tool("cjpegli")
        cjpegli_status = i18n.t("已找到") if cjpegli_path else missing
        cwebp_path = webp_cli.find_tool("cwebp")
        cwebp_raw = webp_cli.get_version() if cwebp_path else None
        cwebp_version = cwebp_raw or missing
        avifenc_path = avif_cli.find_tool("avifenc")
        avifenc_raw = avif_cli.get_version() if avifenc_path else None
        avifenc_version = avifenc_raw or missing
        project_url = "https://github.com/XiaoFeng496/JxlForge-Converter"
        # 显示文本去掉协议头，与用户手敲的地址条一致；跳转仍用完整 URL。
        project_host = project_url[len("https://"):]

        # 整页包进 QScrollArea，与输出页 / 设置页完全同构：系统信息与许可清单
        # 增加后内容已高于默认窗口，裸 QWidget 会把窗口 minimumSize 整个撑大
        # （自动检测的 QLabel 换行高度 + 13 行系统信息 + 10 行许可）。滚动区自身
        # 不参与最小尺寸传导，超高时只在页内出现滚动条。
        # 透明链与输出页一致（scroll / viewport / inner 全部关 autoFill，且
        # inner 在 setWidget() 之后再关一次），透出 QTabWidget 面板色、自动
        # 跟随浅色 / 深色主题，不写死任何颜色。
        widget = QWidget()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setAutoFillBackground(False)
        scroll.viewport().setAutoFillBackground(False)
        self.about_scroll = scroll
        inner = QWidget()
        inner.setAutoFillBackground(False)
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        # ---- 头部：程序名 / 版本 / 简介 / 作者 / 项目主页 ----
        # 品牌名与版本号不进 i18n：项目约定是「品牌名不参与翻译」，版本更
        # 该显示原文而非译文（避免与 tag 对不上）。
        title = QLabel("JxlForge Converter v%s" % app_version)
        title.setWordWrap(True)
        layout.addWidget(title)
        desc = QLabel(i18n.t(
            "本程序是一个基于 libjxl / jpegli / libwebp / libavif 官方命令行工具的"
            "批量图像转换与压缩工具，支持 JPEG XL、JPEG、PNG、WebP、AVIF、BMP 输出"
            "与链式图像处理，以 GPL v3 许可证发布。"))
        desc.setWordWrap(True)
        desc.setStyleSheet("color: #888; font-size: 11px;")
        layout.addWidget(desc)

        # 作者与项目主页排成两列网格：第 0 列标签、第 1 列内容。中文的
        # 「作者：」「项目主页：」同为三个全角字符，下面的网址与作者名天然
        # 左对齐；英文界面下两列各取「较宽的那个」，同样对齐。不用手写空格
        # 补位，切语言也不会错位。
        # 这两行的颜色全部跟随主题（默认黑 / 白），不写死：此前标签用
        # #c8c8c8、链接用纯白，浅色主题下整行几乎不可见。
        contact = QGridLayout()
        contact.setSpacing(4)
        # 余量全给值列：否则两列按 sizeHint 均摊多余宽度，标签列被拉到
        # 几百像素宽，值被推到窗口中部（系统信息区同款写法）。
        contact.setColumnStretch(1, 1)

        def _contact_row(row, label_text, value_label):
            label = QLabel(label_text)
            label.setWordWrap(True)
            # 不写死颜色：此前用 #c8c8c8 是为了在暗色下比 #888 亮一档，但浅
            # 色主题下浅灰几乎看不见。跟随主题的 WindowText 才是「默认黑 /
            # 白」，两套主题都清晰。
            label.setStyleSheet("font-size: 11px;")
            contact.addWidget(label, row, 0, Qt.AlignTop)
            contact.addWidget(value_label, row, 1, Qt.AlignTop)

        def _value_label(html, allow_select=True):
            label = QLabel(html)
            label.setOpenExternalLinks(True)
            # 允许在网址上用左键拖选文本（想手动复制片段时不必开右键菜单），
            # 同时保留点击打开主页的能力。
            label.setTextInteractionFlags(
                Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse
                if allow_select else Qt.LinksAccessibleByMouse)
            # ⚠️ 不要再对控件 setPalette(Link=...)：富文本锚点的取色来源是
            # QApplication.palette() 的 Link（Windows 主题链接蓝），**不看控件
            # palette**，所以那段设置从未生效（实测：控件 Link 是黑/白，渲染
            # 出来却是主题蓝）。链接色统一由 _link_html() 显式写进 HTML。
            return label

        def _copy_project_url():
            try:
                QApplication.clipboard().setText(project_url)
            except Exception:
                self.statusBar().showMessage(i18n.t("复制失败，请稍后重试。"))
                return
            self.statusBar().showMessage(i18n.t("已复制项目主页网址"), 5000)

        # 作者名不进 i18n：人名按项目约定保持原文（与品牌名同规）。
        _contact_row(0, i18n.t("作者："), _value_label("XiaoFeng496"))
        home = _value_label(self._link_html(project_url, project_host))
        # Qt 自带的链接右键菜单文案不随界面语言切换（简中下会露英语），
        # 因此自己挂一个走 i18n 的动作，文案与复制行为都可控。
        home.setContextMenuPolicy(Qt.ActionsContextMenu)
        copy_url_act = QAction(i18n.t("复制网址"), home)
        copy_url_act.setStatusTip(i18n.t("把项目主页网址复制到剪贴板。"))
        copy_url_act.triggered.connect(_copy_project_url)
        home.addAction(copy_url_act)
        _contact_row(1, i18n.t("项目主页："), home)
        # 明暗切换后锚点色不会自动重解析（见 _link_html 注释），存下重建所需的
        # 三要素，供 _refresh_about_link() 在方案 / 主题切换后重建富文本。
        self._about_home_label = home
        self._about_project_url = project_url
        self._about_project_host = project_host
        layout.addLayout(contact)

        def _section(title_text):
            g = QGroupBox(title_text)
            box = QVBoxLayout(g)
            box.setContentsMargins(10, 6, 10, 6)
            box.setSpacing(8)
            return g, box

        # ---- 系统信息 ----
        sys_group, sys_box = _section(i18n.t("系统信息"))
        info_grid = QGridLayout()
        info_grid.setSpacing(8)
        # 左列留固定对齐宽度，右列吃掉余量且允许换行——cjxl/djxl 的 banner
        # 带 SIMD 与编译器信息（如 "[_AVX2_,SSE4,SSE2] {Clang 22.1.3}"），
        # 单行显示会把页面顶宽。
        info_grid.setColumnMinimumWidth(0, 96)
        info_grid.setColumnStretch(1, 1)

        def _info_row(row, key_text, value_text):
            key_label = QLabel(key_text)
            value_label = QLabel(value_text)
            value_label.setWordWrap(True)
            # 允许用鼠标选中长版本串（尤其是引擎路径）直接复制。
            value_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            info_grid.addWidget(key_label, row, 0, Qt.AlignTop)
            info_grid.addWidget(value_label, row, 1, Qt.AlignTop)

        _info_row(0, i18n.t("程序版本"), "%s" % app_version)
        _info_row(1, i18n.t("Python"), _sys.version.split()[0])
        _info_row(2, i18n.t("PySide6"), pyside6_version)
        _info_row(3, i18n.t("Qt"), qt_version)
        _info_row(4, i18n.t("Pillow"), pillow_version)
        _info_row(5, i18n.t("numpy"), numpy_version)
        _info_row(6, i18n.t("cjxl"), cjxl_version)
        _info_row(7, i18n.t("djxl"), djxl_version)
        _info_row(8, i18n.t("cjpegli"), cjpegli_status)
        _info_row(9, i18n.t("cwebp"), cwebp_version)
        _info_row(10, i18n.t("avifenc"), avifenc_version)
        # 不列 jxlinfo：它没有任何自报版本的入口（--version 会被当输入文件名，
        # 处理真实 JXL 时输出的首行同样不带 banner），界面上的版本号只能从
        # version.h / cjxl banner 借来，是推测值；且未安装 jxlinfo 时也会显示
        # 版本号，反而掩盖真相。它的存在与否只影响 JPEG 校验速度，排障时看
        # 诊断快照里的 "jxlinfo path" 即可。cjpegli 同理，只报是否找到。
        _info_row(11, i18n.t("操作系统"), platform.platform())
        _info_row(12, i18n.t("界面语言"), i18n.current_language())
        sys_box.addLayout(info_grid)

        # ---- 第三方依赖与许可证 ----
        # 只列许可名、不内嵌全文：全文已随包分发（LICENSE），界面里再嵌一份
        # 既难读，又可能与正式文本产生版本不一致。
        lic_group, lic_box = _section(i18n.t("第三方依赖与许可证"))
        licenses = QLabel(
            i18n.t("PySide6（Qt 6）：LGPL v3") + "\n"
            + i18n.t("Pillow：MIT-CMU / HPND") + "\n"
            + i18n.t("numpy：BSD 3-Clause") + "\n"
            + i18n.t("libjxl（cjxl / djxl / jxlinfo）：BSD 3-Clause") + "\n"
            + i18n.t("libjpegli（cjpegli / djpegli）：BSD 3-Clause") + "\n"
            + i18n.t("libwebp（cwebp / dwebp）：BSD 3-Clause") + "\n"
            + i18n.t("libavif（avifenc / avifdec）：BSD 2-Clause") + "\n"
            + i18n.t("pi-heif（可选，HEIC/HEIF 输入）：BSD 3-Clause") + "\n"
            + i18n.t("send2trash / pywin32：BSD 3-Clause / PSF-2.0") + "\n"
            + i18n.t("JxlForge Converter：GPL v3"))
        licenses.setWordWrap(True)
        licenses.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lic_box.addWidget(licenses)
        lic_note = QLabel(i18n.t("许可证全文见随包 LICENSE 文件。"))
        lic_note.setStyleSheet("color: #888; font-size: 11px;")
        lic_box.addWidget(lic_note)

        layout.addWidget(sys_group)
        layout.addWidget(lic_group)

        # ---- 诊断信息复制 ----
        # ⚠️ 诊断文本刻意不翻译：键名固定为英文，这样不同语言界面导出的快照
        # 完全一致，报障时可以逐行对照，不受界面语言影响。
        self._diagnostic_lines = [
            "JxlForge Converter %s" % app_version,
            "Python %s" % (_sys.version.split()[0],),
            "PySide6 %s / Qt %s" % (pyside6_version, qt_version),
            "Pillow %s" % pillow_version,
            # 诊断文本不翻译：缺失/不可用时统一写固定英文，保证各语言界面导出的
            # 快照逐行一致。
            "numpy %s" % ((numpy_raw if numpy_ok else None) or "not available",),
            "cjxl %s" % (cjxl_version if cjxl_path else "not found",),
            "djxl %s" % (djxl_version if djxl_path else "not found",),
            "cwebp %s" % (cwebp_raw or "not found",),
            "avifenc %s" % (avifenc_raw or "not found",),
            "cjxl path %s" % (cjxl_path or "not found",),
            "djxl path %s" % (djxl_path or "not found",),
            # jxlinfo 不在界面列（见上方说明），但排障要看它走的是哪一份，
            # 故诊断快照里仍记可执行文件路径。
            "jxlinfo path %s" % (converter.find_jxlinfo() or "not found",),
            "cjpegli path %s" % (cjpegli_path or "not found",),
            "cwebp path %s" % (cwebp_path or "not found",),
            "avifenc path %s" % (avifenc_path or "not found",),
            "OS %s" % platform.platform(),
            "UI language %s" % i18n.current_language(),
        ]
        btn_row = QHBoxLayout()
        copy_btn = QPushButton(i18n.t("复制诊断信息"))
        copy_btn.setToolTip(i18n.t(
            "把本页的版本与引擎路径拼成一段文本复制到剪贴板，反馈问题时可直接粘贴。"))
        # clicked 会带一个 bool 实参，用 lambda 吞掉（项目既有约定）。
        copy_btn.clicked.connect(lambda: self._copy_diagnostic_info())
        btn_row.addWidget(copy_btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

        layout.addStretch(1)
        scroll.setWidget(inner)
        # QScrollArea.setWidget() 会把内容 widget 的 autoFillBackground 强制打开
        # （默认填 Base 角色），从而盖住透明、造成本页变色。这里在 setWidget
        # 之后再关掉它（与输出页 / 设置页同一处理），整条透明链透出 QTabWidget
        # 面板色、跟随主题。
        inner.setAutoFillBackground(False)
        outer = QVBoxLayout(widget)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        return widget

    def _copy_diagnostic_info(self):
        """把运行环境快照写入剪贴板（文本已在构建关于页时备好）。

        剪贴板不可用（无剪贴板后端等）时只在状态栏提示，不弹窗打扰；
        用户此时仍可手动从「系统信息」区选中复制。
        """
        lines = getattr(self, "_diagnostic_lines", None) or []
        if not lines:
            return
        try:
            QApplication.clipboard().setText("\n".join(lines))
        except Exception:
            self.statusBar().showMessage(i18n.t("复制失败，请稍后重试。"))
            return
        self.statusBar().showMessage(i18n.t("已复制到剪贴板"), 5000)

    def _on_cpu_priority_changed(self, _index):
        """Persist the CPU-priority choice whenever the user changes it."""
        self._save_conversion_settings()

    def _on_cpu_cores_changed(self, _index):
        """Persist the CPU-core-count choice whenever the user changes it."""
        self._save_conversion_settings()

    # ------------------------------------------------------------------
    # 大图并发校准（一键傻瓜式；独立于「高级参数」）
    # ------------------------------------------------------------------
    def _start_power_poll(self):
        """启动电源方案轮询：每 2 秒读一次注册表中的活动方案 GUID，切换时轻量提示。

        选注册表轮询而非 WM_POWERBROADCAST 监听：注册表值随方案切换由系统同步更新、
        零进程、不闪窗，且不受窗口消息路由影响，比 nativeEvent 可靠。
        """
        self._last_seen_state = power.get_power_state()
        if self._power_poll_timer is None:
            self._power_poll_timer = QTimer(self)
            self._power_poll_timer.setInterval(2000)
            self._power_poll_timer.timeout.connect(self._on_power_poll)
        self._power_poll_timer.start()

    def _on_power_poll(self):
        """定时器回调：完整电源状态（计划/插拔电/模式）与上次不同即视为切换，触发
        轻量提示（不自动跑）。"""
        state = power.get_power_state()
        if state == self._last_seen_state:
            return
        self._last_seen_state = state
        self._on_power_state_changed(state)

    def _check_cpu_signature(self):
        """检测 CPU 是否更换：更换则清空全部旧校准数据，当作首次启动重新校准。"""
        try:
            cur = power.cpu_signature()
        except Exception:
            return
        if not cur:
            return
        prev = calibrate.read_cpu_signature()
        if prev is None:
            calibrate.write_cpu_signature(cur)
            return
        if prev != cur:
            calibrate.clear_all_calibration()
            calibrate.write_cpu_signature(cur)
            self.log_edit.appendPlainText(
                i18n.t("检测到 CPU 型号变化，已清除旧校准数据，将按新硬件重新校准。"))
            self.statusBar().showMessage(i18n.t("CPU 已更换，已清除旧阈值并将重新校准"))

    def _on_power_state_changed(self, new_state):
        """电源状态（计划/插拔电/模式任一变化）：轻量提示 + 自动套用该状态下已记录的
        阈值（若有）。不自动跑校准。"""
        scheme, ac, mode = new_state
        if not (scheme or ac or mode):
            return  # 无法判定当前状态，静默忽略
        self._last_seen_state = new_state  # 与轮询去重，避免同一切换重复提示
        per = calibrate.read_per_state_floor_px(new_state) if new_state else None
        if per is not None:
            # 把该状态的记录值同步到通用键，使显示与兜底都与当前状态一致。
            calibrate.write_floor_px(per, scheme=scheme, ac=ac, mode=mode)
            mp = per / 1_000_000.0
            # 状态栏只给结论（默认窗口宽度放不下长句，末尾会被截掉），
            # 完整说明 + 重校准建议写到状态页日志里。
            self.statusBar().showMessage(
                i18n.t("电源状态已切换，已自动套用记录阈值（约 %.1f MP）")
                % mp)
            self.log_edit.appendPlainText(
                i18n.t("电源状态发生变化（计划=%s，供电=%s，模式=%s）：检测到该状态下已记录的阈值，"
                "已自动套用（约 %.1f MP）；如需更精确可重新校准。")
                % (scheme or i18n.t("未知"), ac or i18n.t("未知"), mode or i18n.t("未知"), mp))
        else:
            self.statusBar().showMessage(i18n.t("电源状态发生变化，建议重新校准大图阈值"))
            self.log_edit.appendPlainText(
                i18n.t("电源状态发生变化（计划=%s，供电=%s，模式=%s）：当前状态无已记录阈值，"
                "建议点击「一键校准大图阈值」重新校准。")
                % (scheme or i18n.t("未知"), ac or i18n.t("未知"), mode or i18n.t("未知")))
        self._refresh_calib_value_label()

    def _refresh_calib_value_label(self):
        """刷新设置页「当前已校准阈值」说明文字。"""
        cores = os.cpu_count() or 1
        if calibrate.has_calibration():
            state = power.get_power_state()
            floor = read_big_image_floor_px(cores)  # 已按当前电源状态读取
            mp = floor / 1_000_000.0
            # 电源状态相关提醒：阈值按 CPU 与完整电源状态（计划/插拔电/模式）记忆，
            # 切换后建议重校准或自动套用该状态记录值。
            if calibrate.read_per_state_floor_px(state) is not None:
                note = i18n.t("（已套用当前电源状态记录的阈值）")
            else:
                note = i18n.t("（当前电源状态无记录，建议重新校准；或会自动套用同计划记录值）")
            self.calib_value_label.setText(
                i18n.t("当前已校准阈值：约 %.1f MP（%d 像素）。%s")
                % (mp, floor, note)
            )
        else:
            self.calib_value_label.setText(
                i18n.t("当前使用默认阈值（尚未校准）。建议点击上方按钮进行一次校准；"
                "阈值会按本机 CPU 与电源状态（计划/插拔电/模式）分别记忆。")
            )

    def _on_calibrate_clicked(self):
        """设置页「一键校准」按钮：手动触发一次校准。"""
        self._start_calibration(auto=False)

    def _start_calibration(self, auto):
        """启动后台校准线程（避免阻塞 UI）。重复点击或已在进行中则忽略。"""
        if self._calib_worker is not None and self._calib_worker.isRunning():
            self.statusBar().showMessage(i18n.t("校准正在进行中，请稍候…"))
            return
        self._calib_worker = CalibrateWorker(effort=7, runs=3, max_mp=64)
        self._calib_worker.log_signal.connect(self.log_edit.appendPlainText)
        self._calib_worker.status_signal.connect(self.statusBar().showMessage)
        self._calib_worker.done_signal.connect(self._on_calibration_done)
        if auto:
            self.log_edit.appendPlainText(
                i18n.t("首次启动检测到尚未校准，开始自动校准大图阈值…")
            )
            self.statusBar().showMessage(i18n.t("正在自动校准大图阈值（按本机 CPU）…"))
        else:
            self.log_edit.appendPlainText(i18n.t("开始手动校准大图阈值…"))
            self.statusBar().showMessage(i18n.t("正在校准大图阈值（按本机 CPU）…"))
        self.calib_button.setEnabled(False)
        self._calib_worker.start()

    def _auto_calibrate(self):
        """首次启动自动校准：已校准 / 无 cjxl 则跳过并说明。"""
        if calibrate.has_calibration():
            self._refresh_calib_value_label()
            return
        if not calibrate.cjxl_path():
            self.log_edit.appendPlainText(
                i18n.t("尚未校准且未找到 cjxl，跳过自动校准，继续使用默认阈值。")
            )
            self.statusBar().showMessage(i18n.t("未找到 cjxl，跳过自动校准"))
            return
        self._start_calibration(auto=True)

    def _on_calibration_done(self, floor_px):
        """校准线程结束：刷新状态栏/日志/阈值说明，恢复按钮可用。"""
        if floor_px is None:
            self.statusBar().showMessage(i18n.t("校准未完成（未找到 cjxl 或测量失败）"))
            self.log_edit.appendPlainText(
                i18n.t("校准未完成：未找到 cjxl 或测量失败，继续使用默认阈值。")
            )
        else:
            mp = floor_px / 1_000_000.0
            self.statusBar().showMessage(i18n.t("校准完成：大图阈值 = %.1f MP") % mp)
            self.log_edit.appendPlainText(
                i18n.t("校准完成，大图像素阈值已写入设置：约 %.1f MP。") % mp
            )
        self._refresh_calib_value_label()
        self.calib_button.setEnabled(True)
        self._calib_worker = None

    def _on_adv_threads_toggled(self, _checked):
        """母开关：勾选时解锁下方子项按钮，取消时全部置灰。子项是否生效由各子项
        自身勾选决定（见 _on_adv_*_toggled）。首次勾选（非加载期）弹注意事项。"""
        # 勾选『自定义命令』时编码参数已被整体置灰，跳过本联动（避免重新启用）。
        if self.custom_cmd_check.isChecked():
            self._set_encoding_controls_disabled()
            return
        enabled = self.adv_threads_toggle.isChecked()
        loading = getattr(self, "_conversion_loading", False) or getattr(self, "_jxl_loading", False)
        # 首次（且非加载期、未选「不再提醒」）勾选弹警告，确认用户了解子项作用。
        if enabled and not loading and not getattr(self, "_adv_warning_suppressed", False):
            self._maybe_warn_adv_params()
        self._apply_adv_threads_state(enabled)
        self._save_conversion_settings()
        # 加载阶段不刷新预览/持久化 jxl，否则会用默认态覆盖待恢复值。
        if loading:
            return
        # effort 范围与当前选择可能随子项变化（禁用时若原为 10 会被夹到 9），
        # 需同步持久化并刷新命令预览。
        self._save_jxl_output()
        self._update_cmd_preview()

    def _num_threads_enabled(self):
        """num_threads 行是否可用：需同时满足 (a) 母开关「启用高级参数」已勾选；
        (b) 子项「手动设置每文件线程数」已勾选；(c) 当前编码模式支持。任一不满足
        则置灰，避免母开关关闭却仍能勾选线程数，或子项未开却生效的回归。控件未
        构建时（输出页晚于本调用）返回 False。"""
        master = getattr(self, "adv_threads_toggle", None)
        if master is None or not master.isChecked():
            return False
        toggle = getattr(self, "adv_num_threads_toggle", None)
        if toggle is None or not toggle.isChecked():
            return False
        mode = self._current_encode_mode()
        for s in self._current_adv_schema():
            if s["key"] == "num_threads":
                return mode in s["modes"]
        return False

    def _effort_allow_ten(self):
        """输出页 effort 是否允许第 10 档：需母开关与「解锁 effort 第 10 档」子项
        同时勾选。"""
        master = getattr(self, "adv_threads_toggle", None)
        sub = getattr(self, "adv_effort10_toggle", None)
        return bool(master and master.isChecked() and sub and sub.isChecked())

    def _sync_num_threads_row(self):
        """按「手动设置每文件线程数」子项勾选态，刷新输出页 num_threads 行的可用性。"""
        adv_widgets = getattr(self, "_adv_widgets", {})
        entry = adv_widgets.get("num_threads")
        if entry is not None:
            check, val_w, _ = entry
            nt_enabled = self._num_threads_enabled()
            check.setEnabled(nt_enabled)
            if val_w is not None:
                val_w.setEnabled(nt_enabled and check.isChecked())

    def _on_adv_num_threads_toggled(self, _checked):
        """子项「手动设置每文件线程数」勾选变化：刷新输出页 num_threads 行可用性
        并持久化。"""
        self._sync_num_threads_row()
        loading = getattr(self, "_conversion_loading", False) or getattr(self, "_jxl_loading", False)
        if not loading:
            self._save_jxl_output()
            self._update_cmd_preview()
        self._save_conversion_settings()

    def _on_adv_effort10_toggled(self, _checked):
        """子项「解锁 effort 第 10 档」勾选变化：调整输出页 effort 范围并持久化。"""
        self._set_effort_range(self._effort_allow_ten())
        loading = getattr(self, "_conversion_loading", False) or getattr(self, "_jxl_loading", False)
        if not loading:
            self._save_jxl_output()
            self._update_cmd_preview()
        self._save_conversion_settings()

    def _sync_flat_pool_cap_row(self):
        """「并行进程上限」子选项可用性 = 母开关 且 子项「停用大图双队列」勾选。

        它从属于子项「停用大图双队列」，故母开关或该子项任一关闭时一并置灰；
        勾选态本身保留，重新勾选后自动可用。
        """
        combo = getattr(self, "adv_flat_pool_cap_combo", None)
        if combo is None:
            return
        combo.setEnabled(bool(
            self.adv_threads_toggle.isChecked()
            and self.adv_disable_dual_queue_toggle.isChecked()
        ))

    def _on_adv_disable_dual_queue_toggled(self, _checked):
        """子项「停用大图双队列」勾选变化：刷新「并行进程上限」可用性并持久化。

        调度行为在 ConvertWorker 内按本开关即时生效（见 ``_flat_pool_enabled``），
        不改变 cjxl 命令行，故无需刷新命令预览。
        """
        self._sync_flat_pool_cap_row()
        self._save_conversion_settings()

    def _on_adv_flat_pool_cap_changed(self, _index):
        """「并行进程上限」变化：仅持久化（调度时按当前值取并发进程数）。"""
        self._save_conversion_settings()

    def _on_jpeg_hard_skip_toggled(self, _checked):
        """「JPEG 输出：仅保留可无损重建的 JXL」开关变化：仅持久化（拦截逻辑在
        _on_convert 建 job 时按本开关即时生效，无需额外联动）。"""
        self._save_conversion_settings()

    def _on_decode_threads_toggled(self, _checked):
        """「解码侧也限制线程」开关变化：仅持久化（实际取值在转换时按当前阶段
        的每文件线程预算注入，见 ConvertWorker._decode_kwargs）。"""
        self._save_conversion_settings()

    def _show_warning_centered(self, title, text, parent=None):
        """弹一个居中到主窗口的警告框。

        ``QMessageBox.warning(self, ...)`` 在多屏 / 高 DPI / 父窗口未 show 等
        场景下会落到屏幕右上角而非居中。手动构造 ``QMessageBox(self)`` 再
        ``exec()``，Qt 会按「父窗口客户区中心」自动居中（与「输出文件已存在」
        框 ``_ask_on_exist`` 的写法一致）。**不要再 ``box.show()``** —— Qt
        内置居中只发生在 ``exec()`` 的隐式 show 上；显式 ``show()`` 会让 Qt
        在 (0,0) 显示后再被 move 拖到中心，造成一帧位置闪烁 + 偏下。
        """
        box = QMessageBox(parent if parent is not None else self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(title)
        box.setText(text)
        box.setStandardButtons(QMessageBox.Ok)
        box.exec()

    def _maybe_warn_adv_params(self):
        """首次勾选「启用高级参数」时弹警告，确认用户了解各子项作用；提供「不再提醒」
        复选框，勾选后持久化 adv_warning_suppressed，下次不再弹。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(i18n.t("启用高级参数"))
        # 子项列表动态从「高级参数」组收集（排除母开关自身），新增子项自动进弹窗，
        # 无需每次手动同步文本。
        subitems = []
        group = getattr(self, "adv_params_group", None)
        if group is not None and group.layout() is not None:
            for i in range(group.layout().count()):
                w = group.layout().itemAt(i).widget()
                if isinstance(w, QCheckBox) and w is not self.adv_threads_toggle:
                    subitems.append(w.text())
        bullet = "\n".join("• %s" % t for t in subitems)
        box.setText(
            "您正在启用「高级参数」。\n\n"
            "这些选项会改变编码行为与系统资源占用，包括：\n"
            + (bullet + "\n\n" if bullet else "")
            + "请确认您了解上述子项的作用后再逐项开启；"
            "如需恢复默认行为，关闭「启用高级参数」即可。"
        )
        box.setStandardButtons(QMessageBox.Ok)
        cb = QCheckBox(i18n.t("不再提醒"))
        box.setCheckBox(cb)
        box.exec()
        if cb.isChecked():
            self._adv_warning_suppressed = True
            self._save_conversion_settings()

    def _apply_adv_threads_state(self, enabled):
        """「启用高级参数」母开关仅控制下方子项按钮的可用（解锁/置灰），不直接
        决定任何子项是否生效（由各子项自身勾选决定）。同步输出页 num_threads 行
        与 effort 范围到当前子项勾选态，并更新母开关 tooltip。控件未构建时安全跳过。"""
        # 解锁 / 置灰子项按钮（子项自身勾选态不变，由 checked 决定生效与否）。
        # jpeg_hard_skip_check / decode_threads_check 同样是母开关子项，一并跟随禁用。
        for t in (self.adv_num_threads_toggle, self.adv_disable_dual_queue_toggle,
                  self.adv_effort10_toggle,
                  self.jpeg_hard_skip_check, self.decode_threads_check):
            t.setEnabled(enabled)
        # 同步输出页：num_threads 行可用性 + effort 可选范围。
        self._sync_num_threads_row()
        self._sync_flat_pool_cap_row()
        self._set_effort_range(self._effort_allow_ten())
        # 母开关说明文字并入 tooltip。
        if hasattr(self, "adv_threads_toggle"):
            if enabled:
                # 不逐个列举子项名称：新增子项时不必再回来改这里的文案。
                self.adv_threads_toggle.setToolTip(
                    i18n.t("已启用：下方各高级子项已解锁，可逐项单独开启；"
                    "关闭则全部恢复默认行为。")
                )
            else:
                self.adv_threads_toggle.setToolTip(
                    i18n.t("未启用：所有高级子项均锁定为默认行为。勾选以解锁下方子项，"
                    "再自行决定是否逐项开启（首次开启会弹出注意事项）。")
                )

    def _set_effort_range(self, allow_ten):
        """按「启用高级参数」开关调整输出页「速度/质量权衡」的可选范围。

        仅影响 JXL 的 --effort（1..9 / 1..10）；WebP/AVIF/PNG 的固定范围不受
        影响。若当前显示 JXL 控件则立即重建列表（保留当前选择，越界夹到范围内
        最大档）；不触发信号，故调用方负责在用户交互后持久化。"""
        combo = getattr(self, "effort_combo", None)
        if combo is None:
            return
        if self._current_output_format() == "jxl":
            self._refresh_speed_control()

    def _on_center_window(self):
        """Move the window to the centre of the primary screen (keep size)."""
        screen = QApplication.primaryScreen()
        if screen is not None:
            sg = screen.availableGeometry()
            # Centre the window's OUTER (frame) rectangle within the usable work
            # area. frameGeometry()/move() share the frame coordinate space, so
            # this lands the visible window dead-centre. Using geometry()
            # (client size) here would centre only the inner rect and leave the
            # window sitting ~half a title-bar too high.
            fg = self.frameGeometry()
            x = sg.x() + max(0, (sg.width() - fg.width()) // 2)
            y = sg.y() + max(0, (sg.height() - fg.height()) // 2)
            self.move(x, y)
        self._save_geometry()
        self.statusBar().showMessage(i18n.t("窗口已居中"))

    def _on_fit_window(self):
        """Resize to the default 6x3 startup size (keep position)."""
        self._fit_window_to_grid(center=False)
        self._save_geometry()
        self.statusBar().showMessage(i18n.t("已恢复 6×3 默认尺寸"))

    # ---- window geometry persistence (QSettings) ----------------------

    def _save_geometry(self):
        """Persist the window size + position (native format, survives restart)."""
        settings = QSettings()
        settings.beginGroup("main_window")
        settings.setValue("geometry", self.saveGeometry())
        settings.endGroup()

    def _load_geometry(self):
        """Restore a previously persisted window geometry, if any.

        Returns True if a saved geometry was found and applied, False otherwise
        (so the caller can decide whether to fall back to the 6x3 fit).
        """
        settings = QSettings()
        settings.beginGroup("main_window")
        g = settings.value("geometry", None)
        settings.endGroup()
        if g is not None:
            self.restoreGeometry(g)
            return True
        return False

    # ---- JXL output-parameter persistence (QSettings) -----------------

    def _load_speed_memory(self, settings):
        """从 jxl_output 组恢复各格式「速度/质量权衡」取值（缺失项用默认值）。"""
        mem = _default_speed_memory()
        raw = settings.value("effort", None)
        if raw is not None and str(raw).strip() != "":
            try:
                mem["jxl"] = int(str(raw))
            except (TypeError, ValueError):
                pass
        for mem_key, set_key in _SPEED_PERSIST_KEYS:
            val = settings.value(set_key, None)
            if val is not None and str(val).strip() != "":
                try:
                    mem[mem_key] = int(str(val))
                except (TypeError, ValueError):
                    pass
        self._speed_memory = mem

    def _save_jxl_output(self):
        """Persist the JXL encode mode / quality / effort / advanced params so
        they survive a restart of the application. Called whenever any of those
        controls changes (and on close)."""
        # 加载期间（_load_jxl_output）不写回：否则 _on_encode_mode_changed 会在
        # 高级参数尚未恢复前先把默认值存回去，把已持久化的勾选状态覆盖掉。
        if getattr(self, "_jxl_loading", False):
            return
        settings = QSettings()
        settings.beginGroup("jxl_output")
        settings.setValue("mode", self._current_encode_mode())
        self._sync_quality_memory()
        settings.setValue("quality", self._quality_memory.get("default", 90))
        settings.setValue("webp_lossless_quality",
                          self._quality_memory.get("webp_lossless", 75))
        settings.setValue("target_size_kb", self.target_size_spin.value())
        # 各格式「速度/质量权衡」取值：JXL 沿用旧键 effort，其余按格式/模式独立存。
        self._sync_speed_memory()
        settings.setValue("effort", str(self._speed_memory.get("jxl", 7)))
        for _mem_key, _set_key in _SPEED_PERSIST_KEYS:
            settings.setValue(_set_key, str(self._speed_memory.get(_mem_key, "")))
        # 输出格式（JXL / PNG / JPG / WebP / AVIF / BMP）：与编码参数一起持久化。
        settings.setValue("output_format", self.format_combo.currentText())
        settings.setValue("avif_depth", self.avif_depth_combo.currentText())
        # 输出文件已存在时的冲突策略（替换/询问/跳过/重命名）。
        # ⚠️ 只写英文 ID：绝不能退回 currentText() —— 那是当前语言的显示名
        # （"Rename" / 「重新命名」），写进 ini 后下次启动或旧版本会认不出来，
        # 表现为「策略自己变回替换」。取不到 ID 就告警并按默认值保存。
        on_exist = self.on_exist_combo.currentData()
        if on_exist not in ON_EXIST_IDS:
            warnings.warn(
                "冲突策略控件未取到英文 ID（%r），已按默认值 %r 保存"
                % (on_exist, DEFAULT_ON_EXIST), RuntimeWarning)
            on_exist = DEFAULT_ON_EXIST
        settings.setValue("on_exist", on_exist)
        # 删除原文件：勾选后成功转换的源文件移入回收站（QSettings 直接存 bool）。
        settings.setValue("delete_original", self.delete_original_check.isChecked())
        # 大一统元数据 / 颜色配置开关。
        _kmc = getattr(self, "keep_metadata_check", None)
        _kic = getattr(self, "keep_icc_check", None)
        if _kmc is not None:
            settings.setValue("keep_metadata", _kmc.isChecked())
        if _kic is not None:
            settings.setValue("keep_icc", _kic.isChecked())
        # 保持时间戳：输出文件继承原文件的创建/修改时间（QSettings 直接存 bool）。
        settings.setValue("preserve_ctime", self.preserve_ctime_check.isChecked())
        settings.setValue("preserve_mtime", self.preserve_mtime_check.isChecked())
        # 编码结果更大时丢弃输出（保留原文件）：对所有输出格式生效。
        settings.setValue("discard_if_larger", self.discard_if_larger_check.isChecked())
        # 保留文件夹结构 / 保留上级目录：仅「自定义文件夹」输出模式生效。
        settings.setValue("preserve_structure", self.structure_check.isChecked())
        settings.setValue("preserve_parent", self.parent_check.isChecked())
        # 保留原始扩展名：开启后输出文件沿用输入扩展名（QSettings 直接存 bool）。
        settings.setValue("preserve_original_extension", self.preserve_ext_check.isChecked())
        self._save_advanced(settings)
        # 自定义命令：勾选状态 + 已编辑的命令文本。
        settings.setValue("custom_cmd_on", self.custom_cmd_check.isChecked())
        settings.setValue("custom_cmd_text", self.cmd_edit.text())
        # 转换完毕之后的后处理动作（4 个独立开关，重启后由 _load_jxl_output 恢复）。
        settings.setValue("open_explorer", self.open_explorer_check.isChecked())
        settings.setValue("clear_input", self.clear_input_check.isChecked())
        settings.setValue("beep", self.beep_check.isChecked())
        settings.setValue("exit_after", self.exit_after_check.isChecked())
        settings.endGroup()

    def _update_discard_checkbox_state(self):
        """「编码结果更大时丢弃输出」现在对所有输出格式都生效，恒可用。

        原先仅 JXL 输出启用（PNG/JPEG 置灰）；用户明确要求全面放开：任意输出
        格式只要结果不小于原文件就丢弃输出、保留原文件。
        """
        if hasattr(self, "discard_if_larger_check"):
            self.discard_if_larger_check.setEnabled(True)

    def _update_structure_checkbox_state(self):
        """按输出模式刷新「保留文件夹结构」及其子选项「保留上级目录」的可用状态。

        - 仅「文件夹」（自定义文件夹）输出模式下，保留结构才有意义
          （「原文件夹」模式下输出本就落在源文件各自所在目录，结构天然保留）；
        - 子选项「保留上级目录」额外要求主选项已勾选。
        """
        main_on = self.custom_folder_radio.isChecked()
        self.structure_check.setEnabled(main_on)
        self.parent_check.setEnabled(main_on and self.structure_check.isChecked())

    def _load_jxl_output(self):
        """Restore persisted JXL encode parameters onto the output-tab widgets.

        Safe to call only after the output tab (and thus the encode controls)
        has been built. Each mode's own detailed parameters are preserved even
        while disabled, so toggling back reuses the last value.
        """
        self._jxl_loading = True
        settings = QSettings()
        settings.beginGroup("jxl_output")
        mode = settings.value("mode", "lossy")
        # 质量条按上下文独立恢复：默认 90、WebP 无损压缩强度默认 75。
        try:
            self._quality_memory["default"] = int(settings.value("quality", 90))
        except (TypeError, ValueError):
            self._quality_memory["default"] = 90
        try:
            self._quality_memory["webp_lossless"] = int(
                settings.value("webp_lossless_quality", 75))
        except (TypeError, ValueError):
            self._quality_memory["webp_lossless"] = 75
        # 先恢复各格式「速度/质量权衡」取值，恢复模式/格式时控件即可取到。
        self._load_speed_memory(settings)
        if mode == "target_size":
            # WebP 专属模式：先记入格式模式记忆，待下方恢复输出格式为 WebP 时
            # 由 _on_output_format_changed 选中（此刻默认格式仍为 JXL）。
            self._fmt_mode_memory["webp"] = "target_size"
        if mode == "lossless":
            self.lossless_radio.setChecked(True)
        elif mode == "lossless_jpeg":
            self.lossless_jpeg_radio.setChecked(True)
        else:
            self.lossy_radio.setChecked(True)
        # Apply the mode-driven enable/disable state (and re-save) first.
        self._on_encode_mode_changed()
        # Restore the advanced params now that the per-mode enable state is set.
        self._load_advanced(settings)
        # 质量条（含 WebP 无损压缩强度）的显示值已由 _refresh_quality_control
        # 按当前上下文从 _quality_memory 恢复，此处不再统一覆盖。
        try:
            self.target_size_spin.setValue(
                int(settings.value("target_size_kb", 128)))
        except (TypeError, ValueError):
            self.target_size_spin.setValue(128)
        # 恢复输出格式（JXL / PNG / JPG / WebP / AVIF / BMP）。findText 校验避免
        # 脏 ini 触发异常。先把持久化的模式写进格式模式记忆，否则
        # _on_output_format_changed 会用 preferred_mode 覆盖（如 WebP 无损重启后
        # 被错误切回有损，导致「无损压缩强度」设置失效）。
        fmt = settings.value("output_format", "JPEG XL (*.jxl)")
        _fmt_key = None
        for _k in ("webp", "avif", "bmp", "jpg", "png"):
            if _k in fmt.lower():
                _fmt_key = _k
                break
        if _fmt_key is None:
            _fmt_key = "jxl"
        if mode in _FORMAT_CAPS.get(_fmt_key, {}).get("modes", ()):
            self._fmt_mode_memory[_fmt_key] = mode
        if self.format_combo.findText(fmt) >= 0:
            self.format_combo.setCurrentText(fmt)
        depth_txt = settings.value("avif_depth", "8-bit")
        if self.avif_depth_combo.findText(depth_txt) >= 0:
            self.avif_depth_combo.setCurrentText(depth_txt)
        # 格式恢复后同步一次「速度/质量权衡」标签/范围/值与格式提示。
        self._refresh_speed_control()
        self._update_format_hint()
        # 恢复输出文件已存在时的冲突策略（overwrite/ask/skip/rename）。
        # 旧 ini 可能是中文 v1 ID，也可能是某语言显示名（历史脏值）——统一归一。
        # 认不出的值**必须告警**，不能静默退回默认（曾表现为
        # 「重命名悄悄变成替换」，用户完全无感）。
        raw_on_exist = settings.value("on_exist", DEFAULT_ON_EXIST)
        on_exist = _on_exist_id(raw_on_exist)
        if on_exist is None:
            warnings.warn(
                "无法识别的「输出文件已存在时」策略 %r，已回退默认值 %r"
                % (raw_on_exist, DEFAULT_ON_EXIST), RuntimeWarning)
            on_exist = DEFAULT_ON_EXIST
        _oi = self.on_exist_combo.findData(on_exist)
        if _oi < 0:  # 兜底：控件项缺失时宁可回到默认，也不要 setCurrentIndex(-1)
            _oi = max(0, self.on_exist_combo.findData(DEFAULT_ON_EXIST))
        self.on_exist_combo.setCurrentIndex(_oi)
        # 恢复「删除原文件」勾选状态（INI 把 bool 存为字符串，需显式解析）。
        self.delete_original_check.setChecked(
            str(settings.value("delete_original", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        # 恢复大一统元数据 / 颜色配置开关（缺失时默认保留=True）。
        self.keep_metadata_check.setChecked(
            str(settings.value("keep_metadata", True)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        self.keep_icc_check.setChecked(
            str(settings.value("keep_icc", True)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        # 恢复「保持原创建时间」/「保持原修改时间」勾选状态（同 delete_original 解析）。
        self.preserve_ctime_check.setChecked(
            str(settings.value("preserve_ctime", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        self.preserve_mtime_check.setChecked(
            str(settings.value("preserve_mtime", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        # 恢复「编码结果更大时丢弃输出（保留原文件）」勾选状态（同 delete_original 解析）。
        self.discard_if_larger_check.setChecked(
            str(settings.value("discard_if_larger", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        # 恢复「保留原始扩展名」勾选状态（同 delete_original 解析）。
        self.preserve_ext_check.setChecked(
            str(settings.value("preserve_original_extension", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        # 恢复「保留文件夹结构」/「保留上级目录」勾选状态（同 delete_original 解析）。
        self.structure_check.setChecked(
            str(settings.value("preserve_structure", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        self.parent_check.setChecked(
            str(settings.value("preserve_parent", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        # 恢复「转换完毕之后的后处理动作」4 个开关（INI 把 bool 存为字符串，需显式解析）。
        self.open_explorer_check.setChecked(
            str(settings.value("open_explorer", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        self.clear_input_check.setChecked(
            str(settings.value("clear_input", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        self.beep_check.setChecked(
            str(settings.value("beep", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        self.exit_after_check.setChecked(
            str(settings.value("exit_after", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        # 「丢弃输出」对所有输出格式生效，恢复后刷新（恒启用）。
        self._update_discard_checkbox_state()
        # 根据恢复后的输出模式刷新「保留文件夹结构」及其子选项的可用状态。
        self._update_structure_checkbox_state()
        # 恢复自定义命令：用 blockSignals 避免触发 _on_custom_cmd_toggled 的
        # 预填逻辑覆盖已持久化的命令文本。
        self.custom_cmd_check.blockSignals(True)
        # QSettings(INI) 把 bool 存成字符串 "true"/"false"，必须用字符串显式
        # 解析——直接 bool(settings.value(...)) 会让 "false" 也判为 True，
        # 导致「取消勾选后重新打开又变勾选」。
        self.custom_cmd_check.setChecked(
            str(settings.value("custom_cmd_on", False)).strip().lower()
            in ("true", "1", "yes", "on")
        )
        self.cmd_edit.setText(str(settings.value("custom_cmd_text", "")))
        if self.custom_cmd_check.isChecked():
            self.cmd_edit.setReadOnly(False)
            # 持久化为勾选：恢复时同样整体置灰编码参数（blockSignals 期间不会
            # 触发 _on_custom_cmd_toggled，故在此手动禁用）。
            self._set_encoding_controls_disabled()
        else:
            self.cmd_edit.setReadOnly(True)
            self._update_cmd_preview()
        self.custom_cmd_check.blockSignals(False)
        settings.endGroup()
        self._jxl_loading = False

    def closeEvent(self, event):
        # Persist the window layout so "where I left it" survives a restart.
        self._save_geometry()
        # Persist the JXL output parameters so they survive a restart too.
        self._save_jxl_output()
        # Persist the output-location / filename settings.
        self._save_output_settings()
        # Persist the conversion-process CPU priority.
        self._save_conversion_settings()
        # Persist the Input-tab "查看" view mode.
        self._save_view_mode()
        # Persist the chosen UI theme.
        self._save_theme()
        # Persist the action list (if "退出时保存动作列表" is enabled; otherwise
        # clears any previously stored list so it is not resurrected next launch).
        self._save_actions_setting()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # Drag & drop: accept files/folders dropped anywhere on the window.
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        paths = []
        for url in event.mimeData().urls():
            if url.isLocalFile():
                paths.append(url.toLocalFile())
        self._add_from_local_paths(paths, source="drag")
        event.acceptProposedAction()

    def _collect_images_from_folder(self, folder):
        """Recursively collect all image files inside a folder."""
        result = []
        for root, _dirs, files in os.walk(folder):
            for name in sorted(files):
                ext = os.path.splitext(name)[1].lower()
                if ext in IMAGE_EXTENSIONS:
                    result.append(os.path.join(root, name))
        return result

    def _add_from_local_paths(self, paths, source="drag"):
        """把本地文件/文件夹路径加入输入列表（拖拽与启动参数共用）。

        文件夹递归展开为其中支持的图像文件；单文件直接加入。加入后切到
        输入标签页并写入日志。``source`` 区分「drag」（窗口拖拽）与「launch」
        （启动参数带入），仅影响日志措辞。

        返回实际加入的文件数（不含去重剔除的重复项）。
        """
        by_root = {}
        for raw in paths:
            path = os.path.normpath(os.path.abspath(raw))
            if os.path.isfile(path):
                by_root.setdefault(None, []).append(path)
            elif os.path.isdir(path):
                by_root.setdefault(path, []).extend(
                    self._collect_images_from_folder(path)
                )
        added_total = sum(len(v) for v in by_root.values())
        if added_total:
            self.tabs.setCurrentWidget(self.input_tab)
            before = len(self.input_files)
            for root, files in by_root.items():
                self._add_input_paths(files, root=root)
            added = len(self.input_files) - before
            if source == "launch":
                self.log_edit.appendPlainText(
                    i18n.t("已通过启动参数添加 %d 个文件。") % added
                )
            else:
                self.log_edit.appendPlainText(
                    i18n.t("通过拖拽添加了 %d 个文件。") % added
                )
        else:
            if source == "launch":
                self.log_edit.appendPlainText(
                    i18n.t("启动参数中没有可添加的文件。")
                )
            else:
                self.log_edit.appendPlainText(
                    i18n.t("拖拽内容中没有可添加的文件。")
                )
        return added_total

    # ------------------------------------------------------------------
    # Input tab slots
    # ------------------------------------------------------------------
    def _on_add_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, i18n.t("选择输入文件"), "",
            i18n.t("图像文件 (*.jpg *.jpeg *.jpe *.jfif *.png *.bmp *.gif *.tif *.tiff *.webp *.ppm *.pgm *.pbm *.jxl *.avif *.pfm *.pam *.pgx *.exr *.heic *.heif *.ico *.apng);;所有文件 (*.*)"),
        )
        # 多选文件：每文件的根默认取其父目录（root=None 时 _add_input_paths 回退）。
        self._add_input_paths(paths, root=None)

    def _on_add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, i18n.t("选择文件夹"))
        if not folder:
            return
        # 递归收集（与拖拽一致），文件夹本身作为这批文件的根。
        added = self._collect_images_from_folder(folder)
        self._add_input_paths(added, root=folder)
        if not added:
            self.statusBar().showMessage(i18n.t("该文件夹内未发现支持的图像文件"))

    def _add_input_paths(self, paths, root=None):
        now = time.time()
        for path in paths:
            if path and path not in self.input_files:
                self.input_files.append(path)
                self._table_added[path] = now
                self._file_meta.pop(path, None)  # recompute on next paint
                # 记录根目录：显式传入则用之，否则回退到文件自身所在目录。
                self.input_roots[path] = root if root is not None else os.path.dirname(path)
        self._refresh_input_views()
        self.statusBar().showMessage(i18n.t("已添加 %d 个文件") % len(self.input_files))

    def _refresh_list(self):
        mode = getattr(self, "_last_view", DEFAULT_VIEW_MODE)
        is_icon = mode in THUMB_SIZES
        icon_size = THUMB_SIZES.get(mode, QSize(96, 96))
        # 作废上一轮任何在途的缩略图 worker：自增 epoch，旧 worker 的结果会被
        # _drain_thumb_results 按 epoch 丢弃，绝不回填到新列表的 item 上。
        if getattr(self, "_thumb_timer", None) is not None:
            self._thumb_timer.stop()
            self._thumb_timer = None
        self._stop_thumb_drain()
        self._thumb_epoch += 1
        self._thumb_items = {}
        self._thumb_results = queue.Queue()
        self._thumb_inflight = 0
        self._thumb_paused = False
        self._thumb_queue = []
        # Preserve the scroll position across the rebuild so a reorder (or any
        # refresh) does not snap the view back to the top.
        vbar = self.input_list.verticalScrollBar()
        hbar = self.input_list.horizontalScrollBar()
        saved_v = vbar.value() if vbar is not None else 0
        saved_h = hbar.value() if hbar is not None else 0
        gs = GRID_SIZES.get(mode, QSize(122, 154))
        box_square = min(
            gs.width(), gs.height() - self.list_delegate.NAME_BAND
        ) - 2 * THUMB_PAD
        placeholder = self._placeholder_thumbnail(box_square)
        # 缩略图按 box_square * dpr 的实际设备像素解码，delegate 1:1 绘制；
        # 整批 item 同 box_square、同 dpr，故 px 只算一次。
        dpr = self._thumb_dpr()
        px = max(1, int(round(box_square * dpr)))
        self.input_list.clear()
        for path in self.input_files:
            name = os.path.basename(path)
            item = QListWidgetItem(name)
            item.setData(Qt.UserRole, path)
            if is_icon:
                # 先显示灰占位 + 同步给个基础 tooltip（_image_info 很快，不含
                # 解码）；重活（缩略图解码）移交给子线程线程池，结果经
                # _thumb_items 映射回填，避免阻塞 GUI。
                item.setData(Qt.DecorationRole, placeholder)
                self._thumb_items[path] = item
                self._thumb_queue.append((path, box_square, px))
            else:
                tip = self._info_cache.get(path)
                if tip is None:
                    tip = self._image_info(path)
                    self._info_cache[path] = tip
                item.setToolTip(tip)
                # 列表视图下异步补齐尺寸（详情视图不可见，不在此投 worker）。
                self._ensure_dims(path)
            self.input_list.addItem(item)
        self._apply_filter(self.filter_edit.text())
        self.input_list.updateGeometries()
        if vbar is not None:
            vbar.setValue(saved_v)
        if hbar is not None:
            hbar.setValue(saved_h)
        # Qt defers the scrollbar range recomputation past this synchronous
        # rebuild, so the value set above can be clamped; restore it once more
        # after the layout settles so a reorder never snaps the view to top.
        self._restore_scroll(vbar, hbar, saved_v, saved_h)
        # Kick off batched thumbnail generation (no-op when not in icon mode).
        # 投递节拍器每 tick 向线程池投一批 worker；真正解码在子线程完成。
        if self._thumb_queue:
            self._thumb_timer = QTimer(self)
            self._thumb_timer.timeout.connect(self._process_thumb_batch)
            self._thumb_timer.start(0)

    def _placeholder_thumbnail(self, size):
        """A gray square pixmap used as the temporary thumbnail while the real
        one is being decoded asynchronously. Cached per size.

        Returns a plain ``QPixmap`` (not wrapped in ``QIcon``) so the delegate
        can draw it 1:1 without going through ``QIcon.pixmap()`` -- which would
        re-render the thumbnail whenever its cache key disagrees with the view's
        device pixel ratio.
        """
        cached = self._placeholder_cache.get(size)
        if cached is not None:
            return cached
        dpr = self._thumb_dpr()
        px = max(1, int(round(size * dpr)))
        pix = QPixmap(px, px)
        pix.fill(THUMB_PLACEHOLDER_BG)
        self._placeholder_cache[size] = pix
        return pix

    def _process_thumb_batch(self):
        """每个 tick 向线程池投递一批缩略图解码 worker（不再在主线程同步解码）。

        真正的解码在子线程完成，结果经 ``_thumb_results`` 队列回传，由
        ``_drain_thumb_results`` 在主线程回填。投递节拍器停转时机不变：队列清空即停。
        """
        queue = getattr(self, "_thumb_queue", None)
        if not queue:
            if getattr(self, "_thumb_timer", None) is not None:
                self._thumb_timer.stop()
                self._thumb_timer = None
            return
        if getattr(self, "_thumb_paused", False):
            return  # 拖拽/框选中：暂不投递，等待 _resume_thumb_batch
        if self._thumb_pool is None:
            self._thumb_pool = QThreadPool(self)
        epoch = self._thumb_epoch
        batch = queue[:THUMB_BATCH]
        self._thumb_queue = queue[THUMB_BATCH:]
        for path, box_square, px in batch:
            worker = self._ThumbWorker(self, epoch, path, box_square, px)
            self._thumb_inflight += 1
            self._thumb_pool.start(worker)
        self._start_thumb_drain()
        if not self._thumb_queue:
            if getattr(self, "_thumb_timer", None) is not None:
                self._thumb_timer.stop()
                self._thumb_timer = None

    def _pause_thumb_batch(self):
        """Stop the thumbnail decode timer WITHOUT discarding the queue, so a
        drag / rubber-band selection (and its auto-scroll) is never starved by
        synchronous image decoding on the main thread. Resume with
        ``_resume_thumb_batch`` once the interaction finishes.

        This is what keeps rubber-band selection smooth at the page edges: the
        auto-scroll timer and the per-tick thumbnail decoding used to fight for
        the same event loop, so scrolling stuttered badly while images decoded.
        """
        timer = getattr(self, "_thumb_timer", None)
        if timer is not None:
            timer.stop()
            self._thumb_timer = None
        self._thumb_paused = True

    def _resume_thumb_batch(self):
        """Restart a paused thumbnail decode batch if work is still queued."""
        if not getattr(self, "_thumb_paused", False):
            return
        self._thumb_paused = False
        queue = getattr(self, "_thumb_queue", None)
        if queue and getattr(self, "_thumb_timer", None) is None:
            self._thumb_timer = QTimer(self)
            self._thumb_timer.timeout.connect(self._process_thumb_batch)
            self._thumb_timer.start(0)

    def _refresh_table(self):
        # The header is built ONCE (see _build_table_header) and then left
        # alone: Qt owns the visual column order (from header drags) and the
        # per-column hidden / width state. We never call setHorizontalHeaderLabels
        # again, so a logical index stays pinned to its TABLE_COLUMNS position
        # forever -- that is what makes header-click->sort and column-drag->
        # reorder coexist cleanly, and what keeps the column layout STABLE across
        # view switches (the old code rebuilt the header on every refresh, which
        # renumbered logical indices and silently corrupted the sort mapping and
        # the remembered widths).
        table = self.input_table
        header = table.horizontalHeader()
        vbar = table.verticalScrollBar()
        hbar = table.horizontalScrollBar()
        saved_v = vbar.value() if vbar is not None else 0
        saved_h = hbar.value() if hbar is not None else 0

        if not self._table_header_built:
            self._build_table_header()
            self._table_header_built = True

        # Sort (view-only): order a copy of input_files by the active column so
        # the underlying processing order (input_files) is never changed by a
        # header click. Numeric columns sort numerically via _sort_key.
        rows = list(self.input_files)
        sort_key = self._table_sort
        if sort_key is not None:
            skey, asc = sort_key
            rows.sort(key=lambda p: self._sort_key(p, skey), reverse=not asc)

        header.blockSignals(True)
        # Full rebuild: clear first so a row drag never leaves a stale / empty
        # cell behind (this is what previously caused "drag-reorder blanks a
        # row's text" in the Details view). Every row is recreated from
        # input_files, so no leftover item survives.
        table.setRowCount(0)
        table.setRowCount(len(rows))
        for r, path in enumerate(rows):
            meta = self._file_metadata(path)
            # Same hover-info tooltip the list / thumbnail views already show:
            # cache it in _info_cache so we don't re-read the file on every
            # refresh (and keep it in sync with the list view's tooltip text).
            tip = self._info_cache.get(path)
            if tip is None:
                tip = self._image_info(path)
                self._info_cache[path] = tip
            # 仅当详情视图真正可见时才异步补齐尺寸；不可见时尺寸由缩略图 /
            # 列表视图的对应路径负责，避免对不可见表格重复投解码 worker。
            if getattr(self, "input_stack", None) is not None and \
                    self.input_stack.currentWidget() is self.input_table:
                self._ensure_dims(path)
            for c, (key, _l, _v, _w, _a) in enumerate(TABLE_COLUMNS):
                item = QTableWidgetItem(self._table_cell_text(meta, key))
                item.setTextAlignment(_a)
                item.setData(Qt.UserRole, path)
                item.setToolTip(tip)
                table.setItem(r, c, item)

        # Column widths (the last visible column is left to stretch,
        # Explorer-style, so its layout-controlled width is never stored).
        last_visible = -1
        for c in range(len(TABLE_COLUMNS)):
            if not table.isColumnHidden(c):
                last_visible = c
        for c, (key, _l, _v, _w, _a) in enumerate(TABLE_COLUMNS):
            if c == last_visible:
                continue
            w = self._table_widths.get(key)
            if w:
                table.setColumnWidth(c, w)

        # Column visibility.
        for c, (key, _l, _v, _w, _a) in enumerate(TABLE_COLUMNS):
            table.setColumnHidden(c, key in self._table_hidden)
        header.blockSignals(False)

        # Row drag-reorder is ALWAYS allowed, even when a sort is active.
        # Dropping a row while sorted clears the sort (see InputTableWidget.
        # dropEvent), so the rearranged order becomes the new explicit custom
        # order and the header arrow disappears.
        table.setDragEnabled(True)
        table.setDragDropMode(QAbstractItemView.InternalMove)

        # Sort indicator arrow on the active column.
        header.setSortIndicatorShown(sort_key is not None)
        if sort_key is not None:
            try:
                idx = [k for (k, _l, _v, _w, _a) in TABLE_COLUMNS].index(sort_key[0])
                header.setSortIndicator(
                    idx,
                    Qt.AscendingOrder if sort_key[1] else Qt.DescendingOrder,
                )
            except ValueError:
                header.setSortIndicatorShown(False)

        self._apply_filter(self.filter_edit.text())
        table.updateGeometries()
        if vbar is not None:
            vbar.setValue(saved_v)
        if hbar is not None:
            hbar.setValue(saved_h)
        self._restore_scroll(vbar, hbar, saved_v, saved_h)

    def _build_table_header(self):
        # Build the header exactly once. Logical index == position in
        # TABLE_COLUMNS, and that never changes afterwards, so every header
        # handler can resolve a clicked logical index to a column key directly
        # (no drift after a header drag). Column order / visibility / widths are
        # then owned by Qt and persist across refreshes.
        table = self.input_table
        header = table.horizontalHeader()
        header.blockSignals(True)
        # Clear and recreate the sections so the visual order is guaranteed to
        # start at the default (logical == visual). This is essential for
        # "重置列设置", which triggers a rebuild to undo any header drags.
        table.setColumnCount(0)
        table.setColumnCount(len(TABLE_COLUMNS))
        table.setHorizontalHeaderLabels(
            [i18n.t(label) for (_k, label, _v, _w, _a) in TABLE_COLUMNS]
        )
        header.setSectionsMovable(True)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setHighlightSections(False)
        header.setStretchLastSection(True)
        header.setSectionResizeMode(QHeaderView.Interactive)
        for c, (key, _l, _v, w, _a) in enumerate(TABLE_COLUMNS):
            table.setColumnWidth(c, w)
        for c, (key, _l, _v, _w, _a) in enumerate(TABLE_COLUMNS):
            table.setColumnHidden(c, key in self._table_hidden)
        if self._table_sort is not None:
            idx = [k for (k, _l, _v, _w, _a) in TABLE_COLUMNS].index(self._table_sort[0])
            header.setSortIndicator(
                idx,
                Qt.AscendingOrder if self._table_sort[1] else Qt.DescendingOrder,
            )
        # Restore the user's saved visual column order (default == TABLE_COLUMNS
        # order). Done while signals are blocked so the programmatic moves don't
        # re-trigger a save.
        order = self._table_saved_order
        if order:
            key_to_logical = {
                k: i for i, (k, _l, _v, _w, _a) in enumerate(TABLE_COLUMNS)
            }
            for i in range(len(order)):
                wanted = key_to_logical.get(order[i])
                if wanted is None:
                    continue
                if header.logicalIndex(i) != wanted:
                    header.moveSection(header.visualIndex(wanted), i)
        header.blockSignals(False)
        # Capture future header drags (column reorder) for persistence.
        header.sectionMoved.connect(self._save_table_layout)

    # ---- Details-view helpers (columns / sort / metadata) -----------------

    @staticmethod
    def _format_datetime(ts):
        if not ts:
            return "-"
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
        except (ValueError, OSError):
            return "-"

    @staticmethod
    def _table_cell_text(meta, key):
        if key == "name":
            return meta["name"]
        if key == "format":
            return meta["format"]
        if key == "size":
            return meta["size_text"]
        if key == "modified":
            return meta["modified_text"]
        if key == "created":
            return meta["created_text"]
        if key == "operated":
            return meta["operated_text"]
        if key == "resolution":
            return meta["res_text"]
        if key == "ratio":
            return meta["ratio_text"]
        if key == "path":
            return meta["path"]
        return ""

    def _file_metadata(self, path):
        """Lazily compute (and cache) the per-file details-view metadata."""
        cached = self._file_meta.get(path)
        if cached is not None:
            return cached
        name = os.path.basename(path)
        ext = os.path.splitext(path)[1].lstrip(".").upper() or "-"
        try:
            size_bytes = os.path.getsize(path)
        except OSError:
            size_bytes = 0
        size_text = self._format_size(path)
        try:
            modified = os.path.getmtime(path)
        except OSError:
            modified = 0.0
        try:
            created = os.path.getctime(path)
        except OSError:
            created = 0.0
        added = self._table_added.get(path, modified)
        w, h = get_image_dims(path)
        area = w * h
        res_text = ratio_text = "-"
        ratio_value = 0.0
        if w and h:
            res_text = "%d × %d" % (w, h)
            g = math.gcd(w, h)
            rw, rh = w // g, h // g
            # Keep the ratio compact: "16:9" for clean divisors, else "1.78:1".
            ratio_text = (
                "%d:%d" % (rw, rh) if rw <= 16 or rh <= 16
                else "%.2f:1" % (w / float(h))
            )
            ratio_value = w / float(h)
        meta = {
            "name": name,
            "format": ext,
            "size_bytes": size_bytes,
            "size_text": size_text,
            "modified": modified,
            "modified_text": self._format_datetime(modified),
            "created": created,
            "created_text": self._format_datetime(created),
            "operated": added,
            "operated_text": self._format_datetime(added),
            "w": w,
            "h": h,
            "area": area,
            "res_text": res_text,
            "ratio_text": ratio_text,
            "ratio_value": ratio_value,
            "path": path,
        }
        self._file_meta[path] = meta
        return meta

    def _sort_key(self, path, key):
        m = self._file_metadata(path)
        if key == "name":
            return m["name"].lower()
        if key == "format":
            return m["format"].lower()
        if key == "size":
            return m["size_bytes"]
        if key == "modified":
            return m["modified"]
        if key == "created":
            return m["created"]
        if key == "operated":
            return m["operated"]
        if key == "resolution":
            return m["area"]
        if key == "ratio":
            return m["ratio_value"]
        if key == "path":
            return m["path"].lower()
        return m["name"].lower()

    def _on_table_header_clicked(self, logical):
        # The logical index is STABLE (== the column's position in
        # TABLE_COLUMNS) because the header is built only once, so this always
        # resolves to the column the user actually clicked -- no drift after a
        # header drag (the old bug sorted the wrong column and broke toggling).
        if not (0 <= logical < len(TABLE_COLUMNS)):
            return
        key = TABLE_COLUMNS[logical][0]
        if self._table_sort and self._table_sort[0] == key:
            self._table_sort = (key, not self._table_sort[1])
        else:
            self._table_sort = (key, True)
        self._refresh_table()
        self._save_table_layout()

    def _on_table_section_resized(self, logical, old, new):
        # Persist the resized width. Skip the stretched (last visible) column so
        # its layout-controlled width doesn't overwrite a real saved width.
        if not (0 <= logical < len(TABLE_COLUMNS)):
            return
        table = self.input_table
        last_visible = -1
        for c in range(table.columnCount()):
            if not table.isColumnHidden(c):
                last_visible = c
        if logical == last_visible:
            return
        key = TABLE_COLUMNS[logical][0]
        self._table_widths[key] = new
        self._save_table_layout()

    def _build_table_header_menu(self):
        menu = QMenu(self.input_table)
        menu.addAction(i18n.t("显示列：")).setEnabled(False)
        for key, label, _v, _w, _a in TABLE_COLUMNS:
            act = QAction(i18n.t(label), menu)
            act.setCheckable(True)
            act.setChecked(key not in self._table_hidden)
            act.triggered.connect(
                lambda _checked=False, k=key: self._toggle_table_column(k)
            )
            menu.addAction(act)
        menu.addSeparator()
        reset_act = QAction(i18n.t("重置列设置"), menu)
        reset_act.triggered.connect(self._reset_table_columns)
        menu.addAction(reset_act)
        return menu

    def _on_table_header_context_menu(self, point):
        # `point` is a global (screen) coordinate from the header's
        # contextMenuEvent override.
        self._build_table_header_menu().exec(point)

    def _toggle_table_column(self, key):
        visible_count = len(TABLE_COLUMNS) - len(self._table_hidden)
        if key in self._table_hidden:
            self._table_hidden.remove(key)
        else:
            if visible_count <= 1:
                return  # keep at least one column visible
            self._table_hidden.append(key)
            if self._table_sort and self._table_sort[0] == key:
                self._table_sort = None
        self._refresh_table()
        self._save_table_layout()

    def _reset_table_columns(self):
        self._table_hidden = [
            k for (k, _l, v, _w, _a) in TABLE_COLUMNS if not v
        ]
        self._table_widths = {
            k: w for (k, _l, _v, w, _a) in TABLE_COLUMNS
        }
        self._table_sort = None
        self._table_saved_order = []
        # Force a header rebuild so the column ORDER also resets to default.
        self._table_header_built = False
        self._refresh_table()
        self._save_table_layout()

    # ---- column-layout persistence (QSettings) ---------------------------

    def _save_table_layout(self):
        """Persist the current Details column layout to QSettings.

        Captures exactly what the user configured in the GUI: per-column
        widths (read straight from the live header, no manual px counting),
        which columns are hidden, the visual column order, and the active
        sort. Survives a restart.
        """
        table = self.input_table
        header = table.horizontalHeader()
        settings = QSettings()
        settings.beginGroup("details_columns")

        # Widths: only the user-sized columns (the stretched last column is
        # skipped by _on_table_section_resized, so it never lands here).
        widths = []
        for key, _l, _v, _w, _a in TABLE_COLUMNS:
            w = self._table_widths.get(key)
            if w:
                widths.append("%s:%d" % (key, w))
        settings.setValue("widths", widths)

        # Hidden columns.
        settings.setValue("hidden", list(self._table_hidden))

        # Visual order, derived from the live header so it always matches what
        # the user sees (independent of any saved/derived state variable).
        order = []
        if header is not None and header.count() == len(TABLE_COLUMNS):
            for v in range(header.count()):
                li = header.logicalIndex(v)
                if 0 <= li < len(TABLE_COLUMNS):
                    order.append(TABLE_COLUMNS[li][0])
        if order:
            settings.setValue("order", order)

        # Sort state. Store the direction as an int (0/1): QSettings serialises
        # a Python bool to the string "true"/"false", and bool("false") is True
        # (non-empty string) on read-back, which would flip the direction.
        if self._table_sort is not None:
            settings.setValue(
                "sort", [self._table_sort[0], 1 if self._table_sort[1] else 0]
            )
        else:
            settings.remove("sort")

        settings.endGroup()

    def _load_table_layout(self):
        """Load a previously persisted Details column layout, if any.

        Overrides the in-code defaults with whatever the user last set in the
        GUI. Safe to call even when no saved layout exists (leaves defaults
        untouched).
        """
        settings = QSettings()
        settings.beginGroup("details_columns")

        def _as_list(v):
            if v is None:
                return []
            if isinstance(v, str):
                return [v]
            try:
                return list(v)
            except TypeError:
                return []

        # Widths ("key:px").
        for entry in _as_list(settings.value("widths", [])):
            if isinstance(entry, str) and ":" in entry:
                k, v = entry.split(":", 1)
                try:
                    if any(k == kk for kk, _l, _v, _w, _a in TABLE_COLUMNS):
                        self._table_widths[k] = int(v)
                except ValueError:
                    pass

        # Hidden columns (keep at least one visible).
        hidden = [h for h in _as_list(settings.value("hidden", []))
                  if any(h == kk for kk, _l, _v, _w, _a in TABLE_COLUMNS)]
        if 0 < len(hidden) < len(TABLE_COLUMNS):
            self._table_hidden = hidden

        # Visual order (applied when the header is (re)built).
        order = [o for o in _as_list(settings.value("order", []))
                 if any(o == kk for kk, _l, _v, _w, _a in TABLE_COLUMNS)]
        if len(order) == len(TABLE_COLUMNS):
            # De-duplicate defensively; if anything is off, ignore the saved order.
            if len(set(order)) == len(order):
                self._table_saved_order = order

        # Sort state.
        s = settings.value("sort", None)
        if isinstance(s, (list, tuple)) and len(s) == 2:
            key, asc = s
            if any(key == kk for kk, _l, _v, _w, _a in TABLE_COLUMNS):
                try:
                    self._table_sort = (key, bool(int(asc)))
                except (ValueError, TypeError):
                    pass

        settings.endGroup()

    def _restore_scroll(self, vbar, hbar, saved_v, saved_h):
        """Re-apply the saved scroll offsets after the layout has settled.

        Qt recomputes the scrollbar range lazily (during the next paint/layout
        pass), so a value set synchronously right after a rebuild can be clamped
        to the old (stale) maximum and the view snaps back to the top. Re-setting
        it on the next event loop tick, once the new geometry is in place, keeps
        the scroll position stable across reorders/refreshes.
        """
        def _do():
            if vbar is not None:
                vbar.setValue(saved_v)
            if hbar is not None:
                hbar.setValue(saved_h)
        QTimer.singleShot(0, _do)

    def _refresh_input_views(self):
        # 详情表格仅在可见时重建：拖入 / 集合变化无需为不可见表格做整表重建
        # （此前还会在每条路径上同步跑 djxl 取尺寸，是拖入大图卡顿的根因）。
        if getattr(self, "input_stack", None) is not None and \
                self.input_stack.currentWidget() is self.input_table:
            self._refresh_table()
        self._refresh_list()
        # 输入集合变化会影响命令预览里的 --lossless_jpeg=0（有损 + JPG 时），
        # 这里统一刷新一次，使预览与实际命令保持同步。
        self._update_cmd_preview()
        # 输入数量是「输入 [N个]」标签标题的数据源：所有增删入口最终都会
        # 走到这里，故在此统一刷新（顺序调整走 _sync_files_from_*，另行刷新）。
        self._update_tab_titles()

    @staticmethod
    def _reorder_paths(paths, rows, target):
        """Return a reordered copy of `paths` with the items at `rows` moved to
        the insertion seam `target` (an index into the ORIGINAL `paths`,
        0..len(paths) inclusive).

        This is the correct move-within-list algorithm. The naive
        ``remaining[:t] + dragged + remaining[t:]`` shifts by one because the
        dragged items are removed first, which turns a "drop at my own seam"
        (the blue line you see beside the item) into a swap with the next item.
        Rebuilding the list explicitly keeps an item in place when it is dropped
        back at its own seam, and never drops a file.
        """
        dragged = [paths[r] for r in rows]
        drag_set = set(rows)
        new = []
        inserted = False
        for i, p in enumerate(paths):
            if i == target and not inserted:
                new.extend(dragged)
                inserted = True
            if i not in drag_set:
                new.append(p)
        if not inserted:
            new.extend(dragged)
        return new

    def _thumb_dpr(self):
        """Device pixel ratio used when rendering thumbnails (>=1).

        Uses the actual input-list widget's ratio so it matches the value the
        delegate's ``paint`` reads (``view.devicePixelRatio()``). Using the
        primary screen here previously caused a DPR mismatch on multi-monitor /
        HiDPI setups: the rendered pixmap's size then disagreed with what
        ``paint`` requested, so ``QIcon.pixmap()`` missed its cache and
        re-scaled the thumbnail on EVERY repaint -- which made rubber-band
        auto-scroll stutter badly (hundreds of re-renders per frame).
        """
        try:
            w = getattr(self, "input_list", None)
            if w is not None:
                dpr = w.devicePixelRatio()
                if dpr > 0:
                    return max(1.0, float(dpr))
        except Exception:
            pass
        try:
            screen = QApplication.primaryScreen()
            if screen is not None:
                return max(1.0, float(screen.devicePixelRatio()))
        except Exception:
            pass
        return 1.0

    def _make_thumbnail(self, path, size=96):
        """返回正方形缩略图 ``QPixmap``（letterbox 居中），主线程同步路径。

        供需要立即拿到结果的调用（如测试、同步回退）使用；常规列表缩略图已改走
        子线程异步解码（见 ``_process_thumb_batch``）。解码分辨率按 ``size * dpr``
        上限钳制，复用 ``_thumb_cache``（存 QImage）避免重复解码。
        """
        dpr = self._thumb_dpr()
        px = max(1, int(round(size * dpr)))
        img, _tip = self._decode_thumb(path, px)
        if img is None or img.isNull():
            pm = QPixmap(px, px)
            pm.fill(THUMB_PLACEHOLDER_BG)
            return pm
        return QPixmap.fromImage(img)

    @staticmethod
    def _decode_to_qimage(path, px):
        """子线程调用：把 path 解码成 px×px 离屏 ``QImage``（letterbox 居中）。

        绝不创建/操作 QPixmap（QPixmap 只能在 GUI 线程使用）。失败时返回灰色
        占位 QImage，调用方据此继续显示占位，不会崩溃。
        """
        img = QImage(px, px, QImage.Format_ARGB32)
        img.fill(THUMB_PLACEHOLDER_BG)
        try:
            display = _display_path(path)
            if display is None:
                return img
            reader = QImageReader(display)
            src_size = reader.size()
            if src_size.isValid() and not src_size.isNull():
                sw, sh = src_size.width(), src_size.height()
                # 顺带把原图尺寸记进 _DIMS_CACHE，详情/列表视图不必再单独解码。
                with _DIMS_CACHE_LOCK:
                    if _DIMS_CACHE.get(path) in (None, (0, 0)):
                        _DIMS_CACHE[path] = (sw, sh)
                scale = min(px / sw, px / sh)
                fw = max(1, int(round(sw * scale)))
                fh = max(1, int(round(sh * scale)))
                reader.setScaledSize(QSize(fw, fh))
                rimg = reader.read()
                if not rimg.isNull():
                    painter = QPainter(img)
                    painter.drawImage((px - fw) // 2, (px - fh) // 2, rimg)
                    painter.end()
                    return img
        except Exception:
            pass
        # 兜底：整图解码后缩放（原生 QImageReader 失败时的退路）。
        display = _display_path(path)
        if display is None:
            return img
        src = QImage(display)
        if src.isNull():
            return img
        with _DIMS_CACHE_LOCK:
            if _DIMS_CACHE.get(path) in (None, (0, 0)):
                _DIMS_CACHE[path] = (src.width(), src.height())
        scaled = src.scaled(px, px, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        painter = QPainter(img)
        x = (px - scaled.width()) // 2
        y = (px - scaled.height()) // 2
        painter.drawImage(x, y, scaled)
        painter.end()
        return img

    def _decode_thumb(self, path, px):
        """线程安全的缩略图解码入口：返回 ``(QImage, tooltip)``。

        在子线程调用。复用模块级锁保护的 ``_thumb_cache``（QImage）与 ``_info_cache``，
        避免重复解码与重复读取文件头。
        """
        with _INFO_CACHE_LOCK:
            tip = self._info_cache.get(path)
        if tip is None:
            tip = self._image_info(path)
            with _INFO_CACHE_LOCK:
                self._info_cache.setdefault(path, tip)
        img_key = (path, px)
        with _THUMB_IMG_LOCK:
            cached = self._thumb_cache.get(img_key)
        if cached is not None:
            return cached, tip
        img = self._decode_to_qimage(path, px)
        with _THUMB_IMG_LOCK:
            self._thumb_cache[img_key] = img
        return img, tip

    class _ThumbWorker(QRunnable):
        """在 ``QThreadPool`` 内同步解码单张缩略图，完成后把结果放入主窗口队列。

        不在 worker 内直接操作 GUI（QPixmap / QListWidgetItem 均不可跨线程），而是
        把 ``(epoch, path, box_square, QImage, tip)`` 放进 ``host._thumb_results``，
        由主线程的 drain 定时器取出回填——彻底避开 QRunnable 信号的生命周期陷阱。
        """

        def __init__(self, host, epoch, path, box_square, px):
            super().__init__()
            self.host = host
            self.epoch = epoch
            self.path = path
            self.box_square = box_square
            self.px = px

        def run(self):
            try:
                img, tip = self.host._decode_thumb(self.path, self.px)
            except Exception:
                img, tip = None, ""
            self.host._thumb_results.put(
                (self.epoch, self.path, self.box_square, img, tip)
            )


    class _DimsWorker(QRunnable):
        """在子线程异步解码取尺寸，完成后通知主线程刷新。

        与 ``_ThumbWorker`` 同策略：不持有/操作任何 GUI 对象，只把解码完成的
        ``path`` 放入主窗口队列，由主线程 ``_drain_dims`` 抽取后刷新可见 item
        的 tooltip 与分辨率列。主线程调用 ``_ensure_dims`` 只做去重判断，
        绝不在此路径上同步跑 ``djxl``。
        """

        def __init__(self, host, path):
            super().__init__()
            self.host = host
            self.path = path

        def run(self):
            try:
                disp = _display_path(self.path)
                if disp is not None:
                    reader = QImageReader(disp)
                    if reader.canRead():
                        size = reader.size()
                        if size.isValid() and not size.isNull():
                            with _DIMS_CACHE_LOCK:
                                _DIMS_CACHE[self.path] = (
                                    size.width(), size.height())
            except Exception:
                pass
            finally:
                # 无论解码成功与否都通知主线程（成功刷新尺寸，失败则从在途集合移除）。
                try:
                    self.host._dims_queue.put(self.path)
                except Exception:
                    pass

    def _ensure_dims(self, path):
        """尺寸未知时异步解码补齐，绝不阻塞主线程。

        被 ``_refresh_table`` / ``_refresh_list`` 每行调用：主线程只做去重判断，
        真正的解码在 ``_thumb_pool`` 子线程跑；完成后 ``_drain_dims`` 刷新可见
        item。已解码（缓存命中）或已在途则跳过。
        """
        with _DIMS_CACHE_LOCK:
            cur = _DIMS_CACHE.get(path)
        if cur and cur != (0, 0):
            return
        if path in self._dims_inflight:
            return
        self._dims_inflight.add(path)
        if self._thumb_pool is None:
            self._thumb_pool = QThreadPool(self)
        self._thumb_pool.start(self._DimsWorker(self, path))
        self._start_dims_drain()

    def _start_dims_drain(self):
        if getattr(self, "_dims_drain_timer", None) is not None:
            return
        t = QTimer(self)
        t.timeout.connect(self._drain_dims)
        t.start(16)
        self._dims_drain_timer = t

    def _drain_dims(self):
        q = self._dims_queue
        while not q.empty():
            path = q.get()
            self._dims_inflight.discard(path)
            self._refresh_dims_for(path)
        if not self._dims_inflight and q.empty():
            t = getattr(self, "_dims_drain_timer", None)
            if t is not None:
                t.stop()
                self._dims_drain_timer = None

    def _refresh_dims_for(self, path):
        """尺寸补齐后刷新该 path 在所有可见视图里的 tooltip 与分辨率/比率列。"""
        with _INFO_CACHE_LOCK:
            self._info_cache.pop(path, None)
        self._file_meta.pop(path, None)
        tip = self._image_info(path)
        with _INFO_CACHE_LOCK:
            self._info_cache[path] = tip
        # 详细信息表格
        table = self.input_table
        for r in range(table.rowCount()):
            it0 = table.item(r, 0)
            if it0 is None or it0.data(Qt.UserRole) != path:
                continue
            for c in range(table.columnCount()):
                cell = table.item(r, c)
                if cell is None:
                    continue
                cell.setToolTip(tip)
                if TABLE_COLUMNS[c][0] in ("resolution", "ratio"):
                    cell.setText(
                        self._table_cell_text(
                            self._file_metadata(path), TABLE_COLUMNS[c][0]))
            break
        # 列表视图
        for i in range(self.input_list.count()):
            it = self.input_list.item(i)
            if it is not None and it.data(Qt.UserRole) == path:
                it.setToolTip(tip)
                break
        # 缩略图视图
        titem = self._thumb_items.get(path)
        if titem is not None:
            titem.setToolTip(tip)

    def _drain_thumb_results(self):
        """主线程节拍器：取出子线程解码结果并回填到对应 item。

        用 epoch 令牌丢弃陈旧结果（列表已重建的旧 worker）；已从列表移除的 item
        通过 ``_thumb_items`` 映射查找失败而跳过。回填只做 QPixmap.fromImage
        （一次浅拷贝，极快），不触碰任何解码重活。
        """
        q = self._thumb_results
        while not q.empty():
            epoch, path, box_square, img, tip = q.get()
            self._thumb_inflight = max(0, self._thumb_inflight - 1)
            if epoch != self._thumb_epoch:
                continue  # 列表已重建，结果过期，丢弃
            item = self._thumb_items.get(path)
            if item is None:
                continue  # item 已不在当前列表
            if img is not None and not img.isNull():
                pm = QPixmap.fromImage(img)
                item.setData(Qt.DecorationRole, pm)
                # 缩略图解码完成：原图尺寸已可得，刷新 tooltip（含尺寸信息）。
                self._refresh_dims_for(path)
            elif tip:
                item.setToolTip(tip)
            self._thumb_items.pop(path, None)
        if self._thumb_inflight <= 0 and q.empty():
            self._stop_thumb_drain()

    def _start_thumb_drain(self):
        if getattr(self, "_thumb_drain_timer", None) is not None:
            return
        t = QTimer(self)
        t.timeout.connect(self._drain_thumb_results)
        t.start(16)  # ~60fps 抽取，解码完成尽快显示
        self._thumb_drain_timer = t

    def _stop_thumb_drain(self):
        t = getattr(self, "_thumb_drain_timer", None)
        if t is not None:
            t.stop()
            self._thumb_drain_timer = None

    def _image_info(self, path):
        name = os.path.basename(path)
        is_jxl = path.lower().endswith(".jxl")
        ext = "JXL" if is_jxl else (os.path.splitext(path)[1].lstrip(".").upper() or i18n.t("未知"))
        size_text = self._format_size(path)
        dims = i18n.t("未知")
        w, h = get_image_dims(path)
        if w and h:
            dims = "%d x %d" % (w, h)
        # EXR 额外展示头部解析出的通道 / 压缩信息（悬停提示更实用）。
        extra = ""
        if path.lower().endswith(".exr"):
            try:
                meta = formats.parse_exr_header(path)
                ch = "、".join(
                    "%s(%s)" % (c["name"], c["type"]) for c in meta.get("channels", [])
                ) or i18n.t("未知")
                extra = i18n.t("\n通道：%s\n压缩：%s") % (ch, meta.get("compression") or i18n.t("未知"))
            except Exception:
                extra = ""
        return i18n.t("文件名：%s\n格式：%s\n尺寸：%s\n大小：%s\n路径：%s%s") % (
            name, ext, dims, size_text, path, extra,
        )

    @staticmethod
    def _format_size(path):
        try:
            size = os.path.getsize(path)
        except OSError:
            return "-"
        if size >= 1024 * 1024:
            return "%.1f MB" % (size / (1024.0 * 1024.0))
        return "%.1f KB" % (size / 1024.0)

    def _on_view_changed(self, mode_id):
        # 兼容：旧调用方 / 旧 ini 可能还传中文显示名，这里统一转成英文 ID。
        # 用冻结的旧映射，避免显示名改文案后旧值失配（见 LEGACY_VIEW_MODE_MAP）。
        mode_id = LEGACY_VIEW_MODE_MAP.get(mode_id, mode_id)
        # De-duplicate: currentIndexChanged and activated both fire on a popup
        # pick, and the user may re-pick the current item. Skip redundant work
        # (and the double _refresh_list flicker) when nothing actually changes.
        if mode_id == getattr(self, "_last_view", None):
            return
        self._last_view = mode_id
        if getattr(self, "view_button", None) is not None:
            # mode_id 是内部 ID，显示给用户的是它的译文
            self.view_button.setText(
                i18n.t(VIEW_MODE_LABELS.get(mode_id, mode_id)))
        # Persist immediately so the choice survives even an abnormal exit.
        # Must run before the per-mode early returns below (the "details"
        # branch returns early and would otherwise skip the save).
        # The guard inside _save_view_mode blocks the load-time restore.
        self._save_view_mode()
        if mode_id == "details":
            self.input_stack.setCurrentWidget(self.input_table)
            self._refresh_table()
            return
        self.input_stack.setCurrentWidget(self.input_list)
        if mode_id == "list":
            # Drag-select only (no reorder); use the default delegate and let
            # Qt lay out normal list rows. Clear the grid (an empty QSize) and
            # the icon size so rows are packed normally; setting gridSize to
            # (0,0) previously collapsed every row onto the same spot.
            self.input_list.setViewMode(QListWidget.ListMode)
            self.input_list.setDragDropMode(QAbstractItemView.NoDragDrop)
            self.input_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
            self.input_list.setGridSize(QSize())
            self.input_list.setIconSize(QSize(0, 0))
            # A fresh default delegate (not None) is required: setItemDelegate(
            # None) does not restore the built-in delegate in Qt6 and leaves the
            # list unable to compute row geometry (rows collapse / overlap).
            self.input_list.setItemDelegate(QStyledItemDelegate(self.input_list))
        else:
            # Thumbnail modes: fixed-ratio grid + drag-sort. The custom delegate
            # forces every cell to the grid size (constant ratio, name always
            # visible).
            #
            # uniformItemSizes MUST be True here: every thumbnail cell is the
            # same grid size, so Qt can use a single cached item size and lay
            # out in O(1). With it OFF (the old setting), Qt recomputed the
            # geometry of EVERY item on each layout pass; when you drag a tile to
            # the viewport edge, Qt's auto-scroll re-lays-out the whole list
            # every frame, which stuttered badly with many images. Snap + Adjust
            # let items be drag-reordered and reflow when the window is resized
            # (instead of staying fixed at N columns).
            self.input_list.setViewMode(QListWidget.IconMode)
            self.input_list.setDragDropMode(QAbstractItemView.InternalMove)
            self.input_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
            self.input_list.setDragEnabled(True)
            self.input_list.setDefaultDropAction(Qt.MoveAction)
            icon_size = THUMB_SIZES.get(mode_id, QSize(96, 96))
            self.input_list.setIconSize(icon_size)
            self.input_list.setGridSize(
                GRID_SIZES.get(mode_id, QSize(122, 154)))
            self.input_list.setUniformItemSizes(True)
            self.input_list.setMovement(QListWidget.Snap)
            self.input_list.setResizeMode(QListWidget.Adjust)
            self.input_list.setSpacing(0)
            self.input_list.setItemDelegate(self.list_delegate)
        self.input_list.setWordWrap(False)
        self.input_list.setTextElideMode(Qt.ElideRight)
        self._refresh_list()

    def _selected_paths(self):
        """Return the set of input file paths currently selected, regardless of
        which view (table or list) is active. Paths are used (not row indices)
        so removal stays correct even when the details table is sorted and its
        display order no longer matches input_files order."""
        if self.input_stack.currentWidget() is self.input_table:
            paths = set()
            for index in self.input_table.selectedIndexes():
                item = self.input_table.item(index.row(), 0)
                p = item.data(Qt.UserRole) if item is not None else None
                if p:
                    paths.add(p)
            return paths
        return {
            item.data(Qt.UserRole)
            for item in self.input_list.selectedItems()
            if item.data(Qt.UserRole)
        }

    def _sync_files_from_list(self):
        """Rebuild input_files from the (reordered) list item order."""
        order = []
        for i in range(self.input_list.count()):
            item = self.input_list.item(i)
            path = item.data(Qt.UserRole)
            if path:
                order.append(path)
        self.input_files = order
        self._refresh_table()
        self._update_tab_titles()
        self.statusBar().showMessage(i18n.t("已调整顺序，共 %d 个文件") % len(self.input_files))

    def _sync_files_from_table(self):
        """Rebuild input_files from the (reordered) table row order."""
        order = []
        for r in range(self.input_table.rowCount()):
            item = self.input_table.item(r, 0)
            path = item.data(Qt.UserRole) if item is not None else None
            if path:
                order.append(path)
        self.input_files = order
        self._refresh_list()
        self._update_tab_titles()
        self.statusBar().showMessage(i18n.t("已调整顺序，共 %d 个文件") % len(self.input_files))

    def _on_remove_selected(self):
        paths = self._selected_paths()
        if not paths:
            return
        self.input_files = [p for p in self.input_files if p not in paths]
        for p in paths:
            self._file_meta.pop(p, None)
            self._table_added.pop(p, None)
        self._refresh_input_views()
        self.statusBar().showMessage(i18n.t("已移除，剩余 %d 个文件") % len(self.input_files))

    def _on_clear_inputs(self):
        self.input_files.clear()
        self._file_meta.clear()
        self._table_added.clear()
        self._refresh_input_views()
        self.statusBar().showMessage(i18n.t("已清空输入列表"))

    # ------------------------------------------------------------------
    # Filtering
    # ------------------------------------------------------------------
    def _apply_filter(self, text):
        text = (text or "").strip().lower()
        table = self.input_table
        for r in range(table.rowCount()):
            item = table.item(r, 0)
            path = item.data(Qt.UserRole) if item is not None else None
            name = os.path.basename(path).lower() if path else ""
            match = (text == "") or (text in name)
            table.setRowHidden(r, not match)
        for index, path in enumerate(self.input_files):
            item = self.input_list.item(index)
            if item is not None:
                name = os.path.basename(path).lower()
                match = (text == "") or (text in name)
                item.setHidden(not match)

    def _on_remove_filtered(self, mode):
        text = (self.filter_edit.text() or "").strip().lower()
        keep = []
        removed = 0
        for path in self.input_files:
            name = os.path.basename(path).lower()
            matched = (text == "") or (text in name)
            if mode == "filtered":
                if matched:
                    removed += 1
                else:
                    keep.append(path)
            else:  # unfiltered
                if matched:
                    keep.append(path)
                else:
                    removed += 1
        self.input_files = keep
        self._refresh_input_views()
        self.statusBar().showMessage(
            i18n.t("已移除 %d 个文件，剩余 %d 个") % (removed, len(self.input_files))
        )

    # ------------------------------------------------------------------
    # Preview
    # ------------------------------------------------------------------
    def _open_preview(self, path):
        if not path or not os.path.isfile(path):
            return
        dialog = PreviewDialog(path, self)
        dialog.exec()

    # ------------------------------------------------------------------
    # Actions tab slots
    # ------------------------------------------------------------------
    def _fit_on_source_change(self):
        """「切换预览源后自动适应窗口」复选框的当前值（控件未就绪时按 True）。"""
        cb = getattr(self, "fit_on_source_change_check", None)
        if cb is None:
            return True
        return bool(cb.isChecked())

    def _load_fit_on_source_change(self):
        """恢复「切换预览源后自动适应窗口」勾选状态（默认启用）。"""
        settings = QSettings()
        settings.beginGroup("actions")
        checked = settings.value("fit_on_source_change", True, type=bool)
        settings.endGroup()
        cb = getattr(self, "fit_on_source_change_check", None)
        if cb is not None:
            cb.setChecked(bool(checked))

    def _save_fit_on_source_change(self):
        """持久化「切换预览源后自动适应窗口」勾选状态。"""
        settings = QSettings()
        settings.beginGroup("actions")
        settings.setValue(
            "fit_on_source_change", self._fit_on_source_change())
        settings.endGroup()

    def _update_tab_titles(self):
        """刷新「输入」/「动作」标签标题上的数量统计。

        输入 → 「输入 [N个]」；动作 → 「动作 [启用数/总数]」。
        增删输入文件、增删动作、勾选启用状态变化时都要调用。
        """
        tabs = getattr(self, "tabs", None)
        if tabs is None:
            return
        input_idx = getattr(self, "_input_tab_index", 0)
        action_idx = getattr(self, "_actions_tab_index", 1)
        count = len(getattr(self, "input_files", None) or [])
        if 0 <= input_idx < tabs.count():
            tabs.setTabText(input_idx, i18n.t("输入 [%d个]") % count)
        if 0 <= action_idx < tabs.count():
            enabled, total = self._action_counts()
            tabs.setTabText(action_idx, i18n.t("动作 [%d/%d]") % (enabled, total))

    def _insert_action_item(self, row, action, render_preview=True):
        """在 ``row`` 处插入一个**全新**的动作项（item 与 widget 都新建）。

        所有动作项的创建都必须走这里，保证信号连接与启用状态一致。
        ⚠️ 绝不能复用从列表摘下来的 item / widget（见 ``_on_move_action_for``
        的注释）—— 那是点击上移/下移闪退的根因。

        ``row`` 为 None 或越界时追加到末尾。``render_preview`` 控制是否立即
        刷新动作预览——批量恢复时为 False，待全部加完后再统一刷新一次。
        """
        item = QListWidgetItem()
        item.setData(Qt.UserRole, action)
        widget = ActionItemWidget(
            action, on_change=self._on_action_param_changed)
        # summary 由 ActionItemWidget 内部根据 action 派生；保留属性以便
        # 其他代码（move/refresh 路径）继续可读写。
        # 宽度交给 QListWidget 视口（0 表示自适应），只固定高度；否则英文长
        # 动作名会把 item.sizeHint 宽度撑到 400+px，出现左右滚动条。
        item.setSizeHint(QSize(0, widget.sizeHint().height()))
        if row is None or row < 0 or row >= self.action_list.count():
            self.action_list.addItem(item)
        else:
            self.action_list.insertItem(row, item)
        self.action_list.setItemWidget(item, widget)
        widget.item = item
        # ⚠️ QPushButton.clicked 会带一个 checked 布尔实参，若写成
        # ``lambda it=item: ...``，该实参会顶掉默认参数 it（变成 bool）→
        # ``action_list.row(False)`` 报 TypeError。故必须用首参吃掉它。
        widget.enable_check.toggled.connect(
            lambda checked, it=item: self._on_action_toggled(it, checked))
        widget.up_button.clicked.connect(
            lambda _checked=False, it=item: self._on_move_action_for(it, -1))
        widget.down_button.clicked.connect(
            lambda _checked=False, it=item: self._on_move_action_for(it, 1))
        widget.remove_button.clicked.connect(
            lambda _checked=False, it=item: self._on_remove_action_for(it))
        self._update_tab_titles()
        if render_preview:
            # 添加动作是「同图刷新」：源图与当前预览图相同，仅动作链多一步，
            # 应保留用户当前缩放位置（与「清空/删除/拖动参数」一致）。
            # 仅当此前没有任何预览图（首次加载）才 fit，让用户先看到完整图。
            had_preview = self._preview_processed_pixmap is not None
            self._render_action_preview(fit=not had_preview)
        return item

    def _add_action_item(self, action, render_preview=True):
        """根据动作字典在列表末尾追加一个动作项。

        供「点菜单项添加动作」(``_add_action_by_id``) 与「启动恢复已保存动作
        列表」(``_load_actions_setting``) 共用。
        """
        return self._insert_action_item(None, action, render_preview)

    def _on_action_toggled(self, item, checked):
        """启用勾选框变化：写回动作数据、刷新标签计数与预览。

        fit=False：同图刷新（启用/停用不换图），保留用户当前缩放位置。
        """
        row = self.action_list.row(item)
        if row < 0:
            return
        data = item.data(Qt.UserRole)
        if not isinstance(data, dict):
            return
        data["enabled"] = bool(checked)
        item.setData(Qt.UserRole, data)
        self._update_tab_titles()
        self._render_action_preview(fit=False)

    def _on_action_param_changed(self, item, key, value):
        """inline 参数控件变化：写回动作数据、防抖触发预览、刷新摘要。

        防抖 250ms：连续拖动 spinbox 时不每个值都重渲染，而是在用户停顿
        后再调一次 ``_render_action_preview``。
        """
        row = self.action_list.row(item)
        if row < 0:
            return
        data = item.data(Qt.UserRole)
        if not isinstance(data, dict):
            return
        data.setdefault("params", {})[key] = value
        item.setData(Qt.UserRole, data)
        # 同步摘要文本（保留类型指示；只在 label 上更新，不动 inline 控件，
        # 避免 valueChanged 回调形成死循环）。
        widget = self.action_list.itemWidget(item)
        if widget is not None:
            try:
                widget.summary_label.setText(self._action_summary(data))
            except Exception:
                pass
        if self._param_change_timer is None:
            self._param_change_timer = QTimer(self)
            self._param_change_timer.setSingleShot(True)
            # fit=False：参数变化是同图刷新，保留用户当前缩放位置。
            # 否则拖动滑块时图片一直弹回适应窗口，干扰看细节。
            self._param_change_timer.timeout.connect(
                lambda: self._render_action_preview(fit=False))
        self._param_change_timer.start(250)

    def _open_add_action_menu(self):
        """点「添加动作▶」时弹出动作类型下拉列表（在按钮左下角对齐展开）。

        菜单项在 ``_build_actions_tab`` 里已构建好（显示译文、userData 存中文
        ID），点某一项即触发 ``_add_action_by_id`` 添加对应动作。

        ⚠️ 用 ``menu.popup()`` 而非 ``QPushButton.setMenu()``：后者会把按钮
        渲染成带分离箭头的样式，且弹出位置不可控；手动定位与项目既有的
        ``_open_folder_menu`` 一致。
        ⚠️ 同样不要用 ``menu.exec()``：它会进入模态事件循环并阻塞调用者
        （自动化脚本 / 泄漏扫描器一旦调到该方法就会挂死）。popup() 是非
        阻塞的，功能等价——用户点菜单项照样触发下面的 _add_action_by_id。
        """
        btn = self.add_action_button
        self.add_action_menu.popup(btn.mapToGlobal(QPoint(0, btn.height())))

    def _add_action_by_id(self, action_id):
        """按给定的动作**英文稳定 ID** 以默认参数追加一个动作项。

        参数改为 inline 暴露在列表项上：用户可即时调整任意参数，无需切换
        弹窗（旧 ActionParamDialog 已不再被 UI 调用，仅留作历史代码）。

        ⚠️ ``action_id`` 必须是英文 ID（菜单项的 userData），不能是显示译文：
        英文界面下菜单显示 "Resize"，但 action dict 必须存 "resize"。
        """
        defaults = dict(processor.DEFAULT_PARAMS.get(action_id, {}))
        action = {"type": action_id, "params": defaults, "enabled": True}
        self._add_action_item(action)
        label = processor.ACTION_LABELS.get(action_id, action_id)
        self.statusBar().showMessage(i18n.t("已添加动作：%s") % i18n.t(label))

    def _action_summary(self, action):
        """动作列表标题只显示动作名，参数信息由下方 inline 参数区展示。

        ⚠️ ``atype`` 是英文稳定 ID，只用于查表；显示一律用
        ``i18n.t(processor.ACTION_LABELS[atype])``。
        旧配置读入时已由 ``migrate_legacy_actions`` 升级成英文 ID。
        """
        atype = action.get("type", "")
        return i18n.t(processor.ACTION_LABELS.get(atype, atype))

    def _collect_actions(self):
        """Return the ordered list of **enabled** action dicts (处理用)。

        未勾选（停用）的动作不参与处理，但仍保留在列表与持久化数据中。
        顺序 = 列表从上到下的顺序，``processor.apply_actions`` 依此链式执行。
        """
        return [a for a in self._all_action_data() if a.get("enabled", True)]

    def _all_action_data(self):
        """Return every action dict in list order, 含已停用的（持久化用）。"""
        actions = []
        for i in range(self.action_list.count()):
            item = self.action_list.item(i)
            data = item.data(Qt.UserRole)
            if isinstance(data, dict) and "type" in data:
                actions.append(data)
        return actions

    def _action_counts(self):
        """(启用数, 总数) —— 供标签标题的「动作 [n/m]」使用。"""
        all_actions = self._all_action_data()
        enabled = sum(1 for a in all_actions if a.get("enabled", True))
        return enabled, len(all_actions)

    def _on_remove_action_for(self, item):
        """Remove a specific action item (used by each item's 移除 button).

        fit=False：删除动作是同图刷新（动作链变化但图源不变），保留缩放。
        """
        row = self.action_list.row(item)
        if row < 0:
            return
        self._discard_action_item(row)
        self._update_tab_titles()
        self._render_action_preview(fit=False)

    def _discard_action_item(self, row):
        """把第 row 项从列表摘除，并显式销毁其 itemWidget。

        摘除时必须让 widget 一并退场：``takeItem`` 只把 item 交还给调用方，
        widget 仍挂在 viewport 下，若放任不管会残留在界面上或成为野控件。
        """
        item = self.action_list.takeItem(row)
        if item is None:
            return None
        widget = self.action_list.itemWidget(item)
        if widget is not None:
            # 先断开关联再延迟销毁：deleteLater 保证即使此刻正处在该 widget
            # 内部按钮的 clicked 回调中，也能安全返回后再销毁，不会 use-after-free。
            self.action_list.removeItemWidget(item)
            widget.setParent(None)
            widget.deleteLater()
        return item

    def _on_move_action_for(self, item, delta):
        """Move a specific action item up/down (used by each item's buttons).

        ⚠️ 闪退根因（务必保持现在的写法）：旧实现是
            ``widget = itemWidget(item)`` → ``takeItem(row)`` →
            ``insertItem(new_row, item)`` → ``setItemWidget(item, widget)``
        即**把摘下来的 widget 原样塞回去**。``takeItem`` 会把该项的
        indexWidget 从 ``QAbstractItemView`` 的 persistent widget 表中摘除，
        Qt 会在随后的刷新中释放它；等到再把同一个 widget ``setItemWidget``
        回去，这个控件已进入销毁流程，而视图在绘制 / 事件分发时仍会访问它
        → 真实桌面上点击上移/下移直接闪退（offscreen 不绘制，所以测不出来）。

        修复：移动 = 「摘除旧项并让其 widget 一并退场」+「在目标行插入全新
        item 与全新 widget」。旧 widget 一经摘除就永不复用。
        """
        row = self.action_list.row(item)
        if row < 0:
            return
        new_row = row + delta
        if not (0 <= new_row < self.action_list.count()):
            return
        data = item.data(Qt.UserRole)
        if not isinstance(data, dict):
            return
        self._discard_action_item(row)
        new_item = self._insert_action_item(new_row, data, render_preview=False)
        # 选中跟随数据走，用户连点同一按钮可以持续移动。
        self.action_list.setCurrentItem(new_item)
        # fit=False：移动是同图刷新（动作链顺序变但内容变），保留缩放。
        self._render_action_preview(fit=False)

    def _on_clear_actions(self):
        self.action_list.clear()
        self._update_tab_titles()
        # fit=False：清空动作是同图刷新（源图不变），保留用户当前缩放位置，
        # 否则点「清空」会强制把预览图弹回适应窗口，与拖动参数时保留缩放不一致。
        self._render_action_preview(fit=False)

    def _on_remove_selected_actions(self):
        """Delete key handler: remove all selected action items."""
        rows = sorted(
            {index.row() for index in self.action_list.selectedIndexes()},
            reverse=True,
        )
        if not rows:
            return
        for r in rows:
            self._discard_action_item(r)
        self._update_tab_titles()
        # fit=False：删除动作是同图刷新（源图不变），保留用户当前缩放位置。
        self._render_action_preview(fit=False)

    # ------------------------------------------------------------------
    # Actions-tab live preview
    # ------------------------------------------------------------------
    # 动作页预览解码上限改为动态计算（见 _render_action_preview），不再用常量。


    class _ActionPreviewWorker(QRunnable):
        """在子线程解码动作页预览源（JXL 走 djxl、AVIF 走 Pillow）+ 应用动作，
        产出 original / processed 两张 QImage 回传主线程。QPixmap 不能跨线程，
        故 worker 只构建 QImage，主线程再做 QPixmap.fromImage 回填。"""

        def __init__(self, host, epoch, path, max_side, actions):
            super().__init__()
            self.host = host
            self.epoch = epoch
            self.path = path
            self.max_side = max_side
            self.actions = actions  # list[dict]，JSON 安全、可跨线程传递

        def run(self):
            try:
                from PIL import Image
                from jxlforge import processor
                loadable = _display_path(self.path)
                if loadable is None:
                    raise RuntimeError(
                        i18n.t("无法解码该图片（%s）") % os.path.basename(self.path))
                img = Image.open(loadable)
                img.load()
                w, h = img.size
                if max(w, h) > self.max_side:
                    scale = self.max_side / float(max(w, h))
                    img = img.resize(
                        (max(1, int(round(w * scale))),
                         max(1, int(round(h * scale)))),
                        Image.LANCZOS,
                    )
                original_qi = MainWindow._pil_to_qimage(img)
                if self.actions:
                    processed = processor.apply_actions(
                        img.copy(), self.actions)
                    processed_qi = MainWindow._pil_to_qimage(processed)
                else:
                    processed_qi = original_qi
                self.host._action_preview_queue.put(
                    (self.epoch, original_qi, processed_qi, None))
            except Exception as exc:  # noqa: BLE001 - 把错误回传主线程显示
                self.host._action_preview_queue.put(
                    (self.epoch, None, None, str(exc)))

    def _on_tab_changed(self, index):
        if self.tabs.widget(index) == self.actions_tab:
            self._render_action_preview()

    def _refresh_preview_sources(self):
        combo = self.preview_source_combo
        if combo is None:
            return
        previous = combo.currentText()
        combo.blockSignals(True)
        combo.clear()
        for i, path in enumerate(self.input_files):
            combo.addItem("%d. %s" % (i + 1, os.path.basename(path)))
        idx = combo.findText(previous)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        elif combo.count() > 0:
            combo.setCurrentIndex(0)
        combo.blockSignals(False)

    def _current_preview_source(self):
        idx = self.preview_source_combo.currentIndex()
        if 0 <= idx < len(self.input_files):
            return self.input_files[idx]
        return None

    @staticmethod
    def _pil_to_qimage(img):
        img = img.convert("RGBA")
        data = img.tobytes("raw", "RGBA")
        return QImage(data, img.width, img.height, QImage.Format_RGBA8888)

    def _set_action_preview_visible(self, visible):
        """同步动作页预览视图与缩放百分比的显隐。

        无图 / 加载中 / 预览失败时预览视图隐藏，百分比是「当前预览图」的
        缩放信息，此时一并隐藏；所有显隐切换点统一走这里，避免漏同步。
        """
        self.preview_view.setVisible(visible)
        self.preview_zoom_label.setVisible(visible)

    def _render_action_preview(self, fit=True):
        """刷新动作预览（异步）。

        ``fit`` 控制回填时是否重置缩放到适应窗口：
        - True：图源切换/首次加载——需要 fit 让用户先看到完整图
        - False：参数/勾选/移动/删除触发的同图刷新——保留用户当前缩放位置，
          否则拖动参数滑块时图片一直被弹回适应窗口，干扰看细节
        通过 ``self._next_preview_fit`` 传给回填路径 ``_drain_action_preview``。
        """
        self._next_preview_fit = bool(fit)
        self._refresh_preview_sources()
        path = self._current_preview_source()
        self._cancel_preview_loading_hint()
        if path is None:
            self._set_action_preview_visible(False)
            # 必须重置文本：否则若此前进入过「加载中」状态（文本已被改写成
            # "预览加载中…"），此处只隐藏 preview_view、显示 preview_msg 却
            # 保留了旧文本，清空输入后再回动作页就会一直显示「加载中」。
            self.preview_msg.setText(
                i18n.t("请先在「输入」标签添加图片，\n再在此处预览动作效果。")
            )
            self.preview_msg.setVisible(True)
            self.preview_msg_container.setVisible(True)
            self._preview_original_pixmap = None
            self._preview_processed_pixmap = None
            self._action_preview_epoch += 1  # 作废任何在途 worker
            self._stop_action_preview_drain()
            return
        # 解码（djxl/Pillow）+ apply_actions 全部移到子线程；主线程只负责
        # 投递与回填，切标签 / 选大图源都不会再冻结 GUI。epoch 令牌保证只
        # 有最新一次请求的回传结果被采用。
        self._action_preview_epoch += 1
        epoch = self._action_preview_epoch
        actions = self._collect_actions()
        if self._thumb_pool is None:
            self._thumb_pool = QThreadPool(self)
        # 解码上限 = OOM 保护上限：一般图片（单边 ≤ _PREVIEW_OOM_CAP）按原生
        # 分辨率解码，fit 始终「从大到小缩」清晰；仅超巨图才等比缩到上限以内。
        max_side = _PREVIEW_OOM_CAP
        worker = self._ActionPreviewWorker(
            self, epoch, path, max_side, actions)
        self._action_preview_busy = True
        self._ensure_action_preview_drain()
        # 切图 / 改动作瞬间：若当前已有预览图，【保持旧图不动】——不隐藏视图、
        # 不切「加载中」文字。旧逻辑无条件走「隐藏视图 + 显示加载中」，形成
        # 「图消失 → 文字 → 图回来」的三步跳变；该跳变与解码耗时无关，小图
        # 解码只要几毫秒却仍完整跳变一次，所以「不管大图小图都闪」。
        # 只有解码超过 _PREVIEW_LOADING_HINT_DELAY 仍未完成（真·大图）才切到
        # 加载态，此时跳变一次是合理反馈。
        if (self.preview_view.isVisible()
                and self._preview_processed_pixmap is not None):
            self._schedule_preview_loading_hint()
        else:
            # 当前无图可留（首次进入 / 上次失败 / 清空后重新添加）：必须给出
            # 即时反馈，否则预览区会长时间空白。
            self._preview_fit_deferred = True
            self._set_action_preview_visible(False)
            self.preview_msg.setText(i18n.t("预览加载中…"))
            self.preview_msg.setVisible(True)
            self.preview_msg_container.setVisible(True)
        self._thumb_pool.start(worker)

    def _schedule_preview_loading_hint(self):
        """延迟显示「预览加载中…」，快速完成的解码根本不会显示它。"""
        if self._preview_loading_timer is None:
            self._preview_loading_timer = QTimer(self)
            self._preview_loading_timer.setSingleShot(True)
            self._preview_loading_timer.timeout.connect(
                self._show_preview_loading)
        self._preview_loading_timer.start(_PREVIEW_LOADING_HINT_DELAY)

    def _cancel_preview_loading_hint(self):
        """解码已回填 / 请求作废时取消挂起的加载提示。"""
        if self._preview_loading_timer is not None:
            self._preview_loading_timer.stop()

    def _show_preview_loading(self):
        if not self._action_preview_busy:
            return  # 已在阈值内回填，无需提示（也就不会闪）
        self._preview_fit_deferred = True
        self._set_action_preview_visible(False)
        self.preview_msg.setText(i18n.t("预览加载中…"))
        self.preview_msg.setVisible(True)
        self.preview_msg_container.setVisible(True)

    def _ensure_action_preview_drain(self):
        if self._action_preview_drain is None:
            self._action_preview_drain = QTimer(self)
            self._action_preview_drain.timeout.connect(
                self._drain_action_preview)
            self._action_preview_drain.start(16)

    def _stop_action_preview_drain(self):
        if self._action_preview_drain is not None:
            self._action_preview_drain.stop()
            self._action_preview_drain = None

    def _drain_action_preview(self):
        handled = False
        while True:
            try:
                epoch, original_qi, processed_qi, err = \
                    self._action_preview_queue.get_nowait()
            except queue.Empty:
                break
            handled = True
            # 过期结果（源 / 动作已变）：直接丢弃，绝不回填到新选择。
            if epoch != self._action_preview_epoch:
                continue
            self._action_preview_busy = False
            self._cancel_preview_loading_hint()
            if err is not None:
                # 只显文件名而非完整路径，避免长路径撑大窗口（同 test 断言）。
                path = self._current_preview_source()
                err_text = err
                if path:
                    full = os.path.abspath(path) + os.sep
                    err_text = err_text.replace(full, "")
                    err_text = err_text.replace(path, os.path.basename(path))
                self._set_action_preview_visible(False)
                self.preview_msg.setText(i18n.t("预览失败：%s") % err_text)
                self.preview_msg.setVisible(True)
                self.preview_msg_container.setVisible(True)
                self._preview_original_pixmap = None
                self._preview_processed_pixmap = None
                continue
            # 子线程产出的 QImage 在此转 QPixmap（仅一次拷贝，极快）。
            self._preview_original_pixmap = QPixmap.fromImage(original_qi)
            self._preview_processed_pixmap = QPixmap.fromImage(processed_qi)
            # 视图此前被隐藏（首次进入 / 已切到加载态 / 上次失败）时才需要切
            # 显隐：此时布局会重算，fit 必须推迟一拍拿最终 viewport。
            # 若视图本来就在显示旧图（本修复的「保持旧图」路径），则完全不碰
            # 显隐 —— 布局零变化，下一步可同步 fit，做到「旧图→新图」一次重绘。
            if not self.preview_view.isVisible():
                self._preview_fit_deferred = True
                # 先让视图可见、隐藏提示容器（两者均占 stretch=1），再回填并
                # fit：否则 fit 时 preview_msg_container 仍可见会抢走一半高度。
                self._set_action_preview_visible(True)
                self.preview_msg.setVisible(False)
                self.preview_msg_container.setVisible(False)
            # fit 标志来自 _render_action_preview(fit=...)：图源切换/首次加载
            # 才 fit；参数/勾选/移动触发的同图刷新保留用户缩放位置。
            self._apply_preview_pixmap(fit=self._next_preview_fit)
        # 队列空且无在途请求时停止节拍器，避免常驻空转。
        if not handled and not self._action_preview_busy:
            self._stop_action_preview_drain()

    def _apply_preview_pixmap(self, fit=True):
        """显示当前模式（处理后 / 原图）的 pixmap。

        fit=True 时切换图片后自动 fit 到屏幕（消除沿用上一张缩放比例的问题）；
        peek（按住显示原图 / 松开恢复）传 fit=False，避免重置用户的手动缩放。

        fit 的时机分两种：
        - 布局刚变化（视图由隐藏转可见，见 _preview_fit_deferred）：resize 是
          异步的，必须推迟到下一事件循环，同步 fit 会拿到未落定的 viewport。
        - 布局未变（视图一直在显示旧图）：viewport 尺寸稳定，【同步 fit】。
          这与 set_pixmap 处于同一次事件回调内，Qt 在事件末尾只绘制一次，
          不会出现「新图 + 上一张的 transform」的中间帧 —— 这是切图闪烁的
          第二个来源（无条件 singleShot(0) 会先按旧缩放画一帧，再 fit 重画）。
        """
        pix = (
            self._preview_original_pixmap
            if self._preview_mode == "original"
            else self._preview_processed_pixmap
        )
        if pix is not None:
            self.preview_view.set_pixmap(pix)
            if fit and self.preview_view.isVisible():
                if self._preview_fit_deferred:
                    QTimer.singleShot(0, self.preview_view.fit)
                else:
                    self.preview_view.fit()
        self._preview_fit_deferred = False

    def _preview_show_original(self):
        """Press-and-hold peek: show the un-processed source image."""
        if self._preview_original_pixmap is None:
            return
        self._preview_mode = "original"
        self._apply_preview_pixmap(fit=False)

    def _preview_show_processed(self):
        """Release: return to the processed (action-applied) preview."""
        if self._preview_processed_pixmap is None:
            return
        self._preview_mode = "processed"
        self._apply_preview_pixmap(fit=False)

    def _preview_actual(self):
        self.preview_view.zoom_to_actual()

    def _on_preview_zoom_changed(self, logical_scale):
        self.preview_zoom_label.setText(_zoom_percent_text(logical_scale))

    # ------------------------------------------------------------------
    # Output tab slots
    # ------------------------------------------------------------------
    def _on_browse_folder(self):
        folder = QFileDialog.getExistingDirectory(self, i18n.t("选择输出文件夹"))
        if folder:
            folder = os.path.normpath(folder)
            self.custom_folder_edit.setText(folder)
            self._add_folder_history(folder)
            self._save_output_settings()

    def _on_custom_folder_changed(self):
        """Persist the typed/selected custom folder. Suppressed while we are
        restoring saved settings (so loading doesn't bounce back a save)."""
        if self._output_loading:
            return
        self._save_output_settings()

    def _add_folder_history(self, path):
        """Record a custom output folder into the history (most recent first,
        de-duplicated, capped) and refresh the history menu."""
        if not path:
            return
        history = list(getattr(self, "_folder_history", []))
        if path in history:
            history.remove(path)
        history.insert(0, path)
        max_history = 20
        if len(history) > max_history:
            history = history[:max_history]
        self._folder_history = history
        self._rebuild_folder_menu()

    def _on_folder_history_delete(self, row):
        """Remove a single entry from the folder-history (triggered by the
        per-row "✕" button). The history menu stays open so more entries can
        be removed in a row; preserves the currently typed text.

        The row is removed *in place* — only the deleted QWidgetAction is
        taken out and the remaining rows are re-numbered — instead of
        rebuilding the whole menu. Rebuilding (clear() + repopulate) on a
        visible popup collapses every widget and repaints the list, which
        reads as a flicker on every delete."""
        if not (0 <= row < len(self._folder_history)):
            return
        self._folder_history.pop(row)
        actions = self.folder_menu.actions()
        if 0 <= row < len(actions):
            act = actions[row]
            self.folder_menu.removeAction(act)
            act.deleteLater()  # release the QWidgetAction + its row widget
        # Re-number the surviving rows so their delete signals keep pointing
        # at the correct index (the widget emits its own _row, not the closure).
        for r, act in enumerate(self.folder_menu.actions()):
            w = act.defaultWidget()
            if isinstance(w, HistoryRowWidget):
                w.set_row(r)
        # A blank menu looks broken; show the placeholder when nothing remains.
        if not self._folder_history:
            empty = QAction(i18n.t("(无历史记录)"), self.folder_menu)
            empty.setEnabled(False)
            self.folder_menu.addAction(empty)
        self._save_output_settings()

    def _rebuild_folder_menu(self):
        """Rebuild the custom-folder history menu from self._folder_history.
        Each row is a HistoryRowWidget (clickable path + per-row delete)."""
        self.folder_menu.clear()
        if not getattr(self, "_folder_history", []):
            empty = QAction(i18n.t("(无历史记录)"), self.folder_menu)
            empty.setEnabled(False)
            self.folder_menu.addAction(empty)
            return
        for idx, path in enumerate(self._folder_history):
            row = HistoryRowWidget(path, idx, self.folder_menu)
            row.selected.connect(lambda p=path: self._select_history(p))
            row.deleteRequested.connect(
                lambda r=idx: self._on_folder_history_delete(r))
            act = QWidgetAction(self.folder_menu)
            act.setDefaultWidget(row)
            self.folder_menu.addAction(act)

    def _select_history(self, path):
        """Choose a history entry: fill the editable field and close the menu."""
        self.custom_folder_edit.setText(path)
        self.folder_menu.hide()

    def _open_folder_menu(self):
        """Open the folder-history menu manually (triggered by the arrow
        button's clicked signal). Positioning it here — instead of via
        setMenu()/aboutToShow — lets the popup anchor to the bottom-left of the
        whole combo unit and match its width, like a QComboBox dropdown."""
        # Keep the popup's colours in sync with the current system light/dark
        # theme. Fusion caches its palette and only re-reads it on a theme
        # change event, which can arrive *after* the first open following a
        # switch — leaving the list showing the previous theme's colours.
        # Re-applying the live application palette and rebuilding the rows on
        # every open guarantees the text always uses the current theme.
        self.folder_menu.setPalette(QApplication.palette())
        self._rebuild_folder_menu()
        combined_w = (
            self.custom_folder_edit.width() + self.custom_folder_dropdown.width()
        )
        pos = self.custom_folder_edit.mapToGlobal(
            QPoint(0, self.custom_folder_edit.height())
        )
        self.folder_menu.setMinimumWidth(combined_w)
        self.folder_menu.popup(pos)

    def _sync_inactive_palette(self):
        """Keep every selection-indicator control's Inactive palette group
        equal to its Active group, so a selected control does not dim / turn
        black when the window loses focus.

        Root cause: Qt repaints the controls of an unfocused window using the
        QPalette.Inactive colour group. Under the native Windows style the
        checked indicator of a radio/checkbox is drawn with the QPalette.Accent
        role, whose Inactive-group value resolves to black while the Active
        group holds the OS accent (blue). Syncing Inactive -> Active makes the
        control keep its focused colour when unfocused. Re-derived from the live
        application palette so it also tracks system theme switches.

        Only radio buttons and checkboxes are covered here: both are driven by
        the Accent role. Push buttons are intentionally left out so their
        genuine inactive dimming is preserved."""
        app_pal = QApplication.palette()
        synced = QPalette(app_pal)
        for role_int in range(
            QPalette.ColorRole.Window.value,
            QPalette.ColorRole.PlaceholderText.value + 1,
        ):
            role = QPalette.ColorRole(role_int)
            synced.setColor(
                QPalette.ColorGroup.Inactive, role,
                app_pal.color(QPalette.ColorGroup.Active, role),
            )
        for rb in self.findChildren(QRadioButton):
            rb.setPalette(synced)
        for cb in self.findChildren(QCheckBox):
            cb.setPalette(synced)
        # 进度条同样规避 Fusion 样式在窗口失焦时把填充色暗化/变黑：
        # 把 Inactive 组设为与 Active 组一致，失焦时颜色保持焦点态。
        if hasattr(self, "progress_bar"):
            self.progress_bar.setPalette(synced)

    def changeEvent(self, event):
        """React to a system light/dark theme switch while the app is running:
        refresh the custom-folder history popup's colours (live, if it is open,
        otherwise on the next open), and keep radio buttons from dimming when
        the window is unfocused."""
        if event.type() == QEvent.PaletteChange:
            # The menu may not exist yet when Qt delivers an early palette
            # change during construction.
            menu = getattr(self, "folder_menu", None)
            if menu is not None:
                menu.setPalette(QApplication.palette())
                if menu.isVisible():
                    self._rebuild_folder_menu()
            self._sync_inactive_palette()
            # System light/dark switch: re-sync the dropdown popups, whose
            # palette is a snapshot taken at style-apply time.
            self._refresh_combo_styles()
            # 「跟随系统」下系统明暗切换：显式 setPalette 冻住了 Qt 的自动
            # 刷新（见 _capture_scheme_palettes 注释），生效方案变了就必须
            # 自己重建调色板。busy 标志防 setStyle 同步触发 PaletteChange
            # 造成递归。_last_effective_scheme 为 None（尚未初始化）时跳过。
            eff = _effective_scheme_key()
            if (getattr(self, "_last_effective_scheme", None) not in (None, eff)
                    and not getattr(self, "_scheme_rebuild_busy", False)):
                self._scheme_rebuild_busy = True
                try:
                    self._apply_app_style(_APP_THEME)
                    self._apply_tab_pane_style()
                finally:
                    self._scheme_rebuild_busy = False
            # 明暗切换影响 Fusion 的暗色判定：切到暗色挂 pane 覆盖、切回亮色摘掉。
            # ⚠️ offscreen 段错误限制见 FUSION_DARK_* 常量块注释（真机稳定）。
            self._apply_tab_pane_style()
            # 跟随系统时的明暗切换同样要重建网址富文本（锚点色不自动重解析）。
            self._refresh_about_link()
        super().changeEvent(event)

    # ---- output location / filename persistence (QSettings) ----------

    def _save_output_settings(self):
        """Persist the output-location choice, the custom folder, the filename
        naming choice, the suffix, and the folder-history list."""
        settings = QSettings()
        settings.beginGroup("output_settings")
        settings.setValue(
            "dest_mode",
            "custom" if self.custom_folder_radio.isChecked() else "same",
        )
        settings.setValue("custom_folder", self.custom_folder_edit.text())
        settings.setValue(
            "name_mode",
            "suffix" if self.add_suffix_radio.isChecked() else "keep",
        )
        settings.setValue("suffix", self.suffix_edit.text())
        settings.setValue("folder_history", getattr(self, "_folder_history", []))
        settings.endGroup()

    def _load_output_settings(self):
        """Restore persisted output-location / filename settings and populate the
        custom-folder history dropdown. Safe to call after the output tab is
        built."""
        self._output_loading = True
        settings = QSettings()
        settings.beginGroup("output_settings")
        dest_mode = settings.value("dest_mode", "same")
        custom_folder = settings.value("custom_folder", "")
        name_mode = settings.value("name_mode", "keep")
        suffix = settings.value("suffix", "_converted")
        history = settings.value("folder_history", [])
        settings.endGroup()

        if not isinstance(history, list):
            history = [history] if history else []
        self._folder_history = list(history)

        # The restored active custom folder is the "last-used" path; make sure
        # it is also visible in the history dropdown even if it was only typed
        # (never browsed/converted) in the previous session.
        if custom_folder and os.path.isdir(custom_folder) \
                and custom_folder not in self._folder_history:
            self._folder_history.insert(0, custom_folder)

        # Populate the history menu from the restored list, then set the active
        # custom folder text (block signals so this doesn't trigger a save).
        self.custom_folder_edit.blockSignals(True)
        self._rebuild_folder_menu()
        self.custom_folder_edit.setText(custom_folder)
        self.custom_folder_edit.blockSignals(False)

        if dest_mode == "custom":
            self.custom_folder_radio.setChecked(True)
        else:
            self.same_folder_radio.setChecked(True)

        if name_mode == "suffix":
            self.add_suffix_radio.setChecked(True)
        else:
            self.keep_name_radio.setChecked(True)
        self.suffix_edit.setText(suffix)

        self._output_loading = False

    def _set_flat_pool_cap(self, value):
        """把「并行进程上限」下拉恢复到给定值；不在档位内则回退默认值。

        ``value`` 可能来自 QSettings 反解析的 float，故按 userData 的**数值**匹配
        而非按 index。恢复期不阻断信号：``_save_conversion_settings`` 在
        ``_conversion_loading`` 为真时本就早退，与既有子项恢复写法一致。
        """
        combo = getattr(self, "adv_flat_pool_cap_combo", None)
        if combo is None:
            return
        idx = -1
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            idx = combo.findData(int(value))
        if idx < 0:
            idx = combo.findData(DEFAULT_FLAT_POOL_CAP)
        combo.setCurrentIndex(max(0, idx))

    def _flat_pool_cap_value(self):
        """返回当前「并行进程上限」整数值，缺省（None / 非法）回退默认值。"""
        cap = self.adv_flat_pool_cap_combo.currentData()
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
            return DEFAULT_FLAT_POOL_CAP
        return cap

    # ---- conversion-process settings persistence (QSettings) ----------
    def _save_conversion_settings(self):
        """Persist the conversion-process settings (CPU priority, core count,
        advanced-thread toggle) to QSettings.

        Guarded by ``_conversion_loading`` so restoring on launch does not
        immediately re-save (and clobber) the stored value.
        """
        if getattr(self, "_conversion_loading", False):
            return
        settings = QSettings()
        settings.beginGroup("conversion")
        settings.setValue("cpu_priority", self.cpu_priority_combo.currentData())
        settings.setValue("cpu_cores", self.cpu_cores_combo.currentData())
        settings.setValue("adv_threads_enabled", self.adv_threads_toggle.isChecked())
        settings.setValue("adv_num_threads", self.adv_num_threads_toggle.isChecked())
        settings.setValue(
            "adv_disable_dual_queue",
            self.adv_disable_dual_queue_toggle.isChecked(),
        )
        settings.setValue("adv_flat_pool_cap", self._flat_pool_cap_value())
        settings.setValue("adv_effort10", self.adv_effort10_toggle.isChecked())
        settings.setValue(
            "jpeg_hard_skip", getattr(self, "jpeg_hard_skip_check", None)
            and self.jpeg_hard_skip_check.isChecked()
        )
        settings.setValue(
            "decode_threads", getattr(self, "decode_threads_check", None)
            and self.decode_threads_check.isChecked()
        )
        settings.setValue(
            "adv_warning_suppressed",
            bool(getattr(self, "_adv_warning_suppressed", False)),
        )
        settings.endGroup()

    def _load_conversion_settings(self):
        """Restore the persisted conversion-process settings onto the UI.
        Safe to call only after the settings tab (and thus the combos) is built."""
        self._conversion_loading = True
        settings = QSettings()
        settings.beginGroup("conversion")
        key = settings.value("cpu_priority", converter.DEFAULT_PRIORITY)
        cores = settings.value("cpu_cores", "auto")
        adv_enabled = settings.value("adv_threads_enabled", False, type=bool)
        adv_num_threads = settings.value("adv_num_threads", False, type=bool)
        adv_disable_dual_queue = settings.value(
            "adv_disable_dual_queue", False, type=bool)
        adv_flat_pool_cap = settings.value("adv_flat_pool_cap", DEFAULT_FLAT_POOL_CAP,
                                           type=int)
        adv_effort10 = settings.value("adv_effort10", False, type=bool)
        jpeg_hard_skip = settings.value("jpeg_hard_skip", False, type=bool)
        decode_threads = settings.value("decode_threads", False, type=bool)
        adv_warning_suppressed = settings.value(
            "adv_warning_suppressed", False, type=bool
        )
        settings.endGroup()
        self._adv_warning_suppressed = bool(adv_warning_suppressed)
        if not isinstance(key, str) or self.cpu_priority_combo.findData(key) < 0:
            key = converter.DEFAULT_PRIORITY
        self.cpu_priority_combo.setCurrentIndex(
            self.cpu_priority_combo.findData(key)
        )
        if self.cpu_cores_combo.findData(cores) < 0:
            cores = "auto"
        self.cpu_cores_combo.setCurrentIndex(self.cpu_cores_combo.findData(cores))
        # 子项勾选态需在母开关联动前恢复，_apply_adv_threads_state 按其刷新输出页。
        self.adv_num_threads_toggle.setChecked(bool(adv_num_threads))
        self.adv_disable_dual_queue_toggle.setChecked(bool(adv_disable_dual_queue))
        self.adv_effort10_toggle.setChecked(bool(adv_effort10))
        if getattr(self, "jpeg_hard_skip_check", None) is not None:
            self.jpeg_hard_skip_check.setChecked(bool(jpeg_hard_skip))
        if getattr(self, "decode_threads_check", None) is not None:
            self.decode_threads_check.setChecked(bool(decode_threads))
        self.adv_threads_toggle.setChecked(bool(adv_enabled))
        # 高级参数子项按钮可用性由母开关控制；此时输出页已构建，可安全联动。
        self._apply_adv_threads_state(bool(adv_enabled))
        # 并行进程上限需等子项勾选态与母开关都恢复后再落值，否则会被联动逻辑置灰。
        self._set_flat_pool_cap(float(adv_flat_pool_cap))
        self._conversion_loading = False

    # ---- application theme (persisted) --------------------------------
    def _init_theme(self):
        """Read the persisted theme and apply it BEFORE the UI is built, so
        every NoFlickerComboBox constructed during the build uses the correct
        dropdown style from the start. Default is 原生（NoFlicker框）."""
        settings = QSettings()
        settings.beginGroup("appearance")
        theme = settings.value("theme", DEFAULT_THEME)
        settings.endGroup()
        if theme not in _THEME_ORDER:
            theme = DEFAULT_THEME
        set_app_theme(theme)
        # 先把持久化的配色方案推给 QStyleHints，再套样式：_apply_app_style
        # 依据「生效方案」选取调色板快照（显式 setPalette 会冻住方案驱动
        # 刷新，见 _capture_scheme_palettes 注释），方案没就位就套样式会把
        # 系统明暗当成生效方案，浅色设置启动成深色。
        self._init_color_scheme()
        self._apply_app_style(theme)

    # ---- application color scheme (persisted) ------------------------
    def _init_color_scheme(self):
        """Read the persisted color scheme and apply it BEFORE the UI is built.

        Default is "follow_system", which keeps the existing behaviour: the
        palette tracks the OS / Qt style hints automatically.
        """
        settings = QSettings()
        settings.beginGroup("appearance")
        scheme = settings.value("color_scheme", "follow_system")
        settings.endGroup()
        if scheme not in _COLOR_SCHEME_ORDER:
            scheme = "follow_system"
        # Push the scheme into QStyleHints so the active QStyle paints with
        # light/dark colours from the very first frame; nothing else to do at
        # this stage — the UI is not built yet, so no widget refresh is needed.
        set_app_color_scheme(scheme)

    # ---- actions-tab persistence (save action list on exit) ------------
    def _save_actions_setting(self):
        """Persist the action-list save-on-exit toggle, and (when enabled) the
        current action list itself, to QSettings.

        Guarded by ``_actions_loading`` so restoring on launch does not immediately
        re-serialize (and is not needed to, since load writes directly). When the
        toggle is OFF we remove any previously stored list, so a later launch never
        resurrects stale actions — matching the "关闭 = 不保存" semantics.
        Called both on toggle and from closeEvent.
        """
        if getattr(self, "_actions_loading", False):
            return
        # 必须用「全量」列表：_collect_actions() 只返回已启用的动作，若用它
        # 持久化，被取消勾选（停用）的动作会在下次启动时凭空消失。
        actions = self._all_action_data()
        settings = QSettings()
        settings.beginGroup("actions")
        save_on_exit = bool(
            getattr(self, "save_actions_on_exit_check", None)
            and self.save_actions_on_exit_check.isChecked()
        )
        settings.setValue("save_on_exit", save_on_exit)
        # 写入 schema 版本：v1 = 中文 ID（老版本），v2 = 英文稳定 ID。
        # 有了这个键，将来再改 ID 规则时可以按版本精确迁移，而不是靠猜。
        settings.setValue("version", processor.ACTIONS_SCHEMA_VERSION)
        if save_on_exit:
            try:
                settings.setValue(
                    "list", json.dumps(actions, ensure_ascii=False)
                )
            except (TypeError, ValueError):
                settings.remove("list")
        else:
            settings.remove("list")
        settings.endGroup()

    def _load_actions_setting(self):
        """Restore the action-list save-on-exit toggle and, when it was enabled,
        rebuild the action list from QSettings. Safe to call only after the
        actions tab (and thus ``self.action_list``) has been built.
        """
        self._actions_loading = True
        settings = QSettings()
        settings.beginGroup("actions")
        save_on_exit = settings.value("save_on_exit", False, type=bool)
        # 无 version 键 = 本版本之前写的老数据（v1，中文 ID）。
        stored_version = settings.value(
            "version", 1, type=int) or 1
        if getattr(self, "save_actions_on_exit_check", None) is not None:
            self.save_actions_on_exit_check.setChecked(bool(save_on_exit))
        if save_on_exit:
            raw = settings.value("list", "", type=str)
            actions = []
            if raw:
                try:
                    actions = json.loads(raw)
                except (TypeError, ValueError):
                    actions = []
            if isinstance(actions, list):
                # v1 中文 ID → v2 英文 ID；顺带拆分旧「亮度/对比度」。
                # 迁移函数幂等，v2 数据再过一遍也不会变。
                if stored_version > processor.ACTIONS_SCHEMA_VERSION:
                    # 未来版本写的格式：按当前规则尽量解析，避免启动即空白。
                    pass
                for a in processor.migrate_legacy_actions(actions):
                    if isinstance(a, dict) and "type" in a:
                        self._add_action_item(a, render_preview=False)
                # 批量恢复后统一刷新一次预览，避免逐项重复渲染。
                self._render_action_preview()
        settings.endGroup()
        self._actions_loading = False

    def _capture_scheme_palettes(self):
        """Snapshot the native palette under both color schemes (light+dark).

        必须在任何 setPalette / setStyle 之前调用（见 __init__ 内的注释）：
        此时应用调色板仍随 ``QStyleHints::setColorScheme()`` 走，轮流推 Light /
        Dark 各拍一份快照，再把启动时的方案推回去。这两份快照之后作为所有
        显式 setPalette 的基底（`_scheme_palette`），方案切换由本类主动重建。
        """
        hints = QGuiApplication.styleHints()
        saved = hints.colorScheme()
        snaps = {}
        for key, cs in (("light", Qt.ColorScheme.Light),
                        ("dark", Qt.ColorScheme.Dark)):
            hints.setColorScheme(cs)
            # 快照是同步取的，processEvents 只为排掉刚触发的 PaletteChange，
            # 此时除主窗口外没有任何窗口，安全。
            QApplication.processEvents()
            snaps[key] = QPalette(QApplication.palette())
        hints.setColorScheme(saved)
        QApplication.processEvents()
        self._palette_light = snaps["light"]
        self._palette_dark = snaps["dark"]

    def _scheme_palette(self):
        """A fresh native palette matching the effective color scheme.

        Qt 不再自动刷新被显式 setPalette 冻住的调色板（根因见
        `_capture_scheme_palettes` 的注释），所以每次重建都从对应方案的快照
        复制一份，避免拿到上个方案的陈旧底色。
        """
        light = getattr(self, "_palette_light", None)
        dark = getattr(self, "_palette_dark", None)
        if light is None or dark is None:
            return QPalette(QApplication.palette())
        return QPalette(dark if _effective_scheme_key() == "dark" else light)

    def _apply_app_style(self, theme):
        """Set the application-wide style: Fusion for the 'fusion' theme, the
        captured native style otherwise. A fresh style is created each call so
        re-applying the same QStyle instance never collides on ownership."""
        name = "Fusion" if theme == "fusion" else self._native_style_name
        style = QStyleFactory.create(name)
        if style is not None and theme != "fusion":
            # 原生主题套一层绘制内缩，复现 6.11.1 版样式插件的按钮外观；
            # Fusion 主题不套（那里从来没有这个插件的差别）。详见
            # _InsetPushButtonStyle 的说明。每次新建一层，沿用「不重用
            # QStyle 实例」的既有约定（见 _fusion_style 的注释）。
            style = _InsetPushButtonStyle(style)
        if style is not None:
            QApplication.setStyle(style)
        # 调色板一律从「当前方案对应的快照」重建（显式 setPalette 会冻住
        # Qt 的方案驱动刷新，快照是唯一可靠的新底色来源）。
        pal = self._scheme_palette()
        self._last_effective_scheme = _effective_scheme_key()
        if theme == "fusion":
            # Fusion paints the checked radio/checkbox indicator (and other
            # accent controls) using the QPalette.Accent role, which defaults
            # to blue. For the Fusion theme we override that accent to black,
            # so the checked indicator background is black instead of blue.
            # Other themes keep their native accent unchanged.
            pal.setColor(QPalette.Accent, QColor(0, 0, 0))
            # Fusion + 暗色：Qt 默认的全局背景 (#1E1E1E) 偏黑，提亮到
            # FUSION_DARK_WINDOW_BG。仅在暗色下覆盖，免得亮色模式被刷成深色。
            if _is_dark_palette(pal):
                pal.setColor(QPalette.Window, QColor(FUSION_DARK_WINDOW_BG))
            QApplication.setPalette(pal)
        else:
            QApplication.setPalette(pal)
        # 样式换了 → 「圆角边框是否由外层绘制」也跟着变，列表子视口的底色填充
        # 要重新对一次（Fusion 下必须保持自动填充，详见 _frame_preserving_viewport）。
        self._refresh_view_frame_corners()

    def _refresh_view_frame_corners(self):
        """按当前样式重新同步列表子视口的底色填充。

        ``_frame_preserving_viewport`` 的开关取决于样式名（只有圆角边框样式才关
        子视口填充），所以样式切换后必须再跑一遍；UI 未建好时无控件，静默跳过。
        """
        preserve = QApplication.style().objectName() in ROUNDED_FRAME_STYLES
        for name in ("input_list", "action_list"):
            view = getattr(self, name, None)
            if view is None:
                continue
            _frame_preserving_viewport(view, preserve)
            vp = view.viewport()
            if vp is not None:
                vp.update()

    def _apply_tab_pane_style(self, theme=None):
        """Apply (or clear) the Fusion dark override on the QTabWidget pane.

        The pane — the "tab 区域" that fills most of the window — is painted by
        the Fusion style with a **hard-coded** colour (#4B4B4B); it does not
        follow ``QPalette::Window`` (measured on the real Windows platform:
        switching Window to #353535 recolours the tab bar and window frame but
        leaves the pane untouched). Only a stylesheet can override it, and the
        stylesheet must spell out ``border`` too — Qt silently ignores a lone
        ``background`` on ``::pane``.

        ⚠️ See the FUSION_DARK_* constants block for the offscreen-platform
        segfault caveat: on offscreen, repeated set/clear of this stylesheet
        combined with theme switches eventually crashes in
        ``view.setStyleSheet``; the real Windows platform is stable across 8
        alternating rounds. Regression tests therefore exercise at most two
        full ``_apply_theme`` rounds here and cover the rest by direct calls.

        Non-Fusion themes and light palettes clear the stylesheet so the
        platform look is untouched.
        """
        tabs = getattr(self, "tabs", None)
        if tabs is None:      # called before the UI is built (e.g. during __init__)
            return
        if theme is None:
            theme = _APP_THEME
        if theme == "fusion" and _is_dark_palette():
            qss = ("QTabWidget::pane { background-color: %s; border: 1px solid %s; }"
                   % (FUSION_DARK_TAB_PANE_BG, FUSION_DARK_TAB_PANE_BORDER))
        else:
            qss = ""
        if tabs.styleSheet() != qss:
            tabs.setStyleSheet(qss)

    def _apply_theme(self, theme):
        """Apply a theme in full: update global state, switch the app-wide
        style, and re-style every existing dropdown (comboboxes + the folder
        menu) so the change takes effect immediately, with no restart."""
        # 先按主题把所有 NoFlickerComboBox 代理切到对应实现（真原生 / 自绘原型），
        # 这样紧随其后的 _refresh_combo_styles() 才会作用到刚换上的实现上，
        # 否则新实现拿不到 palette 刷新 → 小蓝条变黑。
        # root=self → findChildren 最可靠（不依赖全局注册表）。
        combo_switch.apply_mode_for_theme(theme, root=self)
        set_app_theme(theme)
        self._apply_app_style(theme)
        self._refresh_combo_styles()
        self._apply_theme_to_folder_menu()
        # Native vs Fusion styles have different arrow / frame margins, so the
        # explicitly-sized combos need their minimum width recalculated.
        for combo in (getattr(self, "theme_combo", None),
                      getattr(self, "cpu_priority_combo", None),
                      getattr(self, "cpu_cores_combo", None),
                      getattr(self, "effort_combo", None)):
            if combo is not None:
                self._set_combo_min_width(combo)
        self._sync_inactive_palette()
        # Native vs Fusion frames differ by 1px at the bottom; keep the root
        # layout's bottom margin in sync with the active theme so the gap above
        # the bottom button bar stays visually correct after a switch.
        central = self.centralWidget()
        if central is not None and central.layout() is not None:
            central.layout().setContentsMargins(
                ROOT_MARGIN_LTR, ROOT_MARGIN_LTR, ROOT_MARGIN_LTR,
                _root_bottom_margin())
        self.statusBar().showMessage(
            i18n.t("主题已切换为：%s") % i18n.t(_THEME_LABELS.get(theme, theme)))
        # ⚠️ pane 的 QSS 必须放在 _refresh_combo_styles() **之后**挂：tabs 的
        # QSS 会传播进下拉的 popup view，若先挂 QSS 再对 view 调
        # setStyleSheet，真机/offscreen 都会在几轮内段错误（已实测）。
        # 挂在末尾则真机 8 轮交替稳定。详见 FUSION_DARK_* 常量块注释。
        self._apply_tab_pane_style(theme)
        # 锚点色不随 palette 重解析，需按新 palette 重建网址富文本。
        self._refresh_about_link()

    def _refresh_combo_styles(self):
        """Re-apply the active style and palette to every dropdown.

        ``NoFlickerComboBox`` pins its popup view to a *snapshot* of the
        application palette (that is what keeps the native selection indicator
        blue instead of black), so that snapshot goes stale on every palette
        change and has to be refreshed explicitly. Called on theme switches,
        colour-scheme switches and system light/dark switches.
        """
        for cb in self.findChildren(NoFlickerComboBox):
            cb._apply_fusion_style()

    def _set_combo_min_width(self, combo, cap=False):
        """Set the combo's minimum width to fit its widest item under the
        current style. This is needed because the native Windows style's arrow
        button and frame padding are wider than Fusion's, so a width measured
        for Fusion will truncate text when the user switches to native.

        When ``cap`` is True the measured width is applied as the combo's
        *maximum* width and ``QComboBox.AdjustToContents`` is enabled. This lets
        the closed box shrink to the currently selected item instead of staying
        as wide as the longest item, while still preventing the combo from
        growing beyond the measured width and pushing the surrounding page
        wider ("页面向右膨胀"). The dropdown popup still auto-expands to the
        widest item, so the full option text remains readable on click.
        Used for the settings "常规" section combos, whose width would otherwise
        dominate the settings page under English + native.
        """
        combo.updateGeometry()
        w = combo.sizeHint().width() + 8
        combo.setMinimumWidth(w)
        if cap:
            combo.setMaximumWidth(w)
            combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)

    def _apply_theme_to_folder_menu(self):
        """The custom-folder history popup always renders with the Fusion
        style, so its look is identical under both the "原生" and
        "原生（Fusion框）" themes (the latter is the canonical look the user
        wants). Other dropdowns keep following the active theme; this popup is
        intentionally forced to Fusion for cross-theme consistency."""
        if not hasattr(self, "folder_menu"):
            return
        fusion = _fusion_style()
        if fusion is not None:
            self.folder_menu.setStyle(fusion)

    def _on_theme_changed(self, _index):
        """Persist and apply the newly chosen theme."""
        self._apply_theme(self.theme_combo.currentData())
        self._save_theme()

    def _save_theme(self):
        """Persist the chosen theme. Guarded so restoring on launch / building
        the settings tab does not clobber the stored value."""
        if getattr(self, "_theme_loading", False):
            return
        settings = QSettings()
        settings.beginGroup("appearance")
        settings.setValue("theme", self.theme_combo.currentData())
        settings.endGroup()
        settings.sync()

    def _on_language_combo_changed(self, _index):
        """持久化所选语言，并明确告知「重启后生效」。

        这里**不**调用 ``i18n.set_language()``：界面上成百上千处文本在窗口
        构建时就已取定，运行时改字典只会让新旧语言混在一起（新弹出的控件
        是英文、已存在的是中文）。语言由 ``__main__.run()`` 在下次启动、
        构造窗口之前统一应用。
        """
        code = self.language_combo.currentData()
        if code not in _LANGUAGE_COMBO_ORDER:
            return
        settings = QSettings()
        settings.beginGroup("appearance")
        settings.setValue("language", code)
        settings.endGroup()
        settings.sync()
        label = _LANGUAGE_LABELS.get(code, code)
        # 「跟随系统」是功能描述（不是语言自称名），随界面语言翻译；
        # 其它真实语言项按约定保持自称名原样（English / 简体中文 / 繁體中文），
        # 否则英文界面下会出现 "Traditional Chinese" 之类让人认不出的译文。
        if code == "follow_system":
            label = i18n.t(label)
        # label 是语言自称名（简体中文 / English），按约定保持原样不翻译。
        tip = i18n.t("语言已切换为%s，重启程序后生效。") % label
        self.statusBar().showMessage(tip, 8000)

    def _apply_color_scheme(self, scheme):
        """Apply a color scheme in full: update the global key, push the new
        scheme to QStyleHints, and force every top-level widget to repaint so
        the change is visible immediately, with no restart.

        The setColorScheme() call fires QEvent.PaletteChange on each top-level
        widget, which is already routed through ``changeEvent`` to refresh
        the custom-folder popup palette and re-sync the Inactive palette
        group (so selected radio/checkbox indicators stay blue when the
        window loses focus under dark mode).
        """
        if scheme not in _COLOR_SCHEME_ORDER:
            return
        set_app_color_scheme(scheme)
        # ⚠️ 显式 setPalette 会冻住 Qt 的方案驱动调色板刷新（根因见
        # _capture_scheme_palettes 的注释），所以切完方案必须自己按新方案
        # 重建调色板，否则浅色会残留深色背景 / 反之亦然。
        self._apply_app_style(_APP_THEME)
        self._apply_tab_pane_style()
        # Force every top-level widget to repaint; some styles cache the
        # palette and only re-read it on a PaletteChange event, but a manual
        # update() guarantees the new colours show even on offscreen tests
        # and on Windows native style where the PaletteChange may be delayed.
        for w in QApplication.topLevelWidgets():
            w.update()
        # Dropdown popups hold a palette snapshot, so they must be re-synced
        # explicitly — otherwise an already-created popup keeps the colours of
        # the previous scheme until the style is switched away and back.
        self._refresh_combo_styles()
        self._sync_inactive_palette()
        # 锚点色不随 palette 重解析，需按新 palette 重建网址富文本。
        self._refresh_about_link()
        self.statusBar().showMessage(
            i18n.t("颜色方案已切换为：%s") % i18n.t(_COLOR_SCHEME_LABELS.get(scheme, scheme)))

    def _on_color_scheme_changed(self, _index):
        """Persist and apply the newly chosen color scheme."""
        self._apply_color_scheme(self.color_scheme_combo.currentData())
        self._save_color_scheme()

    def _save_color_scheme(self):
        """Persist the chosen color scheme. Guarded so restoring on launch /
        building the settings tab does not clobber the stored value."""
        if getattr(self, "_color_scheme_loading", False):
            return
        settings = QSettings()
        settings.beginGroup("appearance")
        settings.setValue("color_scheme", self.color_scheme_combo.currentData())
        settings.endGroup()
        settings.sync()

    # ---- Input-tab view-mode persistence (QSettings) --------------------
    def _save_view_mode(self):
        """Persist the current Input-tab "查看" view mode to QSettings.

        Guarded by ``_view_loading`` so the default applied during build and
        the restore on launch do not clobber the stored value before it is
        read.
        """
        if getattr(self, "_view_loading", False):
            return
        settings = QSettings()
        settings.beginGroup("input_view")
        settings.setValue("mode", getattr(self, "_last_view", DEFAULT_VIEW_MODE))
        settings.endGroup()
        # Flush immediately so the choice survives even an abnormal exit
        # (the other settings rely on the closeEvent flush; view mode is
        # changed interactively and should be durable the moment it changes).
        settings.sync()

    def _load_view_mode(self):
        """Restore the persisted Input-tab "查看" view mode.

        Safe only after the input tab (and thus view_button / _on_view_changed)
        is built. Mirrors the conversion-settings restore: the save guard is
        held while applying so the restore itself never re-writes the value.
        """
        self._view_loading = True
        settings = QSettings()
        settings.beginGroup("input_view")
        mode = settings.value("mode", DEFAULT_VIEW_MODE)
        settings.endGroup()
        # 旧 ini 里存的是中文显示名（schema v1）→ 升级为英文 ID。
        mode = LEGACY_VIEW_MODE_MAP.get(mode, mode)
        if mode not in VIEW_MODE_IDS:
            mode = DEFAULT_VIEW_MODE
        self._on_view_changed(mode)
        self._view_loading = False

    def _current_encode_mode(self):
        """Return the active JXL encode mode as one of the keys used by the
        converter: 'lossy', 'lossless', or 'lossless_jpeg'."""
        if self.lossless_radio.isChecked():
            return "lossless"
        if self.lossless_jpeg_radio.isChecked():
            return "lossless_jpeg"
        if self.target_size_radio.isChecked():
            return "target_size"
        return "lossy"

    def _current_format_caps(self):
        """当前输出格式的能力表项。"""
        return _FORMAT_CAPS.get(self._current_output_format(), _FORMAT_CAPS["jxl"])

    def _speed_memory_key(self, fmt, mode):
        """「速度/质量权衡」取值记忆键：WebP 按有损/无损区分，其余按格式。"""
        if fmt == "webp":
            return "webp:" + ("lossless" if mode == "lossless" else "lossy")
        return fmt

    def _speed_range(self, fmt):
        """当前格式「速度/质量权衡」的下拉数值范围 (lo, hi)；无此参数返回 None。"""
        spec = _SPEED_SPECS.get(fmt) or {}
        if spec.get("min") is None:
            return None
        lo, hi = int(spec["min"]), int(spec["max"])
        if fmt == "jxl" and self._effort_allow_ten():
            hi = int(spec.get("effort_max", hi))
        return lo, hi

    def _speed_default(self, fmt, mode):
        """格式（WebP 按模式）对应的默认值。"""
        spec = _SPEED_SPECS.get(fmt) or {}
        if "defaults" in spec:
            return int(spec["defaults"].get(mode, spec["defaults"].get("lossy", 0)))
        return int(spec.get("default", 0))

    def _sync_speed_memory(self):
        """把当前控件值写回当前格式/模式的记忆项。"""
        key = getattr(self, "_speed_context", None)
        if key is None:
            return
        try:
            self._speed_memory[key] = int(self.effort_combo.currentText())
        except (TypeError, ValueError):
            pass

    def _current_speed_value(self):
        """当前格式「速度/质量权衡」的值；JPG/BMP 等无此参数返回 None。"""
        fmt = self._current_output_format()
        if (_SPEED_SPECS.get(fmt) or {}).get("min") is None:
            return None
        try:
            return int(self.effort_combo.currentText())
        except (TypeError, ValueError):
            return None

    def _current_jxl_container(self):
        """JXL 容器开关显式取值：勾选=1，取消勾选=0（修复原先关不掉的问题）。"""
        w = getattr(self, "_format_adv_widgets", {}).get("jxl", {}).get("container")
        return 1 if (w and w[0].isChecked()) else 0

    def _webp_metadata_mode(self):
        """按大一统开关推导 cwebp -metadata 取值。

        Windows 版 cwebp 本身只支持读取/写入 ICC（EXIF/XMP 不受支持），
        所以命令行只按「保留颜色配置」取 icc / none；EXIF/XMP 由 pipeline
        在编码完成后按 WebP RIFF 规范手动注入 EXIF / XMP chunk。
        """
        keep_icc = (getattr(self, "keep_icc_check", None) is None
                    or self.keep_icc_check.isChecked())
        return "icc" if keep_icc else "none"

    def _on_keep_meta_icc_changed(self, *_):
        """大一统元数据/颜色配置开关变更：持久化并刷新命令预览。"""
        if getattr(self, "_jxl_loading", False):
            return
        self._save_jxl_output()
        self._update_cmd_preview()

    def _refresh_speed_control(self):
        """按输出格式 × 编码模式切换「速度/质量权衡」的标签/范围/取值。

        - JXL: 速度/质量权衡 (--effort) 1..9（解锁后 1..10），默认 7；
        - WebP: 压缩方法 (-m) 0..6，有损默认 4、无损默认 6（+ -q 75 = cwebp 默认值）；
        - AVIF: 编码速度 (-s) 0..10，默认 6；
        - PNG: 压缩等级 (compress_level) 0..9，默认 6；
        - JPG/BMP: 无此参数，标签显示通用名并返回 False（由调用方置灰）。
        返回 True 表示当前格式有此控件（可用性由 `_refresh_encoding_controls`
        再按模式/自定义命令决定）。各格式（WebP 按模式）取值分别记忆。
        """
        if not hasattr(self, "effort_combo") or not hasattr(self, "effort_label"):
            return False
        fmt = self._current_output_format()
        mode = self._current_encode_mode()
        # 先记住切换前上下文的用户选择（加载期间不写，避免覆盖待恢复的记忆）。
        if (not getattr(self, "_jxl_loading", False)
                and getattr(self, "_speed_context", None) is not None):
            self._sync_speed_memory()
        spec = _SPEED_SPECS.get(fmt, _SPEED_SPECS["jpg"])
        self.effort_label.setText(i18n.t(spec["label"]))
        rng = self._speed_range(fmt)
        combo = self.effort_combo
        if rng is None:
            self._speed_context = None
            return False
        lo, hi = rng
        items = [str(v) for v in range(lo, hi + 1)]
        combo.blockSignals(True)
        if [combo.itemText(i) for i in range(combo.count())] != items:
            combo.clear()
            combo.addItems(items)
        key = self._speed_memory_key(fmt, mode)
        val = self._speed_memory.get(key)
        if val is None:
            val = self._speed_default(fmt, mode)
        try:
            val = max(lo, min(hi, int(val)))
        except (TypeError, ValueError):
            val = max(lo, min(hi, self._speed_default(fmt, mode)))
        combo.setCurrentText(str(val))
        combo.blockSignals(False)
        self._speed_memory[key] = val
        self._speed_context = key
        return True

    def _on_speed_changed(self, *_):
        """用户改动「速度/质量权衡」：更新记忆、持久化并刷新命令预览。"""
        self._sync_speed_memory()
        if getattr(self, "_jxl_loading", False):
            return
        self._save_jxl_output()
        self._update_cmd_preview()

    def _quality_context_key(self, fmt, mode):
        """质量条取值记忆键：仅 WebP 无损使用独立上下文（无损压缩强度）。"""
        return "webp_lossless" if fmt == "webp" and mode == "lossless" else "default"

    def _sync_quality_memory(self):
        """把质量条当前值写回切换前上下文的记忆项。"""
        key = getattr(self, "_quality_context", None)
        if key is not None:
            self._quality_memory[key] = self.quality_spin.value()

    def _refresh_quality_control(self, fmt, mode, caps):
        """按格式 × 模式切换质量条的标签/tooltip/取值，返回是否启用。

        - WebP 无损：标签「无损压缩强度 (-q)」，tooltip 说明值越大压缩越充分、
          文件越小但耗时更长、不影响无损画质；数值默认 75、独立记忆。
        - 其余有损模式：标签「质量 (--quality)」，沿用原有取值与默认 90。
        - PNG/BMP 及其他格式的无损模式仍禁用质量条。
        """
        if not getattr(self, "_jxl_loading", False):
            self._sync_quality_memory()
        webp_lossless = fmt == "webp" and mode == "lossless"
        key = self._quality_context_key(fmt, mode)
        if webp_lossless:
            label = i18n.t("无损压缩强度 (-q)：")
            tip = i18n.t("值越大压缩越充分、文件越小，但耗时更长；不影响无损画质。默认 75（与 cwebp 默认一致）。")
        else:
            label = i18n.t("质量 (--quality)：")
            tip = ""
        self.quality_label.setText(label)
        for _qw in (self.quality_label, self.quality_slider, self.quality_spin):
            _qw.setToolTip(tip)
        val = self._quality_memory.get(key, 75 if webp_lossless else 90)
        self.quality_slider.blockSignals(True)
        self.quality_spin.blockSignals(True)
        self.quality_slider.setValue(val)
        self.quality_spin.setValue(val)
        self.quality_slider.blockSignals(False)
        self.quality_spin.blockSignals(False)
        self._quality_context = key
        return bool(caps.get("quality")) and (mode == "lossy" or webp_lossless)

    def _refresh_encoding_controls(self):
        """按「输出格式 × 编码模式」重建输出页编码控件的可用/禁用态。

        - 模式单选：仅该格式支持的模式可选（JPEG 只有有损；PNG/BMP 只有无损；
          非 JXL 一律禁用「JPG 无损重编码」）；当前模式不受支持时自动切到支持项。
        - 速度/质量权衡：随格式切换为 --effort / -m / -s / compress_level；
          JPG/BMP 无此参数置灰。
        - 质量：仅「有损」且该格式支持质量时可用（PNG/BMP 禁用）。
        - 高级参数：当前格式 schema 中，仅当前模式可用项可勾选；num_threads
          另受「启用高级参数」母开关与子项门控。
        """
        if getattr(self, "custom_cmd_check", None) is not None \
                and self.custom_cmd_check.isChecked():
            self._set_encoding_controls_disabled()
            return
        if not hasattr(self, "encode_mode_label"):
            return
        fmt = self._current_output_format()
        caps = self._current_format_caps()
        tmp_mode = self._current_encode_mode()
        # 条件显隐（与启用/禁用分离，自定义命令模式下也保持正确可见性）：
        # - JPG 无损重编码仅 JXL 输出显示；
        # - 不支持压缩级别调整的格式（JPG/BMP）直接隐藏压缩级别控件；
        # - 仅 WebP 显示「目标文件大小」模式，选中时质量条换成文件大小输入框。
        self.lossless_jpeg_radio.setVisible(fmt == "jxl")
        show_speed = bool((_SPEED_SPECS.get(fmt) or {}).get("min") is not None
                          and caps.get("speed"))
        self.effort_label.setVisible(show_speed)
        self.effort_combo.setVisible(show_speed)
        is_target_size = fmt == "webp" and tmp_mode == "target_size"
        self.target_size_radio.setVisible(fmt == "webp")
        # QLayout 不能 setVisible，逐个切换子控件；全部子控件隐藏后该行
        # sizeHint 归零，不留空行间距，也不改变质量条原有布局结构。
        # 冻结整窗绘制并「先隐藏、后显示」：否则切回有损/无损时，质量条先
        # 出现而目标文件大小行尚未收起，中间一帧会出现两行并存（质量条下方
        # 多出一空行）的闪烁。
        updates_were_enabled = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            if is_target_size:
                for _qw in (self.quality_label, self.quality_slider,
                            self.quality_spin):
                    _qw.setVisible(False)
                self.target_size_label.setVisible(True)
                self.target_size_spin.setVisible(True)
            else:
                self.target_size_label.setVisible(False)
                self.target_size_spin.setVisible(False)
                for _qw in (self.quality_label, self.quality_slider,
                            self.quality_spin):
                    _qw.setVisible(True)
        finally:
            if updates_were_enabled:
                self.setUpdatesEnabled(True)

        mode = tmp_mode
        if mode not in caps["modes"]:
            preferred = caps.get("preferred_mode", "lossy")
            radio = {"lossy": self.lossy_radio,
                     "lossless": self.lossless_radio,
                     "lossless_jpeg": self.lossless_jpeg_radio,
                     "target_size": self.target_size_radio}.get(preferred,
                                                                 self.lossy_radio)
            radios = (self.lossy_radio, self.lossless_radio,
                      self.lossless_jpeg_radio, self.target_size_radio)
            for r in radios:
                r.blockSignals(True)
            radio.setChecked(True)
            for r in radios:
                r.blockSignals(False)
            mode = preferred

        # 模式单选可用性
        self.encode_mode_label.setEnabled(True)
        self.lossy_radio.setEnabled("lossy" in caps["modes"])
        self.lossless_radio.setEnabled("lossless" in caps["modes"])
        self.lossless_jpeg_radio.setEnabled("lossless_jpeg" in caps["modes"])
        self.target_size_radio.setEnabled("target_size" in caps["modes"])

        # 速度/质量权衡（随格式自动切换为对应压缩级别控制参数）
        fmt = self._current_output_format()
        has_speed = self._refresh_speed_control()
        spec_modes = (_SPEED_SPECS.get(fmt) or {}).get("modes", ())
        # PNG 勾选 optimize 会强制 compress_level=9，压缩等级控件随之置灰。
        png_optimize_on = (fmt == "png"
                           and "optimize" in self._adv_widgets
                           and self._adv_widgets["optimize"][0].isChecked())
        speed_on = bool(has_speed and caps.get("speed") and mode in spec_modes
                        and not png_optimize_on)
        self.effort_combo.setEnabled(speed_on)
        self.effort_label.setEnabled(speed_on)
        speed_tip = (i18n.t("已启用 optimize：强制按 compress_level=9 编码，压缩等级设置不再生效。")
                     if png_optimize_on else "")
        self.effort_label.setToolTip(speed_tip)
        self.effort_combo.setToolTip(speed_tip)

        # 质量 / WebP 无损压缩强度（目标文件大小模式下整行隐藏）
        quality_on = self._refresh_quality_control(fmt, mode, caps)
        self.quality_slider.setEnabled(quality_on)
        self.quality_spin.setEnabled(quality_on)
        self.quality_label.setEnabled(quality_on)
        self.target_size_label.setEnabled(is_target_size)
        self.target_size_spin.setEnabled(is_target_size)

        # AVIF 位深（已收进高级参数面板，仅 AVIF 输出可用）
        if hasattr(self, "avif_depth_combo"):
            avif_on = fmt == "avif"
            self.avif_depth_label.setEnabled(avif_on)
            self.avif_depth_combo.setEnabled(avif_on)

        # 大一统元数据 / 颜色配置开关：不支持的格式自动禁用并说明。
        if hasattr(self, "keep_metadata_check"):
            meta_ok = bool(caps.get("metadata", True))
            self.keep_metadata_check.setEnabled(meta_ok)
            self.keep_metadata_check.setToolTip(
                i18n.t("勾选后尽量保留输入的 EXIF/XMP 等元数据；取消勾选则从输出剥离元数据。")
                if meta_ok else
                i18n.t("当前输出格式不支持保留 EXIF/XMP 元数据（如 BMP 不支持元数据）。"))
        if hasattr(self, "keep_icc_check"):
            icc_ok = bool(caps.get("icc", True))
            self.keep_icc_check.setEnabled(icc_ok)
            self.keep_icc_check.setToolTip(
                i18n.t("勾选后尽量保留输入的 ICC 颜色配置；取消勾选则剥离颜色配置"
                       "（按目标格式默认色彩空间解释）。")
                if icc_ok else
                i18n.t("当前输出格式不支持保留颜色配置（BMP 不存储 ICC）。"))

        # 高级参数（当前格式面板）
        for s in self._current_adv_schema():
            check, val_w, _ = self._adv_widgets[s["key"]]
            enabled = mode in s["modes"]
            if s["key"] == "num_threads":
                enabled = self._num_threads_enabled()
            check.setEnabled(enabled)
            if val_w is not None:
                val_w.setEnabled(enabled and check.isChecked())
        self.reset_adv_button.setEnabled(bool(self._current_adv_schema()))
        self._update_adv_summary()

    def _on_output_format_changed(self):
        """输出格式切换：恢复该格式可用模式、切换高级参数面板并刷新提示/预览。"""
        fmt = self._current_output_format()
        prev = getattr(self, "_last_output_fmt", None)
        if prev and prev != fmt:
            pmode = self._current_encode_mode()
            if pmode in _FORMAT_CAPS.get(prev, {}).get("modes", ()):
                self._fmt_mode_memory[prev] = pmode
        self._last_output_fmt = fmt
        caps = _FORMAT_CAPS.get(fmt, _FORMAT_CAPS["jxl"])
        desired = self._fmt_mode_memory.get(fmt, caps.get("preferred_mode", "lossy"))
        if desired not in caps["modes"]:
            desired = caps.get("preferred_mode", "lossy")
        if self._current_encode_mode() != desired:
            radio = {"lossy": self.lossy_radio,
                     "lossless": self.lossless_radio,
                     "lossless_jpeg": self.lossless_jpeg_radio,
                     "target_size": self.target_size_radio}[desired]
            radios = (self.lossy_radio, self.lossless_radio,
                      self.lossless_jpeg_radio, self.target_size_radio)
            for r in radios:
                r.blockSignals(True)
            radio.setChecked(True)
            for r in radios:
                r.blockSignals(False)
        self._switch_adv_panel(fmt)
        self._refresh_encoding_controls()
        self._update_format_hint()
        self._update_discard_checkbox_state()
        self._update_cmd_preview()
        self._save_jxl_output()

    def _on_encode_mode_changed(self):
        # 勾选『自定义命令』时编码参数已被整体置灰，不随编码模式变化重新启用。
        if self.custom_cmd_check.isChecked():
            self._set_encoding_controls_disabled()
            return
        self._refresh_encoding_controls()
        self._update_format_hint()
        if getattr(self, "_jxl_loading", False):
            return
        self._update_cmd_preview()
        self._save_jxl_output()

    # ------------------------------------------------------------------
    # Convert
    # ------------------------------------------------------------------
    def _scroll_log_to_bottom(self):
        """把状态页日志滚到最底部。

        每次开始新一批转换前调用：用户在上一批转换中向上翻看历史后，日志可视区
        会停在中段；不显式回到底部的话，新批次打出的分隔线与「开始转换」就看不见
        （``appendPlainText`` 只在光标原本贴底时才跟随滚动，不能可靠地复位）。
        """
        sb = self.log_edit.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def _on_convert(self):
        if not self.input_files:
            self.statusBar().showMessage(i18n.t("错误：请先在「输入」中添加文件"))
            self.log_edit.appendPlainText(i18n.t("错误：输入列表为空。"))
            return

        tools = converter.check_tools()
        if not tools["cjxl"] or not tools["djxl"]:
            missing = []
            if not tools["cjxl"]:
                missing.append("cjxl")
            if not tools["djxl"]:
                missing.append("djxl")
            msg = (
                i18n.t("未检测到 libjxl 命令行工具（%s），无法执行转换。\n\n"
                "请确认 libjxl 已正确安装，并将其所在目录加入系统的 PATH 环境变量，"
                "然后重新启动本程序。") % "、".join(missing)
            )
            self.statusBar().showMessage(i18n.t("错误：cjxl / djxl 未就绪"))
            self.log_edit.appendPlainText(
                i18n.t("错误：%s 未就绪，请确认 libjxl 已安装并加入 PATH。")
                % i18n.t(" 与 ").join(missing)
            )
            self._show_warning_centered(i18n.t("libjxl 未就绪"), msg)
            return

        actions = self._collect_actions()
        if actions and not processor.AVAILABLE:
            self.statusBar().showMessage(i18n.t("错误：Pillow 未安装，无法执行动作"))
            self.log_edit.appendPlainText(
                i18n.t("错误：未检测到 Pillow 库，无法执行图像处理动作。"
                "请用命令 `pip install Pillow` 安装后重试。")
            )
            return

        # Remember a valid custom output folder (typed or picked): record it into
        # the history dropdown and persist, so it's recalled next launch.
        if self.custom_folder_radio.isChecked():
            cf = self.custom_folder_edit.text().strip()
            if cf:
                self._add_folder_history(cf)
                self._save_output_settings()

        # Derive cjxl encode parameters from the output-tab controls. The three
        # modes are mutually exclusive: only 有损 uses --quality; 无损 forces
        # distance 0; JPG 无损重编码 adds --lossless_jpeg=1. Effort is shared.
        mode = self._current_encode_mode()
        _fmt_now = self._current_output_format()
        _speed_now = self._current_speed_value()
        effort = int(_speed_now) if (
            _fmt_now == "jxl" and _speed_now is not None) else 7
        quality = self.quality_spin.value()
        if mode in ("lossy", "target_size"):
            distance, quality_arg, lossless_jpeg = None, quality, False
        elif mode == "lossless":
            # WebP 无损的质量条实际是「无损压缩强度 (-q)」，须传给 cwebp；
            # 其余格式无损仍按 distance=0 / quality=None（JXL）或 100（回退）。
            distance = 0
            quality_arg = quality if _fmt_now == "webp" else None
            lossless_jpeg = False
        else:  # lossless_jpeg
            distance, quality_arg, lossless_jpeg = None, None, True

        # 收集高级参数（数据驱动）。distance 若被显式勾选，则覆盖 quality
        # （两者互斥：用 -d 距离时不再传 --quality）。
        adv = self._collect_advanced(mode)
        if _fmt_now == "jxl":
            # 容器开关始终显式传 --container=0/1（不再依赖 cjxl 默认值）。
            adv["container"] = self._current_jxl_container()
        dist_val = adv.pop("distance", None)
        if dist_val is not None:
            distance = dist_val
            quality_arg = None

        # 自定义命令：勾选时以用户编辑的命令替代自动拼装。命令必须包含
        # <输入> 与 <输出> 占位符（逐文件替换为真实路径），否则无法正确执行。
        custom_cmd = None
        if self.custom_cmd_check.isChecked():
            raw = self.cmd_edit.text().strip()
            if not raw:
                self.statusBar().showMessage(i18n.t("错误：自定义命令为空"))
                self.log_edit.appendPlainText(i18n.t("错误：自定义命令已勾选但内容为空。"))
                return
            has_in = "<输入>" in raw or "<input>" in raw
            has_out = "<输出>" in raw or "<output>" in raw
            if not has_in or not has_out:
                self._show_warning_centered(
                    i18n.t("自定义命令格式"),
                    i18n.t("自定义命令必须同时包含 <输入> 和 <输出> 占位符"
                    "（会被替换为每个文件的真实路径）。"),
                )
                return
            custom_cmd = raw

        # Build the job list on the UI thread (reads widget state safely),
        # then hand it to a worker thread so the GUI stays responsive.
        # In JPG 无损重编码 mode only JPG inputs are valid (cjxl's
        # --lossless_jpeg=1 re-encodes an actual JPEG bitstream); non-JPG
        # files are skipped and reported in the status log.
        jobs = []
        skipped = []
        skipped_jpg_nonrecon = []
        out_fmt = self._current_output_format()
        # jpeg_hard_skip 是「启用高级参数」的子项：母开关关闭时即便此前勾选过也不生效。
        jpeg_hard_skip = bool(
            getattr(self, "adv_threads_toggle", None)
            and self.adv_threads_toggle.isChecked()
            and getattr(self, "jpeg_hard_skip_check", None)
            and self.jpeg_hard_skip_check.isChecked()
        )
        for src in self.input_files:
            if mode == "lossless_jpeg" and not _is_jpeg(src):
                skipped.append(src)
                continue
            # JPEG 输出 + 非自定义命令：校验该 JXL 是否能比特级重建为原 JPG。
            # 可重建者由 djxl 比特级还原；不可重建者按开关决定是否跳过，
            # 不跳过则留入 jobs，由 cjpegli 重新编码（与其它输入一致）。
            if out_fmt == "jpg" and not custom_cmd and src.lower().endswith(".jxl"):
                if _jpeg_recon_action(src, jpeg_hard_skip) == "skip":
                    skipped_jpg_nonrecon.append(src)
                    continue
            out_path = self._build_output_path(src)
            out_is_jxl = out_path.lower().endswith(".jxl")
            jobs.append((src, out_path, out_is_jxl))

        # JPEG 输出 + 非自定义命令：若系统缺 jxlinfo，弹一次「建议安装」推荐框
        # （jxlinfo 头解析远快于回退的 djxl 全解码校验，缺失会拖慢批量校验）。
        if out_fmt == "jpg" and not custom_cmd:
            self._maybe_prompt_jxlinfo()

        # JPG 无损重编码模式：把被跳过的非 JPG 文件在状态中提示出来。
        if skipped:
            self.statusBar().showMessage(
                i18n.t("已跳过 %d 个非 JPG 文件（JPG 无损重编码仅处理 JPG）") % len(skipped)
            )
            self.log_edit.appendPlainText(
                i18n.t("提示：JPG 无损重编码模式仅支持 JPG 输入，以下 %d 个非 JPG 文件已跳过：")
                % len(skipped)
            )
            for s in skipped:
                self.log_edit.appendPlainText("    - %s" % s)
        # 严格模式跳过的不可重建 JXL：在状态中提示出来。
        if skipped_jpg_nonrecon:
            self.statusBar().showMessage(
                i18n.t("已跳过 %d 个无法无损重建的 JXL") % len(skipped_jpg_nonrecon)
            )
            self.log_edit.appendPlainText(
                i18n.t("提示：以下 %d 个 JXL 无法比特级重建为 JPG，"
                "已按「仅保留可无损重建的 JXL」跳过：") % len(skipped_jpg_nonrecon)
            )
            for s in skipped_jpg_nonrecon:
                self.log_edit.appendPlainText("    - %s" % s)
        # 输出文件已存在时的冲突策略（替换/询问/跳过/重命名）：在主线程预处理，
        # 不在 worker 线程弹窗。「替换」即 cjxl/djxl 默认覆盖，原样保留 jobs。
        jobs, skipped_exist, exist_cancelled = self._resolve_existing_outputs(jobs)
        if exist_cancelled:
            self.statusBar().showMessage(i18n.t("已取消转换"))
            self.log_edit.appendPlainText(
                i18n.t("已取消转换（用户在「文件已存在」冲突询问中选择了取消）。")
            )
            return
        if skipped_exist:
            self.log_edit.appendPlainText(
                i18n.t("提示：以下 %d 个输出文件已存在且策略为「跳过」，已跳过：")
                % len(skipped_exist)
            )
            for s in skipped_exist:
                self.log_edit.appendPlainText("    - %s" % s)
        if not jobs:
            self.statusBar().showMessage(i18n.t("没有可处理的文件，转换未开始"))
            self.log_edit.appendPlainText(
                i18n.t("错误：当前没有可处理的文件，转换未开始。")
            )
            return

        # 策略 A：高位深图像挂动作但当前环境/格式无法保位深时，整批只弹一次确认框，
        # 由用户决定是否降采样到 8-bit（不逐文件弹窗打断批次；确认后仍会逐文件记警告）。
        if actions and not custom_cmd:
            _unpreservable_hi = pipeline.unsaveable_high_depth_count(
                jobs, avif_depth=self._current_avif_depth())
            if _unpreservable_hi:
                box = QMessageBox(self)
                box.setIcon(QMessageBox.Question)
                box.setWindowTitle(i18n.t("高位深图像处理确认"))
                box.setText(
                    i18n.t("检测到 %d 张高位深图像，当前环境或目标输出格式无法保持其高位深"
                           "（可能未安装 numpy、源格式不支持无损高位深读取，或目标格式仅支持 8-bit）。\n\n"
                           "继续转换将把这部分图像降采样到 8-bit 后再处理，高位深（HDR）数据不可逆丢失。\n\n"
                           "是否继续？") % _unpreservable_hi
                )
                b_ok = box.addButton(i18n.t("继续（降采样至 8-bit）"), QMessageBox.AcceptRole)
                b_cancel = box.addButton(i18n.t("取消"), QMessageBox.RejectRole)
                box.setDefaultButton(b_cancel)
                box.setStandardButtons(QMessageBox.NoButton)
                box.exec()
                if box.clickedButton() is not b_ok:
                    self.statusBar().showMessage(i18n.t("已取消转换"))
                    self.log_edit.appendPlainText(
                        i18n.t("已取消转换（用户选择不将高位深图像降采样处理）。")
                    )
                    return

        # Disconnect any stale worker and prepare a fresh one.
        if self._convert_worker is not None:
            try:
                self._convert_worker.deleteLater()
            except Exception:
                pass
            self._convert_worker = None

        self.convert_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.stop_button.setText(i18n.t("停止"))
        self._lock_ui_for_convert()
        self._stop_requested = False
        # Jump to the 状态 tab so the user can watch progress live.
        self.tabs.setCurrentWidget(self.status_tab)
        # 新批次开始：日志先回到底部，避免停在上一批的历史位置。
        self._scroll_log_to_bottom()
        self._convert_worker = ConvertWorker(
            jobs, actions, effort, distance, quality_arg, lossless_jpeg,
            **self._build_convert_worker_kwargs(
                cpu_priority=self.cpu_priority_combo.currentData(),
                advanced=adv,
                custom_cmd=custom_cmd,
                cpu_cores=self.cpu_cores_combo.currentData(),
                out_fmt=out_fmt,
            )
        )
        self._convert_worker.log_signal.connect(self.log_edit.appendPlainText)
        self._convert_worker.status_signal.connect(self.statusBar().showMessage)
        self._convert_worker.finished_signal.connect(self._on_convert_finished)
        self._convert_worker.progress_signal.connect(self._on_progress_update)
        # 重置进度条与文案，并记录起点用于预计剩余时间
        self.progress_bar.setMaximum(max(1, len(jobs)))
        self.progress_bar.setValue(0)
        self.progress_label.setText(i18n.t("当前进度：0 / %d 文件") % len(jobs))
        self.eta_label.setText(i18n.t("预计剩余：--"))
        self._convert_start_time = time.time()
        self._convert_worker.start()

    def _build_convert_worker_kwargs(self, cpu_priority, advanced, custom_cmd,
                                     cpu_cores, out_fmt):
        """UI 勾选态 → :class:`ConvertWorker` 构造参数的**唯一出口**。

        抽成方法而不是内联在 ``_start_conversion`` 里，是为了让「多勾选态组合 →
        worker 参数」这条链路可被直接断言：worker 内的调度开关（如
        ``_flat_pool_enabled``）依赖若干 UI 勾选态的合取，一旦这里取错某个开关，
        表现就是「界面上明明勾了、跑起来却不生效」（见 ``adv_threads_enabled``
        的取值说明）。测试 ``tools/test_disable_dual_queue.py`` 依赖本方法。
        """
        return {
            "priority": cpu_priority,
            "advanced": advanced,
            "custom_cmd": custom_cmd,
            "cpu_cores": cpu_cores,
            # 注意：这里取的是「启用高级参数」**母开关**，不是子项
            # 「手动设置每文件线程数」。worker 把本参数当作「高级参数已启用」的
            # 前提判断（见 ConvertWorker._flat_pool_enabled），若误取子项勾选态，
            # 用户只勾「停用大图双队列」而不勾「手动设置每文件线程数」时会静默失效。
            "adv_threads_enabled": self.adv_threads_toggle.isChecked(),
            # 高级参数子项「停用大图双队列」：同样以母开关开启为前提。
            "adv_disable_dual_queue": bool(
                self.adv_threads_toggle.isChecked()
                and self.adv_disable_dual_queue_toggle.isChecked()
            ),
            "flat_pool_cap": int(
                self.adv_flat_pool_cap_combo.currentData()
                or DEFAULT_FLAT_POOL_CAP
            ),
            # 解码侧线程控制是「启用高级参数」的子项：母开关关闭时即便此前勾选过也不生效。
            "decode_threads_enabled": bool(
                self.adv_threads_toggle.isChecked()
                and getattr(self, "decode_threads_check", None) is not None
                and self.decode_threads_check.isChecked()
            ),
            "out_fmt": out_fmt,
            "avif_depth": self._current_avif_depth(),
            "delete_original": self.delete_original_check.isChecked(),
            "discard_if_larger": self.discard_if_larger_check.isChecked(),
            "keep_metadata": self.keep_metadata_check.isChecked(),
            "keep_icc": self.keep_icc_check.isChecked(),
            "preserve_ctime": self.preserve_ctime_check.isChecked(),
            "preserve_mtime": self.preserve_mtime_check.isChecked(),
        }

    def _maybe_prompt_jxlinfo(self):
        """JPEG 输出 + 非自定义命令时，若系统未安装 jxlinfo，弹窗推荐安装
        （jxlinfo 仅解析文件头，远快于回退的 djxl 全量解码校验；缺失会拖慢大批量
        转换前的重建可行性校验）。提供「不再提示」复选框，勾选后本次会话不再弹。"""
        if converter.find_jxlinfo() is not None:
            return
        if getattr(self, "_jxlinfo_remind_suppressed", False):
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle(i18n.t("建议安装 jxlinfo"))
        box.setText(
            i18n.t("检测到当前系统未安装 jxlinfo（libjxl 工具集的一部分）。\n\n"
            "在「JPEG 输出」模式下，本程序需要逐个判断 JXL 是否可比特级重建为原 JPG。"
            "有 jxlinfo 时仅解析文件头（毫秒级）；未安装则回退到 djxl 全量解码校验，"
            "大批量转换时会明显变慢。\n\n"
            "建议前往 libjxl 发布页安装 jxlinfo 并加入 PATH，可显著提升校验性能。"
            "（不影响功能，仅影响速度。）")
        )
        box.setStandardButtons(QMessageBox.Ok)
        cb = QCheckBox(i18n.t("不再提示"))
        box.setCheckBox(cb)
        box.exec()
        if cb.isChecked():
            self._jxlinfo_remind_suppressed = True

    def _on_convert_finished(self):
        worker = self._convert_worker
        stopped = self._stop_requested
        now = time.time()
        log = self.log_edit.appendPlainText

        # 汇总块
        log("")
        log(i18n.t("已输入文件： %d") % worker._stat_processed)
        log(i18n.t("已输出文件： %d") % worker._stat_ok)
        log(i18n.t("错误： %d") % worker._stat_err)
        log("")
        log(i18n.t("输入文件总大小： %s") % _format_bytes(worker._stat_in_bytes))
        log(i18n.t("输出文件总大小： %s") % _format_bytes(worker._stat_out_bytes))
        if worker._stat_in_bytes > 0:
            ratio = (worker._stat_out_bytes - worker._stat_in_bytes) \
                / worker._stat_in_bytes * 100.0
            log(i18n.t("文件大小比例： %s") % ("%+d%%" % round(ratio)))
        else:
            log(i18n.t("文件大小比例： --"))
        log("")
        duration = now - worker._stat_started
        if duration < 1:
            log(i18n.t("总持续时间： 不到 1 秒"))
        else:
            total = int(round(duration))
            if total < 60:
                log(i18n.t("总持续时间： %d 秒") % total)
            else:
                days = total // 86400
                h = (total % 86400) // 3600
                m = (total % 3600) // 60
                s = total % 60
                if days > 0:
                    log(i18n.t("总持续时间： %d 天 %d 时 %d 分 %d 秒")
                        % (days, h, m, s))
                elif h > 0:
                    log(i18n.t("总持续时间： %d 时 %d 分 %d 秒") % (h, m, s))
                else:
                    log(i18n.t("总持续时间： %d 分 %d 秒") % (m, s))
        log("")
        if stopped:
            log("转换停止：" + _format_datetime(now))
            self.statusBar().showMessage(i18n.t("转换已停止"))
            self._stop_requested = False
        else:
            log(i18n.t("转换完成：") + _format_datetime(now))
            self.statusBar().showMessage(
                i18n.t("转换完成：%d 个文件") % worker._stat_ok
            )
        log("")

        # 删除原文件：将本批「成功转换」的源文件移入回收站（非永久删除）。
        # 失败的文件不会进入 _ok_sources，故不会被删除。逐文件容错：单个失败
        # 不影响其余，并在日志中提示保留原因。
        # 仅在本批正常完成（未点「停止」）时执行：用户中途中止时保留全部原文件，
        # 避免「中止却丢失已转换原文件」的意外数据损失，可安全地重新运行。
        ok_sources = getattr(worker, "_ok_sources", None)
        if ok_sources and not stopped:
            n_del = 0
            for src in ok_sources:
                try:
                    _move_to_recycle_bin(src)
                    n_del += 1
                except Exception as exc:
                    log(i18n.t("删除原文件失败（已保留）：%s —— %s") % (src, exc))
            if n_del:
                log(i18n.t("已将 %d 个成功转换的原文件移入回收站。") % n_del)
            if n_del < len(ok_sources):
                log(i18n.t("注意：%d 个原文件因删除失败而保留。") % (len(ok_sources) - n_del))
            log("")

        # 「转换完毕之后」的后处理动作（4 个独立开关，由 _save_jxl_output 持久化）：
        # 仅在正常完成（未点「停止」）时执行——与「删除原文件」同一判定，避免
        # 中止时意外清空输入列表或自动退出。执行顺序刻意安排为
        # 打开资源管理器 -> 清除输入文件 -> 提示音 -> 退出，保证「退出」永远最后，
        # 且「打开资源管理器」需要的输出目录在「清除输入文件」清空前就已算出。
        if not stopped:
            self._run_post_convert_actions()

        # 进度条收尾：停在已处理数（正常完成=总数，中止=部分），清除预计剩余。
        self.progress_bar.setValue(worker._stat_processed)
        self.eta_label.setText(i18n.t("预计剩余：--"))

        self.convert_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.stop_button.setText(i18n.t("停止"))
        self._unlock_ui_after_convert()
        if worker is not None:
            worker.deleteLater()
            self._convert_worker = None

    def _run_post_convert_actions(self):
        """转换正常完成后执行的「转换完毕之后」后处理动作。

        4 个开关各自独立、由 _save_jxl_output 持久化。顺序固定为
        打开资源管理器 -> 清除输入文件 -> 提示音 -> 退出：
        - 打开资源管理器依赖输入文件路径推导输出目录，必须先于「清除输入文件」，
          否则输入列表被清空后将无法定位输出文件夹；
        - 退出放最后，确保前三个动作（尤其是 explorer / beep）都已触发。
        任意一步失败都不应阻断其余步骤，故各步独立 try 容错。
        """
        # 1) 打开资源管理器：定位输出目录（可能多个，取最近公共祖先），统一打开。
        if self.open_explorer_check.isChecked():
            try:
                self._open_output_in_explorer()
            except Exception as exc:  # 打开文件夹失败不应中断其余动作
                self.log_edit.appendPlainText(
                    i18n.t("打开资源管理器失败：%s") % exc
                )

        # 2) 清除「输入」文件（仅清空列表，不删除磁盘原始文件）。
        if self.clear_input_check.isChecked():
            try:
                self._on_clear_inputs()
            except Exception as exc:
                self.log_edit.appendPlainText(
                    i18n.t("清除输入列表失败：%s") % exc
                )

        # 3) 过程结束时发出提示音。
        if self.beep_check.isChecked():
            try:
                QApplication.beep()
            except Exception as exc:
                self.log_edit.appendPlainText(
                    i18n.t("播放提示音失败：%s") % exc
                )

        # 4) 转换完毕之后退出：必须最后执行。
        if self.exit_after_check.isChecked():
            try:
                QApplication.quit()
            except Exception as exc:
                self.log_edit.appendPlainText(
                    i18n.t("自动退出失败：%s") % exc
                )

    def _open_output_in_explorer(self):
        """根据当前输入文件推导输出目录，并在资源管理器中打开。

        输出目录由各源文件经 _build_output_path 推算后取 dirname 得到；
        多个（如开启「保留文件夹结构」散布到不同子目录）时取它们的
        最近公共祖先（commonpath），让窗口落在用户最可能关心的根目录。
        某个目录不存在（尚未实际写出）时跳过该目录，但只要有一个有效即打开。
        """
        dirs = set()
        for src in self.input_files:
            out = self._build_output_path(src)
            d = os.path.dirname(out)
            if d:
                dirs.add(d)
        dirs = [d for d in dirs if os.path.isdir(d)]
        if not dirs:
            return
        if len(dirs) == 1:
            target = dirs[0]
        else:
            try:
                target = os.path.commonpath(dirs)
            except ValueError:
                # 跨盘符等情况无法取公共祖先时，退回首个目录。
                target = sorted(dirs)[0]
        if target and os.path.isdir(target):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _on_progress_update(self, processed, total):
        """Update the progress bar, current count, and ETA from worker progress."""
        if total <= 0:
            return
        self.progress_bar.setMaximum(total)
        self.progress_bar.setValue(processed)
        self.progress_label.setText(
            i18n.t("当前进度：%d / %d 文件") % (processed, total)
        )
        start = getattr(self, "_convert_start_time", None)
        elapsed = time.time() - start if start else 0.0
        if processed > 0 and elapsed > 0:
            avg_per_file = elapsed / processed
            remaining = total - processed
            eta = avg_per_file * remaining
            self.eta_label.setText(i18n.t("预计剩余：%s") % _format_duration(eta))
        else:
            self.eta_label.setText(i18n.t("预计剩余：--"))

    def _on_convert_stop(self):
        if self._convert_worker is None or not self._convert_worker.isRunning():
            return
        # 第一段：点「停止」= 优雅停止——不再派发新文件，当前在跑的图自然跑完。
        # 按钮变为「强制停止」并保持可点击；此时并不杀进程。
        if not self._stop_requested:
            self._stop_requested = True
            self._convert_worker.request_stop()
            self.stop_button.setText(i18n.t("强制停止"))
            self.log_edit.appendPlainText(
                i18n.t("正在停止……（当前文件处理完毕后中止；如需立即结束进程请点「强制停止」）")
            )
            return
        # 第二段：用户在优雅停止期间再点「强制停止」——立即杀掉在途进程。
        self.stop_button.setEnabled(False)
        self.log_edit.appendPlainText(i18n.t("正在强制停止……（立即结束当前进程）"))
        self._convert_worker.request_force_stop()

    def _current_output_format(self):
        """返回输出格式键：jxl / png / jpg / webp / avif / bmp（按下拉文本判断）。"""
        lower = self.format_combo.currentText().lower()
        if "webp" in lower:
            return "webp"
        if "avif" in lower:
            return "avif"
        if "bmp" in lower:
            return "bmp"
        if "jpg" in lower:
            return "jpg"
        if "png" in lower:
            return "png"
        return "jxl"

    def _current_avif_depth(self):
        """当前选定的 AVIF 输出位深（8 / 10 / 12）。"""
        combo = getattr(self, "avif_depth_combo", None)
        if combo is None:
            return 8
        txt = combo.currentText()
        for d in (8, 10, 12):
            if txt.startswith(str(d)):
                return d
        return 8

    def _update_format_hint(self):
        """切换输出格式/编码模式时刷新格式右侧提示（JPG 说明 / AVIF 无损警告）。"""
        fmt = self._current_output_format()
        self.format_hint_label.setVisible(fmt == "jpg")
        avif_lossless = (
            fmt == "avif" and self._current_encode_mode() == "lossless")
        if hasattr(self, "avif_lossless_hint_label"):
            self.avif_lossless_hint_label.setVisible(avif_lossless)

    def _build_output_path(self, src):
        base, _ = os.path.splitext(src)
        out_ext = {
            "jxl": ".jxl", "png": ".png", "jpg": ".jpg",
            "webp": ".webp", "avif": ".avif", "bmp": ".bmp",
        }.get(self._current_output_format(), ".jxl")

        # 保留原始扩展名（高级参数，默认关闭）：开启后输出文件沿用输入的扩展名，
        # 而非按输出格式推导（如 .jxl/.png/.jpg）。输入无扩展名时回退到格式推导值。
        if getattr(self, "preserve_ext_check", None) and self.preserve_ext_check.isChecked():
            src_ext = os.path.splitext(src)[1].lower()
            if src_ext:
                out_ext = src_ext

        if self.custom_folder_radio.isChecked():
            folder = self.custom_folder_edit.text().strip()
            if folder:
                # 手动输入或选择的目标文件夹可能尚不存在：自动创建之，
                # 否则 os.path.isdir 为 False 会静默回退到原文件夹，
                # 表现为「手动输入自定义文件夹路径无效」。空路径才回退源目录。
                try:
                    os.makedirs(folder, exist_ok=True)
                except OSError:
                    pass
                if getattr(self, "structure_check", None) and self.structure_check.isChecked():
                    # 保留文件夹结构：按源文件相对「根」的子路径，镜像到自定义文件夹下。
                    root = self.input_roots.get(src)
                    if not root:
                        root = os.path.dirname(src)
                    # 保留上级目录：根上移一级，使被添加文件夹本身成为输出下的顶层段。
                    if getattr(self, "parent_check", None) and self.parent_check.isChecked():
                        parent = os.path.dirname(root)
                        if parent and parent != root:
                            root = parent
                    src_dir = os.path.dirname(src)
                    try:
                        rel = os.path.relpath(src_dir, root)
                    except ValueError:
                        rel = ""  # 跨盘符等无法取相对路径时退化为拍平
                    if rel in ("", "."):
                        out_dir = folder
                    else:
                        out_dir = os.path.join(folder, rel)
                    try:
                        os.makedirs(out_dir, exist_ok=True)
                    except OSError:
                        pass  # 目录创建失败时在编码阶段报错，此处不中断
                    base = os.path.join(out_dir, os.path.splitext(os.path.basename(src))[0])
                else:
                    base = os.path.join(folder, os.path.splitext(os.path.basename(src))[0])

        if self.add_suffix_radio.isChecked():
            suffix = self.suffix_edit.text().strip()
            if suffix:
                base = base + suffix

        return base + out_ext

    # ------------------------------------------------------------------
    # 输出文件已存在时的冲突策略（替换 / 询问 / 跳过 / 重命名）
    # ------------------------------------------------------------------
    def _resolve_existing_outputs(self, jobs):
        """按「当输出文件已经存在时」策略预处理 job 列表。

        在主线程执行（不进入 worker 线程弹窗）。返回
        ``(已解析 jobs, 被跳过的输出路径列表, 是否用户取消全部)``。

        - 替换：cjxl/djxl 默认即覆盖已存在文件，原样返回 jobs，无需额外处理；
        - 跳过：输出已存在则移出 jobs（不调用编码），记入 skipped；
        - 重命名：输出已存在则改写为 ``name (1).ext`` 等首个不冲突路径；
        - 询问：对首个冲突文件逐个弹窗，用户可选
          全部替换 / 替换 / 跳过 / 重命名 / 取消全部。选择「全部替换」后，
          本批次剩余冲突文件不再弹窗，统一按「替换」处理。
        """
        # 每批次重新初始化「全部替换」标志，避免跨批次沿用。
        self._replace_all_pending = False
        # 取 userData（英文稳定 ID）而非显示文本 —— 下面的分支判断全靠它。
        # 兜底认历史脏值（未走迁移的中文旧 ID / 某语言的显示名）；仍认不出就按
        # 默认策略（替换）处理，宁可显式走默认，也不要把未知字符串当成分支命中。
        on_exist = (_on_exist_id(self.on_exist_combo.currentData())
                    or _on_exist_id(self.on_exist_combo.currentText())
                    or DEFAULT_ON_EXIST)
        if on_exist == "overwrite":
            return jobs, [], False
        resolved, skipped, cancelled = [], [], False
        for src, out_path, out_is_jxl in jobs:
            if not os.path.exists(out_path):
                resolved.append((src, out_path, out_is_jxl))
                continue
            if on_exist == "skip":
                skipped.append(out_path)
            elif on_exist == "rename":
                resolved.append((src, self._uniquify_path(out_path), out_is_jxl))
            elif on_exist == "ask":
                if getattr(self, "_replace_all_pending", False):
                    resolved.append((src, out_path, out_is_jxl))
                    continue
                choice = self._ask_on_exist(out_path)
                if choice == "replace":
                    resolved.append((src, out_path, out_is_jxl))
                elif choice == "replace_all":
                    self._replace_all_pending = True
                    resolved.append((src, out_path, out_is_jxl))
                elif choice == "skip":
                    skipped.append(out_path)
                elif choice == "rename":
                    resolved.append((src, self._uniquify_path(out_path), out_is_jxl))
                else:  # cancel
                    cancelled = True
                    break
        return resolved, skipped, cancelled

    def _uniquify_path(self, path):
        """若 ``path`` 已存在，返回 ``base (1).ext`` 形式、首个尚未存在的路径。"""
        if not os.path.exists(path):
            return path
        base, ext = os.path.splitext(path)
        i = 1
        while True:
            cand = "%s (%d)%s" % (base, i, ext)
            if not os.path.exists(cand):
                return cand
            i += 1

    def _ask_on_exist(self, out_path):
        """输出文件已存在且策略为「询问」时，弹窗让用户决定单个文件的处理方式。

        返回 ``"replace"`` / ``"skip"`` / ``"rename"`` / ``"cancel"``。
        """
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(i18n.t("输出文件已存在"))
        box.setText(i18n.t("输出文件已存在：\n%s\n\n如何处理该文件？") % out_path)
        b_replace_all = box.addButton(i18n.t("全部替换"), QMessageBox.AcceptRole)
        b_replace = box.addButton(i18n.t("替换"), QMessageBox.AcceptRole)
        b_skip = box.addButton(i18n.t("跳过"), QMessageBox.RejectRole)
        b_rename = box.addButton(i18n.t("重命名"), QMessageBox.ActionRole)
        b_cancel = box.addButton(i18n.t("取消全部"), QMessageBox.DestructiveRole)
        # 清空标准按钮，避免额外 OK/Cancel 与自定义按钮叠加。
        box.setStandardButtons(QMessageBox.NoButton)
        box.exec()
        clicked = box.clickedButton()
        if clicked == b_replace_all:
            return "replace_all"
        if clicked == b_replace:
            return "replace"
        if clicked == b_skip:
            return "skip"
        if clicked == b_rename:
            return "rename"
        return "cancel"


    # ------------------------------------------------------------------
    # Environment detection (written into the 状态 tab log)
    # ------------------------------------------------------------------
    def _refresh_environment(self):
        os_id = converter.detect_os()
        tools = converter.check_tools()
        cjxl_state = i18n.t("已找到") if tools["cjxl"] else i18n.t("未找到")
        djxl_state = i18n.t("已找到") if tools["djxl"] else i18n.t("未找到")
        self.log_edit.appendPlainText(
            i18n.t("检测到操作系统：%s | cjxl：%s | djxl：%s")
            % (os_id, cjxl_state, djxl_state)
        )
        if tools["cjxl"]:
            version = converter.get_cjxl_version()
            if version:
                self.log_edit.appendPlainText(version)
        if not tools["cjxl"] or not tools["djxl"]:
            self.statusBar().showMessage(i18n.t("提示：cjxl / djxl 未完全就绪"))
        else:
            self.statusBar().showMessage(i18n.t("环境就绪：cjxl 与 djxl 均可用"))


class CalibrateWorker(QThread):
    """在后台线程运行大图像素地板校准，避免阻塞 UI。

    进度通过 status_signal（状态栏）与 log_signal（状态标签页日志）回流；
    done_signal 携带校准结果（int 像素地板 或 None）。
    """

    log_signal = Signal(str)
    status_signal = Signal(str)
    done_signal = Signal(object)

    def __init__(self, effort=7, runs=3, max_mp=64, parent=None):
        super().__init__(parent)
        self.effort = effort
        self.runs = runs
        self.max_mp = max_mp
        self._abort = False

    def run(self):
        def progress_cb(msg):
            if self._abort:
                return
            self.status_signal.emit(msg)

        def log_cb(line):
            if self._abort:
                return
            self.log_signal.emit(line)

        floor_px = calibrate.run_calibration(
            progress_cb=progress_cb,
            log_cb=log_cb,
            effort=self.effort,
            runs=self.runs,
            max_mp=self.max_mp,
        )
        if floor_px is not None:
            # 按当前完整电源状态记录阈值（同时写通用键、状态专属复合键、兼容方案键），
            # 并记下 CPU 指纹，以便切换计划/插拔电/模式自动套用、或换硬件时丢弃旧数据。
            try:
                state = power.get_power_state()
                calibrate.write_cpu_signature(power.cpu_signature())
            except Exception:
                state = (None, None, None)
            calibrate.write_floor_px(
                floor_px, scheme=state[0], ac=state[1], mode=state[2])
        self.done_signal.emit(floor_px)


class ConvertWorker(QThread):
    """Run the cjxl/djxl conversion loop off the UI thread.

    The job list (``(src, out_path, out_is_jxl)`` tuples) and the action list
    are built on the UI thread and passed in, so this worker never touches any
    Qt widget. Progress, logs and completion are reported back via signals.
    """

    log_signal = Signal(str)
    status_signal = Signal(str)
    finished_signal = Signal()
    progress_signal = Signal(int, int)  # (已处理文件数, 总文件数)

    def __init__(self, jobs, actions, effort=7, distance=None,
                 quality=None, lossless_jpeg=False,
                 priority=converter.DEFAULT_PRIORITY, advanced=None,
                 custom_cmd=None, cpu_cores="auto", adv_threads_enabled=False,
                 adv_disable_dual_queue=False, flat_pool_cap=DEFAULT_FLAT_POOL_CAP,
                 decode_threads_enabled=False,
             out_fmt="jxl", discard_if_larger=False,
             delete_original=False, avif_depth=8,
             preserve_ctime=False, preserve_mtime=False,
             keep_metadata=True, keep_icc=True,
             high_depth_policy=pipeline.DEFAULT_HIGH_DEPTH_POLICY):
        super().__init__()
        self.jobs = jobs
        self.actions = actions  # possibly empty list
        self.effort = effort
        self.distance = distance
        self.quality = quality
        self.lossless_jpeg = lossless_jpeg
        self.priority = priority
        # 高级参数 dict（来自 UI _collect_advanced）；键名与 converter.encode 一致，
        # 由 _encode_kwargs 直接展开并覆盖同名基础参数（例如显式 -d 距离）。
        self.advanced = advanced or {}
        # 自定义命令：若提供，逐文件执行该命令（<输入>/<输出> 占位符替换），
        # 取代自动拼装的 cjxl 调用。None 表示不使用自定义命令。
        self.custom_cmd = custom_cmd
        # CPU 核心使用数：int（用户选定）或 "auto"（本机逻辑核心数）。决定并行度。
        self.cpu_cores = cpu_cores
        # 是否启用高级参数手动设置每文件线程数（--num_threads）。
        self.adv_threads_enabled = adv_threads_enabled
        # 是否停用大图双队列（高级参数子项「停用大图双队列」，需母开关同时开启）。
        # 启用后整批进一个并行池，不再按像素数区分大图 / 小图。
        self.adv_disable_dual_queue = adv_disable_dual_queue
        # 停用双队列时的并行进程上限（见 DEFAULT_FLAT_POOL_CAP 处说明）。
        self.flat_pool_cap = flat_pool_cap
        # 解码侧线程控制：默认关闭（djxl 自己吃满核心最快，见 _decode_kwargs 说明）。
        self.decode_threads_enabled = decode_threads_enabled
        # 输出格式键（jxl / png / jpg），供 _encode_tag 在解码/重建路径下
        # 返回正确的重建标签，避免误用 JXL 编码标签（如 [VarDCT, q90]）。
        self._out_fmt = out_fmt
        # AVIF 输出位深（8/10/12；仅 out_fmt == "avif" 时生效）。
        self.avif_depth = avif_depth
        # 删除原文件：勾选时，成功转换的源文件在批处理结束后由主线程移入回收站。
        self.delete_original = delete_original
        # 编码结果更大时丢弃输出（保留原文件）：对所有输出格式生效。
        self.discard_if_larger = discard_if_larger
        # 保持时间戳：成功转换后是否把输出文件的时间属性还原为与原文件一致。
        self.preserve_ctime = preserve_ctime
        self.preserve_mtime = preserve_mtime
        # 大一统元数据 / 颜色配置开关（对所有输出格式生效，不支持的格式由 pipeline 忽略）。
        self.keep_metadata = keep_metadata
        self.keep_icc = keep_icc
        # 高位深策略：preserve=优先走 16bit 保位深链（不可保深时按策略 A 降位并警告）
        self.high_depth_policy = high_depth_policy
        # 收集「成功转换」的源文件路径，供主线程在转换结束后移入回收站。
        # 仅当 delete_original 为真且该文件成功（ok）才入列；失败的不入列。
        self._ok_sources = []
        # 由 _resolve_concurrency 在 run() 开头计算；_encode_kwargs 用它统一覆盖
        # 高级参数里的 num_threads，避免与文件级并行叠加导致超订。
        self._per_file_threads = None
        self._total = 0
        self._stopped = False
        # 大图像素地板：优先读 QSettings 校准值（tools/calibrate_floor.py 写入），
        # 否则回退到按 CPU 核数的启发式估计。分类时用于「绝对值」闸门。
        self.big_image_floor_px = read_big_image_floor_px(self._effective_cores())

    def _target_opts(self):
        """非 JXL 目标编码器（JPEGLI/WebP/AVIF/BMP）所需参数。

        ``lossless`` 由 UI 的「无损」模式（distance == 0）或 JPG 无损重编码模式
        （lossless_jpeg）推断；``quality`` 在无损模式下取 100（供 JPEGLI/回退用）。
        """
        lossless = (self.distance == 0) or bool(self.lossless_jpeg)
        if self.quality is not None:
            q = int(self.quality)
        else:
            q = 100 if lossless else 90
        return {
            "quality": q,
            "lossless": lossless,
            "avif_depth": int(getattr(self, "avif_depth", 8) or 8),
            "priority": self.priority,
            "num_threads": getattr(self, "_per_file_threads", None),
            # 非 JXL 目标的高级参数（键名与对应后端 build_args 参数一致）；
            # JXL 目标的参数已由 _encode_kwargs 透传，无需重复。
            "advanced": dict(self.advanced) if getattr(self, "_out_fmt", "jxl") != "jxl" else {},
            "keep_metadata": bool(getattr(self, "keep_metadata", True)),
            "keep_icc": bool(getattr(self, "keep_icc", True)),
        }

    def _encode_kwargs(self):
        """Encode keyword arguments shared by every cjxl invocation."""
        kw = {
            "effort": self.effort,
            "distance": self.distance,
            "quality": self.quality,
            "lossless_jpeg": self.lossless_jpeg,
            "priority": self.priority,
        }
        kw.update(self.advanced)
        # 并行池统一控制每文件线程数：覆盖高级参数里的 num_threads（若存在），
        # 防止与文件级并行叠加导致 CPU 超订。单文件时这里会设为全部核心。
        if getattr(self, "_per_file_threads", None) is not None:
            kw["num_threads"] = self._per_file_threads
        return kw

    def _decode_kwargs(self):
        """djxl 解码用的关键字参数（与 :meth:`_encode_kwargs` 对应）。

        ``--num_threads`` **默认不传**（``decode_threads_enabled=False``），让 djxl
        自己按机器决定、吃满核心——20 核机上实测：解码的线程收益远小于编码
        （满核 vs 单线程约 1.2x，编码是 2.3x），多文件并发时限制解码线程反而
        慢 7%~13%。所以它做成设置页开关而非常驻行为。

        开启后取当前阶段的每文件线程预算 ``_per_file_threads``（与 cjxl 编码同一
        口径），使「CPU 核心使用数」在解码路径同样生效，代价是上述的速度损失。
        """
        kw = {"priority": self.priority}
        if self.decode_threads_enabled:
            per_file = getattr(self, "_per_file_threads", None)
            # 排除 bool（int 子类）+ 未计算（None）的情形，避免拼出非法参数。
            if isinstance(per_file, int) and not isinstance(per_file, bool):
                kw["num_threads"] = per_file
        return kw

    def _resolve_concurrency(self, n_jobs):
        """把「CPU 核心使用数」解析为 (cores, per_file_threads, pool_size)。

        - 多文件：同时跑 pool_size 个 cjxl 进程；每个进程 --num_threads=1（或
          高级开关打开时为用户设定值），总核占用 ≈ 设定核心数，不会超订。
        - 单文件：不开多进程，直接把全部核心交给这一个 cjxl（--num_threads=cores），
          否则单文件只用 1 核太浪费。

        高级参数里显式设定 --num_threads 时（见 :func:`_adv_num_threads`），
        单文件一律照用；多文件按档位收缩进程数：
          * ``-1``（工具自己决定，会吃满核心）-> pool_size=1，只能串行；
          * ``0``（禁用多线程）-> 进程不占线程预算，开满 min(n_jobs, cores)；
          * ``N>=1`` -> pool_size = min(n_jobs, cores // N)。
        """
        cores = self.cpu_cores
        if not isinstance(cores, int) or cores < 1:
            cores = os.cpu_count() or 1
        adv_num = _adv_num_threads(self.adv_threads_enabled, self.advanced)
        if n_jobs <= 1:
            per_file = adv_num if adv_num is not None else cores
            pool_size = 1
        else:
            per_file = adv_num if adv_num is not None else 1
            if per_file == -1:
                pool_size = 1
            elif per_file == 0:
                pool_size = min(n_jobs, cores)
            else:
                pool_size = max(1, min(n_jobs, cores // per_file))
        return cores, per_file, pool_size

    def _big_threads(self, cores):
        """大图阶段的每文件线程数：默认独占满核，用户显式设定时照用。

        大图是串行逐个跑的，给满核心最快；但高级参数里若显式设了
        ``--num_threads``（-1 / 0 / N）就该尊重用户意图——否则「禁用多线程」
        这类设置在含大图的批次里会静默失效。
        """
        adv = _adv_num_threads(self.adv_threads_enabled, self.advanced)
        return cores if adv is None else adv

    def _encode_tag(self):
        """Bracketed, human-readable description of how files are encoded.

        Mirrors the 状态 tab per-file line, e.g. '[Modular, lossless]' for the
        lossless mode, '[VarDCT, q90]' for lossy, '[JPEG lossless]' for the JPG
        re-encode mode. The conversion parameters are identical for every job,
        so this is computed once before the loop.
        """
        # 自定义命令模式：统一标记为 [自定义命令]（与输出格式无关，优先级最高）。
        if self.custom_cmd:
            return i18n.t("[自定义命令]")
        # 输出格式非 JXL（PNG / JPEG）走解码/重建路径，不经过 cjxl 编码，
        # 不应显示 JXL 的编码标签（如 [VarDCT, q90]），否则会误导。
        out_fmt = getattr(self, "_out_fmt", "jxl")
        lossless_t = (self.distance == 0) or bool(self.lossless_jpeg)
        if out_fmt == "jpg":
            q = self.quality
            if q is None:
                q = 100 if lossless_t else 90
            return "[JPEGLI, q%d]" % int(q)
        if out_fmt == "webp":
            if lossless_t:
                return "[WebP, lossless]"
            q = 90 if self.quality is None else int(self.quality)
            return "[WebP, q%d]" % q
        if out_fmt == "avif":
            d = int(getattr(self, "avif_depth", 8) or 8)
            if lossless_t:
                return "[AVIF, lossless, %dbit]" % d
            q = 90 if self.quality is None else int(self.quality)
            return "[AVIF, q%d, %dbit]" % (q, d)
        if out_fmt == "bmp":
            return "[BMP]"
        if out_fmt == "png":
            return i18n.t("[PNG 重建]")
        # 高级参数 -d 会覆盖基础 distance，两者取其一。以下仅 JXL 输出生效。
        dist = self.advanced.get("distance", self.distance)
        if self.lossless_jpeg:
            return "[JPEG lossless]"
        if dist == 0:
            # 无损 JPEG XL 始终走 Modular 模式。
            return "[Modular, lossless]"
        # 有损：默认 VarDCT，显式 modular=1 时走 Modular。
        if self.advanced.get("modular") == 1:
            codec = "Modular"
        else:
            codec = "VarDCT"
        if self.quality is not None:
            return "[%s, q%d]" % (codec, self.quality)
        return "[%s]" % codec

    def request_stop(self):
        """第一段「停止」：优雅停止——仅置位 _stopped 标志，调度层不再派发新文件，
        但当前在途的 cjxl/djxl 会自然跑完。真正的杀进程由 request_force_stop 负责。

        这样「点停止」默认只会等当前图处理完再停，不会中途掐断正在编码的文件。"""
        self._stopped = True

    def request_force_stop(self):
        """第二段「强制停止」：立即杀掉当前在途的 cjxl/djxl 子进程，
        使长时间单文件任务立即中止（而非等其跑完）。同时置位 _stopped，
        保证调度层停止派发新任务、且被杀任务触发半成品清理（见 _process_job）。"""
        self._stopped = True
        converter.terminate_current()

    def _make_temp(self, suffix):
        """Create an empty temp file with the given suffix and return its path."""
        import tempfile
        fd, path = tempfile.mkstemp(suffix=suffix)
        os.close(fd)
        return path

    def _process_with_actions(self, src, out_path, out_is_jxl, actions, tmp_files, warnings=None):
        """薄包装：动作链路由统一在 pipeline.process_with_actions（返回 legacy 3 元组）。"""
        res = pipeline.process_with_actions(
            src, out_path, out_is_jxl, actions, tmp_files,
            decode_kwargs=self._decode_kwargs(), encode_kwargs=self._encode_kwargs(),
            warnings=warnings, high_depth_policy=self.high_depth_policy,
            target_opts=self._target_opts(),
        )
        return res[0], res[1], res.tag

    def _run_custom_command(self, src, out_path):
        """薄包装：自定义命令经公共 converter.run_command（支持强制停止杀掉）。"""
        return pipeline.run_custom_command(self.custom_cmd, src, out_path, priority=self.priority)

    def _encode_source(self, src, out_path, tmp_files, warnings=None):
        """薄包装：无动作非 JXL 路由统一在 pipeline.encode_source（返回 legacy 3 元组）。"""
        res = pipeline.encode_source(
            src, out_path, tmp_files, encode_kwargs=self._encode_kwargs(),
            warnings=warnings, stopped_fn=lambda: self._stopped,
            high_depth_policy=self.high_depth_policy,
            target_opts=self._target_opts(),
        )
        return res[0], res[1], res.tag

    def _encode_via_pillow(self, src, out_path, tmp_files, native_error="", warnings=None):
        """薄包装：Pillow 中转逻辑统一在 pipeline.encode_via_pillow。"""
        res = pipeline.encode_via_pillow(
            src, out_path, tmp_files, native_error=native_error,
            encode_kwargs=self._encode_kwargs(), warnings=warnings,
            high_depth_policy=self.high_depth_policy,
            target_opts=self._target_opts(),
        )
        return res[0], res[1], res.tag

    def run(self):
        """Run the conversion as a dual-queue scheduler.

        文件按像素数分类（见 :meth:`_classify_jobs`）：
          * 小图 -> 并行池，每图分配一部分核心（``cores // min(k, cores)`` 线程），
            多张小图同时转、不超订；
          * 大图 -> 独占全部核心、逐个串行，单张大图不会让其余 CPU 闲置。

        若「停用大图双队列」子项生效（:meth:`_flat_pool_enabled`），跳过上述分类，
        整批进一个并行池按 :meth:`_flat_pool_size` 的进程数并发（effort 10 下用，
        见 ``DEFAULT_FLAT_POOL_CAP`` 处说明）。

        每文件线程数经 ``_encode_kwargs`` 注入（覆盖高级参数里的 num_threads），
        使总 CPU 占用贴近「CPU 核心使用数」预算。
        """
        total = len(self.jobs)
        self._total = total
        self._stat_started = time.time()
        self._stat_processed = 0
        self._stat_ok = 0
        self._stat_err = 0
        self._stat_in_bytes = 0
        self._stat_out_bytes = 0
        cores = self._effective_cores()
        auto = not isinstance(self.cpu_cores, int)
        try:
            self.log_signal.emit(_LOG_SEPARATOR)
            # 调度模式随「停用大图双队列」变化，此处如实反映：否则日志会自相矛盾
            # （一边说双队列、一边下面又打「已停用大图双队列」）。
            self.log_signal.emit(
                i18n.t("并发设置：核心数=%s，%s")
                % (
                    self.cpu_cores if not auto else i18n.t("自动"),
                    i18n.t("单一并行池调度（不区分大图 / 小图）")
                    if self._flat_pool_enabled()
                    else i18n.t("双队列调度（大图独占满核 / 小图并行均分）"),
                )
            )
            self.log_signal.emit("")
            self.log_signal.emit(i18n.t("开始转换：") + _format_datetime(self._stat_started))
            self.log_signal.emit("")
            if total == 0:
                return

            all_indexed = list(enumerate(self.jobs, start=1))
            flat = self._flat_pool_enabled()
            if flat:
                # 停用双队列：整批进一个并行池，不再区分大图 / 小图。进程数受
                # 「并行进程上限」约束，每图线程数 = 核心数 // 进程数。
                pool_small = self._flat_pool_size(len(all_indexed))
                small, big = all_indexed, []
                nt_small = max(1, cores // pool_small)
            else:
                small, big, nt_small, pool_small = self._classify_jobs(all_indexed)
            nt_big = self._big_threads(cores)
            if flat:
                self.log_signal.emit(
                    i18n.t("调度分类：已停用大图双队列，整批 %d 张进并行池"
                    "（每图 %d 线程，最多 %d 张同时）")
                    % (len(small), nt_small, pool_small)
                )
            else:
                self.log_signal.emit(
                    i18n.t("调度分类：小图 %d 张（每图 %d 线程并行）/ 大图 %d 张（每图 %d 线程）")
                    % (len(small), nt_small, len(big), nt_big)
                )
            self.log_signal.emit("")

            # 阶段 1：小图并行池。整批跑完后才放大图，保证大图启动时无小图在跑、
            # 真正独占全部核心（见 docs/design-decisions.md 双队列说明）。
            self._per_file_threads = nt_small
            if small:
                self._run_pool(small, pool_small or 1)

            # 阶段 2：大图逐个串行（在途小图已在阶段 1 跑完，此处完全独占）。
            # 线程数默认给满核心；若用户显式设了 --num_threads（含 0 / -1 档位）
            # 则照用，否则大图会无视该设置。
            if big and not self._stopped:
                self._per_file_threads = nt_big
                for indexed_job in big:
                    if self._stopped:
                        break
                    self._run_single(indexed_job)

            if self._stopped:
                self.log_signal.emit(i18n.t("已停止。"))
        finally:
            self.finished_signal.emit()

    def _run_pool(self, indexed_jobs, pool_size):
        """把 ``indexed_jobs``（``(index, job)`` 列表）提交到 bounded 线程池运行。

        与旧的单池循环一致：``pool_size`` 个 cjxl 进程并发，每个用
        ``self._per_file_threads`` 线程；完成后即时记录结果，保证每个文件的
        两行日志相邻不交错。
        """
        import concurrent.futures as cf

        executor = cf.ThreadPoolExecutor(max_workers=max(1, pool_size))
        futures = {}
        pending = list(indexed_jobs)

        def submit_next():
            # 优雅停止后不再派发新任务，但已提交的在途任务会继续跑完。
            while pending and len(futures) < max(1, pool_size) and not self._stopped:
                idx, job = pending.pop(0)
                fut = executor.submit(self._process_job, idx, *job)
                futures[fut] = (idx, job[0])

        submit_next()
        # 注意：while 条件不含 not self._stopped —— 优雅停止时仍需等待在途任务
        # 自然跑完；只有「强制停止」会经 terminate_current 杀掉在途进程，使
        # futures 尽快清空。submit_next 内部已用 self._stopped 拦截新派发。
        while futures:
            done, _ = cf.wait(
                list(futures), timeout=0.1,
                return_when=cf.FIRST_COMPLETED,
            )
            for fut in done:
                rec = futures.pop(fut, None)
                if rec is None:
                    continue
                idx, src = rec
                if fut.cancelled():
                    continue
                try:
                    res = fut.result()
                except Exception as exc:
                    res = (False, i18n.t("处理出错：%s") % exc, "", 0, 0, True, False, [])
                ok, message, tag, in_size, out_size, stopped, discarded, warnings = res
                if stopped:
                    continue
                self._record_result(idx, src, ok, message, in_size,
                                   out_size, tag, discarded, warnings)
            submit_next()
        # 优雅停止：在途任务已自然跑完，正常关闭；强制停止：被终止任务的
        # 线程在 proc.wait 返回后即结束，shutdown(wait=True) 快速收尾。
        executor.shutdown(wait=True)

    def _run_single(self, indexed_job):
        """同步处理单个（大图）任务，使用当前 ``_per_file_threads``（调用方设为满核）。"""
        if self._stopped:
            return
        idx, job = indexed_job
        res = self._process_job(idx, *job)
        ok, message, tag, in_size, out_size, stopped, discarded, warnings = res
        if stopped:
            return
        self._record_result(idx, job[0], ok, message, in_size, out_size, tag, discarded, warnings)

    def _effective_cores(self):
        """返回有效核心数（'auto' -> 本机逻辑核心数）。"""
        cores = self.cpu_cores
        if not isinstance(cores, int) or cores < 1:
            cores = os.cpu_count() or 1
        return cores

    def _flat_pool_enabled(self):
        """是否已停用大图双队列（母开关 + 子项「停用大图双队列」同时生效）。

        停用后不再按像素数分大 / 小图，整批进同一个并行池多进程并发。适用场景是
        effort 10：该档位 libjxl 禁用 chunked encoding，单图本来就跑不满核心，
        「大图独占满核 + 逐张串行」只会把剩余核心闲置。
        """
        return bool(self.adv_threads_enabled and self.adv_disable_dual_queue)

    def _flat_pool_size(self, k):
        """停用双队列时整批并行池的进程数：``min(文件数, 有效核心数, 进程上限)``。

        每图线程数由调用方按 ``cores // pool`` 算，因此总线程仍约等于「CPU 核心
        使用数」预算，不会超订；进程上限（默认 4）只是把并发进程数压到内存和
        e10 单图并行天花板都吃得下的水平。
        """
        return max(1, min(k or 1, self._effective_cores(), self.flat_pool_cap))

    def _classify_jobs(self, indexed_jobs):
        """把 ``[(index, job), ...]`` 分为小图 / 大图两个队列。

        一张图被判为「大图」满足下列任一即可：
          * 像素数 >= 已校准地板 ``big_image_floor_px``（硬门槛，独立生效）；
          * 像素数 > ``BIG_IMAGE_RATIO`` × 本批次像素中位数（离群兜底：未达地板
            但明显偏大的图也被隔离，并兼容未校准 / 低核禁用地板的情况）。

        两道闸门取并集而非交集：中位数判定依赖批次内存在可并行的小图，单张图或
        整批同类大图时中位数==自身、相对闸门恒假，若取交集会把它们误判为小图。
        返回 ``(small, big, nt_small,
        pool_small)``，其中 ``nt_small``/``pool_small`` 给出小图并行池配置
        （每小图 ``cores // min(k, cores)`` 线程）。
        """
        cores = self._effective_cores()
        floor_px = self.big_image_floor_px
        adv_num = _adv_num_threads(self.adv_threads_enabled, self.advanced)

        pixels = []
        for _idx, job in indexed_jobs:
            w, h = get_image_dims(job[0])
            pixels.append(w * h if (w and h) else 0)
        valid = [p for p in pixels if p > 0]

        def _small_pool(k):
            if adv_num is not None:
                nt = adv_num
                if adv_num == -1:
                    # 每个进程都会按机器默认吃满核心，同时跑多个必然超订。
                    pool = 1
                elif adv_num == 0:
                    # 单线程进程不占线程预算，按核心数开满进程数。
                    pool = min(k or 1, cores)
                else:
                    pool = max(1, min(k, cores // adv_num)) if adv_num <= cores else 1
            else:
                nt = max(1, cores // min(k or 1, cores))
                pool = min(k, cores)
            return nt, pool

        if not valid:
            # 全部尺寸未知 → 当作小图整批均分核心（不判大图）。
            small = list(indexed_jobs)
            k = len(small)
            nt_small, pool_small = _small_pool(k)
            return small, [], nt_small, pool_small

        median_px = sorted(valid)[len(valid) // 2]
        thr = BIG_IMAGE_RATIO * median_px
        small, big = [], []
        for (idx, job), p in zip(indexed_jobs, pixels):
            if p >= floor_px or p > thr:
                big.append((idx, job))
            else:
                small.append((idx, job))
        k = len(small)
        nt_small, pool_small = _small_pool(k)
        return small, big, nt_small, pool_small

    def _process_job(self, index, src, out_path, out_is_jxl):
        """Process a single job synchronously (in its own thread) and return a
        result tuple ``(ok, message, tag, in_size, out_size, stopped, discarded, warnings)``.

        ``stopped`` is True when the job failed only because the user pressed 停止
        mid-run (the child cjxl/djxl was terminated); such jobs are not counted as
        errors by the caller. ``warnings`` 是命中高位深降采样等时收集的状态页提醒文案。
        """
        try:
            in_size = _safe_getsize(src)
            self.status_signal.emit(
                i18n.t("正在处理 (%d/%d)：%s") % (index, self._total, os.path.basename(src))
            )
            tmp_files = []
            warnings = []
            try:
                if self.custom_cmd:
                    # 自定义命令模式：跳过 Pillow 动作与自动拼装，直接执行用户命令。
                    ok, message, tag = self._run_custom_command(src, out_path)
                elif self.actions:
                    if pipeline.should_skip_actions(src, out_path):
                        warnings.append(pipeline.animated_actions_skip_warning())
                        ok, message, tag = self._encode_source(
                            src, out_path, tmp_files, warnings
                        )
                    else:
                        ok, message, tag = self._process_with_actions(
                            src, out_path, out_is_jxl, self.actions, tmp_files, warnings
                        )
                elif src.lower().endswith(".jxl"):
                    ok, message, tag = pipeline.convert_jxl_direct(
                        src, out_path, out_is_jxl,
                        encode_kwargs=self._encode_kwargs(),
                        decode_kwargs=self._decode_kwargs(),
                        target_opts=self._target_opts(),
                        tmp_files=tmp_files, warnings=warnings,
                        high_depth_policy=self.high_depth_policy,
                    )
                else:
                    ok, message, tag = self._encode_source(
                        src, out_path, tmp_files, warnings
                    )
            finally:
                for t in tmp_files:
                    try:
                        if os.path.exists(t):
                            os.remove(t)
                    except OSError:
                        pass
            # 若运行过程中被中止，子进程被杀会返回失败；标记为 stopped 不计入统计。
            if (not ok) and self._stopped:
                # 删除被杀进程留下的半成品输出（cjxl/djxl 被强杀时文件通常只写了一半），
                # 避免残留破文件误导用户；输出不存在时静默跳过。
                try:
                    if out_path and os.path.exists(out_path):
                        os.remove(out_path)
                except OSError:
                    pass
                return (False, message, "", in_size, 0, True, False, warnings)
            out_size = _safe_getsize(out_path) if ok else 0
            discarded = False
            # 编码结果更大时丢弃输出（保留原文件）：对所有输出格式生效。
            if (ok and self.discard_if_larger
                    and in_size > 0 and out_size >= in_size):
                try:
                    if os.path.exists(out_path):
                        os.remove(out_path)
                    discarded = True
                    self.log_signal.emit(
                        i18n.t("编码结果较大（%d ≥ %d 字节），已丢弃输出，保留原文件。")
                        % (out_size, in_size)
                    )
                except OSError as exc:
                    self.log_signal.emit(
                        i18n.t("丢弃较大输出失败（已保留）：%s —— %s") % (out_path, exc)
                    )
            # 保持时间戳：成功且未丢弃时，把输出文件的时间属性还原为与原文件一致。
            # 任一失败都不影响转换结果（ok 保持 True），仅记日志；丢弃的输出已不存在。
            if ok and not discarded and (self.preserve_mtime or self.preserve_ctime):
                # 修改时间与创建时间各自独立容错：任一项失败都不拖累另一项
                # （此前合并在一个 try 里，mtime 成功后 ctime 一失败就整块跳过），
                # 且提示能明确指出失败的是哪一项，便于定位（如打包版缺
                # win32timezone 只影响创建时间，不影响修改时间）。
                # 任一失败都不影响转换结果（ok 保持 True），仅记日志。
                if self.preserve_mtime:
                    try:
                        _preserve_mtime(src, out_path)
                    except Exception as exc:
                        self.log_signal.emit(
                            i18n.t("保持修改时间失败（已忽略）：%s —— %s")
                            % (out_path, exc)
                        )
                if self.preserve_ctime:
                    try:
                        _preserve_ctime(src, out_path)
                    except Exception as exc:
                        self.log_signal.emit(
                            i18n.t("保持创建时间失败（已忽略）：%s —— %s")
                            % (out_path, exc)
                        )
            return (ok, message, tag, in_size, (0 if discarded else out_size), False, discarded, warnings)
        except Exception as exc:
            stopped = self._stopped
            return (False, i18n.t("处理出错：%s") % exc, "", in_size, 0, stopped, False, [])

    def _record_result(self, index, src, ok, message, in_size, out_size, tag,
                       discarded=False, warnings=None):
        """Update running statistics and emit the per-file log block.

        The '>>> [n/m] path' header and the size/failure line are emitted here
        together at job completion (the orchestrator thread), so each file's two
        lines stay adjacent even under parallel execution — no scrambled order.
        ``warnings`` 里的每条提醒缩进对齐到状态页格式、紧跟本文件日志块。
        """
        self.log_signal.emit(">>> [%d/%d] %s" % (index, self._total, src))
        self._stat_processed += 1
        self._stat_in_bytes += in_size
        self.progress_signal.emit(self._stat_processed, self._total)
        if ok:
            self._stat_out_bytes += out_size
            self._stat_ok += 1
            # 删除原文件：本文件已成功转换，登记源路径，待主线程批处理结束后
            # 统一移入回收站。但若本次「丢弃了输出」（无产出），则视为未成功产出，
            # 不登记源——与「保留原文件」语义一致，避免误删原文件。
            if self.delete_original and not discarded:
                self._ok_sources.append(src)
            # 优先用 cjxl 真实输出抓取的编码标签；若解析为空（如 djxl 解码、
            # 自定义命令无 Encoding 行），兜底用规则推导。
            final_tag = tag or self._encode_tag()
            if not discarded:
                self.log_signal.emit(
                    _format_size_change(in_size, out_size, final_tag)
                )
        else:
            self._stat_err += 1
            self.log_signal.emit(i18n.t("处理失败：%s") % message)
        # 高位深降采样提醒：紧跟本文件日志块，缩进对齐（与 _format_size_change 同款 tab）。
        for _w in (warnings or []):
            self.log_signal.emit("\t" + _w)


class ActionParamDialog(QDialog):
    """Modal dialog that collects parameters for a single action type.

    ``get_params()`` returns the parameter dict for the chosen action type;
    invalid combinations (e.g. resize with both dimensions left at 0) are
    rejected in :meth:`accept` with a warning instead of closing the dialog.
    """

    def __init__(self, action_type, parent=None):
        super().__init__(parent)
        self.setWindowTitle(i18n.t("动作参数 - %s") % i18n.t(
            processor.ACTION_LABELS.get(action_type, action_type)))
        self.action_type = action_type
        self._controls = {}  # name -> (widget, getter)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)

        if action_type == "resize":
            w = _AutoSizeSpinBox()
            w.setRange(0, 100000)
            w.lineEdit().setPlaceholderText(i18n.t("自动"))
            h = _AutoSizeSpinBox()
            h.setRange(0, 100000)
            h.lineEdit().setPlaceholderText(i18n.t("自动"))
            keep = QCheckBox(i18n.t("保持比例"))
            keep.setChecked(True)
            mode = NoFlickerComboBox()
            for key, lab in processor.RESIZE_SCALE_MODES:
                mode.addItem(i18n.t(lab), userData=key)
            form.addRow(i18n.t("目标宽度 (像素, 0=自动):"), w)
            form.addRow(i18n.t("目标高度 (像素, 0=自动):"), h)
            form.addRow("", keep)
            form.addRow(i18n.t("扩大/缩小"), mode)
            self._controls["width"] = (w, lambda: w.value())
            self._controls["height"] = (h, lambda: h.value())
            self._controls["keep_aspect"] = (keep, lambda: keep.isChecked())
            self._controls["scale_mode"] = (mode, lambda: mode.itemData(mode.currentIndex()))
        elif action_type == "rotate":
            a = QSpinBox()
            a.setRange(-360, 360)
            a.setValue(90)
            form.addRow(i18n.t("顺时针角度 (度):"), a)
            self._controls["angle"] = (a, lambda: a.value())
        elif action_type == "watermark":
            t = QLineEdit("Sample")
            fs = QSpinBox()
            fs.setRange(8, 400)
            fs.setValue(32)
            op = QSpinBox()
            op.setRange(0, 255)
            op.setValue(128)
            pos = NoFlickerComboBox()
            for _pid in processor.WATERMARK_POSITION_IDS:
                pos.addItem(i18n.t(processor.WATERMARK_POSITION_LABELS[_pid]), _pid)
            _pi = pos.findData("bottom_right")
            if _pi >= 0:
                pos.setCurrentIndex(_pi)
            col = NoFlickerComboBox()
            col.addItems(["white", "black"])
            col.setCurrentText("white")
            form.addRow(i18n.t("水印文字:"), t)
            form.addRow(i18n.t("字号:"), fs)
            form.addRow(i18n.t("透明度 (0-255):"), op)
            form.addRow(i18n.t("位置:"), pos)
            form.addRow(i18n.t("颜色:"), col)
            self._controls["text"] = (t, lambda: t.text())
            self._controls["font_size"] = (fs, lambda: fs.value())
            self._controls["opacity"] = (op, lambda: op.value())
            self._controls["position"] = (pos, lambda: pos.currentData())
            self._controls["color"] = (col, lambda: col.currentText())
        elif action_type == "brightness_contrast":
            b = QDoubleSpinBox()
            b.setRange(0.0, 3.0)
            b.setSingleStep(0.1)
            b.setValue(1.0)
            c = QDoubleSpinBox()
            c.setRange(0.0, 3.0)
            c.setSingleStep(0.1)
            c.setValue(1.0)
            form.addRow(i18n.t("亮度 (1.0=不变):"), b)
            form.addRow(i18n.t("对比度 (1.0=不变):"), c)
            self._controls["brightness"] = (b, lambda: b.value())
            self._controls["contrast"] = (c, lambda: c.value())
        elif action_type == "sharpen":
            f = QDoubleSpinBox()
            f.setRange(0.0, 5.0)
            f.setSingleStep(0.1)
            f.setValue(1.5)
            form.addRow(i18n.t("锐化强度 (1.0=不变):"), f)
            self._controls["factor"] = (f, lambda: f.value())
        elif action_type == "crop":
            for label, name in (
                (i18n.t("左边距 (像素):"), "left"),
                (i18n.t("上边距 (像素):"), "top"),
                (i18n.t("宽度 (像素, 0=到边界):"), "width"),
                (i18n.t("高度 (像素, 0=到边界):"), "height"),
            ):
                sp = QSpinBox()
                sp.setRange(0, 100000)
                sp.setValue(0)
                form.addRow(label, sp)
                self._controls[name] = (sp, lambda sp=sp: sp.value())

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self):
        if self.action_type == "resize":
            w = int(self._controls["width"][1]())
            h = int(self._controls["height"][1]())
            if w == 0 and h == 0:
                self.parent()._show_warning_centered(
                    i18n.t("参数无效"), i18n.t("调整大小需至少设置宽度或高度之一。"))
                return
        elif self.action_type == "crop":
            w = int(self._controls["width"][1]())
            h = int(self._controls["height"][1]())
            if w == 0 and h == 0:
                self.parent()._show_warning_centered(
                    i18n.t("参数无效"), i18n.t("裁剪需至少设置宽度或高度之一。"))
                return
        elif self.action_type == "watermark":
            if not (self._controls["text"][1]() or "").strip():
                self.parent()._show_warning_centered(
                    i18n.t("参数无效"), i18n.t("水印文字不能为空。"))
                return
        super().accept()

    def get_params(self):
        params = {}
        for name, (widget, getter) in self._controls.items():
            params[name] = getter()
        return params


# =====================================================================
# NoFlicker 原型代理接线（全量迁移：原型仓 → 主项目）
# ---------------------------------------------------------------------
# 把对外暴露的 ``NoFlickerComboBox`` 别名成「可运行时切换实现」的代理
# ``combo_switch.SwitchableComboBox``：
#   * ``原生（Fusion框）``（native_noflicker）/ ``native`` / ``fusion`` →
#     真原生 Fusion-popup，即上面的 ``NativeNoFlickerComboBox``；
#   * ``原生（NoFlicker框）``（native_noflicker_proto）→ 自绘 NoFlicker 原型
#     （no_flicker_combo.NoFlickerPrototypeComboBox：DWM 圆角 + 系统阴影 +
#     120ms 淡入 + 不吞 release）。
# 切主题时由 MainWindow._apply_theme 调 combo_switch.apply_mode_for_theme
# 实时换框（不重建控件，主项目连在代理上的信号全程有效）。
# =====================================================================
combo_switch.configure(
    native_cls=NativeNoFlickerComboBox,
    custom_cls=no_flicker_combo.NoFlickerPrototypeComboBox,
    theme_getter=app_theme,
)
NoFlickerComboBox = combo_switch.SwitchableComboBox

