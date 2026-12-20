# 零配件黑科技：只用一块 ESP32-S3 裸板，手搓云端 Wi-Fi CSI 隔空人体感应雷达

![ESP32-S3 Wi-Fi CSI 隔空人体感应雷达封面](./images/cover.jpg)

> **核心亮点**：不买毫米波雷达、不买人体红外（PIR）、不买任何外设配件，**单块 ESP32-S3 裸板 + 家里现有的 2.4GHz 路由器**，就能实现隔空人体移动感应、64 子载波实时频谱分析、多设备云端管理、SQLite 持久化时间轴、以及带密钥加密的微信 / Webhook 实时告警。

---

## 一、缘起：一块闲置的 ESP32-S3，除了刷小智还能玩什么？

很多人手里都有一块闲置的 ESP32-S3 开发板，刷完小智 AI 之后就开始吃灰——一想到要做新项目，往往又得买屏幕、买温湿度传感器、买毫米波雷达模块、买杜邦线，越买越繁琐。

其实，ESP32-S3 自身就藏着一个极客圈非常硬核的隐藏能力：**Wi-Fi CSI（Channel State Information，信道状态信息）**。

不需要接任何传感器，只需要给板子插上一个普通手机充电头放在房间里，就能靠分析家里 2.4GHz Wi-Fi 信号的物理层微弱波动，实时感知**房间里什么时候有人走动、待了多久、甚至隔空挥手**。

本文将完整复盘我们从零搭建这套**「ESP32-S3 + 云端多设备可视化雷达中心」**的全过程，包括底层原理、核心算法、服务端架构、安全设计以及实战踩坑记录。

---

## 二、核心原理：为什么 Wi-Fi 能“看见”人？

![单板 ESP32-S3 Wi-Fi CSI 隔空人体感应原理图](./images/csi-principle.jpg)

### 1. RSSI 与 CSI 的区别

平时手机状态栏看到的信号格数，对应的是 **RSSI（接收信号强度指示）**。它只是一个粗略的总功率数值（比如 `-69 dBm`），人走过去时可能只跳动 1~2 dBm，很容易被环境噪声淹没。

而 **CSI（信道状态信息）** 是 Wi-Fi 物理层（802.11n OFDM）把无线信号拆分成 **64 个子载波** 后，每一个子载波各自的**复数信道响应（实部 + 虚部，即振幅与相位）**。

房间里的 2.4GHz 电磁波会在墙壁、天花板、家具之间不断反射形成**多径效应**。人体富含水分，对 2.4GHz 电磁波有显著的吸收和散射作用——只要有人在路由器和 ESP32-S3 之间或附近走动、挥手，哪怕 RSSI 纹丝不动，几十个 OFDM 子载波的振幅指纹也会瞬间发生剧烈畸变。

### 2. 单块板子怎么工作？（不需要一发一收两块板子）

很多教程要求准备两块 ESP32（一块发射、一块接收），其实完全没必要——**家里 24 小时开着的路由器就是最好的发射源**：

1. ESP32-S3 连接家里 2.4GHz Wi-Fi，关闭 Wi-Fi 休眠模式（`WiFi.setSleep(false)`）；
2. 板子通过 ESP-IDF 内置的 `esp_ping` 会话，以 **25Hz（每 40ms 一次）** 的频率持续向路由器网关发送轻量 ICMP Ping 包；
3. 路由器每次回复数据包时，ESP32-S3 在底层回调 `wifi_csi_rx_cb` 中截获该帧的 **64 子载波 CSI 数据** 与 **`rx_ctrl` 物理层信息**；
4. 在板端完成信号滤波与扰动评分后，通过 Wi-Fi 以约 **4Hz** 的频率异步推送到云服务器。

---

## 三、系统整体架构

为了彻底让 ESP32-S3 **脱离电脑 USB 线**（插手机充电头就能放客厅、书房、门口 24 小时运行），并且支持多台设备统一管理，我们最终演进出了如下云边协同架构：

```mermaid
flowchart LR
    subgraph Room["房间环境 (2.4GHz Wi-Fi)"]
        R["家用路由器<br/>(2.4GHz 发射源)"] <-->|"25Hz ICMP Ping & 回包"| H(("人体活动<br/>多径信号扰动"))
        H <--> E1["ESP32-S3 #1 (客厅)<br/>Core1: CSI采集 + AGC归一<br/>Core0: HTTP 4Hz上报"]
        R <--> E2["ESP32-S3 #2 (书房)<br/>同份固件 · MAC自动注册"]
    end

    subgraph Cloud["云服务器 (Ubuntu + systemd)"]
        API["Python 3 零依赖服务端<br/>ThreadingHTTPServer :8768"]
        DB[("SQLite (WAL模式)<br/>settings / devices / events")]
        KEY[".secret.key (0600)<br/>HMAC-SHA256-CTR 加密"]
        API <--> DB
        API <--> KEY
    end

    subgraph Client["终端与告警"]
        WEB["毛玻璃实时雷达看板<br/>SSE 实时流 + 日夜主题 + 声音提醒"]
        PUSH["微信 / Webhook 推送<br/>Server酱 / PushPlus / 企微 / 钉钉 / 飞书"]
    end

    E1 -->|"POST /api/ingest"| API
    E2 -->|"POST /api/ingest"| API
    API -->|"SSE /events"| WEB
    API -->|"异步告警 (带冷却防刷屏)"| PUSH
```

### 技术选型亮点

| 层级 | 技术栈 | 选择理由 |
| :--- | :--- | :--- |
| **硬件端** | ESP32-S3 + Arduino-ESP32 4.0（底层 ESP-IDF 5.x） | 原生暴露 `esp_wifi_set_csi` 与 `esp_ping`，支持 FreeRTOS 双核调度，编译快 |
| **服务端** | Python 3 标准库（`ThreadingHTTPServer` + `sqlite3`） | **零 pip 第三方依赖**，直接 `systemd` 托管，内存占用极低，稳定可靠 |
| **持久化** | SQLite（WAL 日志模式） | 单文件数据库、ACID 事务保障，保存设备配置、独立阈值与全部历史事件 |
| **实时通信** | Server-Sent Events（SSE） | 原生 HTTP 长连接，自动断线重连，无需额外 WebSocket 依赖库 |
| **前端看板** | 原生 HTML5 Canvas + CSS 变量毛玻璃主题 | 60fps 流畅渲染波形/24h分布/64子载波频谱，自带日夜切换与 Web Audio 雷达音效 |

---

## 四、硬件端核心算法与工程细节

### 1. 为什么直接算振幅差会频繁误报？—— AGC 归一化

在实际测试中，Wi-Fi 芯片的 **AGC（自动增益控制）** 会时不时整体拉高或压低所有子载波的接收幅度。如果不做处理，哪怕房间里空无一人，AGC 跳变一次也会产生一个巨大的虚假“有人”峰值。

**解决方案**：对每一帧 64 子载波先过滤掉无效的保护带与中心直流（DC）载波（仅保留有效索引 `6..26` 和 `38..58`），然后用**单帧均值归一化**消除 AGC 整体缩放影响，再结合 **EMA（指数移动平均）滑动基线** 计算相对扰动指数：

```cpp
// 过滤保护子载波与中心 DC 子载波
static inline bool isActiveSubcarrier(int idx) {
  if (idx <= 5 || idx >= 59) return false;
  if (idx >= 27 && idx <= 37) return false;
  return true;
}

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
  float norm = amp[i] / mean_amp; // 消除 AGC 跳变
  if (!g_baseline_init) {
    g_baseline[i] = norm;
  } else if (isActiveSubcarrier(i)) {
    diff_sum += fabsf(norm - g_baseline[i]);
    // 缓慢自适应环境变化，静止时平滑回落
    g_baseline[i] = g_baseline[i] * 0.92f + norm * 0.08f;
  }
}
float instant_score = (diff_sum / (float)active_cnt) * 100.0f;
g_score_ema = g_score_ema * 0.65f + instant_score * 0.35f;
```

实测效果：房间无人静止时，`g_score_ema` 稳稳停在 **`4.0 ~ 5.5`** 之间；只要在板子附近挥手或走动，瞬间飙升到 **`15 ~ 40+`**，信噪比非常清晰。

### 2. 双核 FreeRTOS 拆分：不让网络延迟卡住 CSI 采样

HTTP POST 到公网服务器通常需要几十毫秒，如果在 `loop()` 里同步发 HTTP 请求，会严重拖慢 CSI 采样频率。

因此我们利用 ESP32-S3 的双核特性：
* **Core 1（`loop`）**：专心做高频 CSI 回调拷贝、振幅计算、AGC 归一化与板载 RGB LED 控制（静止青绿 / 有人亮红）；
* **Core 0（`cloudUploadTask`）**：独立 FreeRTOS 任务，每 `240ms` 取一次最新快照通过 `HTTPClient`（开启 `setReuse(true)` 复用连接）上报服务器，并从服务器响应中自动同步网页端调节的 `threshold` 阈值。

### 3. 从物理层算出真实的 Wi-Fi 协商速率（Mbps）

ESP32-S3 的 `wifi_csi_info_t.rx_ctrl` 结构体里自带了 `sig_mode`、`rate`、`mcs`、`cwb`（20/40MHz 频宽）和 `sgi`（短保护间隔）。我们顺手写了一个 IEEE 802.11b/g/n 查表函数，直接算出真实的链路协商速率（如 802.11n HT40 SGI MCS7 = `150.0 Mbps`），与 CSI 采样率（`Hz`）区分开展示在看板上。

---

## 五、服务端与安全设计

### 1. 有人/无人状态机与 SQLite 持久化

为了避免人在房间里连续活动时产生几十条碎片记录，服务端实现了一套带“无人判定延迟（Hold Seconds）”的状态机：

```mermaid
stateDiagram-v2
    [*] --> 无人静止
    无人静止 --> 有人活动: score > threshold<br/>创建事件入库 / 触发声音与Webhook
    有人活动 --> 有人活动: 持续检测到扰动<br/>实时更新 peak_score 与 duration_s
    有人活动 --> 无人静止: 连续 hold_seconds 秒无扰动<br/>关闭事件并累加今日有人时长
```

SQLite 数据库 `/root/esp32-csi-radar/data/csi_radar.db` 开启了 `WAL` 模式，包含三张表：
* **`settings`**：全局配置（默认阈值、冷却时间、无人延迟、声音/推送开关、加密后的推送 Key）；
* **`devices`**：多设备表（以 ESP32-S3 唯一 **MAC 地址**为主键，保存自定义名称、独立灵敏度阈值、Wi-Fi 元数据与最后活跃时间）；
* **`events`**：全部历史有人活动记录（精确起止时间、持续时长、扰动峰值、按小时索引用于 24h 活跃分布图）。

> **多设备扩容极其省心**：只要把同一份固件刷到第二块、第三块 ESP32-S3 上，通电连上 Wi-Fi 后就会凭唯一 MAC 地址自动出现在网页顶部设备切换栏里，支持在网页上直接重命名为“客厅”、“书房”、“卧室门口”，并独立设置每台设备的灵敏度。

### 2. 推送 Key 加密存储与前端脱敏

看板支持 **Server酱、PushPlus、企业微信、钉钉、飞书和自定义 Webhook**。考虑到看板部署在公网，明文保存或下发推送 Key 很不安全，因此我们做了端到端保护：
* 服务端启动时自动生成 32 字节随机密钥存放在 `.secret.key`（权限严格限定 `0600`，仅 `root` 可读）；
* 保存 Key 时通过纯标准库实现的 **HMAC-SHA256-CTR 认证加密** 写入 SQLite（格式 `enc:v1:<nonce+tag+ciphertext>`）；
* API 接口和 SSE 推送**永远不返回明文 Key**，前端密码输入框仅展示脱敏占位符（如 `🔒 已加密保存 (SCT12••••89ab) · 留空保持不变`）。

---

## 六、看板 UI 与功能一览

![云端多设备实时雷达看板界面](./images/dashboard-preview.png)

经过几轮打磨，最终的在线看板具备以下特性：
* **毛玻璃吸顶导航栏**：左侧在线设备总览，右侧紧凑排列 `🔔 声音开关`、`📨 推送开关`、`⚙️ 设置弹窗`、`🌙/☀️ 日夜模式切换`；
* **磨砂毛玻璃设备与网络胶囊条**：支持多设备一键切换（实时红/绿/灰状态灯）、自定义重命名、删除，以及当前设备的 `Wi-Fi / CH / IP / MAC`；
* **6 张齐平 KPI 数据卡**：按「感应统计 3 张 + 网络与设备 3 张」逻辑排列：`当前感应状态` → `今日有人次数` → `今日累计有人时长` → `Wi-Fi 与信号` → `Wi-Fi 协商速率 (Mbps)` → `设备运行与采样 (Hz)`；
* **中排核心视图**：左侧实时雷达圆环 + 独立阈值滑块（带“设为全局默认”按钮），右侧实时运动扰动波形图（带 Y 轴 `Δ%` 刻度、X 轴 `-45s ~ 现在` 时间轴与阈值虚线标注）；
* **底排三列同屏**：`今日 24h 活跃分布柱状图` | `64 子载波 CSI 振幅谱` | `🕒 历史活动时间轴表格`，一屏尽收眼底；
* **零音频文件声音提醒**：使用浏览器原生 `Web Audio API` 合成清脆的雷达提示音，无需加载外部 MP3。

---

## 七、快速复现步骤（macOS + Ubuntu 服务器）

### 1. 安装 `arduino-cli` 与 ESP32-S3 工具链

```bash
# 下载官方预编译二进制（Intel Mac 避免 Homebrew 从源码编译 Go）
mkdir -p ~/.local/bin
curl -fsSL https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh | BINDIR=~/.local/bin sh

# 添加 Espressif 源并安装 ESP32 核心
~/.local/bin/arduino-cli config init --overwrite
~/.local/bin/arduino-cli config add board_manager.additional_urls https://espressif.github.io/arduino-esp32/package_esp32_index.json
~/.local/bin/arduino-cli core update-index
~/.local/bin/arduino-cli core install esp32:esp32
```

### 2. 编译并烧录 ESP32-S3 固件

修改 `esp32s3-wifi-csi.ino` 中的 `WIFI_SSID`、`WIFI_PASS` 与 `SERVER_URL`，然后执行：

```bash
~/.local/bin/arduino-cli compile --fqbn esp32:esp32:esp32s3 ./esp32s3-wifi-csi
~/.local/bin/arduino-cli upload -p /dev/cu.usbserial-1440 \
  --fqbn esp32:esp32:esp32s3:UploadSpeed=460800 ./esp32s3-wifi-csi
```

### 3. 云端部署 `systemd` 常驻服务

将 `app.py` 与 `index.html` 上传至服务器 `/root/esp32-csi-radar/`，配置 `/etc/systemd/system/esp32-csi-radar.service`：

```ini
[Unit]
Description=ESP32-S3 Wi-Fi CSI Radar Server
After=network.target

[Service]
Type=simple
WorkingDirectory=/root/esp32-csi-radar
Environment=PORT=8768
ExecStart=/usr/bin/python3 -u /root/esp32-csi-radar/app.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

启动服务并设为开机自启：

```bash
systemctl daemon-reload
systemctl enable --now esp32-csi-radar.service
curl http://127.0.0.1:8768/api/health
```

---

## 八、实战踩坑复盘（真实血泪经验）

1. **macOS 串口 `921600` 烧录丢包**：CH340/CP2102 驱动在 macOS 上跑 921600 极易报 `Unable to verify flash chip connection`，烧录时加上 `:UploadSpeed=460800` 立刻一次成功。
2. **macOS `stty` 退出后波特率重置**：如果本地调试串口，不要用 `stty` 单独设置完再 `cat`，必须在同一进程里通过 Python `termios` 对打开的 fd 设置 `B115200`，否则关闭 fd 时驱动会回退到 9600 导致乱码。
3. **实时 SSE 数据流把阈值滑块弹回旧值**：前端每 240ms 收到一帧 `csi` 事件，如果刚好在用户拖动滑块期间覆盖了 `<input type="range">`，就会出现滑块“回弹”的错觉。解决方法是拖动时设置一个 `threshLockedUntil` 时间锁，并在松手（`change`）时立即提交数据库。
4. **开关同步覆盖未保存的输入框**：切换顶部推送开关触发服务端广播 `settings` 时，前端不能无条件覆写正在输入的表单字段；改用服务端加密存储 + 前端仅在输入新值时更新后，彻底解决了这个问题。
5. **物理摆放技巧**：ESP32-S3 仅支持 **2.4GHz** Wi-Fi；将板子平放在桌面、尽量让人的活动区域位于「路由器 ↔ 板子」连线附近，远离晃动的电风扇，灵敏度和准确率最高。

---

## 九、结语与后续可玩方向

一块几十块钱的 ESP32-S3 裸板，不花一分钱买传感器，就能做出一套体验接近商业级产品的**多设备云端隔空人体雷达**。

如果还想继续折腾，这套架构非常容易继续扩展：
* **接入 Home Assistant**：把有人/无人状态通过 MQTT 或 Webhook 接入 HA，实现人来开灯、人走自动关空调；
* **隔空呼吸监测**：在板端增加低通滤波与 FFT，把板子放在床头即可提取静卧时的呼吸频率曲线；
* **历史报表导出**：基于已建好的 SQLite `events` 表，一键导出每日/每周房间活跃度 CSV 报表。

希望这篇实战记录能帮你把手里吃灰的 ESP32-S3 重新盘活！
