#!/bin/bash
set -e
cd "$(dirname "$0")"

# Ensure Homebrew paths are visible when launched by double-clicking in Finder
export PATH="/opt/homebrew/bin:/usr/local/bin:/Library/Frameworks/Python.framework/Versions/Current/bin:$PATH"

check_venv_ready() {
  [ -x "./.venv/bin/python" ] && ./.venv/bin/python -c "import sys; assert sys.version_info >= (3, 10); import fastapi, uvicorn, pymupdf, cv2, google.genai, webview" >/dev/null 2>&1
}

find_python310_plus() {
  local candidates=(
    "/opt/homebrew/bin/python3.13"
    "/opt/homebrew/bin/python3.12"
    "/opt/homebrew/bin/python3.11"
    "/opt/homebrew/bin/python3.10"
    "/opt/homebrew/bin/python3"
    "/usr/local/bin/python3.13"
    "/usr/local/bin/python3.12"
    "/usr/local/bin/python3.11"
    "/usr/local/bin/python3.10"
    "/usr/local/bin/python3"
    "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"
    "$(command -v python3 2>/dev/null || true)"
  )
  for bin in "${candidates[@]}"; do
    if [ -n "$bin" ] && [ -x "$bin" ]; then
      if "$bin" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
        echo "$bin"
        return 0
      fi
    fi
  done
  return 1
}

if ! check_venv_ready; then
  echo "========================================================"
  echo "🔧 偵測到新電腦或尚未初始化環境，正在自動建置閱讀器環境…"
  echo "========================================================"

  PY_BIN="$(find_python310_plus || true)"

  if [ -z "$PY_BIN" ]; then
    if command -v brew >/dev/null 2>&1; then
      echo "📦 尚未偵測到 Python 3.10+，正在透過 Homebrew 自動安裝 python@3.12…"
      brew install python@3.12
      PY_BIN="$(find_python310_plus || true)"
    fi
  fi

  if [ -z "$PY_BIN" ]; then
    echo ""
    echo "❌ 這台 Mac 尚未安裝 Python 3.10 以上版本（系統內建的 3.9 版本過舊）。"
    echo "請先安裝 Homebrew Python（brew install python@3.12），"
    echo "或至 https://www.python.org/downloads/macos/ 下載安裝 Python 3.12 後再雙擊本檔案。"
    echo ""
    read -r -p "按 Enter 鍵關閉視窗…"
    exit 1
  fi

  echo "🐍 使用 Python：$PY_BIN ($("$PY_BIN" --version))"
  rm -rf .venv
  "$PY_BIN" -m venv .venv

  echo "📥 正在安裝閱讀器所需套件（首次約需 30–60 秒，請稍候）…"
  ./.venv/bin/python -m pip install --upgrade pip >/dev/null
  if ! ./.venv/bin/pip install -r requirements.txt; then
    echo ""
    echo "❌ 套件安裝失敗，請確認網路連線正常後再重新雙擊 launch.command。"
    read -r -p "按 Enter 鍵關閉視窗…"
    exit 1
  fi

  echo "✅ 環境建置完成！正在啟動閱讀器…"
fi

exec ./.venv/bin/python app.py "$@"
