# -*- coding: utf-8 -*-
"""JxlForge Converter - 中文版一键打包脚本（one-folder, windowed）。

为什么中文放在 .py 而不是 .bat：Windows 的 cmd.exe 按系统 OEM 码页读取 .bat
文件本身，chcp 65001 只改“控制台输出”编码、改不了“文件解析”编码，所以 .bat
里写 UTF-8 中文会乱码（经典坑）。正确做法是 .bat 只做纯 ASCII 外壳（切 UTF-8
码页 + 调起本脚本），所有中文提示由 Python 用 UTF-8 输出，控制台已切 UTF-8 即
正常显示。这与项目里 tools/run_compare.bat + run_compare.py 的先例一致。
"""
import os
import sys
import subprocess
import datetime

# 双击 .bat 时由 bat 自己显示「按任意键」并 pause，本脚本就不再等一次按键
# （否则要按两次才能关窗）。直接跑 .py 时才自己等待。
NO_PAUSE = "--no-pause" in sys.argv[1:]


HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, ".."))
BUILD = os.path.normpath(os.path.join(HERE, "..", "..", "JxlForge-Build"))
SPEC = os.path.join(HERE, "JxlForge Converter.spec")
DIST = os.path.join(BUILD, "dist", "JxlForge Converter")
EXE = os.path.join(DIST, "JxlForge Converter.exe")
OLD = os.path.join(BUILD, "_dist_old_bak")
LOG = os.path.join(HERE, "build_dist_zh.log")


def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "[%s] %s" % (ts, msg)
    print(line)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def resolve_python():
    """只用存在性/which 判断，绝不运行 python 去探测（坏 PATH python 会带崩控制台）。"""
    cand = [r"E:\Python\Python312\python.exe"]
    for c in cand:
        if os.path.exists(c):
            return c
    for cmd in ("py", "python"):
        try:
            subprocess.run([cmd, "--version"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10)
            return cmd
        except Exception:
            pass
    return None


# Qt 版本一致性检查放在 check_qt_versions.py（中英文两个构建脚本共用一份实现）：
# 构建前查「装好的 PySide6」、构建后查「dist/_internal」，出现 ≥2 个 Qt 版本就中止。
# 背景见该模块的 docstring（v0.3.0 因混合安装混进 6.11.1 样式插件的事故）。
sys.path.insert(0, HERE)
import check_qt_versions  # noqa: E402


def main():
    open(LOG, "w", encoding="utf-8").close()
    log("===== build_dist_zh 开始 =====")
    py = resolve_python()
    if not py:
        print("未找到可用的 Python 解释器（需 3.10+ 且已安装 PyInstaller）。")
        print("请安装 Python 3.10+ 并加入 PATH，或安装到 E:\\Python\\Python312。")
        return 1
    log("解释器 = %s" % py)
    print("[信息] 使用 Python：%s" % py)

    # 构建前先查「装好的 PySide6」有没有混装（v0.3.0 的按钮外观事故就出在这）。
    # 放在改动 dist 之前：环境不干净就什么都别动。
    print("[预检] 检查 PySide6 环境的版本一致性...")
    if not check_qt_versions.check_environment(log, python_exe=py):
        return 1

    # 构建前把旧 dist 改名移开（不是删除，安全守卫安全）。
    if os.path.isdir(DIST):
        bak = OLD
        if os.path.isdir(bak):
            bak = "%s_%d" % (OLD, os.getpid())
        try:
            os.rename(DIST, bak)
            log("旧 dist 已移开 -> %s" % bak)
        except Exception as e:
            log("移开旧 dist 失败：%s" % e)
            print("[失败] 无法移开旧 dist：%s" % e)
            print("       通常是其它程序占用该目录，最常见：")
            print("       ① 上一次构建的 JxlForge Converter.exe 仍在运行；")
            print("       ② 资源管理器打开着该文件夹（预览窗格也会锁文件）；")
            print("       ③ 杀软正在扫描 dist 目录。")
            print("       请关闭占用进程后重试，不要继续打包——否则可能把")
            print("       旧 exe 当新包发出去，静默发错版本。")
            return 1

    os.chdir(REPO)
    # 收集随包白名单 CLI 工具（libjxl / jpegli / libwebp / libavif / VCRUNTIME）。
    # 放在移开旧 dist 之后、PyInstaller 之前：缺工具时不会毁坏已有产物。
    vendor_bin = os.path.join(HERE, "vendor_bin")
    print("[准备] 收集随包命令工具（jpegli / libwebp / libavif / libjxl）...")
    log("stage_tools 开始")
    rc_stage = subprocess.run([py, os.path.join(HERE, "stage_tools.py"),
                               "--dest", vendor_bin]).returncode
    log("stage_tools rc=%d" % rc_stage)
    if rc_stage != 0:
        print("[失败] 随包工具不完整，已中止打包（详见上方缺失清单）。")
        return rc_stage

    log("开始 PyInstaller ...")
    print("[构建] 正在用 PyInstaller 打包（约 1 分钟）...")
    rc = subprocess.run([
        py, "-m", "PyInstaller", SPEC, "--noconfirm",
        "--distpath", os.path.join(BUILD, "dist"),
        "--workpath", os.path.join(BUILD, "build"),
    ]).returncode
    log("PyInstaller rc=%d" % rc)
    if rc != 0:
        print("[失败] 打包失败，退出码 %d" % rc)
        print("       完整日志：%s" % LOG)
        return rc

    log("PyInstaller 完成")

    # 构建后再查一遍产物：环境一时干净，也可能收到旧 build/ 缓存里的陈文件。
    if not check_qt_versions.check_dir(os.path.join(DIST, "_internal"),
                                       "打包产物 _internal", log):
        bad = DIST + "_QtVersionMixed"
        try:
            os.rename(DIST, bad)
            log("不合格产物已隔离 -> %s" % bad)
            print("[提示] 不合格的产物已改名隔离：%s" % bad)
        except Exception as e:
            log("隔离不合格产物失败：%s" % e)
            print("[提示] 无法改名隔离，请手工删除：%s" % DIST)
        return 1

    print()
    print("[自检] 正在运行打包 exe 完整性检查...")
    log("selftest 开始")
    if not os.path.exists(EXE):
        print("[失败] 未找到生成的 exe：%s" % EXE)
        return 1
    rc = subprocess.run([EXE, "--selftest"]).returncode
    log("selftest rc=%d" % rc)
    if rc == 0:
        print()
        print("[成功] 构建完成且自检通过")
        print("       分发目录：%s" % DIST)
        print()
        print("===== 自检报告 =====")
        rep = os.path.join(DIST, "selftest_report.txt")
        if os.path.exists(rep):
            with open(rep, encoding="utf-8", errors="replace") as f:
                print(f.read())
        else:
            print("（无报告文件）")
        print("====================")
        return 0
    else:
        print()
        print("[失败] 自检未通过！分发目录可能缺少运行时资源（如 i18n）。")
        print("       详见：%s" % os.path.join(DIST, "selftest_report.txt"))
        return rc


def wait_any_key(msg):
    """等任意键关闭。

    真控制台下用 msvcrt.getch() 实现「任意键」；若 stdin 被重定向/无 tty
    （管道、CI、pythonw 等）则回退 input()，避免 getch 读不到控制台而卡死。
    """
    print(msg, end="", flush=True)
    try:
        if os.name == "nt" and sys.stdin is not None and sys.stdin.isatty():
            import msvcrt
            msvcrt.getch()
            print()
            return
    except Exception:
        pass
    try:
        input()
    except EOFError:
        pass


if __name__ == "__main__":
    code = main()
    if not NO_PAUSE:
        wait_any_key("构建脚本结束（rc=%s）。按任意键关闭。" % code)
    sys.exit(code)
