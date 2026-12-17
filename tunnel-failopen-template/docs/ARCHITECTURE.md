# 架构与实现细节

本文记录「为什么这么做」，以及踩过的平台限制。想直接用请看 [../README.md](../README.md)。

---

## 1. 隧道协议（client.js ⟷ server.js）

### 1.1 平台的三条硬限制

| 限制 | 实测表现 |
|---|---|
| 请求体被网关缓冲 | 慢速上传 5,120 B，源站只收到 **1 个 chunk**（`t=0`）→ 一个请求做不了全双工 |
| 单响应约 60 s 切断 | 长轮询必须自己设窗口（本项目用 `sec=50`） |
| 标准代理语义被拒 | `GET http://host/`（absolute-form）→ 403 `X-Tengine-Error: non-existent domain`；`CONNECT` → 405 |

所以浏览器不能把 Pages 地址直接当代理填（[README 第 6 节](../README.md#6-已知限制)），
必须是「本地客户端 → Pages 隧道 → 目标」这条链路。

### 1.2 两条半双工通道

```
本地 → 目标    POST /t/write?sid=<sid>[&fin=1]    短请求，原始字节
目标 → 本地    GET  /t/stream?sid=<sid>&sec=50    长轮询流
```

- `/t/open` 建会话（`sid`），中继在内存里对 `sid` 建一条到 `target` 的 TCP socket。
- 两条通道必须落到**同一个 FC 实例**（会话在进程内存里），靠边缘亲和 cookie 保证：
  客户端维护一个 cookie jar，把每次响应的 `Set-Cookie`（`acw_tc` / `cdn_sec_tc`）回填到后续请求。
- `rev >= 26` 的中继允许把首包放进 `/t/open` 请求体（`merged`），省一个完整往返；
  客户端启动时用 `/t/info` 探测 `rev`，老中继自动退回「先 open 再 write」。
- 会话丢了（实例回收）→ 客户端重新 `open` 并续写，上层连接不感知。

### 1.3 三种模式

| 模式 | 用途 |
|---|---|
| `proxy` | 本地 HTTP 代理（`CONNECT` 透传 + absolute-form 改写），全局代理用的就是它 |
| `forward` | 把一个本地端口固定转发到某个 `host:port` |
| `agent` | 反向隧道：把本机服务暴露到 `/s/<name>/<secret>/…`，或按 `/p/<base64url(url)>` 代理任意 URL |

`proxy` 模式的关键处理：

- `CONNECT host:443`：先本地应答 `200 Connection Established`，再把后续原始字节（含 TLS ClientHello）灌进隧道 —— 不终止 TLS。
- `http://`：absolute-form 改写成 origin-form（直连）或保留 absolute-form（走 squid 跳板）。
- **bypass**：命中直连名单的目标不走隧道，直接本机 socket 连出去；失败再退到 `bypass_fallback` 里配的校内 squid。

直连与跳板的请求行形态不同，这里踩过坑：直连必须 origin-form，代理跳板必须 absolute-form，
所以两处都用 `rebuildHead(req, u, absolute)` 重建请求头，而不是直接透传客户端原始报文。

---

## 2. SSID 取法 <a id="ssid"></a>

macOS 的 TCC 会把 Wi-Fi 名字保护起来：

```
$ /usr/sbin/networksetup -getairportnetwork en0
Current Wi-Fi Network: <redacted>          # 或空
$ scutil                          # State:/Network/Interface/en0/AirPort
  SSID_STR : <redacted>
```

于是退一步：`scutil` 的 `State:/Network/Interface/en0/AirPort` 里还留着 `CachedScanRecord` ——
那是一段十六进制字符串，解出来是 `NSKeyedArchiver` 的 plist，里面**明文**保留了扫描到的 SSID 列表。

```python
blob = bytes.fromhex(cached_scan_record_hex)
plist = plistlib.loads(blob)
# 递归收集所有字符串，过滤 $archiver/$classes 等元数据，
# 再按「当前连接的 BSSID 优先」排序取值
```

实现见 `qwt_global.py` 的 `read_ssid()` / `_strings_from_plist()`。
拿到一组候选名后按 `ssid` 配置做大小写不敏感匹配。

读不到 SSID 时（权限、虚拟网卡、休眠恢复瞬间）退化为**网段判定**：

```python
def in_net(ip, (net, mask)):  # 配置 campus_networks
    ...
```

---

## 3. PAC 与系统代理

### 3.1 PAC 模板

```js
function FindProxyForURL(url, host) {
  if (isPlainHostName(host)) return "DIRECT";
  if (isInNet(__ip(host), "10.0.0.0", "255.0.0.0")) return "DIRECT";   // 及 172.16/12、192.168/16、127/8
  if (shExpMatch(host, "*.campus.example.edu")) return "DIRECT";                // bypass.list 里的每条后缀
  ...
  return "PROXY 127.0.0.1:3128";
}
```

- 服务：`ThreadingHTTPServer`，监听 `pac.listen`（默认 `127.0.0.1:8893`），路径 `pac.path`。
- 为什么用 PAC 而不是系统 HTTP 代理：PAC 里做「内网直连 / 校园直连 / 其余走隧道」最省事，
  而且 `networksetup -setautoproxyurl` 用户态就能改，不需要提权。
- 校验：`bash qwt-ctl.sh pac --check` 会把 PAC 求值一遍 —— 用 node 起一个小 harness，
  补上 `isInNet/dnsDomainIs/shExpMatch/isPlainHostName/dnsResolve/myIpAddress` 这些 PAC 内建函数（node 里没有）。

### 3.2 争夺系统 PAC

系统里可能本来就有校园 PAC（`pep.campus.example.edu/proxy/student.pac`、
`127.0.0.1:8892/student-split.pac`），而且**可能有守护进程每 30 s 重写一次**，把我们的设置覆盖掉。
所以：

- `campus_pac_urls` 记录「这些 URL 属于校园网」，离开时不把它们带回来（`restore_campus_pac=false` 时只关闭不还原）。
- `overwrite_other_pac=true` 时主动接管。
- 如果发现 PAC 一直变回去，说明有第三方守护在写 —— 见 [TROUBLESHOOTING.md](TROUBLESHOOTING.md#pac-被抢)。

---

## 4. 判定循环

```
每 interval 秒
  ├─ resolve_wifi()            当前网络服务 + en0 IP + SSID
  ├─ decide_campus(cfg)        是/不是目标网络（SSID 优先，网段兜底）
  ├─ 是校园网？
  │    └─ probe_open_internet()  并行 curl --noproxy '*' probe_urls
  │         通过数 >= probe_min_ok  → 有开放互联网 → 不需要隧道
  │         否则                     → 需要隧道
  ├─ 需要 且 当前没开  → ensure_client() → selftest() → set_pac(8893)
  ├─ 不需要 且 当前开着 → 连续 leave_after 轮确认 → release_proxy()
  └─ 手动覆盖（override 文件 on/off）优先级最高，且不会被守护进程改写
```

### 4.1 状态文件

| 文件 | 内容 |
|---|---|
| `~/Library/Application Support/QWTunnelProxy/config.json` | 用户配置（缺失时用内置默认） |
| `…/state.json` | 上一轮的判定、PAC 基线、客户端 PID、自检结果 |
| `…/override` | 手动覆盖：`on` / `off`。**独立文件**，守护进程的 `save_state` 会把它剥掉，避免互相覆盖 |
| `…/sync.lock` | 单实例锁（daemon 与 `once` 不能同时改系统代理） |
| `…/client.pid` | 隧道客户端进程 |

### 4.2 fail-open

- 开之前先自检：走 `127.0.0.1:3128` 请求 `selftest_urls`（默认 bilibili + baidu），任一 200 才设系统 PAC。
- 已开启后连续 2 轮自检失败（中继挂了 / 边缘限流）→ 主动释放系统代理，宁可直连也不锁死。
- 首轮失败先重启客户端（自愈），第二轮才放弃。
- SIGTERM 时把系统代理还原（`Daemon.cleanup`）。

### 4.3 防抖与阈值

- `leave_after: 2`：判定「该关」要连续 2 轮才真关，避免探测抖动导致代理反复闪断。
- `probe_min_ok: 2`：见 [README](../README.md#23-判定什么时候开) 里的实测说明 ——
  这条是必须的，单点成功会把隧道误关。

---

## 5. 直连名单（bypass.list）

格式：每行一条**域名后缀**，`*.` 前缀可写可不写，`#` 开头是注释。

两段内容：

1. **校园/内网可达**：`campus.example.edu`、`campus-internal.example.edu`、`yuque.com`、`dingtalk.com`、
   `aliyun*`、`relay.example.cn/.com/.host`、内网主机名 …… → 走隧道反而更慢或直接 404。
2. **中继出口注定到不了的站**：`google.com`、`gstatic.com`、`googleapis.com`、`youtube.com`、
   `facebook.com`、`x.com`、`telegram.org`、`wikipedia.org` ……

第 2 类不是「顺便优化」，是必需的：FC 出口在中国大陆，这些域名从隧道出去必然 503，
而 Chrome 会不停重试（`optimizationguide-pa.googleapis.com` 之类），每次重试占一条隧道会话，
把真正要走的请求挤掉。放进 bypass 让它们**直连快速失败**，隧道并发才留得住。

---

## 6. 中继端（server.js）

跑在 FC 的 Node.js 运行时（`PORT` 默认 8081）。要点：

- `Map<sid, socket>` 保存 forward 会话；`Map<name, agent>` 保存反向隧道注册。
- `/t/stream` 用 `res.write` 流式回传，窗口 `sec` 到点主动结束，客户端立刻再发一次（这就是「长轮询」）。
- 源站连不上时 FC 会把 5xx 换成平台的「页面正在部署」HTML（`Server: ESA`），
  客户端识别这段 HTML 后直接报「目标从 relay 不可达」，而不是抛 `Unexpected token '<'`。
- 中继还会往 HTML 里注入平台顶栏脚本（约 28 KB），`agent` 模式转发前要 `stripPagesBanner()` 删掉。

部署步骤见 [RELAY.md](RELAY.md)。
