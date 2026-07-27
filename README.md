
# ESP32-C3 端侧 AI 功耗高频采集与可靠传输系统

本仓库提供端到端功耗分析工程，包含 ESP-IDF 设备端固件、PC 端数据中转脚本及服务器端分析脚本。设备端以 INA226 conversion-ready 中断严格采样，经 UDP 可靠传输（ACK/NACK/RTO）送至 PC 中转落盘，再由服务器端完成可视化与分阶段能耗分析；PC 中转内置 HTTP 控制接口，可经反向 SSH 隧道由服务器远程触发采集。

```text
power-monitor/
├── firmware/                 # ESP-IDF C 工程 (烧录至 ESP32-C3 Super Mini)
│   ├── CMakeLists.txt
│   ├── sdkconfig.defaults
│   └── main/
│       ├── CMakeLists.txt
│       ├── project_config.h  # 集中配置引脚、协议、量程及系统参数
│       ├── app_main.c        # 系统入口 + 心跳（含实时采样率与 INA226 overrun 统计）
│       ├── wifi_time.c       # SmartConfig + NVS + SNTP + mDNS 管理
│       ├── ina226_driver.c   # I2C 驱动 + conversion-ready ISR + 采样任务
│       ├── ring_buffer.c     # 100KB 三指针环形缓冲区（内部 16 字节/样本）
│       ├── udp_transport.c   # UDP 可靠传输状态机 (ACK/NACK/RTO) + meta 握手
│       └── led_status.c      # LED 状态指示任务
├── pc_relay/
│   ├── pc_relay.py           # PC 数据中转：UDP 接收 + 持久化 + HTTP 控制服务器
│   ├── start_pc_relay.bat    # 一键启动：Conda 激活 + SSH 隧道自愈 + 启动中转
│   ├── data/                 # 运行期生成的 trace 数据（自动创建）
│   └── requirements.txt
├── server_analysis/
│   ├── analyze_on_server.py  # 服务器端分析：V/I/P 三联可视化 + 趋势滤波 + 采样诊断
│   ├── remote_control.py     # 经 SSH 隧道远程控制 pc_relay.py（health/start/stop/upload/capture）
│   ├── test_capture.py       # 端到端联调：一键触发采集并就地分析
│   ├── data/                 # 上传落地的 trace（对应 start_pc_relay.bat 的 UPLOAD_DEST）
│   ├── results/              # 分析产物目录（运行后自动生成，见第 7 节）
│   └── requirements.txt
└── docs/
    └── images/
        └── wiring_esp32c3_ina226.png   # 第 3 节实物接线示意图（彩色飞线标注）
```

---

## 1. 前置工具链安装

### 1.1 ESP-IDF 固件编译环境 (Windows CMD)

本工程要求使用 **ESP-IDF v5.3 及以上版本**（指定 v5.5），以支持最新的 `esp_smartconfig` 与 `esp_sntp` 组件路径。本工程深度依赖 ESP-IDF 原生 API，严禁使用 Arduino 框架。

ESP-IDF 的克隆与工具链安装依赖 **Git** 与 **Python**，须先完成这两项前置工具的安装：

*   **Git for Windows**：https://git-scm.com/download/win
*   **Python 3.8 及以上**（建议 3.10，与 1.3 节 Conda 环境一致）：https://www.python.org/downloads/
    安装时务必勾选 **"Add Python to PATH"**。

安装完成后，验证两者可用：

```cmd
git --version
python --version
```

确认无误后，打开 Windows **命令提示符 (CMD)**，执行以下命令完成 ESP-IDF 环境配置：

```cmd
:: 1. 创建目录并克隆 ESP-IDF v5.5 仓库
mkdir C:\esp
cd /d C:\esp
git clone -b v5.5 --recursive https://github.com/espressif/esp-idf.git
cd esp-idf

:: 若因网络中断导致子模块拉取不全（components 目录缺失），执行以下命令补全：
:: git submodule update --init --recursive

:: 2. 安装 ESP32-C3 工具链及依赖（自动下载编译器、OpenOCD、CMake、Ninja 等）
install.bat esp32c3

:: 3. 导出环境变量至当前 CMD 会话
export.bat
```

**环境变量激活规则**：`export.bat` 仅对当前 CMD 窗口有效。每次启动新的 CMD 窗口进行编译前，必须进入 `C:\esp\esp-idf` 目录并重新执行 `export.bat`。

* 官方 Windows 安装器（备选方案，对新手更友好）：https://dl.espressif.com/dl/esp-idf/
* 官方 ESP32-C3 入门文档：https://docs.espressif.com/projects/esp-idf/en/stable/esp32c3/get-started/index.html

### 1.2 串口驱动 (CP210x / USB-JTAG)

ESP32-C3 Super Mini 采用原生 USB-Serial/JTAG 接口，Windows 11 默认免驱识别为虚拟 COM 端口。若使用外置 USB-UART 桥接芯片的开发板且未被识别，必须安装 Silicon Labs CP210x VCP 驱动：

* 驱动下载页：https://www.silabs.com/developer-tools/usb-to-uart-bridge-vcp-drivers

### 1.3 Python 运行环境 (Conda)

本项目依赖 Python 环境。在微软原生 CMD 终端中，执行以下命令创建并激活 Conda 隔离环境（环境名：`pmon`）。

```cmd
:: 1. 切换至项目根目录（将路径替换为项目实际存放的绝对路径）
cd /d C:\Your\Path\To\esp32_power_mon

:: 2. 创建名为 pmon 的 conda 环境，指定 Python 3.10
conda create -n pmon python=3.10 -y

:: 3. 激活环境
conda activate pmon

:: 4. 升级 pip 基础组件 (防止后续安装报错)
python -m pip install --upgrade pip

:: 5. 安装 PC 中转脚本依赖（纯标准库，无第三方包）
pip install -r pc_relay\requirements.txt

:: 6. 安装服务器分析脚本依赖
pip install -r server_analysis\requirements.txt
```

---

## 2. 固件编译与烧录

### 2.1 网络架构说明

本系统采用 ESP32 作为 UDP 服务端架构。设备启动后在 `ESP32_LISTEN_PORT`（默认 8080）被动监听，并通过 mDNS 广播域名 `powermon.local`。PC 端脚本通过域名发现设备并发送注册包。此机制确保 DHCP 重新分配 IP 时连接自动恢复，无需硬编码 IP 地址。

自定义域名或端口需修改 `firmware/main/project_config.h`：

```c
#define MDNS_HOSTNAME       "powermon"   // 局域网内需唯一，最终域名为 powermon.local
#define ESP32_LISTEN_PORT   8080
```

### 2.2 编译与烧录 (Clean Build)

确保已执行 `export.bat` 激活 ESP-IDF 环境，在 CMD 中执行：

```cmd
:: 激活 ESP-IDF 环境
cd /d C:\esp\esp-idf
call export.bat

:: 进入固件工程目录
cd /d C:\Your\Path\To\esp32_power_mon\firmware

:: 拉取依赖并设置目标芯片
idf.py add-dependency "espressif/mdns^1.3.0"
idf.py set-target esp32c3

:: 强制删除旧的 build 目录，确保干净构建
if exist build rmdir /s /q build

:: 编译、烧录并监视串口日志 (将 COM4 替换为实际串口号)
idf.py build
idf.py -p COM4 flash monitor
```

### 2.3 烧录硬件复位与 Boot 模式操作

执行 `idf.py flash` 时，根据开发板硬件电路执行对应操作：

*   **原生 USB 或全功能自动下载电路开发板**：`esptool` 自动接管复位与 Boot 引脚，全程无需手动按键。
*   **精简电路开发板（无自动下载电路）**：若终端停滞于 `Connecting...` 并提示超时，必须手动触发 Boot 模式。标准操作序列：
    1. 按住 **BOOT** 键（将 GPIO9 拉低）。
    2. 短按 **RST** (Reset/EN) 键后松开（触发硬件复位）。
    3. 松开 **BOOT** 键。
*   **烧录后重启**：烧录进度达 100% 后，若设备未自动运行新固件，短按 **RST** 键以退出下载模式并启动应用程序。

### 2.4 首次配网与自动重新配网 (SmartConfig / ESP-TOUCH)

*   设备首次启动时，因 NVS 中无 Wi-Fi 凭证，自动进入 SmartConfig 等待状态（串口日志提示 `SmartConfig started`）。
*   在 Android 设备上安装 **ESP-TOUCH** 应用程序，下载地址：
    https://github.com/EspressifApp/EsptouchForAndroid/releases
*   确保手机连接至 2.4GHz Wi-Fi 频段，输入路由器密码并执行广播配网。
*   配网成功后，凭证持久化至 NVS（日志 `Credentials saved`），后续设备重启自动连接。

#### 自动重新配网

当已保存的 Wi-Fi 凭证失效、路由器密码变更或网络环境改变时，设备会自动重新进入 SmartConfig 模式：

*   连续认证失败达到 `WIFI_AUTH_FAIL_MAX`（默认 3 次）后，自动进入 SmartConfig。
*   连续找不到 AP 超过 `WIFI_NO_AP_TIMEOUT_MS`（默认 120000 ms，约 2 分钟）后，自动进入 SmartConfig。
*   进入 SmartConfig 时，设备**不会擦除** NVS 中已有的旧 Wi-Fi 凭证。
*   若未进行配网操作，或配网没有成功，下次重启仍然使用原来的网络配置尝试连接。
*   通过 ESP-TOUCH 下发的新 Wi-Fi 凭证，只有在设备成功连接并获得 IP 后才会写入 NVS，避免错误密码覆盖原有可用凭证。

自动重新配网触发时，每次断连打印一行 `STA disconnected: reason=N`，累计达阈值后进入 SmartConfig，串口日志通常包含以下特征：

```text
WIFI: STA disconnected: reason=15
WIFI: STA disconnected: reason=15
WIFI: STA disconnected: reason=15
WIFI: Re-enter SmartConfig (auth fail x3)
WIFI: SmartConfig started
```

或（长时间找不到 AP）：

```text
WIFI: STA disconnected: reason=201
WIFI: Re-enter SmartConfig (AP timeout)
WIFI: SmartConfig started
```

#### 主动换网方式

如果需要主动切换到新的 Wi-Fi 网络，可采用以下任一方式触发设备进入 SmartConfig：

1. 临时关闭原路由器，或修改原路由器密码，使设备连续认证失败 3 次。
2. 将设备移出原 Wi-Fi 覆盖范围约 2 分钟，使其找不到原 AP。
3. 开发阶段可擦除 NVS 后重启，使设备回到首次配网状态。

设备进入 SmartConfig 后，LED 会快速闪烁，此时使用 ESP-TOUCH 下发新的 SSID 和密码即可。

### 2.5 正常运行日志特征

系统从启动到进入稳态，会依次打印下列关键标志行；只要这四行齐备，即表明 Wi-Fi、NTP、INA226 与 UDP 监听均已就绪：

```text
WIFI: NTP synced: base_us=...
WIFI: mDNS: powermon.local :8080
INA226: OK mfg=0x5449 die=0x2260 cfg=0x40DF rd=0x40DF expected_period=1160us fs~862Hz
UDP: Listen :8080 (powermon.local)
```

#### 典型启动日志（实测节选）

下列节选自一次真实上电过程，用于在调试时与本机串口输出逐行对照。其中夹杂的 `W` 级告警与启动期 Wi-Fi 重试属正常现象，解读见本节末"启动日志里程碑解读"及第 9 节故障排查表。

```text
I (24) boot: ESP-IDF v5.5 2nd stage bootloader
I (25) boot: chip revision: v1.1
I (25) boot.esp32c3: SPI Speed      : 80MHz
I (25) boot.esp32c3: SPI Mode       : DIO
I (25) boot.esp32c3: SPI Flash Size : 2MB
I (196) cpu_start: cpu freq: 160000000 Hz
I (197) app_init: Project name:     power_monitor
I (197) app_init: ESP-IDF:          v5.5
W (199) spi_flash: Detected size(4096k) larger than the size in the binary image header(2048k). Using the size in the binary image header.
W (200) i2c: This driver is an old driver, please migrate your application code to adapt `driver/i2c_master.h`
I (201) MAIN: === Power Monitor boot ===
I (209) RING: Ring buffer ready: cap=6400 samples, entry=16 bytes
I (210) LED: started
I (263) wifi:mode : sta (xx:xx:xx:xx:xx:xx)
I (266) WIFI: Connecting '<your-ssid>'
W (1375) WIFI: STA disconnected: reason=15
W (4563) WIFI: STA disconnected: reason=4
I (6677) wifi:connected with <your-ssid>, aid = 2, channel 11, BW20, bssid = xx:xx:xx:xx:xx:xx
I (7726) esp_netif_handlers: sta ip: 192.168.4.100, mask: 255.255.255.0, gw: 192.168.4.1
I (7726) WIFI: Got IP
I (7730) WIFI: mDNS: powermon.local :8080
I (8884) WIFI: NTP synced: base_us=1784771994078455
I (8886) INA226: OK mfg=0x5449 die=0x2260 cfg=0x40DF rd=0x40DF expected_period=1160us fs~862Hz
I (8887) UDP: Listen :8080 (powermon.local)
I (8887) MAIN: === Init done ===
I (10887) MAIN: hb wifi=1 ntp=1 drop=0 sens=1 strm=0 fs=0 Hz
I (10887) MAIN: ina ov=0 miss=0 isrdrop=0 i2cerr=0 maxsvc=0us qhwm=0
```

**启动日志里程碑解读**：

1.  `RING: Ring buffer ready: cap=6400 samples, entry=16 bytes`：环形缓冲区就绪，内部以 16 字节/样本存储，共 6400 样本，合计约 100 KB。
2.  `WIFI: Connecting '<SSID>'`：已从 NVS 读取上次保存的 Wi-Fi 凭证并发起连接，无需重新配网。
3.  连接过程中可能短暂出现 `STA disconnected: reason=15`、`reason=4` 等 `W` 级日志，随后自动重试并打印 `connected with <SSID>`。此为启动期握手 / 关联的瞬态抖动，**非故障**，原因码含义与处理见第 9 节。
4.  `connected with <SSID>` → `sta ip: ...` → `Got IP`：Wi-Fi 关联成功并取得 IP 地址。
5.  `WIFI: mDNS: powermon.local :8080`：mDNS 服务就绪，PC 端可经域名 `powermon.local` 发现设备。
6.  `WIFI: NTP synced: base_us=...`：NTP 同步成功，`base_us` 为微秒级绝对时间基准，用于设备端与移动端 / 服务器端的时间对齐。
7.  `INA226: OK mfg=0x5449 ...`：INA226 I2C 通信正常（Manufacturer ID `0x5449` 即 Texas Instruments），并完成配置回读校验。
8.  `UDP: Listen :8080 (powermon.local)`：进入被动监听，等待 PC 中转脚本发送注册包。
9.  `MAIN: === Init done ===`：初始化完成，此后按固定周期打印心跳行，字段含义见 2.7 节。

### 2.6 LED 状态指示灯

本工程通过 ESP32-C3 Super Mini 板载 LED（GPIO8）指示系统运行状态。GPIO8 仅用于板载 LED 状态指示，不作为 INA226、I2C、UART 或其他外部业务引脚使用；第 3 节"严禁使用的引脚"中关于 GPIO8 的限制，指不要将其用于外部硬件扩展。

| 系统状态 | LED 行为 | 含义说明 |
| :--- | :--- | :--- |
| `LED_STATE_OFF` | 熄灭 | LED 任务未启动或系统处于关闭指示状态 |
| `LED_STATE_BOOTING` | 慢速闪烁 | 设备启动初始化中 |
| `LED_STATE_SMARTCONFIG` | 快速闪烁 | 正在等待 ESP-TOUCH 配网或自动重新配网 |
| `LED_STATE_CONNECTING` | 中速闪烁 | 正在连接已保存的 Wi-Fi 网络 |
| `LED_STATE_WAITING_RELAY` | 间歇闪烁 | Wi-Fi 已连接，等待 PC 中转脚本发起流式传输 |
| `LED_STATE_RUNNING` | 常亮 | 正在流式传输数据（`ina226_is_streaming()` 为真） |
| `LED_STATE_ERROR` | 急促闪烁 | INA226 未检测到或 I2C 通信异常 |

**状态优先级说明**（见 `app_main.c` 心跳循环）：

*   当设备处于 SmartConfig 状态时，LED 优先显示 `LED_STATE_SMARTCONFIG`，即使 INA226 暂未检测到，也会优先提示配网状态。
*   若未处于 SmartConfig 且 INA226 异常，LED 显示 `LED_STATE_ERROR`。
*   若正在流式传输（`strm=1`），LED 显示 `LED_STATE_RUNNING`。
*   若 Wi-Fi 已连接但尚未流式传输，LED 显示 `LED_STATE_WAITING_RELAY`。

### 2.7 运行期心跳日志

进入稳态后，`app_main` 默认每 **2 秒** 打印**两行**心跳日志：

```text
I (xxxxx) MAIN: hb wifi=1 ntp=1 drop=0 sens=1 strm=0 fs=0 Hz
I (xxxxx) MAIN: ina ov=0 miss=0 isrdrop=0 i2cerr=0 maxsvc=1053us qhwm=2
```

第一行反映系统与链路健康度，第二行反映 INA226 采样链路的 overrun 统计。各字段含义如下：

| 字段 | 取值 | 含义说明 |
| :--- | :--- | :--- |
| `wifi` | 1 / 0 | 1 = Wi-Fi 已连接并取得 IP；0 = 未连接 |
| `ntp` | 1 / 0 | 1 = NTP 已同步；0 = 尚未同步 |
| `drop` | 非负整数 | 环形缓冲区累计丢样数；链路正常时应保持 0 或增长极慢 |
| `sens` | 1 / 0 | 1 = INA226 工作正常；0 = 传感器 / I2C 异常 |
| `strm` | 1 / 0 | 1 = 正在流式传输；0 = 待命（此时 LED 为 `LED_STATE_WAITING_RELAY`） |
| `fs` | 非负整数 | 最近 2 秒窗口的实测采样率（Hz）；待命时为 0，正常流式时约 850 |
| `ov` | 非负整数 | overrun 次数：单次 I2C 服务耗时超过采样周期阈值的累计计数 |
| `miss` | 非负整数 | 估算丢失的 conversion-ready 周期数 |
| `isrdrop` | 非负整数 | ISR 队列溢出丢弃的中断数；正常应为 0 |
| `i2cerr` | 非负整数 | I2C 读取错误累计次数 |
| `maxsvc` | 非负整数（µs） | 单次采样服务耗时峰值（ISR 时刻至 I2C 读完） |
| `qhwm` | 非负整数 | ISR 队列高水位；持续接近队列长度说明任务落后于中断 |

> 注：上述字段语义以固件 `main/app_main.c` 与 `main/ina226_driver.c` 的实际实现为准。

**典型判读**：

*   当 `wifi=1 ntp=1 sens=1` 而 `strm=0` 时，表明设备侧一切正常，仅缺少 PC 中转脚本发起流式传输；启动 `pc_relay.py` 并触发 `start` 后，`strm` 应变为 1，`fs` 升至约 850，LED 由间歇闪烁转为常亮（`LED_STATE_RUNNING`）。
*   若 `drop` 持续增长，通常意味着网络长时间中断导致环形缓冲区 Unacked 区域溢出，应结合第 9 节排查 Wi-Fi 信号与 PC 端 ACK 回复情况。
*   若 `ov` / `miss` / `qhwm` 同步上升，说明采样链路出现真实丢样，应检查 I2C 边沿质量（见第 9 节）或降低 `I2C_MASTER_FREQ_HZ`。

**每样本字节数澄清**：环形缓冲区**内部**以 16 字节/样本存储（含绝对时间戳等字段），而 UDP **线上**报文经差分编码后为 10 字节/样本（详见第 8 节）。二者分别为内存表示与传输表示，并不矛盾；`cap=6400 samples × 16 bytes ≈ 100 KB` 与第 8 节"100 KB 三指针环形缓冲区"的描述一致。

---

## 3. 硬件接线核对清单

本接线方案将 I2C 数据线 SDA 置于 GPIO4、时钟线 SCL 置于 GPIO3，使两信号在"错位对齐"摆放时能以最短走线连接 INA226 模块；ALERT 中断线则经飞线接至 GPIO6。GPIO3 与 GPIO4 均为自由 GPIO，不含 Strapping 约束，故 I2C 总线在启动 / 复位 / 烧录瞬间不存在电平敏感隐患。

### 3.0 实物接线示意图

下图为 ESP32-C3 Super Mini 与 CJMCU-226（INA226）模块的实物飞线连接照片。图中以不同颜色线条标注各条飞线，**颜色仅用于在视觉上区分走线、不承载固定语义**；各引脚的实际对应关系一律以下方"接线核对表格"及模块板上丝印为准，切勿按颜色臆断。两板呈并排摆放，飞线即为避免"整排 pin-to-pin 误焊"而采用的点名连接方式。

![ESP32-C3 Super Mini 与 INA226 模块实物飞线接线示意图](docs/images/wiring_esp32c3_ina226.png)

**提醒**：高压被测侧（`IN+` / `IN-` / `VBUS`）严禁接入 ESP32 任何 GPIO。照片中 ESP32 的 `5V` 焊盘经飞线连至 INA226 的 `IN+`，此为下文 3.1 节所述"5V 自供电"拓扑的一部分（`5V` 为电源焊盘而非 GPIO，不违反上述规则）。

| ESP32-C3 Super Mini | CJMCU-226 (INA226 模块) | 备注说明 |
| :--- | :--- | :--- |
| 3.3V | VCC | 飞线点名连接；外部上拉电阻的 3.3 V 端亦接此处（与芯片同电源域） |
| GND (**多股并联**) | GND | 飞线点名连接；必须与负载侧共地 |
| GPIO4 | SDA | 短线 / 对齐焊盘；需外接 2.2kΩ 上拉电阻至 3.3V |
| GPIO3 | SCL | 短线 / 对齐焊盘；需外接 2.2kΩ 上拉电阻至 3.3V |
| GPIO6 | ALERT | 飞线；中断触发，模块侧开漏，ESP32 侧内部上拉 |
| — | A0/A1 → GND | 设定 I2C 地址为 0x40 |
| **不接 ESP32 任何 GPIO** | IN+ / IN- / VBUS | 高压被测侧，严禁接入任何 GPIO。**5V 自供电例外**：本实物接线将被测 5V 经 ESP32 的 `5V` 电源焊盘（非 GPIO）飞线至 `IN+`，使被测电源同时为系统供电，详见 3.1；被测电压 > 5V 时禁止此接法，须在 `IN+` 与 `5V` 焊盘之间加 LDO / DC-DC。 |

**物理摆放与焊接提醒（错位对齐摆放必读）**：

*   本表假设两板"错位对齐"摆放以缩短 I2C 线长；"对齐"仅服务于 SDA / SCL 两根短线，**严禁整排 pin-to-pin 直接焊接**，否则 INA226 的 VCC / GND 乃至高压侧 IN± / VBUS 将错落到 ESP32 的 GPIO 上，导致供电错误甚至烧毁端口。
*   VCC 必须接标有 `3.3 / 3V3` 的焊盘，GND 必须接标有 `G / GND` 的焊盘，不得因"就近"而接到任何 GPIO。
*   IN+ / IN- / VBUS 为高压被测侧，错位后可能正对某些 GPIO 焊盘，**这些焊盘必须留空、不得焊接**。
*   外部上拉电阻的 3.3 V 端应直接接 ESP32 的 3.3 V（与芯片同电源域），以保证上电瞬间 SDA / SCL 立即为高。
*   物理焊盘编号须以手上板子的官方 pinout 图逐根核对，确认 GPIO3 / GPIO4 / GPIO6 的真实位置，勿仅凭"对齐"臆断。

### 3.1 供电与负载接线拓扑

INA226 的高压侧（`IN+` / `IN-` / `VBUS`）与芯片逻辑侧（`VCC`）相互独立：`VCC` 须为 3.3 V 逻辑电平，而 `IN+` 承载被测回路的母线电压。因此"被测回路如何接入"与"ESP32 / INA226 逻辑侧如何供电"是两件事，须按下述拓扑之一明确连接。

> ⚠️ **供电稳定性首要原则——推荐独立供电（拓扑 C）**
>
> ESP32-C3 在 Wi-Fi 关联、尤其是 **UDP 启动 / 突发传输**瞬间，射频发射电流会出现**数百 mA 级的瞬态尖峰**（典型 TX 平均约 300 mA 量级，PA 瞬态尖峰更高）。ESP32-C3 Super Mini 的**板载 LDO**（5V→3.3V）输出能力、压差与散热裕量均有限。若由被测回路经该 LDO 取电（拓扑 A / B），当**被测设备耗电较大**或**被测电源带载能力不足**时，发射尖峰叠加负载电流会把 5V 输入与 3.3V 输出**瞬时拉低**，触发 Wi-Fi 断连、INA226 读数异常、UDP 大量丢包 / RTO 重传乃至 brownout 复位，**系统无法稳定工作**。
>
> 因此，凡需长时间、高可靠连续采集，或被测对象工作电流较大者，**一律优先采用拓扑 C（独立供电）**：ESP32 与 INA226 逻辑侧由独立、充足的电源供电，与被测回路仅共地。详见本节末"供电方案选型建议"。

#### 拓扑 A：5V 自供电（本实物接线采用，适用于被测对象为 5V 设备）

外部 5V 电源接入 ESP32-C3 Super Mini 的 `5V` 焊盘（即系统供电入口，经板载 LDO 降压得到 3.3V），再由该 `5V` 焊盘飞线至 INA226 的 `IN+`，使被测 5V 电源同时为 ESP32 系统供电与 INA226 测量回路供电，无需额外电源。INA226 的 `VCC` 由 ESP32 的 `3.3V` 焊盘供给，故 INA226 逻辑侧与 ESP32 同处 3.3V 电源域。被测电流路径为 `IN+` → 采样电阻 R100 → `IN-` → 负载 → GND。

> 适用前提：被测 5V 电源须有**充足电流裕量**（建议 ≥ 1 A），且被测设备耗电较小。否则在 UDP 突发传输时易因板载 LDO 供电不足而失稳，此时应改用拓扑 C。

```text
  External 5V(+) ----> ESP32 [5V] --+--> on-board LDO --> 3.3V --(wire)--> INA226 [VCC]
                                    |
                                    +--(wire)--> INA226 [IN+] --[R100]--> [IN-] --> Load(+)
  External 5V(GND) ---> ESP32 [GND] --(wire)--> INA226 [GND] <------------------- Load(GND)
                                                    INA226 [VBUS] -- tie to [IN-] (measure load-side voltage)
```

#### 拓扑 B：高压被测且从被测回路取电（被测对象为 12V 等 > 5V，须加 LDO / DC-DC）

若被测对象为 12V 或其他高于 5V 的电压，且仍希望从被测回路（`IN+` 端）取电为 ESP32 系统供电，则**严禁**将高压直接接到 ESP32 的 `5V` 焊盘——高压将烧毁 ESP32 板载 LDO 及 5V 网络。必须在"被测正极（即 `IN+` 所在节点）"与 ESP32 `5V` 焊盘之间串入 **LDO 或 DC-DC 降压模块**，将高压降至 5V 后再供给 ESP32。INA226 高压侧（`IN+` / `IN-` / `VBUS`）本身可承受至 36V，故 `IN+` 仍可直接接高压被测正极做电流感测，仅"为 ESP32 供电"的那一支路需要降压。

> 适用前提：降压模块须有充足输出电流裕量；同样存在 UDP 突发传输时供电瞬态压力，被测设备耗电较大或需高可靠采集时建议改用拓扑 C。

```text
  External 12V(+) --+--> INA226 [IN+] --[R100]--> [IN-] --> Load(+)
                    |
                    +--> [LDO / DC-DC 12V->5V] --> ESP32 [5V] --> on-board LDO --> 3.3V --> INA226 [VCC]
  External 12V(GND) --> ESP32 [GND] / INA226 [GND] / Load(GND)  (common ground)
```

#### 拓扑 C：独立供电（⭐ 推荐，不从被测回路取电）

若系统由独立电源供电，则 ESP32 的 `5V` / `3.3V` 由独立电源提供，INA226 的 `VCC` 取自 3.3V，`IN+` 仅接被测回路正极；此时 `IN+` 与 ESP32 的 `5V` 焊盘之间**不存在**飞线。被测回路与供电回路仅在 GND 处共地。**该拓扑把"测量"与"供电"彻底解耦，UDP 突发传输的电流尖峰由独立电源承担，不再受被测负载与被测电源能力牵制，是长时间稳定采集的首选。**

```text
  Independent PSU(5V/3.3V) --> ESP32 [5V]/[3.3V] ; 3.3V --(wire)--> INA226 [VCC]
  Measured circuit(+) ------------------------------> INA226 [IN+] --[R100]--> [IN-] --> Load(+)
  All GND tied together (ESP32 / INA226 / Load / PSU)
```

**负载侧接线规范（以 USB 供电设备为例，对应拓扑 A / B 的负载串入方式）**：

```text
充电器(+) → VIN+ [CJMCU-226] VIN- → 负载设备 VBUS(+)
                    VBUS 接 VIN-（注意：非 VIN+，用于测量负载侧电压）
充电器 GND → 负载设备 GND，且必须与 ESP32/模块 GND 物理共地
```

> 在拓扑 A 中，"充电器(+)"在物理上即落在 ESP32 的 `5V` 焊盘，故实物照片表现为 `5V` 焊盘飞线至 `IN+`；在拓扑 B 中，"充电器(+)"为高压节点，须经降压模块后才能接入 ESP32 的 `5V` 焊盘；在拓扑 C 中，ESP32 由独立电源供电，"充电器(+)"仅作为被测回路接入 INA226 高压侧，与 ESP32 `5V` 焊盘无飞线连接。

#### 供电方案选型建议（推荐独立供电）

**为何自供电（拓扑 A / B）在 UDP 传输时会失稳**：

1.  **发射瞬态电流尖峰**：ESP32-C3 在 Wi-Fi 发射（尤其 UDP 启动 / 持续突发传输）时，PA 会抽取数百 mA 级的瞬态电流，远超稳态待机电流。
2.  **板载 LDO 裕量有限**：ESP32-C3 Super Mini 的板载 LDO（5V→3.3V）输出能力为数百 mA 量级，且存在约 1.7 V 压差与封装发热（`P ≈ 1.7V × I`）。当输入 5V 被负载拉低、或输出电流逼近上限时，3.3V 轨随发射尖峰**瞬时跌落**。
3.  **被测设备耗电大进一步恶化**：自供电时，ESP32 与被测设备**共用同一电源**。被测设备耗电越大，电源电压被拉低越多，LDO 输入压差越不足，发射尖峰时 3.3V 跌落越严重。
4.  **失稳表现**：3.3V 跌落会引发 Wi-Fi 断连 / 重连、INA226 I2C 读数异常或复位、UDP 大量丢包与 `RTO` 重传、心跳中断、采样链路 overrun，严重时触发 brownout 复位。典型现象为：**待命时正常，一旦 `STREAM ON` 开始流式传输或负载电流增大即掉线 / 数据断流 / 设备重启**。

**何时必须采用独立供电（拓扑 C）**：

*   被测对象工作电流较大（经验阈值 > 0.5 ~ 1 A），或被测电源为弱电源（小功率充电器、电池、能量采集等，带载能力不足）。
*   使用拓扑 A / B 时已观察到 Wi-Fi 频繁断连、`drop` 持续增长、`RTO` 重传频发或设备 brownout 复位。
*   需要长时间、高可靠的连续功耗采集。

**独立供电（拓扑 C）的接线要点**：

*   ESP32 的 `5V`（或经外部稳压的 3.3V）由**独立、充足**的电源提供（建议 5V / ≥ 1A）；INA226 的 `VCC` 取自该 3.3V 电源域。
*   INA226 高压侧仍串入被测回路：`IN+` → R100 → `IN-` → 负载，`VBUS` 接 `IN-` 以测量负载侧电压。
*   **所有 GND 必须物理共地**（ESP32 / INA226 / 负载 / 独立电源 / 被测电源），否则 shunt 测量参考点错误，电流读数无效。
*   此时 `IN+` 与 ESP32 `5V` 焊盘之间**不存在**任何飞线，测量回路与供电回路完全解耦。

**若受条件限制必须自供电（拓扑 A / B）的缓解措施**：

*   确保被测电源有充足电流裕量（建议 ≥ 1 A @ 5V），避免与大功率负载共用同一弱电源。
*   在 ESP32 `5V` / `3.3V` 焊盘**就近**增加储能电容（如 100 ~ 470 µF 电解并联 0.1 µF 陶瓷），抑制发射尖峰引起的瞬时跌落。
*   必要时改用**外部大电流 DC-DC** 替代板载 LDO 为 3.3V 供电，提升瞬态响应与散热裕量。
*   缩短供电飞线、加粗线径、加强共地，降低供电路径阻抗。

### 3.2 采样电阻与测量量程

INA226 通过测量采样电阻（shunt）两端压降换算电流。本工程使用 CJMCU-226 模块板载采样电阻 **R100 = 100 mΩ**（贴片电阻丝印 "R100"）。INA226 的 shunt 电压量程为芯片固定的 **±81.92 mV**（无任何寄存器可调），故电流量程由采样电阻唯一决定。各物理量量程如下：

| 物理量 | LSB | 量程 | 说明 |
| :--- | :--- | :--- | :--- |
| 母线电压 | 1.25 mV | 0 ~ 40.95 V（推荐工作 ≤ 36 V） | INA226 母线电压寄存器；线上以 mV 编码 |
| 采样电流 | 25 µA | **±819.2 mA**（@100 mΩ） | = ±81.92 mV / 0.1 Ω；线上以 int32 µA 编码 |
| 功率 | — | 由 V × I 计算 | 设备端不传输功率，PC / 服务器侧 `power_uw = voltage_mv × current_ua / 1000` |

换算关系（见 `ina226_driver.c` 的 `to_mv32()` / `to_ua()`）：

*   电压：`V_mv = raw_bus × 1.25`
*   电流：`I_ua = raw_shunt × 2.5 µV / R_Ω = raw_shunt × 2500 / R_mΩ`（@100 mΩ 即 `× 25`）

**电流量程饱和警告**：当负载电流超过 **±819.2 mA** 时，shunt 寄存器饱和钳位于满量程，读数恒为 **±819175 µA**（= 32767 × 25）且不再随真实电流变化——此即"电流卡死在 819175"现象的根因，属模拟前端量程饱和而非软件溢出。若被测负载电流更大，须**减小采样电阻**以扩展量程，并同步修改固件 `to_ua()` 系数（`= 2500 / R_mΩ`）与 `udp_transport.c` 中 `send_meta()` 的 `i_lsb` / `shunt_mohm` 字段：

| 采样电阻 | 电流量程 | 电流 LSB | 适用负载峰值 |
| :--- | :--- | :--- | :--- |
| 100 mΩ（现状） | ±819 mA | 25 µA | < 0.8 A |
| 50 mΩ | ±1.64 A | 50 µA | ≈ 1 A |
| 20 mΩ | ±4.10 A | 125 µA | ≈ 2–3 A |
| 10 mΩ | ±8.19 A | 250 µA | ≈ 5 A |

> 电流量程恒等于 `81.92 mV / R_shunt`。减小电阻在扩大量程的同时会增大电流 LSB（分辨率变粗），须按负载峰值与分辨率需求权衡。更换 / 并联电阻后，其焊点必须落在 R100 两端的 Kelvin 点上，避免引线电阻污染测量。

**🚫 严禁使用的引脚**：

GPIO18/19 (USB D-/D+)、GPIO20/21 (UART0)、GPIO8 (板载 LED/Strapping)、GPIO9 (BOOT/Strapping)、GPIO2 (Strapping)。

> 注：GPIO8 在本工程中仅驱动 ESP32-C3 Super Mini 板载 LED，用于状态指示；不要将 GPIO8 用于外部传感器、通信总线或其他扩展功能。
> 注：本工程 I2C 与 ALERT 使用 GPIO3 / GPIO4 / GPIO6，三者均为自由 GPIO（非 Strapping、非内置 Flash、非 USB-Serial/JTAG、非 UART0）。其中 GPIO4–7 仅在启用"外部 GPIO-JTAG"时被 JTAG 复用，本工程未启用，故可作普通 I2C / 中断引脚。
> 注：GPIO2 在本工程未使用，仍保留于严禁表；其为 Strapping pin，复位瞬间电平敏感，不建议用于外部扩展。

---

## 4. 运行 PC 中转脚本

`pc_relay.py` 负责接收 ESP32 遥测流、按需启停录制并持久化，同时内置一个 HTTP 控制服务器（默认监听 `127.0.0.1:8765`），供服务器端经 SSH 隧道远程触发采集（见第 5 节）。

### 4.1 一键启动（推荐）

在 CMD 中直接运行批处理脚本，它将自动激活 Conda 环境、建立并自愈反向 SSH 隧道、再启动中转：

```cmd
cd /d C:\Your\Path\To\power-monitor\pc_relay
start_pc_relay.bat
```

`start_pc_relay.bat` 的隧道管理逻辑：先经隧道实际发起 `curl http://127.0.0.1:8765/health` 做**端到端功能性健康检查**（而非仅检查端口是否在监听，以识别半开 / 僵尸隧道）；若不通，则在服务器侧 `fuser -k 8765/tcp` 释放残留端口、清理本机残留的 `ssh.exe`，再重建 `ssh -R 8765:127.0.0.1:8765` 隧道并循环验证至成功。脚本顶部可配置 `SSH_HOST`、`CONTROL_PORT`、`UPLOAD_DEST`、`COMPRESSION` 等变量。

### 4.2 手动启动

确保已激活 Conda 环境，在 CMD 中执行：

```cmd
cd /d C:\Your\Path\To\power-monitor\pc_relay
python pc_relay.py --out-dir ./data --flush-every 1000
```

常用参数：

| 参数 | 默认 | 说明 |
| :--- | :--- | :--- |
| `--esp32-host` | `powermon.local` | 设备 mDNS 域名 |
| `--esp32-ip` | 无 | mDNS 解析失败时直接指定设备 IP |
| `--esp32-port` | `8080` | 设备 UDP 监听端口 |
| `--local-port` | `0`（随机） | 本机 UDP 绑定端口 |
| `--out-dir` | `./data` | trace 落盘目录 |
| `--flush-every` | `1000` | 每接收多少页刷盘一次 |
| `--control-host` / `--control-port` | `127.0.0.1` / `8765` | HTTP 控制服务器监听地址 |
| `--upload-dest` | 空 | 停止录制后自动 `scp` 上传的目标（如 `ai-server:/path/to/data/`） |
| `--upload-timeout` | `600` | 上传超时（秒） |
| `--compression` | `gzip` | 落盘压缩：`gzip`→`.csv.gz`、`xz`→`.csv.xz`、`none`→`.csv` |
| `--compress-level` | `6` | 压缩级别 |
| `--record-on-start` | 关 | 启动即自动开始录制 |

**运行机制**：

*   脚本启动后，通过 mDNS 解析 `powermon.local`，向 ESP32 发送 1 字节 (`0xCC`) 注册包；在收到设备 meta 握手包前，每秒补发一次注册包。
*   收到 meta 后建立会话，开始接收高频数据流；触发 `start` 时设备进入流式传输。
*   发送 `START_STREAM` / `STOP_STREAM` 控制命令前，脚本会自动补发一次注册包，以刷新设备端 60 秒（`REGISTER_TIMEOUT_MS`）会话超时，避免控制命令被静默丢弃。
*   数据按 `--flush-every` 设定的批次定期落盘，写入 `power_trace_<时间戳>_<标签>.<后缀>`。
*   落盘含三层时间戳保护：设备 NTP 未同步时以 PC 时间建立单调偏移；按 capture 窗口拒绝过早 / 过晚样本；页内非单调时间戳按上一有效步长顺延修复。
*   使用 `Ctrl+C` 终止进程时，脚本安全 flush 缓存中的数据。

**mDNS 解析失败处理方案**：

Windows 10/11 原生支持 mDNS/LLMNR。若解析失败，通过参数直接指定 IP 地址（临时应急方案）：

```cmd
python pc_relay.py --esp32-ip <esp32-lan-ip> --out-dir ./data
```

*注：若 Windows 防火墙弹出提示，必须允许 Python 访问专用及公用网络的 UDP 端口。*

---

## 5. 远程控制与端到端联调

PC 中转的 HTTP 控制接口默认只监听本机回环地址。为允许 AI 服务器远程触发采集，`start_pc_relay.bat` 会建立一条**反向 SSH 隧道**，将服务器侧的 `127.0.0.1:8765` 映射到 PC 的 `127.0.0.1:8765`。服务器端脚本因此可直接以 `http://127.0.0.1:8765` 访问 PC 中转。

控制接口提供以下 HTTP 端点：`GET /status`、`GET /health`、`POST /start`、`POST /stop`、`POST /upload`。

### 5.0 PC 端 SSH 配置示例

`start_pc_relay.bat` 中的 `SSH_HOST`（对应本仓库示例中的 `ai-server`）必须是 PC 上 `~/.ssh/config`（Windows 下通常为 `C:\Users\<you>\.ssh\config`）里配置好的一个别名，指向你的 AI 服务器。示例：

```text
Host ai-server
    HostName <your-server-ip-or-domain>
    User <your-username>
    Port <your-ssh-port>
    PubkeyAuthentication yes
    ForwardX11 yes
    ForwardX11Trusted yes
```

> 请将 `<your-server-ip-or-domain>`、`<your-username>`、`<your-ssh-port>` 替换为你自己的服务器信息；**切勿将真实 IP、端口、用户名提交到公开仓库**。`ForwardX11` 与本项目的数据链路无关（仅在你需要转发图形界面工具时有用），可按需保留或删除。建议使用密钥登录（`PubkeyAuthentication yes` + 已配置的公钥），避免脚本中出现密码。

配置完成后，`start_pc_relay.bat` 会以该别名自动建立/自愈反向隧道（`ssh -R 8765:127.0.0.1:8765 ai-server`），服务器端只需访问 `http://127.0.0.1:8765` 即可，无需知道 PC 的真实公网地址。

### 5.0.1 配置项速查表：SSH 别名与目录到底在哪里被用到

为避免"改了一个地方、另一个地方忘了改"，下表列出仓库里**所有**引用 SSH 别名 / 目录路径的位置，以及它们之间的对应关系：

| 变量 | 定义位置 | 默认值 | 被谁使用 / 用途 |
| :--- | :--- | :--- | :--- |
| `SSH_HOST` | `pc_relay/start_pc_relay.bat` 第 16 行 | `ai-server`（需与你 `~/.ssh/config` 中的 `Host` 别名一致） | 该 `.bat` 内所有 `ssh ... %SSH_HOST% "..."` 调用（健康检查、`fuser -k` 清理残留端口、`-N -R` 建立反向隧道、失败时打印的手动排查命令），共 6 处引用，见脚本 48/63/76/84/96/97 行。 |
| `CONTROL_PORT` | 同上，第 13 行 | `8765` | 1) 反向隧道 `-R %CONTROL_PORT%:127.0.0.1:%CONTROL_PORT%`；2) 传给 `pc_relay.py` 的 `--control-port` 参数；3) 服务器端 `remote_control.py` / `test_capture.py` 的 `--control-url` 默认值 `http://127.0.0.1:8765` 必须与此端口一致，改一处需同步改另一处。 |
| `UPLOAD_DEST` | 同上，第 14 行 | `ai-server:/path/to/esp32_power_mon/server_analysis/data/`（示例，**需替换为你自己的服务器别名 + 真实目录**） | 作为 `pc_relay.py --upload-dest` 参数值；停止录制并触发上传时，`pc_relay.py` 内部执行 `scp <本地trace文件> %UPLOAD_DEST%`，把文件传到服务器上这个目录。**冒号前的别名必须与 `SSH_HOST` 指向同一台服务器**（可以是同一个别名，也可以是另一个专门配置了 scp 权限的别名），**冒号后的路径必须与下面 `--server-data-dir` 指向同一个目录**，否则服务器端分析脚本会找不到刚上传的文件。 |
| `ESP32_HOST` | 同上，第 9 行 | `powermon.local` | 传给 `pc_relay.py --esp32-host`；用于 mDNS 发现设备，无需改动，除非你在固件 `project_config.h` 里改了 `MDNS_HOSTNAME`。 |
| `OUT_DIR` | 同上，第 8 行 | `%SCRIPT_DIR%data`（即 `pc_relay/data/`） | 传给 `pc_relay.py --out-dir`；PC 本机保存原始 trace 的目录，纯本地路径，与服务器无关。 |
| `--server-data-dir` | `server_analysis/test_capture.py` 命令行参数 | `/data/power_analysis`（示例） | 服务器端脚本据此查找 `pc_relay.py` 上传上来的 trace 文件（`power_trace_*.csv*`）。**必须等于 `UPLOAD_DEST` 冒号后的路径**，两者是同一目录在"发送方"和"接收方"两端的写法。 |
| `--control-url` | `server_analysis/remote_control.py` / `test_capture.py` 命令行参数 | `http://127.0.0.1:8765` | 服务器通过本地环回地址访问 PC 中转的 HTTP 控制接口——之所以能通，是因为 `SSH_HOST` 建立的反向隧道已经把服务器的 `127.0.0.1:8765` 映射到了 PC 的 `127.0.0.1:8765`；这个 URL 本身**不包含**任何 PC 的真实地址。 |

**改动清单（当你切换到自己的服务器时）**：

1. 在 PC 的 `~/.ssh/config` 里新增 `Host ai-server`（或你喜欢的别名）条目，见 5.0 节。
2. `pc_relay/start_pc_relay.bat` 里把 `SSH_HOST` 改成同一个别名（如果你用了别的别名名字）。
3. `UPLOAD_DEST` 里冒号前的别名同样改成这个别名，冒号后的路径改成服务器上你想存 trace 的真实目录。
4. `server_analysis/test_capture.py` 调用时的 `--server-data-dir` 改成与第 3 步相同的目录。
5. 如果你改了 `CONTROL_PORT`（默认 8765），需要同时改 `remote_control.py` / `test_capture.py` 的 `--control-url` 里的端口号。

仓库里除上表外，**不存在**任何硬编码的真实 IP、真实用户名或真实域名；所有涉及网络地址的字段均通过上述变量/命令行参数注入，且默认值均为占位符或本地回环地址（`127.0.0.1`）。

### 5.1 远程控制客户端 `remote_control.py`

在服务器端（已激活 Python 环境）执行：

```bash
cd server_analysis

# 隧道健康检查（5s 短超时，快速失败）
python3 remote_control.py health

# 查询中转状态（录制状态、样本数、meta、ESP32 地址等）
python3 remote_control.py status

# 手动启停录制
python3 remote_control.py start --label run1
python3 remote_control.py stop

# 上传最新 trace
python3 remote_control.py upload --path <file>

# 一键采集：health → start → 等待 → stop →（可选）upload
python3 remote_control.py capture --duration 10 --label run1 --upload
```

`--control-url` 默认 `http://127.0.0.1:8765`。当请求超时或连接被拒时，客户端会在错误信息中附带 SSH 隧道排障提示。

### 5.2 端到端联调 `test_capture.py`

`test_capture.py` 串联完整链路：`health → status → start → sleep → stop → upload → analyze`，并在采集结束后就地调用 `analyze_on_server.py` 分析最新 trace：

```bash
python3 test_capture.py \
    --duration 10 \
    --label test \
    --server-data-dir /path/to/esp32_power_mon/server_analysis/data \
    --out-dir ./results
```

脚本会在 `--server-data-dir` 下自动生成 capture 起止事件文件（JSON），用作分阶段能耗分析的事件标记；若已有事件日志，可用 `--events` 指定。常用参数：`--control-url`、`--duration`、`--label`、`--no-upload`、`--http-timeout`、`--health-timeout`。

---

## 6. 数据传输至 AI 服务器

数据有两种落地方式：

```bash
# 方式 A：离线批量同步（推荐，数据完整性高）
scp pc_relay/data/*.csv.gz user@ai-server:/data/power_analysis/

# 方式 B：增量同步
rsync -avz --progress pc_relay/data/ user@ai-server:/data/power_analysis/
```

也可让 PC 中转在每次停止录制后**自动上传**：在 `start_pc_relay.bat` 中设置 `UPLOAD_DEST`（或手动启动时传 `--upload-dest`），并在 `start` 时携带 `upload_on_stop`；或对已生成文件执行 `remote_control.py upload --path <file>`。

同步数据时，将移动端或车机端记录的 AI 事件日志一并上传至服务器同目录下。事件日志支持 CSV 或 JSON：时间戳列可名为 `timestamp_us` / `timestamp` / `time` / `t`，标签列可名为 `label` / `phase` / `event` / `name`；`test_capture.py` 默认生成 JSON 格式。

---

## 7. 服务器端分析

在服务器端激活相应的 Python 环境后，执行分析脚本：

```bash
cd server_analysis
python3 analyze_on_server.py /data/power_analysis \
    --events /data/power_analysis/model_events.csv \
    --out-dir ./results
```

若当前没有 AI 事件日志，`--events` 可省略；脚本会自动跳过分阶段能耗计算，仅输出全局统计、采样诊断与完整数据，不影响其余产物的生成。

常用参数：

| 参数 | 默认 | 说明 |
| :--- | :--- | :--- |
| `input` | 必填 | trace 文件或目录（支持 `.csv` / `.csv.gz` / `.csv.xz`） |
| `--events` | 无 | 事件日志（CSV 或 JSON） |
| `--out-dir` | `./results` | 产物输出目录 |
| `--expected-fs` | 自动 | 期望采样率（Hz），用于 overrun 判定 |
| `--overrun-threshold-ms` | 1.5×周期 | dt 超过此值计为 overrun / 丢样间隙 |
| `--plot-max-gap-ms` | 自动 | 绘图断线阈值 |
| `--start-us` / `--end-us` / `--capture-window-s` | 0 | 显式 capture 窗口，用于剔除陈旧样本 |
| `--session` | `latest` | 会话选择：`latest` / `longest` / `all` / 会话序号 |
| `--session-gap-ms` | `1000` | 切分会话的时间空窗阈值 |
| `--no-filter` | 关 | 关闭趋势滤波叠加，仅绘原始波形 |
| `--filter-window-s` | `0.05` | 中值滤波窗口（秒），平滑窗口取其一半；越大趋势越平滑 |

**趋势滤波**：针对本场景密集单向脉冲毛刺，脚本对 V / I / P 各通道施加"中值 + 移动平均"串联滤波（零相位、`center=True`），在图中以加粗趋势线叠加于淡化的原始波形之上，并追加 `*_filt` 列至 `trace_data.csv`。滤波仅服务于可视化与附加列，**不进入** `phase_summary` / `sampling_summary` 统计，原有指标保持不变。

**输出产物**（均写入 `--out-dir` 指定目录，默认 `./results`）：

| 文件 | 内容 |
| :--- | :--- |
| `trace_data.csv` | 完整逐样本数据：`timestamp`、`timestamp_us`、`voltage_mv`、`voltage_v`、`current_ua`、`current_ma`、`power_mw`、`power_uw`、`rel_time_s`；启用滤波时追加 `voltage_v_filt`、`current_ma_filt`、`power_mw_filt`。 |
| `phase_summary.csv` | 各事件阶段的平均电压/电流/功率、峰值功率 (mW)、持续时间 (ms) 及积分能耗 (mJ)；仅当事件日志有效时生成。 |
| `sampling_summary.csv` | 采样率诊断：样本数、时长、dt 均值/中位/p99、fs 均值/中位、overrun 间隙数、估算丢样数、时间戳修复数等。 |
| `power_profile.png` | 电压/电流/功率三联堆叠图，共享时间轴；主 X 轴为相对时间，顶部 X 轴为绝对 UTC 时间，叠加事件窗口高亮与（可选）滤波趋势线。 |

全部绘图使用 Matplotlib 的 `Agg` 无界面后端，适配纯 SSH 终端环境，无需 X11 或 Jupyter。

---

## 8. 关键协议与设计要点

*   **物理量换算**：基于 100 mΩ 采样电阻，电压 LSB = 1.25 mV，电流 LSB = 25 µA；电压 / 电流 / 功率量程见 3.2 节。
*   **电流量程饱和**：INA226 shunt 量程固定 ±81.92 mV，@100 mΩ 电流量程为 ±819.2 mA；超限后读数饱和钳位于 ±819175 µA。扩展量程须减小采样电阻（见 3.2 节）。
*   **线上样本编码**：`PowerSample_t` 为 10 字节 packed 结构（little-endian），字段依次为 `voltage_mv`(uint16) + `current_ua`(int32) + `reserved`(int16，置 0) + `delta_time_10us`(uint16)。`current_ua` 采用 int32 以容纳超过 ±32.767 mA 的电流（数字量程 ±2.147 A，物理量程仍受 shunt 限制为 ±819.2 mA）。PC 侧 `struct` 格式串为 `<HihH`，二者宽度与顺序必须严格一致。
*   **时间戳编码**：`sample_timestamp_us = base_abs_time_us + delta_time_10us × 10`，`delta_time_10us` 为页内偏移而非累积差分。
*   **meta 握手**：注册或流式启动后，设备回复 JSON meta，含 `fs_hz`、`v_lsb`、`i_lsb`、`i_type:"int32"`、`shunt_mohm:100`、`sample_bytes:10`、`session_id`、`next_page` 等，供 PC 侧对齐解码与会话同步。
*   **UDP 报文结构**：19 字节报头 (`<BIHQI`：Magic, Page ID, Sample Count, Base Abs Time, Drop Count) + N×10 字节样本数据。默认 100 样本/包，总长约 1019 字节，严格控制在 MTU 限制内以避免分片。
*   **连接自愈机制**：PC 端为主动发起方，ESP32 为被动监听方。任一端重启或 IP 变更，均通过注册心跳与重传机制自动恢复会话，无需重新烧录固件。
*   **可靠传输控制**：RTO (Retransmission TimeOut) 初始值为 200 ms（`RTO_INITIAL_MS`），下限 50 ms（`RTO_MIN_MS`），超时后呈指数级退避，上限 1000 ms（`RTO_MAX_MS`）；基于 SRTT / RTTVAR 自适应估计（Jacobson 算法）；支持服务端发送 NACK 请求重传特定 Page ID。
*   **环形缓冲区策略**：采用 Write/Unacked/Read 三指针设计，内部 16 字节/样本，容量约 100 KB（6400 样本）。仅当网络长时间中断（>2s 未收到 ACK）导致 Unacked 区域溢出时，执行丢样操作并记录 Drop Count，确保固件主循环不被阻塞。
*   **数据压缩策略**：差分编码后的二进制数据熵接近极限，Heatshrink 压缩率仅为 5–15%。ESP32-C3 单核 160MHz 的算力限制下，压缩操作占用 10–20% CPU 资源，引发 Wi-Fi 中断处理延迟及丢包，故设备端不引入压缩；落盘压缩（gzip/xz）由 PC 中转在主机侧完成。
*   **重新配网策略**：设备在连续认证失败或长时间找不到 AP 后自动重新进入 SmartConfig。旧凭证不会被自动擦除；新凭证仅在成功获得 IP 后写入 NVS。

---

## 9. 故障排查速查表

| 异常现象 | 潜在原因 | 处理方案 |
| :--- | :--- | :--- |
| 固件日志持续打印 `SmartConfig started` | 手机 App 未连接 2.4GHz 频段，或密码输入有误。 | 确认路由器 2.4GHz 频段已开启，重新使用 ESP-TOUCH 执行配网。 |
| 设备自动进入 SmartConfig（`Re-enter SmartConfig (...)`） | 原 Wi-Fi 密码失效、路由器更换，或 AP 长时间不可见。 | 若原网络仍有效，重启设备可继续使用旧凭证；若需换网，使用 ESP-TOUCH 重新配网。 |
| ESP-TOUCH 输入错误新密码后设备无法联网 | 新凭证未成功获得 IP，不会写入 NVS。 | 重新执行 ESP-TOUCH；设备重启后仍会回退到原凭证。 |
| LED 快速闪烁但手机无法完成配网 | 设备处于 SmartConfig，但手机未连接 2.4GHz 频段，或 ESP-TOUCH 参数错误。 | 确认手机连接 2.4GHz Wi-Fi，重新广播配网。 |
| LED 显示 ERROR，但 Wi-Fi 已连接 | INA226 未检测到或 I2C 通信异常。 | 参阅第 3 节核对清单，检查 SDA/SCL/ALERT 接线、共地及上拉电阻。 |
| LED 常亮但 PC 脚本无数据 | PC 已发起流式传输但数据链路异常，或防火墙拦截 UDP 端口。 | 检查 `pc_relay.py` 日志、UDP 8080 端口及 Windows 防火墙规则。 |
| **电流读数恒为 ±819175 µA 不变** | **负载电流超过 ±819.2 mA，INA226 shunt 寄存器饱和钳位**（@100 mΩ）。 | 见 3.2 节：减小采样电阻以扩展量程，并同步修改 `to_ua()` 系数与 meta 的 `i_lsb` / `shunt_mohm`。先用万用表测 R100 两端压差确认是否真超量程。 |
| **电流读数为负但幅值合理** | INA226 的 `IN+` / `IN-` 相对电流方向接反，shunt 电压极性相反。 | 交换模块 `IN+` 与 `IN-` 两根线使电流方向为 `IN+ → R100 → IN- → 负载`；或在固件 `to_ua()` 取反（须注释说明，硬件改正后移除）。 |
| **开始流式传输后设备掉线 / 数据断流 / 重启** | **自供电（拓扑 A/B）下板载 LDO 供电不足**，UDP 发射尖峰拉低 3.3V。 | 改用拓扑 C 独立供电；或见 3.1 节"缓解措施"加大电源裕量、增加储能电容。 |
| **服务器端远程控制 `timed out` / 连接被拒** | **反向 SSH 隧道半开或从未建立**（端口在监听但转发已死）。 | 在 PC 重跑 `start_pc_relay.bat`（会自动功能性探测并重建隧道）；或在服务器侧 `fuser -k 8765/tcp` 后重跑。可用 `remote_control.py health` 验证。 |
| 400 kHz 下 INA226 偶发读取失败 / Manufacturer ID 读不到 | I2C 总线边沿质量不足：上拉偏弱、SDA/SCL 上误接对地电容、走线过长或共地不良。 | 确认 SDA/SCL 各 2.2kΩ 上拉至 3.3V；若模块 SDA/SCL 旁贴片为对地电容，移除或减小；缩短走线、加强共地；仍不稳则将 `project_config.h` 中 `I2C_MASTER_FREQ_HZ` 由 400000 降至 100000 验证连通性。 |
| 日志提示 `I2C read failed - INA226 not responding` | I2C 总线接线错误、未共地或缺少上拉电阻。 | 参阅第 3 节核对清单。驱动层具备自动重试机制，修复硬件后无需重启设备。 |
| 心跳 `ov` / `miss` / `qhwm` 持续上升 | 采样链路真实丢样：I2C 服务耗时侵入下一采样窗口。 | 检查 I2C 边沿质量（见上）；降低 `I2C_MASTER_FREQ_HZ`；排查是否有高优先级任务长期抢占。 |
| PC 脚本停滞于注册、无法建立会话 | mDNS 解析失败，或 Windows 防火墙拦截 UDP 8080 端口。 | 检查防火墙出入站规则；或使用 `--esp32-ip` 参数强制指定 IP 地址。 |
| 设备日志停滞于 `Listen :8080` 后无流式传输 | PC 脚本未启动 / 未触发 start，或注册包被局域网隔离（如跨 VLAN/AP 隔离）。 | 确认 `pc_relay.py` 正在运行并已 `start`；确保 PC 与 ESP32 处于同一二层广播域。 |
| `phase_summary.csv` 数据为空 | 事件日志时间戳与设备 NTP 时间未对齐，或事件窗口与 trace 无交集。 | 确认多端时间同步（NTP 成功标志：`NTP synced`），统一使用 UTC 时间戳；检查 `--start-us` / `--capture-window-s` 是否覆盖事件区间。 |
| 串口频繁打印 `RTO p=... rto=...` 重传日志 | Wi-Fi 信号衰减严重，或 PC 端 ACK 回复延迟。 | 缩短设备与 AP 的物理距离；检查 PC 端是否存在 UDP 端口资源竞争。 |
| 烧录时终端卡死在 `Connecting...` | 开发板缺少自动下载电路（精简版克隆板常见）。 | 参阅第 2.3 节，手动按住 BOOT 键并短按 RST 键进入下载模式。 |
| 启动初期出现 `STA disconnected: reason=15` 或 `reason=4`，随后自动 `connected` | 启动期 Wi-Fi 四次握手 / 关联的瞬态抖动（信号波动、AP 瞬时繁忙）。常见 reason：`2` = AUTH_EXPIRE、`4` = ASSOC_EXPIRE、`15` = 4WAY_HANDSHAKE_TIMEOUT（完整定义见 ESP-IDF `esp_wifi_types.h` 中的 `wifi_err_reason_t`）。 | 属正常自愈，无需处理；确认后续出现 `connected with <SSID>` 与 `Got IP` 即可。仅当连续失败达 `WIFI_AUTH_FAIL_MAX` 或长时间无 AP 时才触发自动重新配网（见 2.4）。 |
| `W spi_flash: Detected size(4096k) larger than the size in the binary image header(2048k)...` | 板载 Flash 实际容量（如 4MB）大于固件镜像头声明容量（2MB），ESP-IDF 按镜像头容量使用。 | 无害，可忽略。若需启用全部 Flash 容量，于 `idf.py menuconfig` → `Serial flash config` → `Flash size` 调整为实际容量后重新编译。 |
| `W i2c: This driver is an old driver, please migrate your application code to adapt driver/i2c_master.h` | ESP-IDF v5.x 对旧版 I2C 驱动（`driver/i2c.h`）的弃用提示。 | 无害，功能正常，可忽略；后续版本可迁移至 `driver/i2c_master.h` 新 API。 |

