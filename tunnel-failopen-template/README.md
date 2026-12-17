# QW 隧道全局代理 · macOS

把「QW Pages（阿里云函数计算）当隧道中继」做成一个**只在校园网/受限网络下自动接管系统代理**的常驻工具：
校园里能直连的站点直连，连不上的走隧道（出口在阿里云上海），离开该网络就自动摘掉代理。

- 不需要 root：`networksetup`/`launchctl` 用用户态就能改系统 PAC。
- 失败即放开（fail-open）：隧道不通就把系统代理还原，不会把人锁在「没网」状态。
- 一条命令装／卸，附带 .app 弹窗开关、端点管理台、多隧道聚合器。

```
                    ┌──────────────────────────── 你的 Mac ────────────────────────────┐
  Chrome/Safari ──▶ │ 系统 PAC  http://127.0.0.1:8893/tunnel.pac                        │
                    │        │                                                          │
                    │        ├── 校园内可达（bypass.list）──▶ 直连 / 校内 squid           │
                    │        └── 其余 ──▶ 127.0.0.1:3128 (client.js proxy) ──┐           │
                    │                                    守护进程 qwt_global.py│          │
                    └───────────────────────────────────────────────────────┼──────────┘
                                                                            ▼
                                        https://<你的中继>/t/open /t/write /t/stream
                                                    （阿里云 FC，半双工隧道）
                                                                            ▼
                                                                    目标站点
```

---

## 1. 30 秒开始

```bash
tar xzf qwtunnel-1.0.0.tar.gz
cd qwtunnel-1.0.0
./install.sh
```

装完会立刻打印一次判定结果。之后：

```bash
bash qwt-ctl.sh            # 现在判定一次 + 紧凑摘要
bash qwt-ctl.sh status     # 完整状态（SSID / 探测 / PAC / 客户端 / 日志尾巴）
bash qwt-ctl.sh on|off|auto  # 手动强制开 / 强制关 / 交回自动
bash qwt-ctl.sh log        # 看日志
bash qwt-ctl.sh pac --check # 校验 PAC 分流结果
bash proxies.sh            # 端点管理台：各端口/进程/健康一览
```

**装完必须改的三项**（`~/Library/Application Support/QWTunnelProxy/config.json`，改完 `bash qwt-ctl.sh auto`）：

| 字段 | 为什么要改 |
|---|---|
| `ssid` | 你的 Wi-Fi 名，默认只是示例（`campus-wifi`） |
| `tunnel.relay` | 隧道中继地址。**默认值是作者的中继，随时可能下线**，请按 [docs/RELAY.md](docs/RELAY.md) 部署自己的 |
| `tunnel.bypass_fallback` | 校内 squid 兜底（直连失败时改走它），没有就填空字符串 |

`campus_networks`（校园网段）也建议按自己学校改，用于「读不到 SSID 时」的兜底判定。

> 想先跑通链路再自建中继：`tunnel.relay` 可以先填 `https://your-relay.example.com`
> （作者的中继，**共享、随时可能下线或被限流**，只适合试跑）。

---

## 2. 它怎么工作

### 2.1 隧道：为什么是半双工

QW Pages 的 FC 运行时有三条硬限制（实测，见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)）：

1. 网关会先把**整个请求体**缓冲完才交给源站 → 一个 HTTP 请求做不了全双工；
2. 单个响应约 **60 s** 被切断；
3. 标准代理请求行（`GET http://host/`）和 `CONNECT` 在边缘会被 403/405 拒掉。

所以隧道拆成两条独立半双工通道，靠边缘亲和 cookie 钉在同一个 FC 实例上：

```
本地 → 目标   POST /t/write?sid=…   短请求，原始字节
目标 → 本地   GET  /t/stream?sid=…  长轮询，流式返回（sec=50）
```

`rev >= 26` 的中继支持把首包塞进 `/t/open` 的请求体，省掉一个完整往返（TLS ClientHello 也算）。

### 2.2 全局代理：PAC 而不是系统 HTTP 代理

PAC 里做分流最简单，而且改 PAC 只需要用户态权限：

```
# PAC 逻辑（简化）
内网/私有地址          -> DIRECT
bypass.list 后缀命中   -> DIRECT
其他                  -> PROXY 127.0.0.1:3128
```

`client.js proxy` 是个本地 HTTP 代理：`CONNECT` 走原始字节透传（不终止 TLS），`http://` 把 absolute-form 改写成 origin-form。命中 bypass 的目标由**本机直连**（直连失败再走校内 squid）。

### 2.3 判定：什么时候开

每 15 s 一轮：

1. 当前 Wi-Fi 是不是目标 SSID？读不到 SSID 时（macOS TCC 会把 `SSID_STR` 变成 `<redacted>`）会退化为按网段判定 —— 具体做法见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#ssid)，是从 `scutil` 的扫描缓存里反序列化出来的。
2. 在校园网里，再探测「是否已经有开放互联网」：`probe_urls` 里**至少 `probe_min_ok` 个**通，才算有网 → 不开隧道。
3. 该开：起客户端 → 自检（走代理能 200）→ 设系统 PAC。
4. 该关：连续 `leave_after` 轮（默认 2 轮）确认后才摘，防抖。

> `probe_min_ok` 默认 2 是踩过的坑：旧逻辑「任一探测通就算有网」，被校园网 ACL 的偶发放行骗过（实测 `bilibili=200` 而 `baidu`/`deepseek=000`），结果把隧道关掉 20 多分钟，表现是「明明没网，代理却说网好了」。

---

## 3. 命令一览

| 命令 | 作用 |
|---|---|
| `bash qwt-ctl.sh` | `once` + `summary`（.app 弹窗用的就是它） |
| `bash qwt-ctl.sh status` | 判定、PAC、客户端、最近日志 |
| `bash qwt-ctl.sh on/off/auto` | 手动覆盖（写在独立文件里，守护进程改不到） |
| `bash qwt-ctl.sh install/uninstall` | 装／卸 LaunchAgent |
| `bash qwt-ctl.sh pac [--check]` | 打印 PAC；`--check` 用 node 求值校验分流 |
| `bash qwt-ctl.sh start-client/stop-client` | 只动隧道客户端，不动系统代理 |
| `bash make-app.sh [--desktop]` | 生成「双击看状态 + 一键开关」的 .app |
| `bash proxies.sh [list\|health\|up\|down\|restart\|logs\|test] [端点]` | 端点管理台（见下） |
| `node fanout.js --listen … --upstream …` | 多上游客端聚合/故障转移（见 [docs/MULTI-TUNNEL.md](docs/MULTI-TUNNEL.md)） |

`proxies.sh` 默认管这几个端点：

| 端点 | 端口 | 说明 |
|---|---|---|
| `tunnel` | 3128 | 隧道客户端（HTTP 代理，PAC 指向它） |
| `pac-tunnel` | 8893 | 本工具的 PAC 服务 |
| `pac-campus` | 8892 | 校园 PAC 同步守护（可选，本工具会接管系统 PAC） |
| `clash` / `clash-api` | 7897 / 33331 | 第三方客户端，只观测，不启停 |

---

## 4. 配置

配置：`~/Library/Application Support/QWTunnelProxy/config.json`
状态：同目录 `state.json`；手动覆盖：同目录 `override`（内容 `on`/`off`）；日志：`~/Library/Logs/QWTunnelProxy*.log`

| 字段 | 默认 | 说明 |
|---|---|---|
| `ssid` | `["campus-wifi","campus-wifi-5g"]` | 目标 Wi-Fi（大小写不敏感） |
| `match_mode` | `auto` | `auto`=SSID 优先、读不到用网段；`ssid`；`ip` |
| `campus_networks` | 3 个私网段 | SSID 读不到时的兜底判定（`[net, mask]`） |
| `probe_urls` | bilibili / baidu / deepseek | 「有没有开放互联网」的探测目标 |
| `probe_timeout` | `5` | 单个探测超时（秒） |
| `probe_min_ok` | `2` | 至少几个探测通过才算有网 |
| `interval` | `15` | 轮询间隔（秒） |
| `leave_after` | `2` | 连续几轮「该关」才真关 |
| `tunnel.listen` | `127.0.0.1:3128` | 本地代理端口 |
| `tunnel.relay` | 示例中继 | 你的中继地址 |
| `tunnel.bypass_file` | `bypass.list` | 直连名单（后缀匹配，每行一条，`#` 注释） |
| `tunnel.bypass_fallback` | `10.0.0.22:3128,…` | 直连失败时的 squid 兜底 |
| `tunnel.node` | 空（自动找） | node 绝对路径 |
| `tunnel.selftest_urls` | bilibili + baidu | 开隧道后的自检目标（任一 200 即认为通） |
| `tunnel.stop_when_idle` | `false` | 关掉时是否结束 node 进程 |
| `pac.listen` / `pac.path` | `127.0.0.1:8893` / `/tunnel.pac` | PAC 服务地址 |
| `restore_campus_pac` | `false` | 关闭时是否把校园 PAC 还原回去 |
| `campus_pac_urls` | pep/8892 两条 | 认定「本来就属于校园网」的 PAC，离开时不带回 |
| `overwrite_other_pac` | `true` | 已有别的 PAC 时是否接管 |

---

## 5. 实测数据（这台机器 / 2026-12）

**隧道吞吐（单中继实例，5.8 MB 文件，`registry.npmmirror.com`）**

| 并发 | 墙钟 | 成功 | 吞吐 |
|---|---|---|---|
| 1 | 0.79 s | 1/1 | **7.39 MB/s** |
| 4 | 3.03 s | 4/4 | **7.70 MB/s** |
| 8 | 7.77 s | 8/8 | 6.00 MB/s |
| 12 | 11.65 s | 12/12 | 6.00 MB/s |
| 16 | 15.59 s | 16/16 | 5.98 MB/s |

→ 4 并发即打满，约 **6–8 MB/s 是实例级封顶**；继续加压只是公平分摊，不是更快。

**同一个文件直连校园网**：单流 125 KB/s，8 并发合计 0.57 MB/s → **隧道比直连快约 10 倍**。

**两个客户端进程（3128 + 3129）各 4 并发**：合计 7.01 MB/s，与单实例 7.70 MB/s 同级；
`/t/info` 不论从哪个进程探、加压期间反复探，`instance` 始终是同一个
（`sr-6b17a31d-…`，`pid=12`，`uptime` 连续递增）→ **本地多开客户端不提速**，详见
[docs/MULTI-TUNNEL.md](docs/MULTI-TUNNEL.md)。

**延迟（`https://www.baidu.com/`，8 次平均）**：单隧道 0.232 s；经 `fanout.js` 转发 0.241 s（+9 ms）。

**分流抽样**：`www.campus.example.edu`、`your-relay.example.com`、`www.relay.example.cn` 直连（200/301/308，60–250 ms）。

完整测量方法与原始命令见 [docs/MEASUREMENTS.md](docs/MEASUREMENTS.md)。

---

## 6. 已知限制

| 限制 | 说明 |
|---|---|
| 带宽天花板 | 一个中继实例约 6–8 MB/s，与本地并发无关；要更高只能**再部署一个中继**（新 Pages 应用 = 新 FC 实例） |
| 单响应 50 s | 每个 `/t/stream` 窗口 50 s，到期换窗口；长连接视频会周期性顿一下 |
| 并发敏感 | 边缘对瞬时并发会限流（冷却约 60 s），突发时会话会排队/超时 |
| 出口在中国大陆 | `google / youtube / meta / x` 一类从 FC 出口**必然不可达**（503），必须写进 `bypass.list` 让它快速失败，否则后台重试会吃掉隧道并发 |
| 部分站点限流 | 例：`chat.deepseek.com` 对中继的共享出口 IP 回 429，而 `api.deepseek.com` 正常（10/10 成功） |
| 只支持 macOS | 依赖 `networksetup` / `scutil` / `launchctl` |
| 无 root | 因此只能改**用户级**系统代理（`networksetup -setautoproxyurl`），够了 |

**注意**：HTTP 明文流量到中继是明文可见的。用自己的中继，别把它当公共代理转发敏感凭据。

---

## 7. 排错

| 症状 | 原因 | 处理 |
|---|---|---|
| 浏览器完全没网 | 系统 PAC 指向了没起来的端口 | `bash qwt-ctl.sh status`；`bash proxies.sh restart pac-tunnel` |
| PAC 被改回 `127.0.0.1:8892/student-split.pac` | 校园自己的 PAC 守护每 30 s 重写系统 PAC | 见 [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md#pac-被抢)，用 disabled + 哨兵文件停掉它 |
| 判定一直「有开放互联网」但实际不通 | 探测目标被偶发放行 | 调大 `probe_min_ok`，或换 `probe_urls` |
| 隧道里全 503 | 目标从 FC 出口不可达 | 把它加进 `bypass.list`（直连快速失败） |
| `networksetup` 报 `unbound variable` | bash 3.2 + 全角标点 | 变量写成 `${var}` |
| 图标/弹窗脚本没反应 | `.app` 在别的机器生成 | `bash make-app.sh --desktop` 在本机重新生成 |

更多见 [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)。

---

## 8. 卸载

```bash
./uninstall.sh            # 卸 LaunchAgent + 还原系统代理，保留配置和日志
./uninstall.sh --purge    # 连 ~/Library/Application Support/QWTunnelProxy 和日志一起删
```

手动回滚（不想跑脚本时）：

```bash
launchctl bootout gui/$(id -u)/org.qwtunnel.proxy
rm ~/Library/LaunchAgents/org.qwtunnel.proxy.plist
networksetup -setautoproxystate "Wi-Fi" off
```

---

## 9. 目录结构

```
qwtunnel-1.0.0/
├── install.sh / uninstall.sh      安装 / 卸载
├── qwt_global.py                  守护进程（判定 + PAC + 客户端管理），也是唯一入口
├── qwt-ctl.sh                     快捷命令
├── proxies.sh                     端点管理台
├── client.js                      隧道客户端（proxy / forward / agent 三种模式）
├── fanout.js                      多上游聚合 / 故障转移
├── server.js                      中继端（部署到 QW Pages / FC）
├── bypass.list                    直连名单
├── start-global.sh / start-proxy.sh / start-tunnel.sh / open-tunnel-chrome.sh
├── make-app.sh                    生成 .app
├── config.example.json
└── docs/
    ├── ARCHITECTURE.md            隧道协议、SSID 取法、PAC、判定细节
    ├── RELAY.md                   部署你自己的中继
    ├── MEASUREMENTS.md            实测数据与复现命令
    ├── MULTI-TUNNEL.md            多隧道能不能提速（结论 + 怎么用 fanout.js）
    └── TROUBLESHOOTING.md         踩过的坑
```

---

## 10. 许可

MIT，见 [LICENSE](LICENSE)。中继（`server.js`）与客户端（`client.js`）是同一套协议的两端，改一端要同步另一端。
