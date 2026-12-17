# 实测数据与复现方法

环境：macOS（Apple Silicon）、`node v26.13.0`、`/usr/bin/python3 3.9.6`、
中继 `rev=26`（阿里云 FC，上海）、客户端在校园网内（`10.0.x.x`，网关 `10.20.0.1`）。

所有命令都可以直接复制重跑。测速对象固定为 `registry.npmmirror.com` 的 5.83 MB tar 包，
因为它在国内 CDN 上、既可从校园网直连也可从 FC 出口访问。

```bash
URL="https://registry.npmmirror.com/typescript/-/typescript-5.4.5.tgz"
```

---

## 1. 单中继吞吐 vs 并发

```bash
# 单流
curl -sL -x http://127.0.0.1:3128 -o /dev/null -w '%{http_code} %{size_download} %{speed_download} %{time_total}\n' "$URL"

# N 并发
for i in $(seq 1 N); do
  curl -sL -x http://127.0.0.1:3128 -o /dev/null -w "%{http_code} %{size_download}\n" "$URL" >> /tmp/r.$i &
done
```

| 并发 | 墙钟 | 成功 | 聚合吞吐 |
|---|---|---|---|
| 1 | 0.79 s | 1/1 | **7.39 MB/s** |
| 4 | 3.03 s | 4/4 | **7.70 MB/s** |
| 8 | 7.77 s | 8/8 | 6.00 MB/s |
| 12 | 11.65 s | 12/12 | 6.00 MB/s |
| 16 | 15.59 s | 16/16 | 5.98 MB/s |

结论：**4 并发就打满**，之后只是公平分摊（单流墙钟线性变长：0.85 → 3.09 → …），
聚合吞吐稳定在 6–8 MB/s。这是实例级上限，不是本地瓶颈（16 并发零失败说明边缘并未拒绝）。

> 早期版本记录过「4 个同时发出容易 3 个超时、冷却约 60 s」，那是把不可达域名
> （google 系）塞进隧道导致的 —— 每次 503 都会占一个会话。把它们移到 `bypass.list` 后，
> 16 并发可全部成功。

---

## 2. 同一文件：隧道 vs 校园直连

```bash
curl -sL --noproxy '*' -o /dev/null -w 'direct %{speed_download}\n' "$URL"     # 直连
curl -sL -x http://127.0.0.1:3128 -o /dev/null -w 'tunnel %{speed_download}\n' "$URL"
```

| 路径 | 单流 | 8 并发聚合 |
|---|---|---|
| 校园直连 | 125–128 KB/s | **0.57 MB/s** |
| 隧道（阿里云 FC 出口） | 4.8–7.4 MB/s | 6.0–7.7 MB/s |

隧道比校园直连快 **约 10 倍**。这也是为什么不能「把国内 CDN 都塞进 bypass」——
直连名单只放**校园可达且更快**的站点（内网、办公域、以及从 FC 出口不可达的站）。

---

## 3. 多开本地客户端有没有用

两个 `client.js proxy` 进程分别监听 3128 / 3129，各发 4 并发：

| 拓扑 | 总字节 | 墙钟 | 聚合 |
|---|---|---|---|
| 单进程 4 并发 | 23.3 MB | 3.03 s | 7.70 MB/s |
| 单进程 8 并发 | 46.6 MB | 7.77 s | 6.00 MB/s |
| **两进程 × 4 并发** | 46.6 MB | 6.65 s | **7.01 MB/s** |

同时反复探中继的运行时身份：

```bash
curl -s https://<中继>/t/info      # 加压过程中连探 6 次
# → instance 始终 sr-6b17a31d-…，pid=12，uptimeSec 连续递增，stats.opens 单调增长
```

结论：**所有请求都落在同一个 FC 实例**，多开客户端只是把同一根管子切成更多份。
详见 [MULTI-TUNNEL.md](MULTI-TUNNEL.md)。

---

## 4. 延迟

```bash
for i in $(seq 1 8); do
  curl -s -x http://127.0.0.1:3128 -o /dev/null -w 'tunnel %{time_total}\n' https://www.baidu.com/
  curl -s -x http://127.0.0.1:3127 -o /dev/null -w 'fanout %{time_total}\n' https://www.baidu.com/
done
```

| 路径 | 8 次平均 |
|---|---|
| 直连隧道 3128 | **0.232 s** |
| 经 `fanout.js` | 0.241 s（+9 ms） |

单看中继域名本身（校园网直连中继）：`/t/info` 200 约 0.07 s —— 也就是每个新连接
额外承担的隧道税大约是「1 个 RTT 到阿里云 + 目标 RTT」。

---

## 5. 分流抽样

```bash
curl -sL --noproxy '*' -o /dev/null -w '%{http_code} %{time_total}\n' https://your-relay.example.com/t/info
```

| 目标 | 结果 |
|---|---|
| `your-relay.example.com/t/info` | 200 / 0.07 s |
| `www.relay.example.cn` | 301 / 0.06 s |
| `www.relay.example.com` | 308 / 0.25 s |

这些都在 `bypass.list` 里 → 直连，正确。

---

## 6. 出口可达性（必须写进 bypass 的那批）

| 目标 | 经隧道 | 结论 |
|---|---|---|
| `www.baidu.com` | 200 | 可达 |
| `www.bilibili.com` | 200 | 可达 |
| `api.deepseek.com/v1/models` | 401（没带 key）/ 10 次全成功，0.25–0.35 s | 可达 |
| `chat.deepseek.com` | **429** | 出口 IP 被目标站限流 |
| `optimizationguide-pa.googleapis.com` | **503** | FC 出口不可达 → 直连快速失败 |
| `accounts.google.com` | 503 | 同上 |

`429` 与 `503` 处理方式不同：

- `429`（目标站限流）：本地无解，只能换出口或换端点（`api.` 路径正常）。
- `503`（出口根本到不了）：写进 `bypass.list`，让浏览器直连去失败，别占隧道会话。

---

## 7. 判定阈值的由来

某次状态机误判：隧道被关掉 **22 分钟**（15:33 → 15:55），期间所有请求走直连 → 全 `000`。

```bash
# 同一时刻的并行探测
curl -s --noproxy '*' -o /dev/null -w 'bilibili %{http_code} %{time_total}\n' https://www.bilibili.com/
curl -s --noproxy '*' -o /dev/null -w 'baidu    %{http_code} %{time_total}\n' https://www.baidu.com/
curl -s --noproxy '*' -o /dev/null -w 'deepseek %{http_code} %{time_total}\n' https://chat.deepseek.com/
# → bilibili 200 / baidu 000 / deepseek 000
```

于是把「任一通过 = 有网」改成 `probe_min_ok = 2`（≥2/3 通过才算有网），
并且把自检目标也改成多选（`selftest_urls`）。改后状态稳定为
`无开放互联网（1/3 通，需 ≥2）` → `should_enable = True`。
