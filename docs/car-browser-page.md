# 车机浏览器页面

`render/web/car.html` 在车机浏览器里显示 Amadeus 的角色和场景。目标设备是 2025 款
Model 3，**尚未在实车上测试**。

## 边界

- `renderer.js` 管角色，`wallpaper_scene.js` 管场景；`car.js` 只管触摸按钮和数据来源。
- 页面只访问提供它的那个来源，不写死本机地址：
  - `GET /car/scene.json`：场景和角色的初始化调用，素材都是 `/assets/...` 形式。
  - `GET /render/web/*`、`GET /assets/*`：脚本与素材。
  - `/ws`（可选，仅桌面后端）：只读取 `render.*` 事件。连不上时仍显示画面。
- 从车上打开要经过[带登录的远程入口](remote_access.md)。它在 `scene.json` 中给出 `live` 地址，页面据此显示
  “对话”“音量”“返回”按钮，由 `car_voice.mjs` 处理录音、播放和口型。没有 `live` 时页面没有声音。

## 画面退路

| 情况 | 结果 |
| --- | --- |
| 有视频包，且浏览器支持 WebCodecs | 视频画面 |
| 没有 `VideoDecoder`、编码不支持或没有视频包 | 现有 KTX2 静态贴图 |
| 没有可用的角色素材包 | 只显示场景，并给出提示 |
| 没有 WebGL | 静态背景图，并给出提示 |

![占位角色与字幕](screenshots/car-browser-speaking.jpg)

图中是没有“对话”按钮的本机预览，人物是测试用占位图，不是正式角色素材。

## 仅驻车使用

打开页面后要先确认已驻车。页面读不到挡位和车速，所以这只是提醒，不是安全联锁。

## 推测值，待实车确认

- 有 `VideoDecoder` 时 30 帧，没有时 12 帧；分辨率倍率 1、贴图抽帧：可在网址里用 `renderMaxFps`、`renderMaxResolution`、
  `renderTextureSampling` 覆盖。
- 贴图内存上限 512 MiB：`render/car_scene.py` 的 `CAR_FRAME_BUDGET_MIB`；
  设置了 `RENDER_FRAME_BUDGET_MIB` 时以设置为准。
- 按钮放在左侧，方便左舵车驾驶位。
- 她说完后等 0.4 秒再打开麦克风，避免录到车内的尾音：`car_voice.mjs` 的 `ECHO_TAIL_MS`。

## 流量

每张贴图约 0.4 MB。限速 20 Mbps、使用真实角色包、没有 `VideoDecoder` 时，桌面
Chromium 第一分钟下载约 100–125 MB，动作平均每秒更新约 6–9 次。下载过的贴图留在
浏览器缓存里，之后流量会下降。角色大约 9–15 秒后出现。车载网络请先留意流量。

## 在电脑上预览

```text
python tools/preview_car_page.py
```

打开它打印的地址。角色和场景素材按[外部素材说明](external_asset_bundles.md)安装，
不要提交到仓库。Kurisu 素材仅限非商业学习、研究和演示，权利归 ©MAGES./NITRO PLUS
及各权利人所有。
