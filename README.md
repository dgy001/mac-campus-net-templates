# 🌐 macOS Fail-Open Campus Network Templates

> **Fail-open macOS networking templates: automatic Clash Verge proxy failover, LaunchAgent helpers, zero-root PAC switching, and a Swift menubar client.**
>
> *面向受限网络环境的 macOS 无 root 断网自愈与零污染网络工具模板集（已完全脱敏，仅含通用代码与示例配置）。*

---

### 🧩 Included Templates

| Directory | Stack | Purpose |
| :--- | :--- | :--- |
| [`clash-autofailover/`](./clash-autofailover) | **Python + Node + Shell** | Monitors VPN/network state changes and switches Clash Verge / mihomo cleanly without fighting system routes |
| [`tunnel-failopen-template/`](./tunnel-failopen-template) | **Node.js + Python + Chrome Ext** | User-space `networksetup` / `launchctl` PAC switcher with strict **fail-open** behavior (restores direct connection whenever tunnel is unhealthy) |
| [`swift-menubar-client/`](./swift-menubar-client) | **Swift + Shell** | Lightweight macOS menubar wrapper and build scripts |
| [`docs-proxy-template/`](./docs-proxy-template) | **Python / Gunicorn** | Strict allowlist documentation reader proxy (Python 3 & MDN docs only, domain-checked on every redirect) |

---

### 🔒 Sanitization Note

All real relay URLs, private keys, personal domains, Wi-Fi SSIDs, and internal IPs have been replaced with generic placeholders (`your-relay.example.com`, `example.edu`, `campus-wifi`). Supply your own endpoints and secrets via environment variables or local `.json` config files before running.
