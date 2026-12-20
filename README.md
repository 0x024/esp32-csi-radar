# 📡 ESP32-S3 Wi-Fi CSI 隔空人体感应雷达

![ESP32-S3 Wi-Fi CSI Radar](./images/cover.jpg)

**零外设配件！** 只需一块 **ESP32-S3 裸板 + 家用 2.4GHz 路由器**，即可通过 Wi-Fi 物理层 **CSI（64 子载波信道状态信息）** 实现隔空人体活动感应，并配套零依赖云端多设备监控中心。

> 📖 完整原理解析、算法细节与踩坑复盘请阅读：[BLOG.md](./BLOG.md)

## ✨ 核心特性

- **零传感器裸板运行**：不买毫米波雷达、不买人体红外，ESP32-S3 持续 25Hz Ping 家用路由器提取物理层 64 子载波 CSI；
- **抗误报算法**：板端内置 **AGC 归一化 + EMA 滑动基线 + 保护/DC 载波过滤**，双核 FreeRTOS 分离采集（Core 1）与 HTTP 上报（Core 0）；
- **多设备自动注册**：多块 ESP32-S3 刷入同一份固件，通电即按 MAC 地址自动上线，支持网页自定义设备名称与独立灵敏度阈值；
- **零依赖云端服务端**：纯 Python 3 标准库实现（`ThreadingHTTPServer` + `SQLite WAL` + `SSE`），无需安装任何第三方 pip 包；
- **端到端密钥安全**：Webhook / 微信推送 Key 使用服务端独立密钥（`HMAC-SHA256-CTR`）加密落盘，前端全程脱敏；
- **现代化毛玻璃看板**：支持日夜模式切换、实时扰动波形、今日 24h 活跃分布、64 子载波振幅谱、历史时间轴、物理层 Mbps 速率、浏览器 Web Audio 提示音，以及 Server酱 / PushPlus / 企业微信 / 钉钉 / 飞书 / 自定义 Webhook 推送。

## 📁 项目结构

```text
├── esp32s3-wifi-csi.ino        # ESP32-S3 固件源码（CSI 采集 + AGC 归一 + 双核云端上报）
├── secrets.example.h           # Wi-Fi 与服务器地址配置模板（复制为 secrets.h 使用）
├── cloud/
│   ├── app.py                  # 零依赖 Python 3 云端服务端（SQLite + SSE + 加密推送）
│   ├── index.html              # 多设备毛玻璃实时雷达看板
│   └── esp32-csi-radar.service # systemd 开机自启服务配置
├── dashboard/                  # 本地 USB 串口直连调试看板（可选）
├── images/                     # 封面图与 CSI 原理图
└── BLOG.md                     # 图文并茂的完整实战博客
```

## 🚀 快速开始

### 1. 部署云端服务（Ubuntu / Linux）

```bash
mkdir -p /root/esp32-csi-radar
cp cloud/app.py cloud/index.html /root/esp32-csi-radar/
cp cloud/esp32-csi-radar.service /etc/systemd/system/

systemctl daemon-reload
systemctl enable --now esp32-csi-radar.service
```

访问 `http://<你的服务器IP>:8768` 即可打开看板。

### 2. 配置并烧录 ESP32-S3 固件

```bash
# 1. 复制配置模板并填入你的 2.4GHz Wi-Fi 和服务器地址
cp secrets.example.h secrets.h

# 2. 使用 arduino-cli 编译并烧录（macOS 建议 460800 波特率）
arduino-cli compile --fqbn esp32:esp32:esp32s3 .
arduino-cli upload -p /dev/cu.usbserial-1440 \
  --fqbn esp32:esp32:esp32s3:UploadSpeed=460800 .
```

烧录完成后，即可拔掉电脑 USB，给 ESP32-S3 插上任意手机充电头放房间里 24 小时独立运行。

## 📄 License

MIT
