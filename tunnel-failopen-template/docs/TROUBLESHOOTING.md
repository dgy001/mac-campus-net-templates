# 排错手册（都是实际踩过的坑）

每条按「症状 → 原因 → 处理」写。命令默认在安装目录执行（`~/Library/Application Support/QWTunnelProxy/app`）。

---

## 1. 浏览器完全没网，但命令行 `curl` 直连正常

**原因**：系统 PAC 指向了一个没在监听的端口（通常是 `8893` 的 PAC 服务被重启失败）。

```bash
scutil --proxy | grep -i AutoConfig          # 看当前 PAC
lsof -nP -iTCP:8893 -sTCP:LISTEN             # 看 PAC 服务活没活
bash proxies.sh                              # 端点总览
```

**处理**：

```bash
bash proxies.sh restart pac-tunnel           # 会先关系统 PAC 再重载，不会把 PAC 指向死端口
# 或者直接放手：
bash qwt-ctl.sh off                          # 关闭系统代理，先恢复上网
```

> `proxies.sh` 的 `cmd_down` 会**先** `networksetup -setautoproxystate off` 再 `bootout`，
> 就是因为踩过「bootout 之后 PAC 还指着已经死掉的 8893」这种自锁。

---

## 2. PAC 一直变回 `127.0.0.1:8892/student-split.pac` <a id="pac-被抢"></a>

**原因**：系统里还有校园网的 PAC 同步守护，它们在**周期性重写**系统 PAC：

```bash
launchctl list | grep -iE "yungu|pac"
```

| label | 行为 |
|---|---|
| `org.example.campus.proxy.pac` | 每 10 s 把 PAC 改成校园地址 |
| `org.example.campus.proxy.localpac` | 每 30 s 重写，而且**即使系统里是 `Enabled=No` 也会重新打开** |

**处理**：

```bash
UID_=$(id -u)
launchctl bootout  gui/$UID_/org.example.campus.proxy.pac       2>/dev/null
launchctl disable  gui/$UID_/org.example.campus.proxy.pac
launchctl bootout  gui/$UID_/org.example.campus.proxy.localpac  2>/dev/null
# local_pac 需要一个哨兵文件才肯停手（它的实现里有这个开关）
mkdir -p "$HOME/Library/Application Support/CampusProxy"
touch   "$HOME/Library/Application Support/CampusProxy/no_auto_set_pac"
launchctl kickstart -k gui/$UID_/org.example.campus.proxy.localpac
```

验证是否真的停了：看它的状态文件 `~/Library/Application Support/CampusProxy/state.json` 里的
`last_check` 是否**不再前进**，并且 `launchctl list | grep yungu` 里没有进程号。

---

## 3. 判定说「有开放互联网」，但其实没网

**原因**：校园网 ACL 的偶发放行骗过了探测。实测过 `bilibili=200` 而 `baidu`/`deepseek` 全 `000`，
旧逻辑「任一通过即算有网」于是把隧道关了 22 分钟，表现就是「明明没网，代理却说网好了」。

**处理**：

```bash
python3 qwt_global.py status --detailed       # 看每个探测目标的真实结果
```

```json
{ "probe_min_ok": 2 }        // 至少 2/3 通过才算有网（默认值，别调低）
```

如果某个探测目标在你学校长期被放行，把它从 `probe_urls` 里换掉，别只靠调阈值。

---

## 4. 隧道里一堆 503，页面打不开

**原因**：目标从 FC 出口**根本不可达**（中继在上海，出口在中国大陆）。
google / youtube / meta / x / telegram / wikipedia 之类是必 503 的。

```bash
grep -iE "503|relay returned" ~/Library/Logs/QWTunnelProxy.client.log | tail -20
```

**处理**：把这些域加进 `bypass.list`（直连快速失败），别让它们继续占隧道会话：

```
# 中继出口到不了的站
google.com
*.google.com
gstatic.com
googleapis.com
youtube.com
facebook.com
x.com
telegram.org
wikipedia.org
```

改完 `bash qwt-ctl.sh auto` 重启客户端生效。

---

## 5. 突发请求超时 / 冷却一分钟

**原因**：边缘对瞬时并发敏感；每条 503/超时的会话仍然占一个槽位约 60 s。
先按第 4 条把不可达域名踢出隧道，再看并发是否仍然撞墙。

```bash
bash qwt-ctl.sh status        # 看 selftest 与客户端重启次数
```

需要硬性控制并发时，用 `fanout.js --max-per-up N` 给每个上游设上限。

---

## 6. `restart` 之后隧道彻底没了

**原因**：对一个已经 `bootout` 的 label 做 `kickstart -k` 是无效操作，守护进程不会回来。

**处理**：

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.qwtunnel.proxy.plist
```

`proxies.sh` 的 `cmd_up` 已经改成「没加载就 bootstrap，已加载才 kickstart」。

---

## 7. `pkill -f "client.js proxy --listen 127.0.0.1:3130"` 把自己的 shell 也杀了

**原因**：`pkill -f` 匹配整条命令行，发起 `pkill` 的那个 shell 的命令行里也含这个字符串。

**处理**：按端口杀，别按模式杀：

```bash
lsof -ti:3130 | xargs kill
```

---

## 8. 脚本报 `unbound variable`

**原因**：macOS 自带 bash 3.2，处理 `"$var，…"`（变量后面跟全角标点）时会解析错。

**处理**：变量一律写成 `${var}`：

```bash
echo "${code}，端口 ${port}"
```

---

## 9. `timeout` 命令不存在

macOS 没有 GNU `timeout`。用后台 PID + `sleep`/`kill` 自己实现，或者 `gtimeout`（coreutils）。

---

## 10. `pac --check` 报错 `isInNet is not defined`

**原因**：PAC 的内建函数（`isInNet` / `dnsDomainIs` / `shExpMatch` / `isPlainHostName` /
`dnsResolve` / `myIpAddress`）只有浏览器和代理客户端里有，node 里没有。

**处理**：`qwt_global.py` 的 `do_pac(--check)` 已经补了一层 shim（`__ip()` 顺带处理了 PAC 的
字符串 IP 比较），直接用它校验即可；自己写 harness 时别忘这些函数。

---

## 11. 手动 `off` 之后几十秒又被打开

**原因**：手动覆盖写在 `state.json` 里会被守护进程的 `save_state()` 覆盖掉（竞态）。

**处理**：本工具把覆盖值放在**独立文件** `~/Library/Application Support/QWTunnelProxy/override`
（内容 `on` / `off`），`save_state()` 会把它从状态里剥掉。查当前覆盖：

```bash
cat "$HOME/Library/Application Support/QWTunnelProxy/override" 2>/dev/null || echo auto
```

---

## 12. 走 bypass 的 http 站点 000 / 超时

**原因**：直连与「经 squid 跳板」需要的请求行形态不同 —— 直连要 origin-form
（`GET /path HTTP/1.1`），跳板要 absolute-form（`GET http://host/path HTTP/1.1`）。
早期两种都用原报文，结果一种必然失败。

**处理**：已在 `client.js` 里统一用 `rebuildHead(req, u, absolute)` 重建请求头。
若你改了这块代码，注意保持这个区分。

---

## 13. 读不到 Wi-Fi 名字（`<redacted>`）

**原因**：macOS TCC 保护。`networksetup -getairportnetwork` 和 `scutil` 的 `SSID_STR` 都可能被抹掉。

**处理**：本工具从 `scutil` 的 `CachedScanRecord`（十六进制 → `NSKeyedArchiver` plist）里还原，
见 [ARCHITECTURE.md](ARCHITECTURE.md#ssid)。彻底读不到时会退化为按 `campus_networks` 网段判定；
把网段配准就行。

---

## 14. `networksetup -setautoproxystate off` 之后 `-getautoproxyurl` 还显示旧 URL

**原因**：那是**文本残留**，`Enabled` 已经是 `No`，不生效。以 `scutil --proxy` 的
`ProxyAutoConfigEnable` 为准，不要看 URL 字符串。

---

## 15. `chat.deepseek.com` 一直 429，但 `api.deepseek.com` 正常

**原因**：中继的共享出口 IP 被目标站限流，与本地配置无关。

```bash
curl -s -x http://127.0.0.1:3128 -o /dev/null -w 'chat %{http_code}\n' https://chat.deepseek.com/
curl -s -x http://127.0.0.1:3128 -o /dev/null -w 'api  %{http_code}\n' https://api.deepseek.com/v1/models
# → chat 429 ； api 401（= 可达，只是没带 key）
```

**处理**：换端点（用 API 路径的客户端），或换一个中继实例。本地无解。

---

## 16. 中继返回一段 HTML「页面正在部署」

**原因**：目标从 FC 连不上时，平台会把源站的 5xx 换成自己的错误页（`Server: ESA`）。
这不是 WAF，也不是参数名的问题。

**处理**：客户端已能识别这个页面并报「目标从 relay 不可达」。看到这个提示就去查目标站是否
从大陆可访问，而不是反复改配置。

---

## 17. fanout 一上来就让所有并发瞬间失败

**原因**：某个上游没起来（`ECONNREFUSED`），而聚合器把上游 socket 的 `close` 无条件映射成了
`client.end()`，把已经建立好的客户端连接一起掐断。

**处理**：现在的 `fanout.js` 只重试「没能建立连接」的上游，字节流动之后不再换上游。
如果你基于它改造，别把 `close` 直接接到 `client.end()`。

---

## 18. 一键自查清单

```bash
bash qwt-ctl.sh status                     # 判定 / PAC / 客户端 / 自检
bash proxies.sh                            # 各端点端口 / PID / 健康
scutil --proxy | grep -i AutoConfig        # 系统实际生效的 PAC
lsof -nP -iTCP:3128 -sTCP:LISTEN           # 隧道客户端
tail -50 ~/Library/Logs/QWTunnelProxy.client.log
tail -50 ~/Library/Logs/QWTunnelProxy.log
```
