# JxlForge Converter

![License](https://img.shields.io/badge/License-GPL%20v3-blue.svg) ![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-blue) ![Python](https://img.shields.io/badge/python-3.10%2B-blue) [![Release](https://img.shields.io/github/v/release/XiaoFeng496/JxlForge-Converter?color=2ea44f&label=release)](../../releases/latest)

把 PNG / JPEG / HEIC / AVIF 等 **18 種輸入格式**批次轉換為 **JPEG XL、JPEG、PNG、WebP、AVIF、BMP 六種輸出格式**的 Windows 桌面工具，以 **JPEG XL 為旗艦格式**，支援鏈式影像處理、即時預覽、進階參數調整與並行排程。

底層以 **PySide6** 封裝 [libjxl](https://github.com/libjxl/libjxl)、libjpegli、libwebp、libavif 官方命令列工具與 Pillow；發布版隨包附帶全部 9 個命令列工具與 VC 執行階段，解壓即用，無需另外安裝引擎。

[簡體中文](README.md) | **繁體中文** | [English](README_EN.md)

**[下載最新版 →](../../releases/latest)** · 免安裝 · 解壓即用 · 內建編解碼引擎

> 本專案全部程式碼均以自然語言形式在 AI 輔助下完成。

> **平台**：Windows 10 / 11（Windows 10 上暗色標題欄與視窗圓角不生效，其餘功能正常）。發布版依賴 Windows 版官方 CLI 與 VC 執行階段；原始碼態基於跨平台的 PySide6 與 Pillow，理論可在 macOS / Linux 執行，但未經打包驗證，需自行安裝依賴與對應命令列工具後執行 `python main.py`。

---

## 介面預覽

| 輸入 | 輸出 |
|:---:|:---:|
| <img src="docs/images/ui_input_tw.png" width="380" alt="輸入頁：縮圖清單與篩選"> | <img src="docs/images/ui_output_tw.png" width="380" alt="輸出頁：編碼參數與輸出路徑"> |

**進階：動作頁** —— 把「調整大小 → 銳化 → 壓縮」串成一條鏈，一次跑完整批。

<img src="docs/images/ui_actions_tw.png" width="100%" alt="動作頁：鏈式影像處理與即時預覽">

## 功能特性

- **18 種輸入格式**：PNG / APNG / GIF / JPEG / EXR / PPM / PGM / PFM / PAM / PGX / PBM / JXL / WebP / AVIF / BMP / TIFF / ICO / HEIC
- **6 種輸出格式**：JPEG XL（旗艦格式）、JPEG、PNG、WebP、AVIF、BMP，各格式提供對應的編碼模式與進階參數
- **統一後設資料與色彩設定檔**：對所有輸出格式統一控制 EXIF / XMP / ICC 的保留與剝離
- **解碼與資訊檢視**：JXL → PNG/PNM 解碼，檢視圖片基本資訊
- **動作操作鏈**：鏈式組合調整大小、銳化、壓縮等多種動作，支援上移 / 下移 / 移除與批次轉換
- **高位元深處理**：啟用編輯動作時保留 PNG / TIFF / JXL 等高位元深輸入的位元深
- **即時預覽**：縮放、平移與 1:1 檢視
- **並行排程與兩段式停止**：按圖片大小分佇列並行轉換，支援停用雙佇列與並行處理序上限；「停止」等待目前影像跑完，「強制停止」立即結束在途處理序
- **保留來源檔案時間戳**：修改時間 + 建立時間
- **六標籤頁設計**：輸入 / 動作 / 輸出 / 狀態 / 設定 / 關於；底部常駐 轉換 / 停止 / 關閉
- **語言**：簡體中文 / 繁體中文 / English（重啟生效）
- **主題**：跟隨系統 / 淺色 / 深色
- **控制項樣式**：原生及其變體 / Fusion
- **設定持久化**：視窗位置、輸出目錄、檔名範本、自訂歷史、主題等設定存於 QSettings（ini）

---

## 下載與執行（發布版）

1. 前往 [Releases 最新版](../../releases/latest)，下載 `JxlForge-Converter_v<版本號>_win64.7z`（**推薦**，Win11 可直接解壓）或同版本 `..._win64.zip`，解壓到任意目錄。
2. 執行 `JxlForge Converter\JxlForge Converter.exe`。

發布版**已隨包附帶** cjxl / djxl / jxlinfo、cjpegli / djpegli、cwebp / dwebp、avifenc / avifdec 與 `VCRUNTIME140(.1).dll`，**無需自行安裝 libjxl 或設定 PATH**；「關於」頁與診斷快照可查看各引擎的偵測結果。

- 發布包未做程式碼簽名，首次執行可能出現以下安全提示，確認檔案來自本倉庫 Releases 後放行即可：
  - Windows SmartScreen：「Windows 已保護你的電腦」→ 點「仍要執行」。
  - 「開啟檔案 - 安全性警告」：「無法驗證發行者。您確定要執行此軟體嗎？」（發行者：未知發行者）→ 點「執行」。
- 部分防毒軟體對 PyInstaller 打包的程式可能誤報，屬正常現象。

---

## 從原始碼執行（需自行準備命令列工具）

原始碼態**不隨包附帶引擎**，由你自行選擇各官方 CLI 的版本：

1. 安裝 [libjxl](https://github.com/libjxl/libjxl)（cjxl / djxl / jxlinfo；建議 **v0.13.0**，本版在此環境下測試通過），並把所在目錄加入系統 **PATH**。
2. 按需安裝 libjpegli（cjpegli / djpegli）、libwebp（cwebp / dwebp）、libavif（avifenc / avifdec）；缺失時對應格式自動回退 Pillow 並在狀態頁提示。
3. 可選安裝 `numpy~=2.2` 以啟用 16-bit 高位元深動作鏈與 Lanczos1 / 2 / 4；未裝時按原策略降 8-bit 並提示，Lanczos1 / 2 / 4 回退到 Lanczos3。
4. `pip install -r requirements.txt` 後執行 `python main.py`（或雙擊 `run.bat` / `run.pyw` 無控制台啟動）。

---

## 目錄結構

```
JxlForge-Converter/
├── main.py              # 開發態啟動入口（import jxlforge.__main__:run）
├── run.bat             # 開發態一鍵啟動（pythonw 無控制台）
├── run.pyw             # 無控制台啟動入口（Python Launcher 載入）
├── setup.py            # 環境與 libjxl 檢測 / 安裝腳本
├── install_deps.sh     # 跨平台（macOS / Linux / WSL）依賴安裝腳本
├── requirements.txt    # Python 依賴清單
├── packaging/          # 打包與發布設定
│   ├── JxlForge Converter.spec   # PyInstaller 打包規格（隨包帶 i18n、LICENSE、numpy 與 vendor_bin 中的官方 CLI）
│   ├── stage_tools.py           # 建置前收集 9 個官方 CLI 與 VC 執行階段到 vendor_bin
│   ├── check_qt_versions.py     # Qt 家族版本一致性門禁（同一處 ≥2 個版本即中止）
│   ├── build_dist.bat           # 一鍵打包 + 自檢門禁（英文輸出，建置過程即時串流輸出）
│   ├── build_dist_zh.bat/.py    # 同上，中文輸出版
│   ├── make_release.bat/.py     # dist → 發布壓縮檔 ZIP + 7Z（英文輸出）
│   ├── make_release_zh.bat/.py  # 同上，中文輸出版
│   └── _launch_app.py           # 生產打包入口（呼叫 run()）
├── jxlforge/           # 主程式套件
│   ├── __main__.py     # 入口 run()、--selftest 自檢
│   ├── main_window.py  # 主視窗與全部互動邏輯
│   ├── pipeline.py     # 轉換管線與多格式路由
│   ├── processor.py    # 轉換任務處理與動作鏈
│   ├── imagedoc.py     # ImageDoc 與高位元深中轉
│   ├── converter.py    # 相容層與工具偵測
│   ├── backends/       # jxl_cli / jpegli_cli / webp_cli / avif_cli / tools
│   ├── calibrate.py    # 功耗校正
│   ├── power.py        # 電源狀態
│   ├── formats.py      # 格式解碼實作（PFM/PAM/PGX/PBM → PPM 等中轉解碼）
│   ├── combo_switch.py / no_flicker_combo.py  # 自繪無閃爍下拉控制項（支援鍵盤首字母搜尋）
│   ├── i18n.py         # 國際化載入
│   └── i18n/           # 翻譯字典（en_US.json / zh_TW.json）
├── tools/              # 測試、探針與腳本
│   ├── run_tests.py    # 回歸測試入口
│   ├── test_*.py       # headless 回歸測試
│   ├── probe_*.py      # 行為 / 效能探針
│   ├── extract_i18n.py / classify_i18n.py / check_i18n_coverage.py / i18n_wrap_source.py / apply_i18n_batch.py  # i18n 工具鏈
│   └── test_packaged_e2e.py  # 打包產品端到端自檢驅動
├── docs/
│   ├── design-decisions.md   # 設計決策紀錄
│   └── i18n-workflow.md      # i18n 工作流程
├── LICENSE             # GPL v3 全文
└── README_TW.md
```

---

## 授權條款

**GPL v3**（詳見 [LICENSE](LICENSE)）。

---

## 依賴

- [libjxl](https://github.com/libjxl/libjxl)（cjxl / djxl / jxlinfo，BSD-3-Clause；發布版隨包）
- [libjpegli](https://github.com/libjxl/libjxl)（cjpegli / djpegli，BSD-3-Clause；發布版隨包）
- [libwebp](https://chromium.googlesource.com/webm/libwebp)（cwebp / dwebp，BSD-3-Clause；發布版隨包）
- [libavif](https://github.com/AOMediaCodec/libavif)（avifenc / avifdec，BSD-2-Clause；發布版隨包）
- [PySide6](https://doc.qt.io/qtforpython/)（Qt 6 綁定，固定 `~=6.12.1` LTS，LGPL v3）
- [Pillow](https://python-pillow.org/)（MIT）
- [numpy](https://numpy.org/)（BSD-3-Clause；可選，用於 16-bit 高位元深動作鏈與 Lanczos1 / 2 / 4，發布版已強制帶入）
- [pi-heif](https://github.com/bigcat88/pillow_heif/tree/master/pi-heif)（BSD-3-Clause；HEIC / HEIF 輸入，發布版已內建解碼鏈，原始碼態可選安裝）
- Python 3.10+（PSF License；發布版基於 3.12 建置）

---

## 已知限制

- 未做程式碼簽名。
- 暫不支援 JPEG XR（.jxr / HD Photo）：Pillow 目前未編譯對應解碼器，需引入額外依賴且收益低，暫不納入。
- 多頁 TIFF 僅轉換第 0 頁（其餘頁被忽略）。
- 動圖僅支援 GIF / APNG → JXL（由 cjxl 原生編碼，保留影格延遲與循環；啟用編輯動作時會略過動作並提示）；輸出 WebP / AVIF 時僅轉換第 0 影格，不支援動圖。帶 ICC 的 APNG 若關閉「保留色彩設定檔」，同樣退化為單影格。
- 本人的首個項目，難免存在一些不足之處，歡迎在 Issues 回饋問題。

---

## 致謝

- 介面佈局與設計思路部分參考了 [XnConvert](https://www.xnconvert.com/)，特此致謝；本專案與 XnConvert 無任何隸屬或背書關係。
- 核心編解碼能力來自 [libjxl](https://github.com/libjxl/libjxl)、libjpegli、libwebp、libavif 與 [Pillow](https://python-pillow.org/) 等開源專案。

---

## 貢獻

歡迎提 Issue / PR。開發態請保持 `tools/` 下 headless 回歸測試綠燈（PySide6 offscreen 平台執行）。

### 面向開發者（從原始碼建置）

```bat
git clone <your-repo-url> JxlForge-Converter
cd JxlForge-Converter
pip install -r requirements.txt
python main.py          REM 或雙擊 run.bat/run.pyw（推薦）無控制台啟動
```

打包發布版（英文 / 中文輸出二選一）：

```bat
packaging\build_dist.bat        REM 英文輸出
packaging\build_dist_zh.bat     REM 中文輸出
```

> 打包產物輸出到倉庫外、與倉庫**同級**的 `JxlForge-Build/`（具體位置由 `packaging/build_dist.bat` 按倉庫實際所在磁碟/路徑自動推算，例如倉庫在 `D:\x\JxlForge-Converter` 則落到 `D:\x\JxlForge-Build`），不進 git。Python 解釋器同樣自動解析（`E:\Python\Python312\python.exe` → `py` → PATH 上的 `python`），無需固定磁碟。

它會：① 安全移開舊 dist（移開失敗即中止）② 呼叫 `stage_tools.py` 收集 9 個官方 CLI 與 VC 執行階段 ③ 用 spec 打包（`jxlforge/i18n/*.json`、LICENSE、numpy 與工具目錄一併帶進包）④ 校驗 Qt 家族版本一致性 ⑤ 跑 `exe --selftest` 自檢，漏打資源或工具無法啟動會紅字報警。

打包成發布壓縮檔（須先完成上一步）：

```bat
packaging\make_release.bat      REM 英文輸出
packaging\make_release_zh.bat   REM 中文輸出
```

輸出到 `JxlForge-Build\release\`，檔名自動帶版本號 `JxlForge-Converter_v<版本>_win64.zip` / `.7z`（版本號從 `jxlforge/__init__.py` 讀取，不用手改）。打包前有門禁：dist 或 exe 缺失即中止，`selftest_report.txt` 非 PASS 會警告。

發布包內建 `selftest` 自檢：命令列 `JxlForge Converter.exe --selftest` 可驗證 i18n 資源、numpy 與 9 個隨包 CLI 的存在 / 可啟動性，以及端到端轉碼管線；原始碼態僅當 cjxl / djxl 在 PATH 時執行轉碼用例，缺失則標記 SKIP。
