# 多隧道能不能提速？

**结论先说：本地多开客户端不会变快。** 想真正扩容，只能再来一个**中继实例**（第二个 Pages 应用）。
`fanout.js` 已经写好并实测通过，一旦你有第二个中继，接上就是线性扩容。

---

## 1. 为什么本地多开无效

QW Pages 把一个客户端钉在同一个 FC 实例上（会话表在实例内存里，跨实例就丢），
而实例是**单进程**的：

```bash
$ curl -s https://<中继>/t/info
{"ok":true,"rev":26,"instance":"sr-6b17a31d-…","pid":12,"uptimeSec":5807,
 "forwardSessions":853,"stats":{"opens":853,"writes":3947,"streams":1756,…}}
```

加压期间连探 6 次，`instance` / `pid` 一直是同一个，`uptimeSec` 连续递增，`stats` 单调增长 ——
没有第二个实例被拉起来（FC 不会因为你的并发而横向扩容到另一个实例给你分摊，亲和已经固定）。

实测（同一份 5.83 MB 文件）：

| 拓扑 | 聚合吞吐 |
|---|---|
| 单进程 4 并发 | 7.70 MB/s |
| 单进程 8 并发 | 6.00 MB/s |
| 单进程 16 并发 | 5.98 MB/s |
| **两个进程 × 4 并发（3128 + 3129）** | **7.01 MB/s** |

两进程和三进程都是同一根管子。原始数据与复现命令见 [MEASUREMENTS.md](MEASUREMENTS.md#3-多开本地客户端有没有用)。

---

## 2. 什么时候多隧道才有意义

只有当**每个上游是不同中继实例**时才有带宽收益：

```
第一层：能提速的情况
  relay A (Pages 应用 A -> FC 实例 A，6–8 MB/s)
  relay B (Pages 应用 B -> FC 实例 B，6–8 MB/s)
  fanout.js 把新连接轮流分给 A、B  ->  合计 12–16 MB/s

第二层：不能提速的情况
  relay A 开两个客户端进程（3128 / 3129） -> 还是同一个实例 -> 6–8 MB/s
```

除了带宽，多上游还有两个真实收益（即使只有 1 个中继也成立）：

- **故障切换**：一个客户端进程挂了，新连接自动落到另一个，不会整段断网。
- **连接隔离**：大流量下载和日常浏览落在不同进程里，一个卡住不至于拖死另一个的事件循环。

---

## 3. 怎么用 fanout.js

### 3.1 拉起 N 个客户端（每个可以指不同中继）

```bash
NODE=/usr/local/bin/node          # 或 `command -v node`
HERE=~/Library/Application\ Support/QWTunnelProxy/app

# 上游 1：默认中继
$NODE $HERE/client.js proxy --listen 127.0.0.1:3130 \
  --bypass-file $HERE/bypass.list &
# 上游 2：第二个中继（不同 Pages 应用）
TUNNEL_BASE=https://<第二个中继> \
$NODE $HERE/client.js proxy --listen 127.0.0.1:3131 \
  --bypass-file $HERE/bypass.list &
# 上游 3 …（同一个中继也可以，但没有带宽收益，只有故障切换意义）
```

### 3.2 起聚合器

```bash
$NODE $HERE/fanout.js --listen 127.0.0.1:3127 \
  --upstream 127.0.0.1:3130,127.0.0.1:3131 -v
```

### 3.3 让系统走聚合器

改 `~/Library/Application Support/QWTunnelProxy/config.json`：

```json
{ "tunnel": { "listen": "127.0.0.1:3127" } }
```

```bash
bash qwt-ctl.sh auto        # 守护进程会把 PAC 的 PROXY 目标改成 3127
```

注意：守护进程自己管着 `tunnel.listen` 这个端口的客户端进程。用 fanout 时建议
`stop-client` 让守护别抢端口，或者把 fanout 也做成 LaunchAgent（`proxies.sh` 的端点表可以照着加一行）。

### 3.4 调度策略

- 默认 **least connections**：优先给当前活跃连接最少的上游，平手时看累计失败次数，再平手看连接总数。
- `--max-per-up N`：给每个上游设连接上限（0 = 不限）。
- `--check-ms`：健康探测间隔（默认 5000 ms），探测失败的会从调度池里摘掉。

### 3.5 失败语义（重要）

只重试「**没能建立连接**」的上游；一旦字节开始流动，失败就交还给客户端，不再换上游 ——
`CONNECT` 不是幂等操作，重试会重复请求。这也是实测踩到的坑：
第一版把上游 socket 的 `close` 无条件映射到 `client.end()`，
某个上游 `ECONNREFUSED` 时会把已经建立好的客户端连接一起掐掉（表现为「8 个并发瞬间全失败」）。

---

## 4. 实测记录（fanout.js）

| 场景 | 结果 |
|---|---|
| 两个上游都活着，6 个请求 | 严格交替（3130/3131/3130/…），全部 200，0.23–0.36 s |
| 杀掉 3131 后立刻请求 | 自动切到 3130，200 / 0.355 s（无感） |
| 单上游 8 并发吞吐 | 6.01 MB/s（= 直连隧道 6.06–6.27 MB/s，聚合器本身无开销） |
| 延迟（8 次平均） | 隧道 0.232 s，经 fanout 0.241 s（+9 ms） |
| 两个同中继上游 × 4 并发 | 7.01 MB/s（= 单实例上限，符合预期） |

---

## 5. 想真正扩容要做什么

1. 按 [RELAY.md](RELAY.md) 再部署一个中继（新的 Pages 应用 → 新子域 → 新 FC 实例）。
2. 用上面的命令把它作为第二个 `--upstream` 接进 `fanout.js`。
3. 系统 PAC 指向 fanout 的端口。

每多一个实例，上限加 6–8 MB/s；并且这时的瓶颈会转移到你本地链路 / 目标站自己的限速上。
