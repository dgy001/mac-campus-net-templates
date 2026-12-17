# 部署你自己的中继

包里默认的 `tunnel.relay` 是作者的中继，**随时可能下线，也扛不住多人同时用**。
中继就是一个普通的 QW Pages 网页应用（阿里云函数计算 FC · Node.js），把 `server.js` 传上去就有。

---

## 1. 需要什么

- 一个能创建「QW Pages / 动态网页（Node.js）」应用的账号
- 本包里的 `server.js`（单文件，无第三方依赖，只用 Node 内置模块）
- 一个能跑 `curl` 的终端

## 2. 建应用并上传

1. 在 QW Pages 控制台新建一个**动态网页（Node.js）**应用。
2. 把 `server.js` 作为入口文件上传（运行时 `PORT` 由平台注入，代码里 `process.env.PORT || 8081` 已经兼容）。
3. 部署，拿到形如 `https://<随机串>.relay.example.com` 的地址。

## 3. 验证

```bash
BASE=https://<你的中继>

# 1) 健康检查：应返回 {"ok":true,"rev":26,"instance":"…","pid":…, …}
curl -s "$BASE/t/info"

# 2) 建会话并透传（目标换成任意可直连的站点）
#    rev>=26 支持首包合并，这里手工验证最简路径
curl -s -X POST "$BASE/t/open" -d '{"target":"www.baidu.com:80"}'
# → {"sid":"…"}

# 3) 发一段 HTTP 请求，再把流读回来
curl -s -X POST "$BASE/t/write?sid=<上面返回的 sid>" \
     --data-binary $'GET / HTTP/1.1\r\nHost: www.baidu.com\r\nConnection: close\r\n\r\n'
curl -s "$BASE/t/stream?sid=<同一个 sid>&sec=10"
```

`rev` 至少要是 `26`（支持首包合并）。低于这个版本也能跑，只是每个新连接多一个往返。

## 4. 接上客户端

改 `~/Library/Application Support/QWTunnelProxy/config.json`：

```json
{
  "tunnel": {
    "relay": "https://<你的中继>"
  }
}
```

```bash
bash qwt-ctl.sh auto      # 重新判定并应用
bash qwt-ctl.sh status    # 应该看到「自检：ok」和 relay 地址
```

也可以只测客户端，不动系统代理：

```bash
python3 qwt_global.py start-client
curl -x http://127.0.0.1:3128 -o /dev/null -w '%{http_code} %{time_total}\n' https://www.baidu.com/
python3 qwt_global.py stop-client
```

## 5. 反向隧道（可选）

`server.js` 同时支持把本机服务暴露出去，用于「手机上打开本机网页」这类场景：

```bash
node client.js agent --name mysvc --secret <自己编一个> --host 127.0.0.1 --port 8080
# 输出里会给出公开地址： https://<中继>/s/mysvc/<secret>/
```

`--secret` 别用示例值，否则别人猜到路径就能访问你的本机服务。
`agent` 模式还可以当「按 URL 前缀的代理」用：

```
https://<中继>/s/mysvc/<secret>/p/<base64url(目标URL)>
```

这个形态**能进 SPA 之外的大多数站点**，也是「浏览器里不装客户端就能翻」的唯一可用路径；
限制见 README 第 6 节。

## 6. 浏览器扩展

`extension/` 是一个 Chrome 扩展，把页面里的跨域请求改写成隧道形式
（`https://<中继>/s/<name>/<secret>/p/<base64url>`），适合「不装本地客户端也能看内容站」的场景。

用之前改两处：

1. `extension/manifest.json` → `content_scripts.matches` 换成你自己的中继域名；
2. popup 里的地址框填中继地址（只影响动态注册的那一条）。

改完到 `chrome://extensions` 点「重新加载」。注意 Chrome 137+ 移除了 `--load-extension`，
要走 `chrome://extensions` 手动加载，`start-tunnel.sh` 里用的是调试端口方案。

局限：地址栏是 Pages 域名、目标站的 `Origin`/`Referer` 校验会挂、SPA 的 JS 路由不会被重写。
内容站可用，登录型 SPA 基本不可用。

---

## 7. 自己的中继要注意

| 事项 | 说明 |
|---|---|
| 实例数 | 一个 Pages 应用基本就是**一个** FC 实例，带宽上限 6–8 MB/s，人多了会互相挤（见 [MULTI-TUNNEL.md](MULTI-TUNNEL.md)） |
| 冷启动 | 实例被回收后第一次请求要等冷启动，客户端首次自检可能失败一次，自愈逻辑会重试 |
| 出口位置 | 阿里云上海。google/meta/x/youtube 一类从出口不可达 → 必须留在 `bypass.list` |
| 会话内存 | 会话在实例内存里，实例回收即丢；客户端会自动重建会话，浏览器连接会断一次 |
| 日志 | 生产环境别打印完整 URL，会泄露你访问了什么 |
| 限速对象 | 共享出口 IP 可能被目标站限流（实测 `chat.deepseek.com` 直接 429） |
