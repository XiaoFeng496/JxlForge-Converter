# -*- coding: utf-8 -*-
"""后端协议与 converter 门面兼容测试（硬耦合 1 解耦验证）。"""
import inspect
import os
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
_app = QApplication.instance() or QApplication(["-platform", "offscreen"])

from jxlforge import converter, pipeline
from jxlforge.backends.base import Backend, BackendCapabilities, EncodeResult
from jxlforge.backends.jxl_cli import JxlCliBackend
from jxlforge.main_window import ConvertWorker

checks = []


def check(name, cond, detail=""):
    checks.append((name, bool(cond)))
    print(("PASS  " if cond else "FAIL  ") + name + (("   " + str(detail)) if detail and not cond else ""))


# 1. 公共接口存在，私有调用消除
check("converter.is_jpeg 公共函数识别 jpg/jpeg/jpe/jfif",
      all(converter.is_jpeg(x) for x in ("a.JPG", "b.jpeg", "c.jpe", "d.jfif"))
      and not converter.is_jpeg("a.png"))
check("converter.is_jpeg 与旧别名 _is_jpeg 一致", converter._is_jpeg is converter.is_jpeg)
src_mw = inspect.getsource(ConvertWorker)
check("ConvertWorker 不再调用私有 converter._run / converter._is_jpeg",
      "converter._run" not in src_mw and "converter._is_jpeg" not in src_mw)
check("pipeline 自定义命令走公共 converter.run_command",
      "converter.run_command" in inspect.getsource(pipeline.run_custom_command)
      and "converter._run" not in inspect.getsource(pipeline.run_custom_command))

# 2. run_command 公共入口与 _run 桩点兼容
calls = []
_real_run = converter._run
try:
    converter._run = lambda args, priority=None: (calls.append(list(args)) or (True, "ok", ""))
    r = converter.run_command(["echo", "hello"])
    check("run_command 委托 _run 并返回三元组", r == (True, "ok", "") and calls == [["echo", "hello"]])
finally:
    converter._run = _real_run

# 3. 测试替换 converter._run 时，convert / custom command 链路同步生效
fake_run_calls = []
def _fake_run(args, priority=None):
    fake_run_calls.append(list(args))
    return True, "操作成功完成。", "Encoding [Modular, lossless, effort: 7]\n"

_real_run2 = converter._run
try:
    converter._run = _fake_run
    w = ConvertWorker([], [], custom_cmd="tool <输入> <输出>")
    ok, msg, tag = w._run_custom_command("in.png", "out.jxl")
    check("自定义命令可被 conv_mod._run 测试桩拦截且提取 tag",
          ok and tag == "[Modular, lossless, effort: 7]" and len(fake_run_calls) == 1,
          (ok, tag, fake_run_calls))
finally:
    converter._run = _real_run2

# 4. 真实子进程：run_command 登记的自定义命令可被 terminate_current 立即杀掉
kill_started = threading.Event()
result_holder = []

def _worker():
    kill_started.set()
    result_holder.append(converter.run_command(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        priority=converter.DEFAULT_PRIORITY,
    ))

th = threading.Thread(target=_worker, daemon=True)
th.start()
t0 = time.time()
while time.time() - t0 < 5 and not converter._active_processes:
    time.sleep(0.02)
time.sleep(0.15)
converter.terminate_current()
th.join(timeout=10)
elapsed = time.time() - t0
check("run_command 启动的子进程可被 terminate_current 终止（不卡 30s）",
      not th.is_alive() and result_holder and not result_holder[0][0] and elapsed < 8,
      "alive=%s elapsed=%.2fs res=%s" % (th.is_alive(), elapsed, result_holder))

# 5. 后端协议与 JxlCliBackend
b = JxlCliBackend()
check("JxlCliBackend 是 Backend 子类且 name=libjxl_cli",
      isinstance(b, Backend) and b.name == "libjxl_cli")
cap = b.capabilities()
check("JxlCliBackend capabilities 含 .jxl 写、PNG 原生读",
      ".jxl" in cap.native_encode_exts and ".png" in cap.native_read_exts
      and ".bmp" not in cap.native_read_exts)
check("JxlCliBackend.can_read 对 BMP 为 False、JXL 为 True",
      b.can_read("x.bmp") is False and b.can_read("x.jxl") is True)

b_stub = JxlCliBackend(encode_fn=lambda s, d, **kw: (True, "ok", "[Stub]"))
er = b_stub.encode("a.png", "b.jxl")
check("Backend.encode 返回 EncodeResult（可解包 3 元组、带 path_taken）",
      isinstance(er, EncodeResult) and tuple(er) == (True, "ok", "[Stub]")
      and er.path_taken == "native")

# 6. converter.get_jxl_backend 动态跟随 converter.encode 桩
_real_enc = converter.encode
seen = []
try:
    converter.encode = lambda s, d, **kw: (seen.append((s, d)) or (True, "stubbed", "[M]"))
    jb = converter.get_jxl_backend()
    ok, msg, tag = jb.encode("a.png", "b.jxl", quality=80)
    check("get_jxl_backend 经 converter.encode 走桩", ok and tag == "[M]" and len(seen) == 1)
finally:
    converter.encode = _real_enc

print("\n%d/%d checks passed" % (sum(1 for _, ok in checks if ok), len(checks)))
ok_all = all(ok for _, ok in checks)
print("ALL_OK" if ok_all else "FAILED")
sys.exit(0 if ok_all else 1)
