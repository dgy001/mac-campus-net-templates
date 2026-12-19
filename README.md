# macOS networking templates · 配置样例

A collection of macOS networking prototypes. Each directory has a separate purpose and setup. Reading the source requires no installation or system changes.

## Before running anything

Inspect any shell scripts, LaunchAgent definitions and settings first. Keep a copy of the original network configuration. Only test in an environment you administer and where the changes are permitted. These tools can change connectivity.

这些目录包含独立的配置模板。先确认脚本会修改哪些网络设置和启动项，保留原配置，并将个人地址、令牌、证书和运行日志留在本机。

## Directory guide

| Directory | Stack | Purpose |
| :--- | :--- | :--- |
| [`clash-autofailover/`](./clash-autofailover) | **Python + Node + Shell** | Monitors VPN/network state changes and switches Clash Verge / mihomo cleanly without fighting system routes |
| [`tunnel-failopen-template/`](./tunnel-failopen-template) | **Node.js + Python + Chrome Ext** | User-space `networksetup` / `launchctl` PAC switcher with strict **fail-open** behavior (restores direct connection whenever tunnel is unhealthy) |
| [`swift-menubar-client/`](./swift-menubar-client) | **Swift + Shell** | Lightweight macOS menubar wrapper and build scripts |
| [`docs-proxy-template/`](./docs-proxy-template) | **Python / Gunicorn** | Strict allowlist documentation reader proxy (Python 3 & MDN docs only, domain-checked on every redirect) |
