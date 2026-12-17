#!/bin/bash
set -e
SRC="$HOME/qwkit/app2.swift"
APP="$HOME/qwkit/build/校园网络助手.app"
rm -rf "$APP"; mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
RES="$APP/Contents/Resources"
echo "1/5 编译…"
swiftc -O -o "$APP/Contents/MacOS/CampusHelper" "$SRC" -framework AppKit
echo "2/5 隧道内核…"
cp "$HOME/qwkit/qwclient" "$RES/qwtunnel"; chmod +x "$RES/qwtunnel"
echo "3/5 mihomo…"
MH=""
for c in "/Library/Application Support/clash-verge-service/cores/verge-mihomo" \
         "$HOME/Library/Application Support/QWTunnelBackup/runtime-lga6zwki/verge-mihomo" \
         "/Applications/Clash Verge.app/Contents/Resources/verge-mihomo"; do
  if [ -r "$c" ]; then MH="$c"; break; fi
done
if [ -z "$MH" ]; then MH=$(find "$HOME/Library/Application Support/QWTunnelBackup" /Applications -name 'verge-mihomo' -type f 2>/dev/null | head -1); fi
[ -n "$MH" ] || { echo "找不到 mihomo"; exit 1; }
cp "$MH" "$RES/mihomo"; chmod +x "$RES/mihomo"; echo "   $MH"
echo "4/5 plist…"
cat > "$APP/Contents/Info.plist" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>校园网络助手</string>
<key>CFBundleIdentifier</key><string>local.qw.campushelper2</string>
<key>CFBundleExecutable</key><string>CampusHelper</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>2.0</string>
<key>LSMinimumSystemVersion</key><string>12.0</string>
</dict></plist>
PL
echo "5/5 签名打包…"
codesign --force --deep --sign - "$APP" 2>/dev/null || true
cd "$HOME/qwkit/build" && rm -f 校园网络助手.zip && zip -qry 校园网络助手.zip 校园网络助手.app
echo "OK: $APP"; echo "ZIP: $HOME/qwkit/build/校园网络助手.zip"
