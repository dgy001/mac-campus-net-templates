#!/bin/bash
# 打包「校园网络助手」.app —— 在你这台 Mac 上跑一次，产物可发给同学
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
APPNAME="校园网络助手"
BUILD="$HERE/build"
APP="$BUILD/$APPNAME.app"
GOBIN="${1:-$HOME/Library/Application Support/QWCampusHelper/qwapp}"

[ -x "$GOBIN" ] || { echo "找不到客户端二进制：$GOBIN"; echo "先跑命令行版，或把 qwapp 路径作为第一个参数传进来"; exit 1; }
command -v swiftc >/dev/null || { echo "缺 swiftc：先跑  xcode-select --install"; exit 1; }

rm -rf "$BUILD"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

cat > "$APP/Contents/Info.plist" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>$APPNAME</string>
<key>CFBundleDisplayName</key><string>$APPNAME</string>
<key>CFBundleIdentifier</key><string>local.qw.campushelper</string>
<key>CFBundleExecutable</key><string>qwapp-menubar</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>0.1</string>
<key>CFBundleVersion</key><string>1</string>
<key>LSUIElement</key><true/>
<key>LSMinimumSystemVersion</key><string>11.0</string>
<key>NSHighResolutionCapable</key><true/>
</dict></plist>
PL

cp "$GOBIN" "$APP/Contents/Resources/qwapp"
chmod +x "$APP/Contents/Resources/qwapp"

echo "编译菜单栏程序…"
swiftc -O -target arm64-apple-macos11 -o "$APP/Contents/MacOS/qwapp-menubar" "$HERE/qwapp.swift" 2>/dev/null \
  || swiftc -O -o "$APP/Contents/MacOS/qwapp-menubar" "$HERE/qwapp.swift"

codesign --force --deep --sign - "$APP" >/dev/null 2>&1 || true

cat > "$BUILD/给同学的说明.txt" <<TXT
校园网络助手 · 安装说明

1. 前提（装好这三个，缺一不可）
   - Campus VPN，并且能连上
   - Clash Verge（可选，本 App 不依赖它）
   - 本 App

2. 安装
   - 把「校园网络助手.app」拖进「应用程序」文件夹
   - 双击打开。若提示"无法验证开发者"：在 App 上点右键 → 打开 → 再点打开
   - 第一次会要求输入开机密码（用于写入网络设置，之后不再问）

3. 使用
   - 屏幕右上角菜单栏有个圆点：
     🟢 = 正在加速，正常上网
     🔴 = 连不上，点菜单里的「修复卡住的网页」
   - 菜单里可以：修复卡住的网页 / 重启加速服务 / 开关系统代理 / 退出
   - 不用管终端，不用改任何配置

4. 说明
   - 本 App 只在你自己电脑上运行，不开日志上传
   - 校内网恢复后它自动可用，无需操作
TXT

cd "$BUILD"
rm -f "$HERE/校园网络助手.zip"
zip -qr "$HERE/校园网络助手.zip" "$APPNAME.app" "给同学的说明.txt"

echo
echo "完成："
echo "  App   $APP"
echo "  分享包 $HERE/校园网络助手.zip"
echo
echo "本机试用： open \"$APP\""
