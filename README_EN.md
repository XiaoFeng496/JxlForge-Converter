# JxlForge Converter

![License](https://img.shields.io/badge/License-GPL%20v3-blue.svg) ![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-blue) ![Python](https://img.shields.io/badge/python-3.10%2B-blue) [![Release](https://img.shields.io/github/v/release/XiaoFeng496/JxlForge-Converter?color=2ea44f&label=release)](../../releases/latest)

A Windows desktop tool that batch-converts **18 input formats** — including PNG / JPEG / HEIC / AVIF — to **six output formats: JPEG XL, JPEG, PNG, WebP, AVIF, and BMP**, with **JPEG XL as the flagship format**, chained image processing, live preview, advanced parameter tuning, and parallel scheduling.

Under the hood it wraps the official command-line tools of [libjxl](https://github.com/libjxl/libjxl), libjpegli, libwebp, and libavif in **PySide6**, alongside Pillow. The release build bundles all 9 CLI tools and the VC runtime — unzip and run, no separate engine installation needed.

[简体中文](README.md) | [繁體中文](README_TW.md) | **English**

**[Download the latest release →](../../releases/latest)** · No installer · Unzip and run · Bundled codec engines

> All code in this project is written in natural language with AI assistance.

> **Platform**: Windows 10 / 11 (on Windows 10 the dark title bar and rounded window corners are unavailable; everything else works). The release build depends on Windows CLI tools and the VC runtime. Built on cross-platform PySide6 and Pillow, the source version should run on macOS / Linux, but those builds are neither packaged nor verified — install the dependencies and corresponding CLI tools, then run `python main.py`.

---

## Screenshots

| Input | Output |
|:---:|:---:|
| <img src="docs/images/ui_input_en.png" width="380" alt="Input tab: thumbnail list with filtering"> | <img src="docs/images/ui_output_en.png" width="380" alt="Output tab: encoding parameters and destination"> |

**Advanced: Actions tab** — chain "resize → sharpen → compress" into one pipeline and run the whole batch once.

<img src="docs/images/ui_actions_en.png" width="100%" alt="Actions tab: chained image processing with live preview">

## Features

- **18 input formats**: PNG / APNG / GIF / JPEG / EXR / PPM / PGM / PFM / PAM / PGX / PBM / JXL / WebP / AVIF / BMP / TIFF / ICO / HEIC
- **6 output formats**: JPEG XL (flagship format), JPEG, PNG, WebP, AVIF, and BMP, each with its own encoding modes and advanced parameters
- **Unified metadata & color profile controls**: preserve or strip EXIF / XMP / ICC consistently across all output formats
- **Decoding & image info**: decode JXL → PNG/PNM and view basic image information
- **Action pipeline**: chain actions such as resize, sharpen, and compress; reorder or remove actions and run the whole batch
- **High-bit-depth processing**: preserve the bit depth of PNG / TIFF / JXL high-bit-depth inputs when edit actions are enabled
- **Live preview**: zoom, pan, and 1:1 viewing
- **Parallel scheduling & two-stage stop**: parallel conversion with size-based dual queues, an option to disable the dual queue and cap parallel processes; "Stop" gracefully finishes the current image, while "Force Stop" immediately terminates in-flight processes
- **Preserve source timestamps**: modification time + creation time
- **Six-tab design**: Input / Actions / Output / Status / Settings / About; persistent bottom buttons Convert / Stop / Close
- **Language**: Simplified Chinese / Traditional Chinese / English (takes effect after restart)
- **Theme**: Follow system / Light / Dark
- **Widget style**: Native and variants / Fusion
- **Persistent settings**: window position, output directory, filename template, custom history, theme, etc. are stored via QSettings (ini)

---

## Download & Run (Release Build)

1. Go to [the latest release](../../releases/latest), download `JxlForge-Converter_v<version>_win64.7z` (**recommended**, extracts natively on Windows 11) or the same version's `..._win64.zip`, and extract it anywhere.
2. Run `JxlForge Converter\JxlForge Converter.exe`.

The release build **bundles** cjxl / djxl / jxlinfo, cjpegli / djpegli, cwebp / dwebp, avifenc / avifdec, and `VCRUNTIME140(.1).dll` — **no separate libjxl installation or PATH setup is required**. The About tab and diagnostic snapshot show the detection results for each engine.

- The release package is not code-signed. On first run you may see one of these security prompts; if the file came from this repository's Releases, allow it:
  - Windows SmartScreen: "Windows protected your PC" → click "More info" → "Run anyway".
  - "Open File - Security Warning": "Unknown publisher / Do you want to run this software?" → click "Run".
- Some antivirus tools may falsely flag PyInstaller-packaged executables; this is normal.

---

## Run from Source (CLI Tools Required)

The source version **does not bundle engines**; choose your own CLI versions:

1. Install [libjxl](https://github.com/libjxl/libjxl) (cjxl / djxl / jxlinfo; recommended: **v0.13.0**, tested in this environment) and add its directory to your system **PATH**.
2. Install libjpegli (cjpegli / djpegli), libwebp (cwebp / dwebp), and libavif (avifenc / avifdec) as needed; missing tools cause the corresponding format to fall back to Pillow with a notice on the Status tab.
3. Optionally install `numpy~=2.2` for the 16-bit high-bit-depth action chain and Lanczos1 / 2 / 4; without it, high-bit-depth actions fall back to 8-bit with a notice and Lanczos1 / 2 / 4 fall back to Lanczos3.
4. Run `pip install -r requirements.txt`, then `python main.py` (or double-click `run.bat` / `run.pyw` for console-free launch).

---

## Project Layout

```
JxlForge-Converter/
├── main.py              # Development entry point (imports jxlforge.__main__:run)
├── run.bat             # One-click development launch (pythonw, no console)
├── run.pyw             # Console-free launch entry point (Python Launcher)
├── setup.py            # Environment / libjxl detection and install script
├── install_deps.sh     # Cross-platform dependency installer (macOS / Linux / WSL)
├── requirements.txt    # Python dependencies
├── packaging/          # Packaging & release config
│   ├── JxlForge Converter.spec   # PyInstaller spec (bundles i18n, LICENSE, numpy, and vendor_bin CLI tools)
│   ├── stage_tools.py           # Collects 9 official CLI tools and the VC runtime into vendor_bin before build
│   ├── check_qt_versions.py     # Qt version consistency gate (aborts on >=2 versions in one location)
│   ├── build_dist.bat           # One-click build + self-test gate (English, live streaming output)
│   ├── build_dist_zh.bat/.py    # Same, Chinese output
│   ├── make_release.bat/.py     # dist -> release archives ZIP + 7Z (English output)
│   ├── make_release_zh.bat/.py  # Same, Chinese output
│   └── _launch_app.py           # Production entry point (calls run())
├── jxlforge/           # Main package
│   ├── __main__.py     # Entry run() and --selftest
│   ├── main_window.py  # Main window and all interactions
│   ├── pipeline.py     # Conversion pipeline and multi-format routing
│   ├── processor.py    # Conversion tasks and action chain
│   ├── imagedoc.py     # ImageDoc and high-bit-depth transit
│   ├── converter.py    # Compatibility layer and tool discovery
│   ├── backends/       # jxl_cli / jpegli_cli / webp_cli / avif_cli / tools
│   ├── calibrate.py    # Power calibration
│   ├── power.py        # Power status
│   ├── formats.py      # Format decoding (PFM/PAM/PGX/PBM → PPM transit, etc.)
│   ├── combo_switch.py / no_flicker_combo.py  # Custom flicker-free combo box (keyboard prefix search)
│   ├── i18n.py         # i18n loader
│   └── i18n/           # Translation dictionaries (en_US.json / zh_TW.json)
├── tools/              # Tests, probes, and scripts
│   ├── run_tests.py    # Regression test entry point
│   ├── test_*.py       # Headless regression tests
│   ├── probe_*.py      # Behavior / performance probes
│   ├── extract_i18n.py / classify_i18n.py / check_i18n_coverage.py / i18n_wrap_source.py / apply_i18n_batch.py  # i18n toolchain
│   └── test_packaged_e2e.py  # Packaged build E2E self-test driver
├── docs/
│   ├── design-decisions.md   # Design decision records
│   └── i18n-workflow.md      # i18n workflow
├── LICENSE             # Full GPL v3 text
└── README_EN.md
```

---

## License

**GPL v3** (see [LICENSE](LICENSE)).

---

## Dependencies

- [libjxl](https://github.com/libjxl/libjxl) (cjxl / djxl / jxlinfo, BSD-3-Clause; bundled in the release build)
- [libjpegli](https://github.com/libjxl/libjxl) (cjpegli / djpegli, BSD-3-Clause; bundled in the release build)
- [libwebp](https://chromium.googlesource.com/webm/libwebp) (cwebp / dwebp, BSD-3-Clause; bundled in the release build)
- [libavif](https://github.com/AOMediaCodec/libavif) (avifenc / avifdec, BSD-2-Clause; bundled in the release build)
- [PySide6](https://doc.qt.io/qtforpython/) (Qt 6 bindings, pinned to `~=6.12.1` LTS, LGPL v3)
- [Pillow](https://python-pillow.org/) (MIT)
- [numpy](https://numpy.org/) (BSD-3-Clause; optional, for the 16-bit high-bit-depth action chain and Lanczos1 / 2 / 4, bundled in the release build)
- [pi-heif](https://github.com/bigcat88/pillow_heif/tree/master/pi-heif) (BSD-3-Clause; HEIC / HEIF input, decoder chain bundled in the release build, optional for source builds)
- Python 3.10+ (PSF License; release builds use 3.12)

---

## Known Limitations

- No code signing.
- JPEG XR (.jxr / HD Photo) is not supported: Pillow is not built with the corresponding decoder, adding the dependency has low benefit, so it is not included for now.
- Multi-page TIFF only converts page 0 (remaining pages are ignored).
- Animated images are only supported for GIF / APNG → JXL (encoded natively by cjxl, preserving frame delays and looping; edit actions are skipped with a notice). Converting to WebP / AVIF uses only frame 0; animated output is not supported. An APNG with an embedded ICC profile also falls back to a single frame when "Keep color profile" is turned off.
- As this is my first project, there are inevitably some shortcomings; feedback via Issues is welcome.

---

## Acknowledgements

- Layout and design ideas are partly inspired by [XnConvert](https://www.xnconvert.com/); this project is not affiliated with or endorsed by XnConvert.
- Core codec capability comes from open-source projects including [libjxl](https://github.com/libjxl/libjxl), libjpegli, libwebp, libavif, and [Pillow](https://python-pillow.org/).

---

## Contributing

Issues / PRs are welcome. For development, keep the headless regression tests in `tools/` green (they run on the PySide6 offscreen platform).

### For Developers (Build from Source)

```bat
git clone <your-repo-url> JxlForge-Converter
cd JxlForge-Converter
pip install -r requirements.txt
python main.py          REM Or double-click run.bat / run.pyw (recommended) for console-free launch
```

Build a release package (English or Chinese output):

```bat
packaging\build_dist.bat        REM English output
packaging\build_dist_zh.bat     REM Chinese output
```

> Build output goes to `JxlForge-Build/`, which sits **next to** the repo directory, not inside git. The exact path is automatically derived from the repo location by `packaging/build_dist.bat` (e.g. repo at `D:\x\JxlForge-Converter` → output at `D:\x\JxlForge-Build`). The Python interpreter is also auto-detected (`E:\Python\Python312\python.exe` → `py` → `python` on PATH), so no fixed drive letter is required.

It will: ① safely move the old `dist` (abort immediately if the move fails) ② run `stage_tools.py` to collect the 9 official CLI tools and the VC runtime ③ build with the spec (bundling `jxlforge/i18n/*.json`, LICENSE, numpy, and the tool directory) ④ check Qt family version consistency ⑤ run `exe --selftest`; missing resources or non-responsive tools fail loudly.

Pack the build into distributable archives (run the step above first):

```bat
packaging\make_release.bat      REM English output
packaging\make_release_zh.bat   REM Chinese output
```

Output goes to `JxlForge-Build\release\` with the version baked into the file name: `JxlForge-Converter_v<version>_win64.zip` / `.7z`. The version is read from `jxlforge/__init__.py`, so there is nothing to edit by hand. A pre-pack gate aborts if `dist` or the exe is missing, and warns when `selftest_report.txt` is not PASS.

The release build includes a `selftest`: run `JxlForge Converter.exe --selftest` from the command line to verify i18n resources, numpy, the presence / responsiveness of the 9 bundled CLI tools, and the end-to-end conversion pipeline. In source builds, transcoding test cases run only when cjxl / djxl are on PATH; otherwise they are marked SKIP.
