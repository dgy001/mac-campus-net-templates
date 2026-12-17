# 个人文档代理

在浏览器中通过云谷账号登录后，读取 Python 3 或 MDN 中文文档，可以点击文档内受支持的链接，或下载原始 HTML 字节。下载文件使用 .html.txt 扩展名。代理只向配置的两个文档站点发送 HTTPS GET，每次重定向前会重新检查目标。访问者的云谷 Cookie 不随文档请求转发。

## 本机启动

在解压后的项目目录执行以下命令，随后在浏览器打开 http://127.0.0.1:18763/ 。

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/gunicorn --bind 127.0.0.1:18763 --workers 2 --threads 3 --timeout 35 app:app
```

服务端在云谷验证访问者的会话，再检查学校和账号是否属于应用所有者。代理服务器能够读取目标地址与响应正文。应用不保存浏览历史，也不接管系统流量。

## 云谷发布状态

app.config.json 关联了已创建的云谷应用。当前账号的 Gateway 登记返回 HTTP 403，云端还没有发布版本。源码包未包含本机登录或开发凭据。
