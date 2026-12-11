#!/bin/zsh
# 自動將 safari_extension 編譯打包成 macOS Safari 擴充功能 App (MangaSafariCompanion.app)
set -e

cd "$(dirname "$0")"
ROOT_DIR="$(pwd)"
EXT_SRC="$ROOT_DIR/safari_extension"
APP_OUT="$ROOT_DIR/MangaSafariCompanion.app"
NO_LAUNCH=0
if [[ "$1" == "--no-launch" ]]; then
  NO_LAUNCH=1
fi

echo "=================================================="
echo " 正在為 Safari 編譯「日文漫畫即時文法伴讀」擴充功能 App..."
echo "=================================================="

if ! command -v xcrun >/dev/null 2>&1 || ! xcrun --find safari-web-extension-converter >/dev/null 2>&1; then
  echo "❌ 找不到 Xcode 的 safari-web-extension-converter。"
  echo "請先從 Mac App Store 安裝 Xcode 後再執行此腳本。"
  exit 1
fi

BUILD_TMP="$(mktemp -d /tmp/manga_safari_build.XXXXXX)"
trap 'rm -rf "$BUILD_TMP"' EXIT

xcrun safari-web-extension-converter "$EXT_SRC" \
  --project-location "$BUILD_TMP" \
  --app-name "MangaSafariCompanion" \
  --bundle-identifier "com.local.mangareader.safari" \
  --swift \
  --macos-only \
  --copy-resources \
  --no-open \
  --no-prompt \
  --force >/dev/null

PROJ_DIR="$BUILD_TMP/MangaSafariCompanion"
PBXPROJ="$PROJ_DIR/MangaSafariCompanion.xcodeproj/project.pbxproj"

# 修正 Host App Bundle ID 與子擴充功能一致，並開啟沙盒對外連線權限
python3 - "$PBXPROJ" "$PROJ_DIR" <<'PY'
import pathlib, sys

pbx_path = pathlib.Path(sys.argv[1])
proj_dir = pathlib.Path(sys.argv[2])

text = pbx_path.read_text(encoding="utf-8")
text = text.replace(
    "PRODUCT_BUNDLE_IDENTIFIER = com.local.mangareader.MangaSafariCompanion;",
    "PRODUCT_BUNDLE_IDENTIFIER = com.local.mangareader.safari;",
)
text = text.replace(
    "INFOPLIST_KEY_CFBundleDisplayName = MangaSafariCompanion;",
    'INFOPLIST_KEY_CFBundleDisplayName = "日文漫畫伴讀 Safari";',
)
text = text.replace(
    'INFOPLIST_KEY_CFBundleDisplayName = "MangaSafariCompanion Extension";',
    'INFOPLIST_KEY_CFBundleDisplayName = "日文漫畫即時文法伴讀";',
)
text = text.replace(
    "ENABLE_APP_SANDBOX = YES;",
    "ENABLE_APP_SANDBOX = YES;\n\t\t\t\tENABLE_OUTGOING_NETWORK_CONNECTIONS = YES;",
)
pbx_path.write_text(text, encoding="utf-8")

main_html = proj_dir / "MangaSafariCompanion/Resources/Base.lproj/Main.html"
main_html.write_text("""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
    <meta http-equiv="Content-Type" content="text/html; charset=utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'self'">
    <meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no">
    <link rel="stylesheet" href="../Style.css">
    <script src="../Script.js" defer></script>
</head>
<body>
    <img src="../Icon.png" width="112" height="112" alt="日文漫畫伴讀 Icon">
    <p class="state-unknown">請在 Safari「設定 → 擴充功能」勾選啟用「日文漫畫即時文法伴讀」。<br><small>（若未看到選項，請先在 Safari「設定 → 進階」勾選顯示開發人員功能，並於頂部選單「開發 → 允許未簽署的擴充功能」打勾）</small></p>
    <p class="state-on">✅「日文漫畫即時文法伴讀」已在 Safari 啟用！<br><small>請記得啟動 launch_safari_service.command，即可前往 lulumiru.com 閱讀漫畫。</small></p>
    <p class="state-off">「日文漫畫即時文法伴讀」目前已關閉，請點擊下方按鈕前往 Safari 設定勾選啟用。</p>
    <button class="open-preferences">開啟 Safari 擴充功能設定…</button>
</body>
</html>
""", encoding="utf-8")

script_js = proj_dir / "MangaSafariCompanion/Resources/Script.js"
script_js.write_text("""function show(enabled) {
    if (typeof enabled === "boolean") {
        document.body.classList.toggle("state-on", enabled);
        document.body.classList.toggle("state-off", !enabled);
    } else {
        document.body.classList.remove("state-on");
        document.body.classList.remove("state-off");
    }
}
function openPreferences() {
    webkit.messageHandlers.controller.postMessage("open-preferences");
}
document.querySelector("button.open-preferences").addEventListener("click", openPreferences);
""", encoding="utf-8")
PY

DERIVED="$BUILD_TMP/DerivedData"

echo "⚙️ 正在使用 xcodebuild 編譯 macOS App..."
xcodebuild \
  -project "$PROJ_DIR/MangaSafariCompanion.xcodeproj" \
  -scheme "MangaSafariCompanion" \
  -configuration Release \
  -derivedDataPath "$DERIVED" \
  CODE_SIGN_IDENTITY="-" \
  CODE_SIGNING_REQUIRED=NO \
  CODE_SIGNING_ALLOWED=YES \
  build >/dev/null

BUILT_APP="$DERIVED/Build/Products/Release/MangaSafariCompanion.app"
if [[ ! -d "$BUILT_APP" ]]; then
  echo "❌ 編譯失敗，找不到產出的 MangaSafariCompanion.app"
  exit 1
fi

# 建立乾淨的 App Sandbox + 本地網路連線 Entitlements（macOS Safari .appex 必須具備 app-sandbox 才能被 pluginkit 載入）
ENT_PLIST="$BUILD_TMP/safari_ext.entitlements"
cat > "$ENT_PLIST" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>com.apple.security.app-sandbox</key>
    <true/>
    <key>com.apple.security.network.client</key>
    <true/>
</dict>
</plist>
PLIST

# 自動偵測本機有效的 Apple Development 憑證（若有，Safari 即視為正式簽署擴充功能，重開 Safari 不會失效；若無則退回 Ad-hoc 簽署）
SIGN_ID=$(security find-identity -v -p codesigning 2>/dev/null | grep "Apple Development:" | grep -v "REVOKED" | head -n 1 | awk '{print $2}')
SIGN_FLAGS=()
if [[ -n "$SIGN_ID" ]]; then
  echo "🔐 偵測到本機 Apple Development 憑證 ($SIGN_ID)，將以正式開發者簽章簽署..."
  SIGN_FLAGS=(--options runtime --sign "$SIGN_ID")
else
  echo "ℹ️ 未偵測到 Apple Development 憑證，將使用本機 Ad-hoc 簽署（需在 Safari 開發選單勾選允許未簽署的擴充功能）..."
  SIGN_FLAGS=(--sign -)
fi

# 在 /tmp 內清除附加屬性並由內而外簽署（避免 Desktop / iCloud Drive 自動寫入 FinderInfo xattr 破壞簽章）
xattr -cr "$BUILT_APP"
codesign --force "${SIGN_FLAGS[@]}" --entitlements "$ENT_PLIST" "$BUILT_APP/Contents/PlugIns/MangaSafariCompanion Extension.appex"
codesign --force "${SIGN_FLAGS[@]}" --entitlements "$ENT_PLIST" "$BUILT_APP"

rm -rf "$APP_OUT"
ditto --noextattr "$BUILT_APP" "$APP_OUT"

# 向 macOS LaunchServices 與 PlugInKit 註冊 Safari 擴充功能
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP_OUT" 2>/dev/null || true
pluginkit -a "$APP_OUT/Contents/PlugIns/MangaSafariCompanion Extension.appex" 2>/dev/null || true

echo "✅ 已成功產出：$APP_OUT"

if [[ "$NO_LAUNCH" -eq 0 ]]; then
  echo "🚀 正在啟動擴充功能註冊程式..."
  open "$APP_OUT"
fi
