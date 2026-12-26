# 远程聊天和语音入口（实验功能，默认关闭）

让车机、手机等设备的浏览器通过 HTTPS 登录后，和家里电脑上的 Amadeus 文字聊天、语音对话。

> **素材声明**：牧濑红莉栖（Kurisu）的角色、形象与语音权利归 ©MAGES./NITRO PLUS 及各自权利人所有，
> 不在本项目代码许可证范围内。相关内容仅供非商业的学习、研究和演示。不要关闭登录、不要公开访问码，
> 也不要把这个入口作为公开或收费服务提供给他人。

## 能做什么，不能做什么

登录后只有这些接口：

| 接口 | 作用 |
|---|---|
| `POST /api/chat` | 发送文字，返回角色的文字回复 |
| `POST /api/transcribe` | 上传一段录音（WAV，16 kHz 单声道 16 位，最长 30 秒），返回识别文字 |
| `POST /api/speech` | 把**本次登录中**某条回复合成为语音；不接受任意文本 |
| `GET /api/status`、`POST /api/logout` | 登录状态、退出 |

不开放：文件、设置、任务执行、Provider、桌面 WebSocket、`/shutdown`、角色素材。远程聊天只向所选模型要一段
文字，模型输出中的控制标签会被丢弃，所以远程消息无法启动任务。

[车机角色页面](car-browser-page.md)和[浏览器实时语音](browser_voice.md)目前也不能通过这个入口访问，它们仍属于桌面后端。
不要为了使用它们而转发 17777。

远程对话与桌面对话分开：不读取也不写入桌面会话和长期记忆，只保留在内存中（最近 20 条），退出、过期或重启后端后
消失。所选模型是云端模型时，对话内容会像桌面聊天一样发送给该模型服务商；语音服务同理。

## 结构

```text
车机浏览器 --HTTPS--> 反向代理或隧道（本机） --HTTP--> 127.0.0.1:17780 远程入口
                                                      127.0.0.1:17777 桌面后端（不变，绝不转发）
```

- 远程入口只监听 `127.0.0.1`，不会自己暴露到局域网或公网。
- **只能转发 17780。绝不要转发 17777**，那是桌面后端，拥有文件和任务权限。

## 开启

1. 在仓库根目录生成访问码：

   ```text
   uv run --locked --no-sync python -m server.remote_access
   ```

   记下访问码。它只显示这一次，磁盘上只保存摘要。

2. 在 `.env` 中加入：

   ```text
   AMADEUS_REMOTE_ENABLED=1
   AMADEUS_REMOTE_ORIGIN=https://amadeus.example.com
   AMADEUS_REMOTE_CODE_HASH=sha256:<上一步输出>
   # AMADEUS_REMOTE_PORT=17780
   ```

   `AMADEUS_REMOTE_ORIGIN` 必须与浏览器地址栏中的地址完全一致（含非 443 端口），且必须是 `https`。

3. 完整重启 Amadeus。日志出现 `remote access enabled` 表示已开启。配置有误或端口被占用时，日志会显示
   `remote access stays off`，桌面功能不受影响。

关闭：删除 `AMADEUS_REMOTE_ENABLED` 并重启。换访问码：重新生成、替换摘要并重启，所有已登录设备都会退出。

## HTTPS

任选一种。浏览器只在 HTTPS 页面上提供麦克风，登录 Cookie 也只在 HTTPS 下有效。

### 方式一：Cloudflare Tunnel（路由器不用开端口）

需要一个托管在 Cloudflare 的域名。`config.yml`：

```yaml
tunnel: <隧道 ID>
credentials-file: <凭据文件路径>
ingress:
  - hostname: amadeus.example.com
    service: http://127.0.0.1:17780
  - service: http_status:404
```

HTTPS 在 Cloudflare 终止，因此 Cloudflare 技术上能看到明文内容。不要设置 `httpHostHeader`，入口需要收到原始域名。

### 方式二：Caddy（需要公网 IP 和域名）

路由器只把 80 和 443 转发到这台电脑。`Caddyfile`：

```text
amadeus.example.com {
    reverse_proxy 127.0.0.1:17780
}
```

Caddy 会自动申请证书，并默认保留原始 Host。使用 nginx 时要自行加上 `proxy_set_header Host $host;`
（非 443 端口用 `$http_host`）和 `client_max_body_size 1m;`。

### 关于车机

车机浏览器大概率装不了 VPN 客户端，所以“只在 Tailscale 内网可见”的方式可能用不了，这是**推测，未在车上验证**。

在一台固件为 2026.44 的车上，用独立检测页确认过：车机浏览器（Chromium 155）能在 HTTPS 页面录音、播放声音和使用
WebSocket，但麦克风音量偏低、播放声音偏小，所以本页把语音放大到 200%。本入口自身尚未在车上测试，行车中能否使用
也未验证；其他固件版本可能不同。

## 保护措施

- 访问码由程序生成，含 80 位随机数，不能自己设置弱密码。登录有效期 24 小时，最多 5 个设备，超出时最早的退出。
- Cookie 使用 `__Host-`、`Secure`、`HttpOnly`、`SameSite=Strict`，网页脚本读不到。
- 除登录页和登录接口外，任何路径未登录都返回 401。Host 不符返回 421，Origin 不符返回 403。
- 限流（超出返回 429）：登录每 15 分钟 10 次；聊天和识别各每分钟 20 次；合成每分钟 30 次。
- 错误响应不含本机路径或异常内容；日志不记录访问码和对话内容。

已知限制：

- 代理后面看不到真实客户端地址，限流按整个入口计算。有人反复乱试时，你可能要等最多 15 分钟才能**重新**登录，
  已登录的设备不受影响。需要更强的防护时，在 Cloudflare Access 或代理层再加一道验证。
- 登录 24 小时内，能操作车机屏幕的人就能使用聊天。把车交给别人前请点“退出”。
- 远程识别和合成与桌面共用同一套模型。电脑正在说话时，远程合成会排队。
- 访问码防不住已被入侵的电脑或代理。

## 上线前自查

把域名换成自己的，在**另一台设备**上运行：

```text
curl -i https://amadeus.example.com/api/status        # 应为 401
curl -i https://amadeus.example.com/health            # 应为 401；若返回 JSON 健康信息，说明错误地转发了 17777
curl -i -X POST https://amadeus.example.com/api/chat  # 应为 403
```
