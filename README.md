# ESP32-C3 端侧 AI 功耗高频采集与可靠传输系统

> 📄 配套文章已发表于 **Towards AI**：[*The Sub-$3 Power Meter: Measuring Edge AI Energy Consumption Without an SMU*](https://medium.com/towards-artificial-intelligence/the-sub-3-power-meter-measuring-edge-ai-energy-consumption-without-an-smu-c3a24ca4069a)

以 **ESP32-C3 Super Mini**（≈$2）与 **INA226** 电流/电压传感器（≈$1）构建的端到端功耗分析平台。设备端以 conversion-ready 中断严格采样（~862 Hz），经自研可靠 UDP 协议（ACK/NACK/RTO，类微型 TCP）送至 PC 中转落盘，再由服务器端完成可视化与分阶段能耗积分（mJ）——全程零手动换线，单次迭代成本约为商用功耗分析仪的 1/3000。

```text
┌─────────────┐   UDP (ACK/NACK/RTO)    ┌─────────────┐   SSH 反向隧道    ┌─────────────┐
│  ESP32-C3   │ ──────────────────────▶ │  PC Relay   │ ◀────────────── │  AI Server  │
│  + INA226   │   ~862 Hz, 10 B/sample  │  落盘 + HTTP │   远程触发采集    │  分析 + 可视化│
└─────────────┘                         └─────────────┘                  └─────────────┘
```

---

## 目录结构

```text
power-monitor/
├── firmware/                 # ESP-IDF C 工程（烧录至 ESP32-C3 Super Mini）
│   ├── CMakeLists.txt
│   ├── sdkconfig.defaults
│   └── main/
│       ├── project_config.h  # 集中配置：引脚、协议、量程、系统参数
│       ├── app_main.c        # 系统入口 + 心跳（实时采样率与 overrun 统计）
│       ├── wifi_time.c       # SmartConfig + NVS + SNTP + mDNS
│       ├── ina226_driver.c   # I2C 驱动 + conversion-ready ISR + 采样任务
│       ├── ring_buffer.c     # 100 KB 三指针环形缓冲区（内部 16 B/样本）
│       ├── udp_transport.c   # 可靠 UDP 传输状态机 + meta 握手
│       └── led_status.c      # LED 状态指示
├── pc_relay/
│   ├── pc_relay.py           # UDP 接收 + 持久化 + HTTP 控制服务器
│   ├── start_pc_relay.bat    # 一键启动：Conda + SSH 隧道自愈 + 中转
│   └── requirements.txt
├── server_analysis/
│   ├── analyze_on_server.py  # V/I/P 三联可视化 + 趋势滤波 + 采样诊断
│   ├── remote_control.py     # 经 SSH 隧道远程控制 pc_relay.py
│   ├── test_capture.py       # 端到端联调：一键采集 + 就地分析
│   └── requirements.txt
└── docs/images/              # 接线图、实物照片、示例输出
```

---

## 1. 环境准备

### 1.1 ESP-IDF 固件编译（Windows CMD）

要求 **ESP-IDF v5.3+**（开发基于 v5.5），仅使用原生 ESP-IDF API，严禁 Arduino 框架。前置安装 [Git](https://git-scm.com/download/win) 与 [Python 3.10+](https://www.python.org/downloads/)（勾选 *Add to PATH*）。

```cmd
mkdir C:\esp && cd /d C:\esp
git clone -b v5.5 --recursive https://github.com/espressif/esp-idf.git
cd esp-idf
install.bat esp32c3
export.bat          :: 仅当前窗口有效，新窗口须重新执行
```

### 1.2 Python 运行环境（Conda）

```cmd
cd /d C:\Your\Path\To\power-monitor
conda create -n pmon python=3.10 -y
conda activate pmon
python -m pip install --upgrade pip
pip install -r pc_relay\requirements.txt
pip install -r server_analysis\requirements.txt
```

### 1.3 串口驱动

ESP32-C3 Super Mini 采用原生 USB-Serial/JTAG，Windows 11 免驱。外置 USB-UART 桥接板需安装 [CP210x VCP 驱动](https://www.silabs.com/developer-tools/usb-to-uart-bridge-vcp-drivers)。

---

## 2. 固件编译与烧录

设备以 UDP 服务端架构运行：启动后在 `ESP32_LISTEN_PORT`（默认 8080）被动监听，经 mDNS 广播 `powermon.local`，PC 端通过域名自动发现，DHCP 重分配 IP 无需任何干预。

```cmd
cd /d C:\esp\esp-idf && call export.bat
cd /d C:\Your\Path\To\power-monitor\firmware
idf.py add-dependency "espressif/mdns^1.3.0"
idf.py set-target esp32c3
if exist build rmdir /s /q build
idf.py build
idf.py -p COM4 flash monitor    :: 将 COM4 替换为实际串口号
```

> 精简电路开发板若停滞于 `Connecting...`：按住 **BOOT** → 短按 **RST** → 松开 **BOOT**。

### 首次配网（SmartConfig / ESP-TOUCH）

首次启动因 NVS 无凭证，自动进入 SmartConfig。在 Android 安装 [ESP-TOUCH](https://github.com/EspressifApp/EsptouchForAndroid/releases)，连接 2.4 GHz Wi-Fi 后广播配网。凭证持久化至 NVS，后续重启自动连接。

凭证失效或网络变更时，设备自动重新进入 SmartConfig（连续认证失败 3 次 / 找不到 AP 超 2 分钟），**旧凭证不会被擦除**；新凭证仅在成功获得 IP 后写入 NVS。

### 正常启动标志

以下四行齐备即表明系统就绪：

```text
WIFI: NTP synced: base_us=...
WIFI: mDNS: powermon.local :8080
INA226: OK mfg=0x5449 die=0x2260 cfg=0x40DF rd=0x40DF expected_period=1160us fs~862Hz
UDP: Listen :8080 (powermon.local)
```

### LED 状态指示（GPIO8 板载 LED）

| 状态 | LED 行为 | 含义 |
|:---|:---|:---|
| `BOOTING` | 慢闪 | 初始化中 |
| `SMARTCONFIG` | 快闪 | 等待配网 |
| `CONNECTING` | 中速闪 | 连接 Wi-Fi |
| `WAITING_RELAY` | 间歇闪 | 已联网，等待 PC 触发 |
| `RUNNING` | 常亮 | 正在流式传输 |
| `ERROR` | 急促闪 | INA226 / I2C 异常 |

### 心跳日志（每 2 s 两行）

```text
I MAIN: hb wifi=1 ntp=1 drop=0 sens=1 strm=0 fs=0 Hz
I MAIN: ina ov=0 miss=0 isrdrop=0 i2cerr=0 maxsvc=1053us qhwm=2
```

| 字段 | 含义 |
|:---|:---|
| `wifi` / `ntp` / `sens` / `strm` | Wi-Fi / NTP / 传感器 / 流式传输状态（1/0） |
| `drop` | 环形缓冲区累计丢样 |
| `fs` | 最近 2 s 实测采样率（Hz） |
| `ov` / `miss` / `isrdrop` / `i2cerr` | overrun / 丢失边沿 / ISR 溢出 / I2C 错误累计 |
| `maxsvc` / `qhwm` | 单次采样服务耗时峰值 / ISR 队列高水位 |

---

## 3. 硬件接线

SDA → GPIO4，SCL → GPIO3（均为自由 GPIO，无 Strapping 约束），ALERT → GPIO6。

![接线示意图](docs/images/wiring_esp32c3_ina226.png)

| ESP32-C3 Super Mini | CJMCU-226 (INA226) | 备注 |
|:---|:---|:---|
| 3.3V | VCC | 外部上拉 3.3 V 端亦接此处 |
| GND（多股并联） | GND | 必须与负载侧共地 |
| GPIO4 | SDA | 外接 2.2 kΩ 上拉至 3.3 V |
| GPIO3 | SCL | 外接 2.2 kΩ 上拉至 3.3 V |
| GPIO6 | ALERT | 模块侧开漏，ESP32 侧内部上拉 |
| — | A0/A1 → GND | I2C 地址 0x40 |
| **严禁接 GPIO** | IN+ / IN- / VBUS | 高压被测侧 |

> ⚠️ **严禁整排 pin-to-pin 焊接**，须逐根飞线点名连接。高压侧（IN±/VBUS）错位后可能正对 GPIO 焊盘，这些焊盘**必须留空**。

### 供电拓扑

| 拓扑 | 适用场景 | 要点 |
|:---|:---|:---|
| **A — 5V 自供电** | 被测 5V 小功耗设备 | 5V 焊盘飞线至 IN+，同一电源供电 + 测量；需 ≥1 A 裕量 |
| **B — 高压自供电** | 被测 12V 等 >5V | IN+ 与 5V 焊盘间须串 LDO/DC-DC 降压，严禁直连 |
| **C — 独立供电 ⭐** | 长时间 / 大电流 / 高可靠 | 测量与供电彻底解耦，UDP 发射尖峰不影响测量 |

> ESP32-C3 在 UDP 突发传输时 PA 瞬态电流达数百 mA。自供电（A/B）下板载 LDO 裕量不足会导致 3.3V 跌落 → Wi-Fi 断连 / 数据断流 / brownout 复位。**凡需长时间稳定采集，一律优先拓扑 C。**

### 采样电阻与量程

板载 R100 = 100 mΩ，INA226 shunt 量程固定 ±81.92 mV：

| 物理量 | LSB | 量程 |
|:---|:---|:---|
| 母线电压 | 1.25 mV | 0 ~ 40.95 V |
| 采样电流 | 25 µA | **±819.2 mA**（@100 mΩ） |
| 功率 | — | V × I（PC/服务器侧计算） |

电流超限后读数饱和钳位于 ±819175 µA（硬件量程截止，非软件溢出）。扩展量程须减小采样电阻并同步修改固件 `to_ua()` 系数与 meta 字段：

| 采样电阻 | 电流量程 | 电流 LSB |
|:---|:---|:---|
| 100 mΩ（现状） | ±819 mA | 25 µA |
| 50 mΩ | ±1.64 A | 50 µA |
| 20 mΩ | ±4.10 A | 125 µA |
| 10 mΩ | ±8.19 A | 250 µA |

**严禁使用的引脚**：GPIO18/19（USB D-/D+）、GPIO20/21（UART0）、GPIO8（板载 LED）、GPIO9（BOOT）、GPIO2（Strapping）。

---

## 4. 运行 PC 中转

### 一键启动（推荐）

```cmd
cd /d C:\Your\Path\To\power-monitor\pc_relay
start_pc_relay.bat
```

自动完成：Conda 环境激活 → SSH 隧道端到端功能性健康检查（非仅端口监听）→ 不通则释放残留端口并重建 → 启动中转。

### 手动启动

```cmd
python pc_relay.py --out-dir ./data --flush-every 1000
```

| 参数 | 默认 | 说明 |
|:---|:---|:---|
| `--esp32-host` | `powermon.local` | 设备 mDNS 域名 |
| `--esp32-ip` | — | mDNS 失败时直接指定 IP |
| `--esp32-port` | `8080` | 设备 UDP 端口 |
| `--local-port` | `0`（随机） | 本机 UDP 绑定端口 |
| `--out-dir` | `./data` | trace 落盘目录 |
| `--flush-every` | `1000` | 每 N 页刷盘 |
| `--control-port` | `8765` | HTTP 控制端口 |
| `--upload-dest` | — | 停止后自动 `scp` 目标 |
| `--compression` | `gzip` | 落盘压缩（`gzip`/`xz`/`none`） |
| `--record-on-start` | 关 | 启动即录制 |
| `--ssh-tunnel-host` | — | SSH 隧道宿主别名（如 `AI`） |

**运行机制**：启动后经 mDNS 发现设备并发送注册包（`0xCC`）；收到 meta 后建立会话；触发 `start` 时设备进入流式传输。发送 `START/STOP_STREAM` 前自动补发注册包，刷新设备端 60 s 会话超时。落盘含三层时间戳保护（NTP 未同步偏移 / capture 窗口过滤 / 页内非单调修复）。`Ctrl+C` 安全 flush。

---

## 5. 远程控制与端到端联调

PC 中转 HTTP 控制接口默认监听 `127.0.0.1:8765`。`start_pc_relay.bat` 建立反向 SSH 隧道（`ssh -R 8765:127.0.0.1:8765 <SSH_HOST>`），服务器端经 `http://127.0.0.1:8765` 即可远程触发采集。

### SSH 配置（一次性）

在 PC 的 `~/.ssh/config` 中添加服务器别名：

```text
Host ai-server
    HostName <your-server-ip>
    User <your-username>
    Port <your-ssh-port>
    PubkeyAuthentication yes
```

> 切勿将真实 IP / 端口 / 用户名提交至公开仓库。建议密钥登录。

### 控制端点

| 方法 | 路径 | 功能 |
|:---|:---|:---|
| GET | `/status` | 查询录制状态、样本数、meta 等 |
| GET | `/health` | 隧道健康检查 |
| POST | `/start` | 开始录制（`{"label":"...", "upload_on_stop":bool}`） |
| POST | `/stop` | 停止录制 |
| POST | `/upload` | 上传指定 / 最新 trace |

### 远程控制客户端

```bash
cd server_analysis
python3 remote_control.py health                          # 隧道健康检查
python3 remote_control.py status                          # 查询状态
python3 remote_control.py start --label run1              # 开始录制
python3 remote_control.py stop                            # 停止录制
python3 remote_control.py capture --duration 10 --upload  # 一键采集 + 上传
```

### 端到端联调

```bash
python3 test_capture.py \
    --duration 10 --label test \
    --server-data-dir /path/to/server_analysis/data \
    --out-dir ./results
```

串联完整链路：`health → status → start → sleep → stop → upload → analyze`，自动生成 capture 事件标记并就地分析。

### 配置项对应关系

| 变量 | 定义位置 | 须与谁一致 |
|:---|:---|:---|
| `SSH_HOST` | `start_pc_relay.bat` | `~/.ssh/config` 中的 `Host` 别名 |
| `CONTROL_PORT` | `start_pc_relay.bat` | `remote_control.py` / `test_capture.py` 的 `--control-url` 端口 |
| `UPLOAD_DEST` 冒号后路径 | `start_pc_relay.bat` | `test_capture.py` 的 `--server-data-dir` |

---

## 6. 数据传输

```bash
# 离线批量同步
scp pc_relay/data/*.csv.gz user@ai-server:/data/power_analysis/

# 增量同步
rsync -avz --progress pc_relay/data/ user@ai-server:/data/power_analysis/
```

亦可在 `start` 时携带 `upload_on_stop`，停止后自动 `scp` 上传。事件日志（CSV/JSON）一并上传至同目录。

---

## 7. 服务器端分析

```bash
cd server_analysis
python3 analyze_on_server.py /data/power_analysis \
    --events /data/power_analysis/model_events.csv \
    --out-dir ./results
```

无事件日志时可省略 `--events`，自动跳过分阶段能耗计算。

| 参数 | 默认 | 说明 |
|:---|:---|:---|
| `input` | 必填 | trace 文件或目录（`.csv`/`.csv.gz`/`.csv.xz`） |
| `--events` | — | 事件日志（CSV/JSON） |
| `--out-dir` | `./results` | 产物输出目录 |
| `--expected-fs` | 自动 | 期望采样率（Hz） |
| `--session` | `latest` | 会话选择：`latest`/`longest`/`all`/序号 |
| `--no-filter` | 关 | 关闭趋势滤波叠加 |
| `--filter-window-s` | `0.05` | 中值滤波窗口（秒） |

### 输出产物

| 文件 | 内容 |
|:---|:---|
| `trace_data.csv` | 逐样本 V/I/P + 时间戳；启用滤波时追加 `*_filt` 列 |
| `phase_summary.csv` | 各阶段平均/峰值功率、持续时间、积分能耗（mJ） |
| `sampling_summary.csv` | 采样率诊断：dt 统计、overrun 间隙、估算丢样 |
| `power_profile.png` | V/I/P 三联堆叠图，相对 + 绝对 UTC 双时间轴，事件窗口高亮 |

趋势滤波（中值 + 移动平均串联，零相位）仅服务于可视化与附加列，**不进入**统计指标。全部绘图使用 Matplotlib `Agg` 后端，无需 X11。

---

## 8. 协议与设计要点

| 项目 | 规格 |
|:---|:---|
| 线上样本编码 | 10 B packed LE：`voltage_mv`(u16) + `current_ua`(i32) + `reserved`(i16) + `delta_time_10us`(u16) |
| 时间戳 | `sample_us = base_abs_time_us + delta_time_10us × 10`（页内偏移，非累积差分） |
| UDP 报文 | 19 B 报头（`<BIHQI`）+ N×10 B 样本，默认 100 样本/包（≈1019 B，MTU 内无分片） |
| meta 握手 | JSON：`fs_hz`、`v_lsb`、`i_lsb`、`i_type:"int32"`、`shunt_mohm:100`、`session_id`、`next_page` |
| 可靠传输 | RTO 初始 200 ms，Jacobson SRTT/RTTVAR 自适应，指数退避至 1 s 上限；支持 NACK 重传 |
| 环形缓冲区 | Write/Unacked/Read 三指针，16 B/样本，≈100 KB（6400 样本）；仅网络中断 >2 s 时丢样 |
| 连接自愈 | PC 主动发起，ESP32 被动监听；任一端重启或 IP 变更均自动恢复 |
| 压缩策略 | 设备端不压缩（差分编码已近不可压缩，CPU 开销 > 收益）；落盘压缩由 PC 完成 |

---

## 9. 故障排查

| 现象 | 原因 | 处理 |
|:---|:---|:---|
| 持续 `SmartConfig started` | 手机未连 2.4 GHz 或密码错误 | 确认 2.4 GHz，重新 ESP-TOUCH |
| 电流恒为 ±819175 µA | 负载超 ±819.2 mA，shunt 饱和 | 减小采样电阻（见 §3） |
| 电流为负但幅值合理 | IN+/IN- 接反 | 交换 IN+ 与 IN- |
| 流式传输后掉线/断流/重启 | 自供电下 LDO 不足 | 改用拓扑 C 独立供电 |
| 远程控制 timed out / 拒绝 | SSH 隧道半开或未建立 | PC 重跑 `start_pc_relay.bat`；或服务器侧 `fuser -k 8765/tcp` |
| INA226 偶发读取失败 | I2C 边沿质量不足 | 确认 2.2 kΩ 上拉；移除 SDA/SCL 对地电容；降 `I2C_MASTER_FREQ_HZ` 至 100 kHz |
| `ov`/`miss`/`qhwm` 持续上升 | 采样链路真实丢样 | 检查 I2C 边沿；降 I2C 频率；排查高优先级任务抢占 |
| PC 停滞于注册 | mDNS 失败或防火墙拦截 | 检查防火墙；或 `--esp32-ip` 强制指定 |
| `phase_summary.csv` 为空 | 事件时间戳与设备 NTP 未对齐 | 确认多端 NTP 同步，统一 UTC |
| 频繁 `RTO p=...` | Wi-Fi 信号衰减或 ACK 延迟 | 缩短设备与 AP 距离 |
| 烧录卡死 `Connecting...` | 无自动下载电路 | 按住 BOOT → 短按 RST → 松开 BOOT |
| `STA disconnected: reason=15/4` | 启动期 Wi-Fi 握手瞬态抖动 | 正常自愈，确认后续 `connected` + `Got IP` |

---

## License

[MIT](LICENSE) — Copyright (c) 2026 Gaobin. 接线图、实物照片与示例图表均为作者原创，以相同许可证发布。
