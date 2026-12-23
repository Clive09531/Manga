# 日文漫畫即時文法翻譯閱讀器 (Manga Reader)

專為 macOS 打造的日文漫畫雙欄學習閱讀器（`FastAPI` + `pywebview` 原生獨立桌面視窗），在連續垂直滑動閱讀漫畫時，於右側即時同步顯示具上下文連貫性的繁體中文翻譯、漢字振假名、JLPT N5–N1 文法拆解與生字本。

## 核心功能

- **連續垂直滑動閱讀**：支援 `PDF`、`CBZ`、`ZIP` 與圖片資料夾，捲動時自動偵測閱讀線所在頁碼並即時切換右側文法與翻譯（亦支援切換回傳統單頁翻頁）。
- **支援本地 / 遠端自架模型與 Gemini 雙引擎切換**：
  - **本地 / 遠端自架 OpenAI 相容模型**：直接連線至 `llama.cpp` (`llama-server`)、Tailscale 遠端主機（例如 `http://100.88.71.67:8080/v1`）、`Ollama` (`:11434`)、`LM Studio` (`:1234`)、`vLLM` 或 `MLX`，使用本地 `Qwen4-35B-A3B` / `Qwen3.8-27B` 進行單字查詢、振假名標註與文法拆解，零雲端 API 費用。
  - **Google Gemini API**：亦隨時可切換回雲端 Gemini Flash 模型。
- **零圖片 Token 內嵌 OCR 直譯**：
  - 若開啟已內嵌 OCR 文字層的 PDF（如 `xxx - OCR.pdf`），直接擷取內嵌文字與精準座標送交本地模型或 Gemini 翻譯解說，**圖片辨識 Token 消耗為 0**（本地純文字模型亦可極速運作）。
  - 若開啟未經 OCR 的漫畫檔，會先自動搜尋同資料夾是否已有 `- OCR.pdf` 並自動切換開啟；若無且本機裝有 `~/MangaOCRTool`（`mokuro`），則自動執行離線 OCR 嵌入文字層後開啟；若直接以圖片解析，則自動呼叫多模態視覺模型（VLM）。
- **兩階段上下文連貫翻譯**：開檔預掃描建立 `Story Bible`（劇情大綱、角色固定譯名與語氣表、專有名詞表），搭配前後頁對話記憶，解決日漫主詞省略問題。
- **像素級氣泡框雙向高亮**：結合 PDF 文字座標與本機 OpenCV 氣泡輪廓偵測，點擊氣泡或解說卡片雙向連動（亦提供 `⌖ 調框` 手動拖曳微調）。
- **永久雙重快取（免重複呼叫 AI）**：所有解析結果同時儲存於本機 `data/app.db` 與漫畫同目錄的 `<檔名>.manga-cache.json`，跨電腦搬移或切換程度皆可直接秒讀、不重跑 AI，並提供「書庫」與「僅讀快取」模式。
- **生字本與 Anki 匯出**：單字與文法一鍵收藏（自動裁切該對話氣泡 PNG 小截圖），支援匯出 **Anki 媒體包 (ZIP)**、**Anki CSV** 與 **Markdown**。

## 快速啟動（macOS）

1. Clone 本專案後，直接雙擊 **`launch.command`**（或在終端機執行 `./launch.command`）：
   ```bash
   git clone git@github.com:Clive09531/Manga.git
   cd Manga
   ./launch.command
   ```
   > 首次執行時，`launch.command` 會自動尋找本機 Python 3.10+（如 Homebrew `python@3.12`）、建立 `.venv` 並安裝 `requirements.txt` 所有套件後開啟桌面視窗。
2. 啟動後點選視窗右上角 **「設定」**，選擇你要使用的 AI 引擎：
   - **使用本地 / Tailscale 遠端自架模型**：將「AI 引擎來源」切換為 **「本地 / 遠端自架模型」**，填入 OpenAI 相容端點（例如 Tailscale 遠端主機 `http://100.88.71.67:8080/v1`、本機 `llama.cpp` `http://127.0.0.1:8080/v1`、Ollama `http://127.0.0.1:11434/v1` 或 LM Studio `http://127.0.0.1:1234/v1`），如有設定 Bearer 金鑰則填入 API Key，點選 **「偵測可用模型 / 測試連線」** 並選擇模型（如 `qwen4-35b-a3b`）後儲存即可。
   - **使用 Google Gemini API**：選擇「Google Gemini API」，填入你的 Google AI Studio `Gemini API Key`。

## 瀏覽器伴讀擴充功能（Chrome / Safari）

- **Chrome 擴充功能**：
  1. 執行 `./launch_chrome_service.command` 啟動背景解析服務。
  2. 於 Chrome `chrome://extensions/` 開啟「開發人員模式」→「載入未封裝項目」→ 選擇 `chrome_extension/`。
- **Safari 擴充功能**：
  1. 執行 `./build_safari_app.command`（需安裝 Xcode）自動編譯並啟動 `MangaSafariCompanion.app`，於 Safari 設定啟用擴充功能。
  2. 搭配 `./launch_safari_service.command` 啟動背景服務。

## 執行自動化測試

```bash
./.venv/bin/python -m pytest -v
```
