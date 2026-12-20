# 📡 ESP32-S3 Wi-Fi CSI 隔空人体感应雷达 (`esp32-csi-radar`)

![ESP32-S3 Wi-Fi CSI 隔空人体感应雷达](./images/cover.jpg)

[![Hardware](https://img.shields.io/badge/Hardware-ESP32--S3-blue.svg)](#硬件端架构与核心算法)
[![Backend](https://img.shields.io/badge/Backend-Python%203%20(Zero%20Deps)-green.svg)](#云端服务端架构)
[![Database](https://img.shields.io/badge/Database-SQLite%20(WAL)-003B57.svg)](#sqlite-数据库设计)
[![Realtime](https://img.shields.io/badge/Realtime-SSE%20(Server--Sent%20Events)-orange.svg)](#http--sse-接口说明)
[![License](https://img.shields.io/badge/License-MIT-purple.svg)](#license)

**零传感器、零外设配件！** 只用一块 **ESP32-S3 裸板 + 家用 2.4GHz 路由器**，通过提取 Wi-Fi 物理层 **CSI（Channel State Information，64 子载波信道状态信息）** 实现隔空人体活动感应，并配套**零第三方依赖的云端多设备监控中心**。

> 项目开源地址：https://github.com/0x024/esp32-csi-radar

---

## 🧠 核心原理

![单板 ESP32-S3 Wi-Fi CSI 隔空人体感应原理图](./images/csi-principle.jpg)

1. **为什么不用两块板子？**  
   ESP32-S3 连接家里现有的 2.4GHz 路由器后，通过底层 `esp_ping` 以 **25Hz（每 40ms）** 持续向路由器网关发送轻量 ICMP Ping 包；每次收到路由器回包时，ESP32-S3 在物理层回调 `wifi_csi_rx_cb` 中提取该帧的 **64 个 OFDM 子载波复数响应**（实部 + 虚部）。
2. **为什么能感应人体？**  
   人体富含水分，会对房间内 2.4GHz 电磁波产生明显的吸收与多径反射扰动。当有人在路由器与 ESP32-S3 之间或附近挥手、走动时，64 子载波振幅指纹会剧烈跳变。
3. **如何避免 Wi-Fi 芯片 AGC 导致的误报？**  
   固件自动剔除边缘保护子载波（`0..5`, `59..63`）和中心直流 DC 子载波（`27..37`），对有效子载波做**单帧均值归一化（消除自动增益跳变）**，再与 **EMA 指数滑动基线** 对比计算相对扰动指数 `score`（单位 `Δ%`）。

---

## 🏗️ 系统架构

```mermaid
flowchart LR
    subgraph Room["房间环境 (2.4GHz Wi-Fi)"]
        R["家用路由器<br/>(2.4GHz 发射源)"] <-->|"25Hz ICMP Ping & 回包"| H(("人体活动<br/>多径信号扰动"))
        H <--> E1["ESP32-S3 #1 (客厅)<br/>Core1: CSI采集 + AGC归一<br/>Core0: HTTP 4Hz上报"]
        R <--> E2["ESP32-S3 #2 (书房)<br/>同份固件 · MAC自动注册"]
    end

    subgraph Cloud["云服务器 (Linux + systemd)"]
        API["Python 3 零依赖服务端<br/>ThreadingHTTPServer :8768"]
        DB[("SQLite (WAL模式)<br/>data/csi_radar.db")]
        KEY["data/.secret.key (0600)<br/>HMAC-SHA256-CTR 加密"]
        API <--> DB
        API <--> KEY
    end

    subgraph Client["浏览器看板与推送"]
        WEB["毛玻璃实时雷达看板<br/>SSE 实时流 + 日夜主题 + 声音提醒"]
        PUSH["微信 / Webhook 告警<br/>Server酱 / PushPlus / 企微 / 钉钉 / 飞书"]
    end

    E1 -->|"POST /api/ingest"| API
    E2 -->|"POST /api/ingest"| API
    API -->|"SSE /events"| WEB
    API -->|"异步推送 (带冷却防刷屏)"| PUSH
```

---

## ✨ 功能清单

### 硬件端（`esp32s3-wifi-csi.ino`）
- **双核 FreeRTOS 分离调度**：`Core 1` 专注高频 CSI 采集、振幅计算、AGC 归一化与板载 RGB LED 状态灯控制；`Core 0` 独立运行 HTTP 上报任务（`~4Hz`，长连接复用），避免公网延迟阻塞 CSI 采样。
- **AGC 归一化 + EMA 滑动基线**：过滤边缘保护子载波（`0..5`, `59..63`）与中心直流 DC 载波（`27..37`），通过单帧均值归一化消除 Wi-Fi 芯片自动增益跳变导致的误报，静止基线稳定在 `4 ~ 5`，人挥手或走动瞬间飙升至 `15 ~ 40+`：

```cpp
// 1. 计算 64 子载波振幅并求有效子载波均值
for (int i = 0; i < n_sc; i++) {
  float im = (float)local.raw[2 * i];
  float re = (float)local.raw[2 * i + 1];
  amp[i] = sqrtf(im * im + re * re);
  if (isActiveSubcarrier(i)) {
    mean_amp += amp[i];
    active_cnt++;
  }
}
mean_amp /= (float)active_cnt;

// 2. AGC 归一化 + EMA 滑动基线跟踪
float diff_sum = 0.0f;
for (int i = 0; i < n_sc; i++) {
  float norm = amp[i] / mean_amp; // 消除 Wi-Fi 芯片 AGC 跳变
  if (!g_baseline_init) {
    g_baseline[i] = norm;
  } else if (isActiveSubcarrier(i)) {
    diff_sum += fabsf(norm - g_baseline[i]);
    g_baseline[i] = g_baseline[i] * 0.92f + norm * 0.08f;
  }
}
float instant_score = (diff_sum / (float)active_cnt) * 100.0f;
g_score_ema = g_score_ema * 0.65f + instant_score * 0.35f;
```

- **真实物理层速率计算**：直接解析 `wifi_csi_info_t.rx_ctrl` 中的 `sig_mode`、`rate`、`mcs`、`cwb (20/40MHz)`、`sgi`，按 IEEE 802.11b/g/n 精确换算链路协商速率（`Mbps`，如 802.11n HT40 SGI 满速 `150.0 Mbps`）。
- **多设备零配置扩容**：以芯片唯一 **MAC 地址** 自动上报身份，多块 ESP32-S3 刷入同一份固件即可全部自动注册上线。
- **阈值双向同步**：网页端拖动每台设备的灵敏度阈值滑块后，ESP32-S3 在下次 HTTP 响应中自动同步最新 `threshold` 控制板载 RGB LED。

### 云端与看板（`cloud/app.py` + `cloud/index.html`）

![云端多设备实时雷达看板界面](./images/dashboard-preview.png)

- **零第三方依赖**：后端纯 Python 3 标准库（`http.server`、`sqlite3`、`threading`、`urllib`、`hmac`、`hashlib`），无需 `pip install` 任何依赖。
- **SQLite 持久化存储**：设备配置、自定义名称、独立阈值、全局参数与全部历史有人活动记录均写入 SQLite（WAL 模式），刷新页面或重启服务不丢失。
- **多设备管理**：顶部磨砂毛玻璃设备切换栏实时显示每台设备状态（🟢 静止 / 🔴 有人 / ⚫ 离线），支持自定义重命名、删除及独立灵敏度调节。
- **丰富可视化图表（带完整坐标系与单位）**：
  - 6 张等高齐平 KPI 卡片：`当前感应状态` → `今日有人次数` → `今日累计有人时长` → `Wi-Fi 与信号 (dBm)` → `Wi-Fi 协商速率 (Mbps)` → `设备运行与采样 (Hz)`；
  - 实时雷达圆环 + 独立阈值滑块（支持“设为全局默认”）；
  - 实时运动扰动波形（Y 轴 `Δ%`、X 轴 `-45s ~ 现在`、阈值虚线标注）；
  - 底排三列同屏：`今日 24h 活跃分布 (次/小时)` | `64 子载波 CSI 振幅谱 (幅值)` | `🕒 历史有人活动时间轴`。
- **声音提醒 & 6 种推送渠道**：
  - 浏览器原生 `Web Audio API` 合成雷达提示音（零音频文件，顶部一键开关）；
  - 支持 **Server酱、PushPlus、企业微信、钉钉、飞书、自定义 JSON Webhook**，内置推送冷却防刷屏与“一键测试推送”。
- **毛玻璃日夜主题**：支持 `🌙 夜间 / ☀️ 日间` 一键切换，Canvas 图表配色同步自适应。

---

## 🗄️ 有人状态机与 SQLite 数据库设计

为了避免人在房间里连续走动时产生大量碎片记录，服务端内置了带「无人判定延迟（`hold_seconds`）」的状态机：

```mermaid
stateDiagram-v2
    [*] --> 无人静止
    无人静止 --> 有人活动: score > threshold<br/>创建事件入库 / 触发声音与Webhook
    有人活动 --> 有人活动: 持续检测到扰动<br/>实时更新 peak_score 与 duration_s
    有人活动 --> 无人静止: 连续 hold_seconds 秒无扰动<br/>关闭事件并累加今日有人时长
```

服务端自动在 `cloud/data/csi_radar.db` 初始化 SQLite 数据库，并启用 **`PRAGMA journal_mode=WAL`**（Write-Ahead Logging）提升并发读写性能与断电安全性。

### 1. `settings` 表（全局配置）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `key` | `TEXT PRIMARY KEY` | 配置项名：`default_threshold`、`hold_seconds`、`sound_enabled`、`webhook_enabled`、`webhook_type`、`webhook_url`（加密密文）、`webhook_cooldown` |
| `value` | `TEXT NOT NULL` | JSON 序列化后的配置值 |

### 2. `devices` 表（多设备档案）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `TEXT PRIMARY KEY` | 设备唯一标识（ESP32-S3 大写 MAC 地址，如 `C4:9E:7E:28:7F:14`） |
| `name` | `TEXT NOT NULL` | 用户自定义设备名称（如 `客厅`、`书房`） |
| `threshold` | `REAL NOT NULL` | 该设备独立的运动触发阈值（默认继承 `default_threshold`） |
| `ssid` / `ip` / `gw` | `TEXT` | 最近上报的 Wi-Fi 名称、局域网 IP、路由器网关 |
| `channel` / `rssi` | `INTEGER` | 2.4GHz 信道号与最近信号强度（dBm） |
| `last_seen_str` | `TEXT` | 最近一次检测到有人活动的时间戳 |
| `updated_at` | `REAL` | 最近一次活跃 Unix 时间戳 |

### 3. `events` 表（历史有人活动时间轴）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PRIMARY KEY` | 事件唯一 ID（毫秒时间戳） |
| `device_id` / `device_name` | `TEXT NOT NULL` | 触发设备 MAC 与名称 |
| `day` / `hour` | `TEXT` / `INTEGER` | 日期（`YYYY-MM-DD`）与小时（`0..23`，用于 24h 活跃分布聚合查询） |
| `start_ts` / `start_str` | `REAL` / `TEXT` | 发现有人活动的精确开始时间 |
| `end_ts` / `end_str` | `REAL` / `TEXT` | 恢复无人静止的结束时间（进行中时为 `进行中`） |
| `duration_s` | `REAL` | 本次有人活动持续时长（秒） |
| `peak_score` | `REAL` | 本次活动期间的最高扰动峰值（`Δ%`） |
| `ssid` / `rssi` / `ip` | `TEXT` / `INTEGER` | 触发时的网络快照 |
| `active` | `INTEGER` | `1` = 活动进行中，`0` = 已结束（服务重启时自动闭合残留活动） |

> 建有联合索引 `idx_events_dev_day(device_id, day)` 与 `idx_events_start(start_ts DESC)`，确保按天/按小时统计和历史时间轴查询保持毫秒级响应。

---

## 🔐 推送密钥加密机制

为防止公网部署时 Webhook / 微信推送 Key 泄露，服务端实现了纯标准库的认证加密保护：
1. **独立随机密钥**：首次启动自动生成 32 字节随机密钥写入 `data/.secret.key`，文件权限严格设为 `0600`（仅属主可读）。
2. **落盘加密（HMAC-SHA256-CTR）**：`webhook_url` / SendKey 经随机 16 字节 `nonce` 加密并附加 16 字节 HMAC 完整性校验标签后，以 `enc:v1:<base64>` 存入 SQLite；任何历史明文也会在启动时自动迁移加密。
3. **接口与前端脱敏**：`/api/state` 和 SSE `settings` 事件**绝不返回明文 Key**，仅返回 `webhook_configured: true/false` 与 `webhook_url_masked`（如 `SCT12••••89ab`），前端以 `type="password"` 密码框展示，留空提交不会覆盖已保存密钥。

---

## 🔌 HTTP & SSE 接口说明

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /` | 返回多设备实时雷达前端看板（`index.html`） |
| `GET /api/health` | 健康检查，返回 `db: "sqlite3"`、在线设备数、总设备数与总事件数 |
| `GET /api/state` | 获取全量初始化快照（脱敏配置、所有设备状态、今日统计、24h 分布、历史事件与近期波形） |
| `GET /events` | **SSE 实时推送流**，事件类型：`csi`、`event_new`、`event_update`、`status`、`settings`、`device_renamed`、`device_deleted`、`webhook_status`、`events_cleared` |
| `POST /api/ingest` | ESP32-S3 数据上报入口，返回 `{"ok": true, "threshold": 7.5}` 供板端同步阈值 |
| `POST /api/settings` | 更新全局配置或指定设备 `threshold`（持久化到 SQLite） |
| `POST /api/device/rename` | 修改指定设备名称（同步更新历史事件中的设备名） |
| `POST /api/device/delete` | 删除指定设备及其历史记录 |
| `POST /api/test-webhook` | 立即发送一条测试通知验证推送渠道 |
| `POST /api/clear-events` | 清空指定设备的历史活动记录 |

---

## 📁 项目目录结构

```text
├── esp32s3-wifi-csi.ino        # ESP32-S3 固件源码（25Hz Ping + 64子载波CSI + 双核云端上报）
├── secrets.example.h           # Wi-Fi 与服务器地址配置模板（复制为 secrets.h 使用，已 gitignore）
├── cloud/
│   ├── app.py                  # 零依赖 Python 3 服务端（SQLite WAL + SSE + 加密推送）
│   ├── index.html              # 毛玻璃多设备实时雷达看板（日夜模式 + Canvas图表 + 音效）
│   └── esp32-csi-radar.service # systemd 开机自启配置（默认路径 /root/esp32-csi-radar）
├── dashboard/                  # 可选：本地 USB 串口直连调试看板（Node.js + Python termios）
├── images/                     # 项目封面图与 Wi-Fi CSI 原理图
├── BLOG.md                     # 完整图文实战博客与踩坑复盘
└── README.md                   # 本文档
```

---

## 🚀 快速部署指南

### 第一步：部署云端服务（Ubuntu / Debian Linux）

```bash
# 1. 将 cloud 目录部署到 /root/esp32-csi-radar
mkdir -p /root/esp32-csi-radar
cp cloud/app.py cloud/index.html /root/esp32-csi-radar/
cp cloud/esp32-csi-radar.service /etc/systemd/system/

# 2. 启动服务并设为开机自启（默认监听 8768 端口，可在 service 文件中修改 PORT）
systemctl daemon-reload
systemctl enable --now esp32-csi-radar.service

# 3. 验证服务与 SQLite 状态
curl http://127.0.0.1:8768/api/health
```

> 请确保云服务器安全组 / 防火墙已放行 `8768` 端口（TCP）。

### 第二步：安装编译环境并烧录 ESP32-S3 固件

1. **安装 `arduino-cli` 与 ESP32 核心**（macOS / Linux）：
   ```bash
   curl -fsSL https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh | BINDIR=~/.local/bin sh
   ~/.local/bin/arduino-cli config init --overwrite
   ~/.local/bin/arduino-cli config add board_manager.additional_urls https://espressif.github.io/arduino-esp32/package_esp32_index.json
   ~/.local/bin/arduino-cli core update-index
   ~/.local/bin/arduino-cli core install esp32:esp32
   ```

2. **配置 Wi-Fi 与服务器地址**：
   ```bash
   cp secrets.example.h secrets.h
   # 编辑 secrets.h，填入你的 2.4GHz Wi-Fi 名称、密码与 http://<你的服务器IP>:8768/api/ingest
   ```

3. **编译并烧录到 ESP32-S3**：
   ```bash
   ~/.local/bin/arduino-cli compile --fqbn esp32:esp32:esp32s3 .
   ~/.local/bin/arduino-cli upload -p /dev/cu.usbserial-1440 \
     --fqbn esp32:esp32:esp32s3:UploadSpeed=460800 .
   ```

4. **脱离电脑运行**：烧录完成后拔掉 USB，给 ESP32-S3 插上任意普通手机充电头放房间里，浏览器打开 `http://<你的服务器IP>:8768` 即可实时查看。

---

## 🛠️ 实战踩坑与常见问题（FAQ）

* **Q：macOS 烧录时报错 `Unable to verify flash chip connection`？**  
  A：CH340/CP2102 驱动在 macOS 下跑 `921600` 波特率容易丢包，命令中指定 `:UploadSpeed=460800`（或 `115200`）即可稳定烧录。
* **Q：macOS 本地调试串口输出乱码？**  
  A：macOS 单独执行 `stty` 退出后会把串口波特率重置回 `9600`，需在同一进程内用 Python `termios` 对打开的 fd 设置 `B115200`（仓库内 `dashboard/server.js` 已内置该方案）。
* **Q：前端拖动阈值滑块时为何曾出现回弹？**  
  A：SSE 每 `240ms` 推送一帧实时数据，拖动期间必须加时间锁（`threshLockedUntil`）防止旧帧覆写滑块，并在松手（`change`）时立即提交 SQLite 持久化。
* **Q：连不上 Wi-Fi？**  
  A：ESP32-S3 仅支持 **2.4GHz** Wi-Fi，不支持纯 5GHz 频段；双频合一路由器请确保 2.4G 已开启。
* **Q：怎么摆放灵敏度最高？**  
  A：将板子平放在稳固桌面上，尽量让人体活动区域位于「路由器 ↔ ESP32-S3」连线附近，避开摇头风扇等持续晃动物体，在网页上微调阈值（通常 `6.0 ~ 18.0` 按环境调节）。
* **Q：如何接入第 2、3 台 ESP32-S3？**  
  A：无需改任何代码，直接把同一份固件烧录到新板子并通电，网页顶部设备栏会自动识别其 MAC 地址并新增设备标签，点 **✏️ 重命名** 即可区分房间。

---

## 🔮 后续可扩展方向

* **接入 Home Assistant**：通过 MQTT 或 Webhook 把有人/无人状态接入 HA，实现人来自动开灯、人走自动关空调；
* **隔空呼吸监测**：在板端增加低通滤波与 FFT，将板子放在床头提取静卧时的呼吸周期曲线；
* **历史报表导出**：基于已建好的 SQLite `events` 表，一键导出每日/每周房间活跃度 CSV 报表。

---

## 📄 License

MIT
