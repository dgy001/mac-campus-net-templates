#!/bin/bash
# Package a Swift/AppKit entry point and a self-contained Go main package.
# Usage: build-app.sh SWIFT_MAIN GO_PACKAGE_DIR OUTPUT_DIR [MORE_SWIFT_FILES...]
# Pass - for GO_PACKAGE_DIR to package the standalone network status preview.
# Optional distribution settings: SIGN_IDENTITY, NOTARY_PROFILE, BUNDLE_ID, APP_VERSION.
set -euo pipefail
if (( $# < 3 )); then
  echo 'Usage: build-app.sh SWIFT_MAIN GO_PACKAGE_DIR OUTPUT_DIR [MORE_SWIFT_FILES...]' >&2
  exit 2
fi
main=$1
core=""
if [[ "$2" != "-" ]]; then
  core=$(cd "$2" && pwd -P)
fi
mkdir -p "$3"
out=$(cd "$3" && pwd -P)
shift 3
name=QWTunnel
if [[ -z "$core" ]]; then name="校园网络助手-状态预览"; fi
image="$out/$name.dmg"
if [[ -e "$image" ]]; then
  echo "Output exists: $image. Choose a new output directory." >&2
  exit 1
fi
if [[ -n ${NOTARY_PROFILE:-} && -z ${SIGN_IDENTITY:-} ]]; then
  echo 'Set SIGN_IDENTITY to the Developer ID Application identity before notarizing.' >&2
  exit 2
fi
stage=$(mktemp -d "${TMPDIR:-/tmp}/qwbuild.XXXXXXXX")
publish=$(mktemp "$out/.qwimage.XXXXXXXX")
trap 'rm -rf "$stage"; rm -f "$publish"' EXIT
app="$stage/volume/$name.app"
mac="$app/Contents/MacOS"
helpers="$app/Contents/Helpers"
mkdir -p "$mac" "$helpers"
sdk=$(xcrun --sdk macosx --show-sdk-path)
for arch in arm64 x86_64; do
  goarch=$arch
  [[ $arch != x86_64 ]] || goarch=amd64
  xcrun swiftc -O -sdk "$sdk" -target "$arch-apple-macos13.0" "$main" "$@" -o "$stage/menu-$arch"
  if [[ -n "$core" ]]; then
    (cd "$core" && CGO_ENABLED=0 GOOS=darwin GOARCH="$goarch" go build -trimpath -o "$stage/core-$arch" .)
  fi
done
lipo -create "$stage/menu-arm64" "$stage/menu-x86_64" -output "$mac/$name"
lipo "$mac/$name" -verify_arch arm64 x86_64
if [[ -n "$core" ]]; then
  lipo -create "$stage/core-arm64" "$stage/core-x86_64" -output "$helpers/qw-core"
  lipo "$helpers/qw-core" -verify_arch arm64 x86_64
fi
plist="$app/Contents/Info.plist"
plutil -create xml1 "$plist"
plutil -insert CFBundleExecutable -string "$name" "$plist"
plutil -insert CFBundleName -string "$name" "$plist"
plutil -insert CFBundleIdentifier -string "${BUNDLE_ID:-local.qwtunnel.menu}" "$plist"
plutil -insert CFBundlePackageType -string APPL "$plist"
plutil -insert CFBundleShortVersionString -string "${APP_VERSION:-0.1.0}" "$plist"
plutil -insert CFBundleVersion -string "${BUILD_NUMBER:-1}" "$plist"
plutil -insert LSMinimumSystemVersion -string '13.0' "$plist"
plutil -insert LSUIElement -bool YES "$plist"
plutil -lint "$plist"
sign=(--force --sign "${SIGN_IDENTITY:--}")
if [[ -n ${SIGN_IDENTITY:-} ]]; then
  sign+=(--options runtime --timestamp)
fi
if [[ -n "$core" ]]; then codesign "${sign[@]}" "$helpers/qw-core"; fi
codesign "${sign[@]}" "$app"
codesign --verify --deep --strict --all-architectures "$app"
ln -s /Applications "$stage/volume/Applications"
hdiutil create -quiet -format UDZO -fs HFS+ -volname "$name" -srcfolder "$stage/volume" "$stage/package.dmg"
if [[ -n ${SIGN_IDENTITY:-} ]]; then
  codesign --force --timestamp --sign "$SIGN_IDENTITY" "$stage/package.dmg"
fi
if [[ -n ${NOTARY_PROFILE:-} ]]; then
  xcrun notarytool submit "$stage/package.dmg" --keychain-profile "$NOTARY_PROFILE" --wait
  xcrun stapler staple "$stage/package.dmg"
  xcrun stapler validate "$stage/package.dmg"
fi
hdiutil verify -quiet "$stage/package.dmg"
cp "$stage/package.dmg" "$publish"
chmod 644 "$publish"
ln "$publish" "$image"
echo "$image"
