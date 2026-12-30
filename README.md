# JxlForge Converter

![License](https://img.shields.io/badge/License-GPL%20v3-blue.svg)

![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-blue)

![Python](https://img.shields.io/badge/python-3.10%2B-blue)

![Release](https://img.shields.io/github/v/release/XiaoFeng496/JxlForge-Converter?color=2ea44f\&label=release)

把 PNG / JPEG / HEIC / AVIF 等 **18 种输入格式**批量转换为 **JPEG XL、JPEG、PNG、WebP、AVIF、BMP 六种输出格式**的 Windows 桌面工具，以 **JPEG XL 为旗舰格式**，支持链式图像处理、实时预览、高级参数调整与并行调度。

底层以 **PySide6** 封装 [libjxl](https://github.com/libjxl/libjxl)、libjpegli、libwebp、libavif 官方命令行工具与 Pillow；发布版随包附带全部 9 个命令行工具与 VC 运行库，解压即用，无需另外安装引擎。

|          |                      |                         |
| -------- | -------------------- | ----------------------- |
| **简体中文** | [繁體中文](README_TW.md) | [English](README_EN.md) |

**[下载最新版 →](../../releases/latest)** · 免安装 · 解压即用 · 自带编解码引擎

> 本项目全部代码均以自然语言形式在 AI 辅助下完成。

> **平台**：Windows 10 / 11（Windows 10 上暗色标题栏与弹窗圆角不生效，其余功能正常）。发布版依赖 Windows 版官方 CLI 与 VC 运行库；源码态基于跨平台的 PySide6 与 Pillow，理论可在 macOS / Linux 运行，但未经打包验证，需自行安装依赖与对应命令行工具后执行 `python main.py`。

---

## 界面预览

|                      输入                      |                       输出                       |
| :------------------------------------------: | :--------------------------------------------: |
| <img src="docs/images/ui_input_zh.png" width="380" alt="输入页：缩略图列表与筛选"> | <img src="docs/images/ui_output_zh.png" width="380" alt="输出页：编码参数与输出位置"> |

**进阶：动作页** —— 把「调整大小 → 锐化 → 压缩」串成一条链，一次跑完整批。

![动作页：链式图像处理与实时预览](docs/images/ui_actions_zh.png)

## 功能特性

- **18 种输入格式**：PNG / APNG / GIF / JPEG / EXR / PPM / PGM / PFM / PAM / PGX / PBM / JXL / WebP / AVIF / BMP / TIFF / ICO / HEIC
- **6 种输出格式**：JPEG XL（旗舰格式）、JPEG、PNG、WebP、AVIF、BMP，各格式提供对应的编码模式与高级参数
- **统一元数据与颜色配置**：对所有输出格式统一控制 EXIF / XMP / ICC 的保留与剥离
- **解码与信息查看**：JXL → PNG/PNM 解码，查看图片基本信息
- **动作操作链**：链式组合调整大小、锐化、压缩等多种动作，支持上移 / 下移 / 移除与批量转换
- **高位深处理**：启用编辑动作时保留 PNG / TIFF / JXL 等高位深输入的位深
- **实时预览**：缩放、平移与 1:1 查看
- **并行调度与两段式停止**：按图片大小分队列并行转换，支持停用双队列与并行进程上限；「停止」等待当前图跑完，「强制停止」立即结束在途进程
- **保持源文件时间戳**：修改时间 + 创建时间
- **六标签页设计**：输入 / 动作 / 输出 / 状态 / 设置 / 关于；底部常驻 转换 / 停止 / 关闭
- **语言**：简体中文 / 繁體中文 / English（重启生效）
- **主题**：跟随系统 / 浅色 / 深色
- **控件样式**：原生及其变体 / Fusion
- **设置持久化**：窗口位置、输出目录、文件名模板、自定义历史、主题等设置存于 QSettings（ini）

---

## 下载与运行（发布版）

1. 前往 [Releases 最新版](../../releases/latest)，下载 `JxlForge-Converter_v<版本号>_win64.7z`（**推荐**，Windows 11 可直接解压）或同版本 `..._win64.zip`，解压到任意目录。
2. 运行 `JxlForge Converter\JxlForge Converter.exe`。

发布版**已随包附带** cjxl / djxl / jxlinfo、cjpegli / djpegli、cwebp / dwebp、avifenc / avifdec 与 `VCRUNTIME140(.1).dll`，**无需自行安装 libjxl 或配置 PATH**；「关于」页与诊断快照可查看各引擎的探测结果。

- 发布包未做代码签名，首次运行可能出现以下安全提示，确认文件来自本仓库 Releases 后放行即可：
  - Windows SmartScreen：「Windows 已保护你的电脑」→ 点「仍要运行」。
  - 「打开文件 - 安全警告」：「无法验证发布者。你确定要运行此软件吗？」（发行商：未知发布者）→ 点「运行」。
- 部分杀软对 PyInstaller 打包的程序可能误报，属正常现象。

---

## 从源码运行（需自行准备命令行工具）

源码态**不随包附带引擎**，由你自行选择各官方 CLI 的版本：

1. 安装 [libjxl](https://github.com/libjxl/libjxl)（cjxl / djxl / jxlinfo；建议 **v0.13.0**，本版在此环境下测试通过），并把所在目录加入系统 **PATH**。
2. 按需安装 libjpegli（cjpegli / djpegli）、libwebp（cwebp / dwebp）、libavif（avifenc / avifdec）；缺失时对应格式自动回退 Pillow 并在状态页提示。
3. 可选安装 `numpy~=2.2` 以启用 16-bit 高位深动作链与 Lanczos1 / 2 / 4；不装时按原策略降 8-bit 并提示，Lanczos1 / 2 / 4 回退到 Lanczos3。
4. `pip install -r requirements.txt` 后执行 `python main.py`（或双击 `run.bat` / `run.pyw` 无控制台启动）。

---

## 目录结构

```
JxlForge-Converter/
├── main.py              # 开发态启动入口（import jxlforge.__main__:run）
├── run.bat             # 开发态一键启动（pythonw 无控制台）
├── run.pyw             # 无控制台启动入口（Python Launcher 加载）
├── setup.py            # 环境与 libjxl 检测 / 安装脚本
├── install_deps.sh     # 跨平台（macOS / Linux / WSL）依赖安装脚本
├── requirements.txt    # Python 依赖清单
├── packaging/          # 打包与发布配置
│   ├── JxlForge Converter.spec   # PyInstaller 打包规格（随包带 i18n、LICENSE、numpy 与 vendor_bin 中的官方 CLI）
│   ├── stage_tools.py           # 构建前收集 9 个官方 CLI 与 VC 运行库到 vendor_bin
│   ├── check_qt_versions.py     # Qt 家族版本一致性门禁（同一处 ≥2 个版本即中止）
│   ├── build_dist.bat           # 一键打包 + 自检门禁（英文输出，构建过程实时流式打印）
│   ├── build_dist_zh.bat/.py    # 同上，中文输出版
│   ├── make_release.bat/.py     # dist → 发布压缩包 ZIP + 7Z（英文输出）
│   ├── make_release_zh.bat/.py  # 同上，中文输出版
│   └── _launch_app.py           # 生产打包入口（调用 run()）
├── jxlforge/           # 主程序包
│   ├── __main__.py     # 入口 run()、--selftest 自检
│   ├── main_window.py  # 主窗口与全部交互逻辑
│   ├── pipeline.py     # 转换管线与多格式路由
│   ├── processor.py    # 转换任务处理与动作链
│   ├── imagedoc.py     # ImageDoc 与高位深中转
│   ├── converter.py    # 兼容层与工具探测
│   ├── backends/       # jxl_cli / jpegli_cli / webp_cli / avif_cli / tools
│   ├── calibrate.py    # 功耗校准
│   ├── power.py        # 电源状态
│   ├── formats.py      # 格式解码实现（PFM/PAM/PGX/PBM → PPM 等中转解码）
│   ├── combo_switch.py / no_flicker_combo.py  # 自绘无闪烁下拉控件（支持键盘首字母搜索）
│   ├── i18n.py         # 国际化加载
│   └── i18n/           # 翻译字典（en_US.json / zh_TW.json）
├── tools/              # 测试、探针与脚本
│   ├── run_tests.py    # 回归测试入口
│   ├── test_*.py       # headless 回归测试
│   ├── probe_*.py      # 行为 / 性能探针
│   ├── extract_i18n.py / classify_i18n.py / check_i18n_coverage.py / i18n_wrap_source.py / apply_i18n_batch.py  # i18n 工具链
│   └── test_packaged_e2e.py  # 打包产物端到端自检驱动
├── docs/
│   ├── design-decisions.md   # 设计决策记录
│   └── i18n-workflow.md      # i18n 工作流程
├── LICENSE             # GPL v3 全文
└── README.md
```

---

## 协议

**GPL v3**（详见 [LICENSE](LICENSE)）。

---

## 依赖

- [libjxl](https://github.com/libjxl/libjxl)（cjxl / djxl / jxlinfo，BSD-3-Clause；发布版随包）
- [libjpegli](https://github.com/libjxl/libjxl)（cjpegli / djpegli，BSD-3-Clause；发布版随包）
- [libwebp](https://chromium.googlesource.com/webm/libwebp)（cwebp / dwebp，BSD-3-Clause；发布版随包）
- [libavif](https://github.com/AOMediaCodec/libavif)（avifenc / avifdec，BSD-2-Clause；发布版随包）
- [PySide6](https://doc.qt.io/qtforpython/)（Qt 6 绑定，固定 `~=6.12.1` LTS，LGPL v3）
- [Pillow](https://python-pillow.org/)（MIT）
- [numpy](https://numpy.org/)（BSD-3-Clause；可选，用于 16-bit 高位深动作链与 Lanczos1 / 2 / 4，发布版已强制带入）
- [pi-heif](https://github.com/bigcat88/pillow_heif/tree/master/pi-heif)（BSD-3-Clause；HEIC / HEIF 输入，发布版已自带解码链，源码态可选安装）
- Python 3.10+（PSF License；发布版基于 3.12 构建）

---

## 已知限制

- 未做代码签名。
- 暂不支持 JPEG XR（.jxr / HD Photo）：Pillow 当前未编译对应解码器，需引入额外依赖且收益低，暂不纳入。
- 多页 TIFF 仅转换第 0 页（其余页被忽略）。
- 动图仅支持 GIF / APNG → JXL（由 cjxl 原生编码，保留帧延时与循环；启用编辑动作时会跳过动作并提示）；输出 WebP / AVIF 时仅转换第 0 帧，不支持动图。带 ICC 的 APNG 若关闭「保留颜色配置」，同样退化为单帧。
- 本人的首个项目，难免存在一些不足之处，欢迎在 Issues 反馈问题。

---

## 致谢

- 界面布局与设计思路部分参考了 [XnConvert](https://www.xnconvert.com/)，特此致谢；本项目与 XnConvert 无任何隶属或背书关系。
- 核心编解码能力来自 [libjxl](https://github.com/libjxl/libjxl)、libjpegli、libwebp、libavif 与 [Pillow](https://python-pillow.org/) 等开源项目。

---

## 贡献

欢迎提 Issue / PR。开发态请保持 `tools/` 下 headless 回归测试绿灯（PySide6 offscreen 平台运行）。

### 面向开发者（从源码构建）

```bat
git clone <your-repo-url> JxlForge-Converter
cd JxlForge-Converter
pip install -r requirements.txt
python main.py          REM 或双击 run.bat/run.pyw（推荐） 无控制台启动
```

打包发布版（英文 / 中文输出二选一）：

```bat
packaging\build_dist.bat        REM 英文输出
packaging\build_dist_zh.bat     REM 中文输出
```

> 打包产物输出到仓库外、与仓库**同级**的 `JxlForge-Build/`（具体位置由 `packaging/build_dist.bat` 按仓库实际所在盘符/路径自动推算，例如仓库在 `D:\x\JxlForge-Converter` 则落到 `D:\x\JxlForge-Build`），不进 git。Python 解释器同样自动解析（`E:\Python\Python312\python.exe` → `py` → PATH 上的 `python`），无需固定盘符。

它会：① 安全挪走旧 dist（移开失败即中止）② 调用 `stage_tools.py` 收集 9 个官方 CLI 与 VC 运行库 ③ 用 spec 打包（`jxlforge/i18n/*.json`、LICENSE、numpy 与工具目录一并带进包）④ 校验 Qt 家族版本一致性 ⑤ 跑 `exe --selftest` 自检，漏打资源或工具不可启动会红字报警。

打包成分发压缩包（须先完成上一步）：

```bat
packaging\make_release.bat      REM 英文输出
packaging\make_release_zh.bat   REM 中文输出
```

输出到 `JxlForge-Build\release\`，文件名自动带版本号 `JxlForge-Converter_v<版本>_win64.zip` / `.7z`（版本号从 `jxlforge/__init__.py` 读取，不用手改）。打包前有门禁：dist 或 exe 缺失即中止，`selftest_report.txt` 非 PASS 会警告。

发布包内置 `selftest` 自检：命令行 `JxlForge Converter.exe --selftest` 可验证 i18n 资源、numpy 与 9 个随包 CLI 的存在 / 可启动性，以及端到端转码管线；源码态仅当 cjxl / djxl 在 PATH 时执行转码用例，缺失则标记 SKIP。
