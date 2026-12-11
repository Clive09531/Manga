#!/bin/zsh
# 啟動 Safari / Chrome 線上漫畫伴讀背景服務（固定於 http://127.0.0.1:18765，不開啟桌面視窗）
cd "$(dirname "$0")"
exec ./launch.command --headless "$@"
