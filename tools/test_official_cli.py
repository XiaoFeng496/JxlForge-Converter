# -*- coding: utf-8 -*-
"""官方 CLI 后端（jpegli / libwebp / libavif）与统一路由的回归测试。

覆盖：
  * tools.find_tool 的查找优先级：自带 bin 目录 → search_dirs → 常见安装目录；
  * 三个后端的 build_args / 标签 / 工具缺失返回；
  * pipeline.target_format 扩展名映射与 _target_options 推断；
  * encode_source 路由到 jpg/webp/avif/bmp：参数、tag、path_taken；
  * 工具缺失时 Pillow 回退并写入警告（AVIF 高位深额外标注仅 8-bit）；
  * imagedoc.avif_bit_depth 解析 ISOBMFF ``pixi`` 盒（8/10/12 位）；
  * 高位深 AVIF 经 avifdec -d 16（打桩）读入 16bit ImageDoc。
"""
import os
import struct
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jxlforge import converter as conv_mod
from jxlforge import imagedoc, pipeline
from jxlforge.backends import avif_cli, jpegli_cli, tools, webp_cli

failures = []
total = 0


def check(name, ok, detail=""):
    global total
    total += 1
    if ok:
        print("PASS  " + name)
    else:
        print("FAIL  " + name + (("  " + str(detail)) if detail else ""))
        failures.append(name)


TMP = tempfile.mkdtemp(prefix="jxlforge_cli_test_")


def touch(path):
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    with open(path, "wb") as f:
        f.write(b"x")
    return path


# ---------------------------------------------------------------------------
# 1. tools.find_tool 优先级
# ---------------------------------------------------------------------------
_b_env = os.path.join(TMP, "bundle_bin")
_b_search = os.path.join(TMP, "search_bin")
_b_win = os.path.join(TMP, "win_bin")
_exe = "fake_tool.exe" if os.name == "nt" else "fake_tool"
_old_env = os.environ.get("JXLFORGE_BIN_DIR")
try:
    os.environ["JXLFORGE_BIN_DIR"] = _b_env
    dirs = tools.bundled_bin_dirs()
    check("bundled_bin_dirs 首位为 JXLFORGE_BIN_DIR 覆盖",
          dirs and os.path.normcase(dirs[0]) == os.path.normcase(os.path.abspath(_b_env)))
    check("bundled_bin_dirs 含源码态 <pkg>/bin", any(
        os.path.normcase(d) == os.path.normcase(os.path.join(
            os.path.dirname(os.path.abspath(imagedoc.__file__)),
            "bin")) for d in dirs))

    p_env = touch(os.path.join(_b_env, _exe))
    p_search = touch(os.path.join(_b_search, _exe))
    p_win = touch(os.path.join(_b_win, _exe))
    # 环境覆盖目录优先于 search_dirs / windows_dirs
    got = tools.find_tool("fake_tool", search_dirs=[_b_search], windows_dirs=[_b_win])
    check("find_tool：自带 bin 优先于 search_dirs", got == p_env, got)
    # 删除自带 bin 的文件后，search_dirs 优先于 windows_dirs
    os.remove(p_env)
    got = tools.find_tool("fake_tool", search_dirs=[_b_search], windows_dirs=[_b_win])
    check("find_tool：search_dirs 次之", got == p_search, got)
    os.remove(p_search)
    got = tools.find_tool("fake_tool", search_dirs=[_b_search], windows_dirs=[_b_win])
    if os.name == "nt":
        check("find_tool：windows_dirs 最后兜底", got == p_win, got)
    else:
        check("find_tool：非 Windows 忽略 windows_dirs（找不到）", got is None, got)
    check("find_tool：不存在返回 None", tools.find_tool("definitely_not_a_tool_x") is None)
finally:
    if _old_env is None:
        os.environ.pop("JXLFORGE_BIN_DIR", None)
    else:
        os.environ["JXLFORGE_BIN_DIR"] = _old_env


# ---------------------------------------------------------------------------
# 2. build_args 与标签
# ---------------------------------------------------------------------------
a = jpegli_cli.build_args("in.png", "out.jpg", quality=85)
check("cjpegli args 基本形态",
      a[:3] == ["cjpegli", "in.png", "out.jpg"] and "--quiet" in a
      and a[a.index("-q") + 1] == "85", a)
a = jpegli_cli.build_args("in.png", "out.jpg", quality=0, subsampling="420", progressive=1)
check("cjpegli q 下限夹到 1 且支持色度采样/渐进",
      a[a.index("-q") + 1] == "1" and "--chroma_subsampling=420" in a
      and a[a.index("-p") + 1] == "1", a)
a = jpegli_cli.build_args("in.png", "out.jpg", quality=150)
check("cjpegli q 上限夹到 100", a[a.index("-q") + 1] == "100", a)

a = webp_cli.build_args("in.png", "out.webp", quality=70)
check("cwebp 有损 args",
      a[:2] == ["cwebp", "in.png"] and a[a.index("-o") + 1] == "out.webp"
      and a[a.index("-q") + 1] == "70" and "-lossless" not in a
      and a[a.index("-metadata") + 1] == "all", a)
a = webp_cli.build_args("in.png", "out.webp", lossless=True)
check("cwebp 无损最高档参数完整",
      all(x in a for x in ("-lossless", "-m", "6", "-q", "100", "-exact"))
      and a[a.index("-m") + 1] == "6" and a[a.index("-q") + 1] == "100", a)
a = webp_cli.build_args("in.png", "out.webp", quality=60, method=4, metadata=None)
check("cwebp 有损可调 method，metadata 可关",
      a[a.index("-m") + 1] == "4" and "-metadata" not in a, a)

a = avif_cli.build_args("in.png", "out.avif", quality=60, depth=10)
check("avifenc 有损 args 含位深/速度/采样",
      a[:3] == ["avifenc", "in.png", "out.avif"] and a[a.index("-d") + 1] == "10"
      and a[a.index("-q") + 1] == "60" and a[a.index("-s") + 1] == "6"
      and a[a.index("-y") + 1] == "420", a)
a = avif_cli.build_args("in.png", "out.avif", lossless=True, depth=12, jobs=4)
check("avifenc 无损 args（-l，无 -q/-s）",
      "-l" in a and "-q" not in a and a[a.index("-d") + 1] == "12"
      and a[a.index("-j") + 1] == "4", a)
a = avif_cli.build_args("in.png", "out.avif", quality=50, depth=9, speed=2, subsampling="444")
check("avifenc 非法位深回落 8 且支持 speed/subsampling 覆盖",
      a[a.index("-d") + 1] == "8" and a[a.index("-s") + 1] == "2"
      and a[a.index("-y") + 1] == "444", a)
a = avif_cli.build_args("in.png", "out.avif", lossless=True, depth=10, speed=3)
check("avifenc 无损显式 speed 时仍带 -s",
      "-l" in a and a[a.index("-s") + 1] == "3" and a[a.index("-d") + 1] == "10", a)

a = jpegli_cli.build_args("in.png", "out.jpg", quality=80,
                          xyb=True, std_quant=True, noadaptive_quantization=True)
check("cjpegli 支持 --xyb/--std_quant/--noadaptive_quantization",
      all(x in a for x in ("--xyb", "--std_quant", "--noadaptive_quantization")), a)
a = jpegli_cli.build_args("in.png", "out.jpg", quality=80,
                          progressive=2, fixed_code=True)
check("cjpegli --fixed_code 强制 -p 0",
      "--fixed_code" in a and a[a.index("-p") + 1] == "0", a)

a = webp_cli.build_args("in.png", "out.webp", quality=80, sharpness=5,
                        target_size_kb=128)
check("cwebp 支持 -sharpness 与 -size(KB→字节)",
      a[a.index("-sharpness") + 1] == "5"
      and a[a.index("-size") + 1] == str(128 * 1024), a)
a = webp_cli.build_args("in.png", "out.webp", lossless=True, target_size_kb=128)
check("cwebp 无损忽略 -size（cwebp 无损不支持目标大小）",
      "-size" not in a and a[a.index("-m") + 1] == "6"
      and a[a.index("-q") + 1] == "100", a)

# encode/decode 打桩 run_command 检查 tag 与 argv 替换
_runs = []
_old_run = conv_mod.run_command
_old_find = {m: m.find_tool for m in (jpegli_cli, webp_cli, avif_cli)}


def _rec_run(args, priority=None, **kw):
    _runs.append(list(args))
    return True, "ok", ""


conv_mod.run_command = _rec_run
jpegli_cli.find_tool = lambda n: "C:/bin/" + n
webp_cli.find_tool = lambda n: "C:/bin/" + n
avif_cli.find_tool = lambda n: "C:/bin/" + n
try:
    _runs.clear()
    r = jpegli_cli.encode("a.png", "b.jpg", quality=85)
    check("jpegli encode tag=[JPEGLI, q85] 且可执行路径落到 argv[0]",
          r[0] and r[2] == "[JPEGLI, q85]" and _runs[-1][0].endswith("cjpegli"), r)
    r = jpegli_cli.decode("a.jpg", "b.png", bitdepth=16)
    check("djpegli decode 16bit 加 --bitdepth=16 且不输出高位深时不加",
          r[0] and "--bitdepth=16" in _runs[-1]
          and (jpegli_cli.decode("a.jpg", "b.pam"), "--bitdepth=16" not in _runs[-1])[0])

    r = webp_cli.encode("a.png", "b.webp", lossless=True)
    check("webp encode 无损 tag", r[0] and r[2] == "[WebP, lossless]", r)
    r = webp_cli.encode("a.png", "b.webp", quality=70)
    check("webp encode 有损 tag", r[0] and r[2] == "[WebP, q70]", r)
    r = webp_cli.decode("a.webp", "b.png")
    check("dwebp decode 使用 -o", r[0] and _runs[-1][1:4] == ["a.webp", "-o", "b.png"], _runs[-1])

    r = avif_cli.encode("a.png", "b.avif", depth=10, quality=75)
    check("avif encode 有损 tag 带位深", r[0] and r[2] == "[AVIF, q75, 10bit]", r)
    r = avif_cli.encode("a.png", "b.avif", depth=12, lossless=True)
    check("avif encode 无损 tag 带位深", r[0] and r[2] == "[AVIF, lossless, 12bit]", r)
    r = avif_cli.decode("a.avif", "b.png")
    check("avifdec decode 默认 -d 16", r[0] and _runs[-1][1:4] == ["-d", "16", "a.avif"], _runs[-1])
finally:
    conv_mod.run_command = _old_run
    for m, f in _old_find.items():
        m.find_tool = f


# ---------------------------------------------------------------------------
# 3. pipeline：目标格式映射 / 目标参数
# ---------------------------------------------------------------------------
check("target_format 映射",
      pipeline.target_format("a.jxl") == "jxl"
      and pipeline.target_format("a.PNG") == "png"
      and pipeline.target_format("a.jpeg") == "jpg"
      and pipeline.target_format("a.webp") == "webp"
      and pipeline.target_format("a.avif") == "avif"
      and pipeline.target_format("a.bmp") == "bmp")
o = pipeline._target_options({"distance": 0}, None)
check("_target_options：distance=0 推断无损，q 落 100",
      o["lossless"] is True and o["quality"] == 100 and o["avif_depth"] == 8, o)
o = pipeline._target_options(None, {"quality": 55, "lossless": False, "avif_depth": 12})
check("_target_options：显式 target_opts 透传并夹取",
      o["quality"] == 55 and o["lossless"] is False and o["avif_depth"] == 12, o)
o = pipeline._target_options(None, {"avif_depth": 99})
check("_target_options：非法 avif_depth 回落 8", o["avif_depth"] == 8, o)


# ---------------------------------------------------------------------------
# 4. encode_source：PNG → jpg/webp/avif/bmp 与缺失工具回退
# ---------------------------------------------------------------------------
from PIL import Image

src_png = os.path.join(TMP, "src.png")
Image.new("RGB", (8, 8), (120, 60, 200)).save(src_png)

_runs.clear()
conv_mod.run_command = _rec_run
jpegli_cli.find_tool = lambda n: "C:/bin/" + n
webp_cli.find_tool = lambda n: "C:/bin/" + n
avif_cli.find_tool = lambda n: "C:/bin/" + n
try:
    out_jpg = os.path.join(TMP, "o.jpg")
    warnings = []
    r = pipeline.encode_source(src_png, out_jpg, [], warnings=warnings,
                               target_opts={"quality": 88, "lossless": False})
    check("PNG→JPG：走 cjpegli，path_taken=pillow_to_jpg",
          r.ok and r.path_taken == "pillow_to_jpg" and r.tag == "[JPEGLI, q88]"
          and _runs and "-q" in _runs[-1] and "88" in _runs[-1], (r, warnings))
    check("PNG→JPG：8bit 源不产生高位深警告", warnings == [], warnings)

    out_webp = os.path.join(TMP, "o.webp")
    r = pipeline.encode_source(src_png, out_webp, [],
                               target_opts={"quality": 70, "lossless": True})
    check("PNG→WebP 无损：参数为 -lossless -m 6 -q 100 -exact，tag=[WebP, lossless]",
          r.ok and r.path_taken == "pillow_to_webp" and r.tag == "[WebP, lossless]"
          and all(x in _runs[-1] for x in ("-lossless", "-m", "6", "-exact")), r)

    out_avif = os.path.join(TMP, "o.avif")
    r = pipeline.encode_source(src_png, out_avif, [],
                               target_opts={"quality": 75, "lossless": False, "avif_depth": 10})
    check("PNG→AVIF 10bit：avifenc 收到 -d 10 -q 75，tag带位深",
          r.ok and r.path_taken == "pillow_to_avif" and r.tag == "[AVIF, q75, 10bit]"
          and _runs[-1][_runs[-1].index("-d") + 1] == "10"
          and _runs[-1][_runs[-1].index("-q") + 1] == "75", (r, _runs[-1]))

    out_bmp = os.path.join(TMP, "o.bmp")
    n_before = len(_runs)
    r = pipeline.encode_source(src_png, out_bmp, [])
    with open(out_bmp, "rb") as f:
        head = f.read(2)
    check("PNG→BMP：Pillow 直存（不走 CLI），文件头 BM",
          r.ok and r.path_taken == "pillow_to_bmp" and head == b"BM"
          and len(_runs) == n_before and os.path.getsize(out_bmp) > 0, r)
finally:
    conv_mod.run_command = _old_run
    for m, f in _old_find.items():
        m.find_tool = f

# 缺工具 → Pillow 回退 + 警告
jpegli_cli.find_tool = lambda n: None
webp_cli.find_tool = lambda n: None
avif_cli.find_tool = lambda n: None
try:
    warnings = []
    out_jpg2 = os.path.join(TMP, "fb.jpg")
    r = pipeline.encode_source(src_png, out_jpg2, [], warnings=warnings,
                               target_opts={"quality": 80, "lossless": False})
    with open(out_jpg2, "rb") as f:
        jhead = f.read(2)
    check("缺 cjpegli：Pillow 回退生成 JPEG 并写警告",
          r.ok and r.path_taken == "pillow_to_jpg" and jhead == b"\xff\xd8"
          and any("cjpegli" in w for w in warnings), (r, warnings))

    warnings = []
    out_webp2 = os.path.join(TMP, "fb.webp")
    r = pipeline.encode_source(src_png, out_webp2, [], warnings=warnings,
                               target_opts={"lossless": True})
    check("缺 cwebp：Pillow 无损回退并写警告",
          r.ok and r.path_taken == "pillow_to_webp" and r.tag == "[WebP, lossless]"
          and any("cwebp" in w for w in warnings), (r, warnings))

    warnings = []
    out_avif2 = os.path.join(TMP, "fb.avif")
    r = pipeline.encode_source(src_png, out_avif2, [], warnings=warnings,
                               target_opts={"avif_depth": 10, "quality": 75})
    check("缺 avifenc：Pillow 8-bit 回退并警告高位深仅 8-bit",
          r.ok and r.path_taken == "pillow_to_avif"
          and any("avifenc" in w for w in warnings)
          and any("8-bit" in w for w in warnings), (r, warnings))
finally:
    for m, f in _old_find.items():
        m.find_tool = f


# ---------------------------------------------------------------------------
# 5. avif_bit_depth：pixi 盒解析
# ---------------------------------------------------------------------------
def make_fake_avif(path, bits):
    body = b"\x00\x00\x00\x00" + bytes([len(bits)]) + bytes(bits)
    box = struct.pack(">I", 8 + len(body)) + b"pixi" + body
    ftyp = struct.pack(">I", 16) + b"ftyp" + b"avif" + b"\x00\x00\x00\x00"
    with open(path, "wb") as f:
        f.write(ftyp + box)
    return path


p10 = make_fake_avif(os.path.join(TMP, "d10.avif"), [10, 10, 10])
p12 = make_fake_avif(os.path.join(TMP, "d12.avif"), [12, 12, 12])
p8 = make_fake_avif(os.path.join(TMP, "d8.avif"), [8, 8, 8])
pnone = os.path.join(TMP, "none.avif")
with open(pnone, "wb") as f:
    f.write(b"\x00\x00\x00\x0cJXL \r\n\x87\n")
check("avif_bit_depth 解析 10bit", imagedoc.avif_bit_depth(p10) == 10)
check("avif_bit_depth 解析 12bit", imagedoc.avif_bit_depth(p12) == 12)
check("avif_bit_depth 解析 8bit", imagedoc.avif_bit_depth(p8) == 8)
check("avif_bit_depth 无 pixi 返回 None", imagedoc.avif_bit_depth(pnone) is None)
check("probe_bit_depth 对 10bit AVIF 返回 10-bit",
      imagedoc.probe_bit_depth(p10) == "10-bit", imagedoc.probe_bit_depth(p10))
check("probe_bit_depth 对 8bit AVIF 返回 None",
      imagedoc.probe_bit_depth(p8) is None)


# ---------------------------------------------------------------------------
# 6. 高位深 AVIF 读入：avifdec -d 16 → 16bit PNG → ImageDoc(16bit)
# ---------------------------------------------------------------------------
if imagedoc.NUMPY_AVAILABLE:
    import numpy as np
    avif_src = make_fake_avif(os.path.join(TMP, "hd.avif"), [10, 10, 10])
    _saved_decode = avif_cli.decode
    _dec_args = []

    def _fake_avif_dec(inp, outp, depth=16, priority=None):
        _dec_args.append((inp, outp, depth))
        arr = (np.arange(4, dtype=np.uint16).reshape(2, 2) * 8000)
        imagedoc.write_png16(outp, arr)
        return True, "ok"

    avif_cli.decode = _fake_avif_dec
    try:
        tlist = []
        doc = imagedoc.load_high_depth_doc(
            avif_src, tlist, lambda a, b: (False, "unused"),
            lambda a, b: (False, "unused"))
        check("高位深 AVIF 读入：先调 avifdec -d 16",
              _dec_args and _dec_args[0][0] == avif_src and _dec_args[0][2] == 16, _dec_args)
        _ok_hd = (doc.bit_depth == 16 and int(np.asarray(doc.data).size) == 4
                  and float(np.asarray(doc.data).max()) > 0.3)
        check("高位深 AVIF 读入：得到 16bit ImageDoc 且数值保真", _ok_hd,
              (doc.bit_depth, np.asarray(doc.data).shape))
        check("高位深 AVIF 读入：临时 PNG 登记进 tmp_files",
              any(p.lower().endswith(".png") for p in tlist), tlist)
    finally:
        avif_cli.decode = _saved_decode

    # avifdec 缺失 → can_preserve_high_depth False
    _saved_ft = avif_cli.find_tool
    avif_cli.find_tool = lambda n: None
    try:
        check("avifdec 缺失：can_preserve_high_depth(高位深 AVIF)=False",
              imagedoc.can_preserve_high_depth(avif_src) is False)
    finally:
        avif_cli.find_tool = _saved_ft
else:
    check("numpy 可用（跳过高位深 AVIF 测试）", True)


print("\nTOTAL %d, FAIL %d" % (total, len(failures)))
if failures:
    print("FAILED: " + ", ".join(failures))
    sys.exit(1)
