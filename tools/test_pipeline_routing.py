# -*- coding: utf-8 -*-
"""pipeline.py 路由分支单测（全部 stub 编解码器，不真跑 cjxl/djxl）。"""
import os
import sys
import tempfile
import shutil

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
_app = QApplication.instance() or QApplication(["-platform", "offscreen"])

from PIL import Image
from jxlforge import converter, pipeline

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS  " if cond else "FAIL  ") + name + (("   %s" % (detail,)) if (detail and not cond) else ""))


tmpdir = tempfile.mkdtemp()
enc_calls = []
dec_calls = []


def stub_encode(src, dst, **kw):
    enc_calls.append((src, dst, dict(kw)))
    # 模拟真实编码器写出非空文件（供下游路径使用）
    try:
        with open(dst, "wb") as fh:
            fh.write(b"fake-jxl-bytes")
    except OSError:
        pass
    if "fail_native" in src and dst.endswith(".jxl"):
        return False, "Getting pixel data failed", ""
    return True, "操作成功完成。", "[Modular, lossless, effort: 7]"


def stub_decode(src, dst, **kw):
    dec_calls.append((src, dst, dict(kw)))
    # 解码到 png 时写真实可打开的 PNG；其它后缀写占位文件
    try:
        if str(dst).lower().endswith(".png"):
            Image.new("RGB", (8, 8), (20, 30, 40)).save(dst, "PNG")
        else:
            with open(dst, "wb") as fh:
                fh.write(b"decoded")
    except OSError:
        pass
    return True, "djxl ok"


_real_enc = converter.encode
_real_dec = converter.decode
_real_exr = converter.cjxl_supports_exr
converter.encode = stub_encode
converter.decode = stub_decode
converter.cjxl_supports_exr = lambda: False

try:
    # 1. JXL -> JXL 直通：去掉 lossless_jpeg 参数
    enc_calls.clear(); dec_calls.clear()
    r = pipeline.convert_one(os.path.join(tmpdir, "a.jxl"), os.path.join(tmpdir, "b.jxl"), True,
                             encode_kwargs={"distance": 0, "lossless_jpeg": True})
    check("JXL->JXL 无动作直通调用 encode 一次且剥掉 lossless_jpeg",
          r.ok and len(enc_calls) == 1 and "lossless_jpeg" not in enc_calls[0][2]
          and not dec_calls, enc_calls)

    # 2. JXL -> PNG 走 djxl
    r = pipeline.convert_one("a.jxl", os.path.join(tmpdir, "b.png"), False)
    check("JXL->PNG 无动作走 converter.decode",
          r.ok and len(dec_calls) == 1 and dec_calls[0][1].endswith(".png"))

    # 3. Pillow 中转格式（BMP/WebP）只调一次 encode 且输入是临时 PNG
    for ext, fmt in ((".bmp", "BMP"), (".webp", "WEBP")):
        src = os.path.join(tmpdir, "in" + ext)
        Image.new("RGB", (16, 16), (10, 20, 30)).save(src, fmt)
        enc_calls.clear()
        tmp_files = []
        r = pipeline.convert_one(src, os.path.join(tmpdir, "out" + ext + ".jxl"), True,
                                 tmp_files=tmp_files)
        check("transit %s 直进 Pillow 中转且只编码一次临时 PNG" % ext,
              r.ok and len(enc_calls) == 1 and enc_calls[0][0].endswith(".png")
              and enc_calls[0][0] != src and all(os.path.isfile(t) for t in tmp_files),
              enc_calls)

    # 4. 原生失败兜底 vs 停止后禁止重试
    bad = os.path.join(tmpdir, "fail_native.png")
    Image.new("RGB", (16, 16), (1, 2, 3)).save(bad, "PNG")
    enc_calls.clear()
    r = pipeline.convert_one(bad, os.path.join(tmpdir, "f1.jxl"), True, tmp_files=[])
    check("原生编码失败后兜底 Pillow 中转（共 2 次 encode，第二次临时 PNG）",
          r.ok and len(enc_calls) == 2 and enc_calls[1][0].endswith(".png"),
          (r.ok, len(enc_calls)))

    enc_calls.clear()
    r = pipeline.convert_one(bad, os.path.join(tmpdir, "f2.jxl"), True, tmp_files=[],
                             stopped_fn=lambda: True)
    check("原生编码失败且已停止（_stopped）→ 绝不二次重试 spawn",
          (not r.ok) and len(enc_calls) == 1 and r.path_taken == "stopped",
          (r.ok, len(enc_calls), r.path_taken))

    # 5. EXR 精准拦截（无动作 / 有动作）
    exr = os.path.join(tmpdir, "x.exr")
    open(exr, "wb").close()
    enc_calls.clear()
    r1 = pipeline.convert_one(exr, os.path.join(tmpdir, "x.jxl"), True, tmp_files=[])
    r2 = pipeline.convert_one(exr, os.path.join(tmpdir, "x2.jxl"), True,
                              actions=[{"type": "brightness", "params": {"factor": 1.2}}],
                              tmp_files=[])
    check("EXR 不支持构建：无动作与有动作都给 EXR 提示且不调用 encode",
          (not r1.ok) and (not r2.ok) and "EXR" in r1.message and "EXR" in r2.message
          and not enc_calls, (r1.message, r2.message))

    # 6. 自定义命令路由（stub converter.run_command）
    rc_calls = []
    _real_rc = converter.run_command
    try:
        converter.run_command = lambda tokens, priority=None: (rc_calls.append(tokens) or (True, "ok", "Encoding [VarDCT, d1.000]\n"))
        in_p, out_p = os.path.join(tmpdir, "a.png"), os.path.join(tmpdir, "b.jxl")
        r = pipeline.convert_one(in_p, out_p, True, custom_cmd="foo <input> <output>")
        check("convert_one custom_cmd 走公共 run_command 且返回编码 tag",
              r.ok and r.tag == "[VarDCT, d1.000]" and rc_calls and rc_calls[0][-2:] == [in_p, out_p],
              (r.tag, rc_calls))
    finally:
        converter.run_command = _real_rc

    # 7. 8bit PNG 动作链 → 临时 PNG → cjxl，临时文件登记在 tmp_files
    src8 = os.path.join(tmpdir, "src8.png")
    Image.new("RGB", (32, 24), (100, 150, 200)).save(src8, "PNG")
    enc_calls.clear()
    tfiles = []
    warns = []
    r = pipeline.process_with_actions(src8, os.path.join(tmpdir, "a8.jxl"), True,
                                      [{"type": "brightness", "params": {"factor": 1.2}}],
                                      tfiles, encode_kwargs={"distance": 1.0}, warnings=warns)
    check("8bit 动作路径：成功、警告为空、临时 PNG 已登记、输出 JXL",
          r.ok and warns == [] and len(enc_calls) == 1
          and enc_calls[0][0].endswith(".png") and len(tfiles) >= 1,
          (r.ok, warns, tfiles))
    # 8. 方案 A：动图 + 动作 + 目标 JXL → 跳过动作，直接 native cjxl 并给警告
    anim = os.path.join(tmpdir, "anim.gif")
    fr = [Image.new("RGB", (8, 8), c) for c in ((255, 0, 0), (0, 255, 0))]
    fr[0].save(anim, save_all=True, append_images=fr[1:], duration=100, loop=0)
    enc_calls.clear()
    warns = []
    r = pipeline.convert_one(anim, os.path.join(tmpdir, "anim.jxl"), True,
                             actions=[{"type": "brightness", "params": {"factor": 1.2}}],
                             warnings=warns)
    check("动图+动作→JXL：跳过动作直接 native 编码且产生跳过警告",
          r.ok and len(enc_calls) == 1 and enc_calls[0][0] == anim
          and r.path_taken == "native" and len(warns) == 1
          and "跳过" in warns[0], (r.ok, enc_calls, warns, r.path_taken))
    check("动图判定：多帧 GIF 为真，仅目标 JXL 触发跳过；静态 PNG 不触发",
          pipeline.is_animated_image(anim)
          and pipeline.should_skip_actions(anim, os.path.join(tmpdir, "x.jxl"))
          and not pipeline.should_skip_actions(anim, os.path.join(tmpdir, "x.webp"))
          and not pipeline.should_skip_actions(src8, os.path.join(tmpdir, "x.jxl")))
    # 9. 动图且无 ICC + 关闭保留颜色配置 → native 例外，不经 Pillow 单帧中转
    enc_calls.clear()
    r = pipeline.convert_one(anim, os.path.join(tmpdir, "anim_noicc.jxl"), True,
                             target_opts={"keep_icc": False})
    check("动图无 ICC + 关闭保留颜色配置：native 直编 GIF（不丢帧）",
          r.ok and len(enc_calls) == 1 and enc_calls[0][0] == anim
          and r.path_taken == "native", (r.ok, enc_calls, r.path_taken))

    # 带 ICC 的多帧 APNG、静态 PNG 仍须走 Pillow 中转剥 ICC
    from PIL import ImageCms
    apng_icc = os.path.join(tmpdir, "anim_icc.png")
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    fr[0].save(apng_icc, save_all=True, append_images=fr[1:], duration=100,
               loop=0, icc_profile=icc)
    enc_calls.clear()
    r = pipeline.convert_one(apng_icc, os.path.join(tmpdir, "anim_icc.jxl"), True,
                             target_opts={"keep_icc": False})
    check("带 ICC 的动图 + 关闭保留颜色配置：仍走 Pillow 中转",
          r.ok and len(enc_calls) == 1 and enc_calls[0][0].endswith(".png")
          and enc_calls[0][0] != apng_icc, (r.ok, enc_calls))

    enc_calls.clear()
    r = pipeline.convert_one(src8, os.path.join(tmpdir, "static_noicc.jxl"), True,
                             target_opts={"keep_icc": False})
    check("静态图 + 关闭保留颜色配置：仍走 Pillow 中转",
          r.ok and len(enc_calls) == 1 and enc_calls[0][0].endswith(".png")
          and enc_calls[0][0] != src8, (r.ok, enc_calls))
finally:
    converter.encode = _real_enc
    converter.decode = _real_dec
    converter.cjxl_supports_exr = _real_exr
    shutil.rmtree(tmpdir, ignore_errors=True)

failed = [n for n, ok in results if not ok]
print("\n%d/%d checks passed" % (len(results) - len(failed), len(results)))
print("ALL_OK" if not failed else "FAILED: " + ", ".join(failed))
sys.exit(0 if not failed else 1)
