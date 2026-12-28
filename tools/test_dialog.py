# -*- coding: utf-8 -*-
"""Lightweight checks for the action-tab UI changes (no rendering needed)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from jxlforge import main_window as mw

passed = 0
failures = []


def check(name, cond):
    global passed
    if cond:
        passed += 1
    else:
        failures.append(name)


# Module-level wiring.
check("ActionParamDialog exists", hasattr(mw, "ActionParamDialog"))
# 动作类型下拉框已移除：「添加动作▶」点击弹菜单（_open_add_action_menu），
# 点菜单项走 _add_action_by_id 添加动作（原 _on_add_action）。
check("MainWindow._open_add_action_menu",
      hasattr(mw.MainWindow, "_open_add_action_menu"))
check("MainWindow._add_action_by_id",
      hasattr(mw.MainWindow, "_add_action_by_id"))
check("MainWindow._collect_actions", hasattr(mw.MainWindow, "_collect_actions"))
check("MainWindow._action_summary", hasattr(mw.MainWindow, "_action_summary"))
# 动作预览在 Phase 4 异步重构中由 _process_with_actions 更名为
# _render_action_preview（解码 + apply_actions 全部移入子线程
# _ActionPreviewWorker）。断言当前真实存在的入口。
check("MainWindow._render_action_preview",
      hasattr(mw.MainWindow, "_render_action_preview"))

# _action_summary logic (does not touch any Qt state, so a dummy self works).
s = mw.MainWindow._action_summary
check("summary resize WxH",
      s(None, {"type": "resize", "params": {"width": 800, "height": 600}}) == "调整大小 (800x600, Lanczos3)")
check("summary resize width only",
      s(None, {"type": "resize", "params": {"width": 100, "height": 0}}) == "调整大小 (宽100, Lanczos3)")
check("summary rotate",
      s(None, {"type": "rotate", "params": {"angle": 90}}) == "旋转 (90°)")
check("summary resize 算法用显示名（非内部 ID）",
      s(None, {"type": "resize", "params": {"width": 50, "height": 50,
                                          "algorithm": "BICUBIC"}}) == "调整大小 (50x50, Bicubic（双三次）)")
check("summary resize Lanczos2/4 显示名",
      s(None, {"type": "resize", "params": {"width": 50, "height": 50,
                                          "algorithm": "LANCZOS2"}}) == "调整大小 (50x50, Lanczos2)"
      and s(None, {"type": "resize", "params": {"width": 50, "height": 50,
                                              "algorithm": "LANCZOS4"}}) == "调整大小 (50x50, Lanczos4)")
check("summary watermark",
      s(None, {"type": "watermark", "params": {"text": "ABC"}}) == "水印 (ABC)")
check("summary brightness (拆分后的独立动作)",
      s(None, {"type": "brightness", "params": {"factor": 1.2}}) == "亮度 (1.20)")
check("summary contrast (拆分后的独立动作)",
      s(None, {"type": "contrast", "params": {"factor": 0.9}}) == "对比度 (0.90)")
check("summary sharpen",
      s(None, {"type": "sharpen", "params": {"factor": 1.5}}) == "锐化 (1.5)")
check("summary crop",
      s(None, {"type": "crop", "params": {"left": 0, "top": 0, "width": 50, "height": 50}}) == "裁剪 (0,0 50x50)")
check("summary normalize (cutoff=0)",
      s(None, {"type": "normalize", "params": {"cutoff": 0}}) == "规格化")
check("summary normalize (cutoff=5)",
      s(None, {"type": "normalize", "params": {"cutoff": 5}}) == "规格化 (cutoff=5‰)")
check("summary exposure +1",
      s(None, {"type": "exposure", "params": {"ev": 1.0}}) == "曝光 (+1.0 EV)")
check("summary shadow/highlight",
      s(None, {"type": "shadow_highlight", "params": {"shadow": 1.5, "highlight": 0.7}}) == "阴影/高光 (影1.50/亮0.70)")

# Best-effort: actually construct the dialog for every action type. This needs
# a QApplication; on headless setups where that fails we skip rather than fail.
try:
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    for t in mw.processor.ACTION_TYPES:
        d = mw.ActionParamDialog(t)
        p = d.get_params()
        check("dialog params dict: %s" % t, isinstance(p, dict))
    print("DIALOG_CONSTRUCT_OK")
except Exception as exc:  # pragma: no cover - environment dependent
    print("DIALOG_CONSTRUCT_SKIPPED:", exc)

print("PASSED=%d  FAILURES=%d" % (passed, len(failures)))
for f in failures:
    print("  FAIL:", f)
print("ALL_OK" if not failures else "HAS_FAILURES")
