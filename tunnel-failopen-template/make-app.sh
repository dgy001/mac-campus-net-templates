#!/bin/bash
# 生成「QW隧道代理.app」——双击即可看当前判定，并一键强制开 / 强制关 / 交回自动。
#
#   bash make-app.sh            # 生成到项目目录
#   bash make-app.sh --desktop  # 顺便放一份到桌面
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="$HERE/QW隧道代理.app"
CTL="$HERE/qwt-ctl.sh"
SRC="$(mktemp -t qwtapp).applescript"

cat > "$SRC" <<APPLESCRIPT
on run
	set ctl to quoted form of "$CTL"
	set summary to do shell script "/bin/bash " & ctl & " summary"
	set r to display dialog summary with title "QW 隧道全局代理" buttons {"强制关", "强制开", "自动"} default button "自动"
	set choice to button returned of r
	if choice is "强制开" then
		do shell script "/bin/bash " & ctl & " on >/dev/null 2>&1"
	else if choice is "强制关" then
		do shell script "/bin/bash " & ctl & " off >/dev/null 2>&1"
	end if
	if choice is not "自动" then
		set summary2 to do shell script "/bin/bash " & ctl & " summary"
		display dialog summary2 with title "QW 隧道全局代理（已应用）" buttons {"好"} default button 1
	end if
end run
APPLESCRIPT

rm -rf "$APP"
osacompile -o "$APP" "$SRC" || { echo "osacompile 失败"; rm -f "$SRC"; exit 1; }
rm -f "$SRC"
echo "已生成：$APP"

if [ "${1:-}" = "--desktop" ]; then
  rm -rf "$HOME/Desktop/QW隧道代理.app"
  cp -R "$APP" "$HOME/Desktop/QW隧道代理.app"
  echo "已放到桌面：$HOME/Desktop/QW隧道代理.app"
fi
