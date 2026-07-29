# ESP32-C3 On-Device Power Monitor for Edge AI Benchmarking

> 📄 Companion article published in **Towards AI**: [*The Sub-$3 Power Meter: Measuring Edge AI Energy Consumption Without an SMU*](https://medium.com/towards-artificial-intelligence/the-sub-3-power-meter-measuring-edge-ai-energy-consumption-without-an-smu-c3a24ca4069a)
>
> 中文版说明见 [`README.md`](README.md).

An end-to-end power-analysis platform built around an **ESP32-C3 Super Mini** (≈$2) and an **INA226** current/voltage sensor (≈$1). The device samples strictly on every conversion-ready interrupt (~862 Hz), streams over a custom reliable-UDP protocol (ACK/NACK/RTO, à la a miniature TCP) to a PC relay that persists raw traces, and a server-side pipeline renders visualization and per-phase energy integration (mJ) — all with zero manual cable-swapping per iteration, at roughly 1/3000th the cost of a commercial power analyzer.

```text
┌─────────────┐   UDP (ACK/NACK/RTO)   ┌─────────────┐   SSH reverse tunnel   ┌─────────────┐
│  ESP32-C3   │ ──────────────────────▶ │  PC Relay   │ ◀───────────────────── │  AI Server  │
│  + INA226   │   ~862 Hz, 10 B/sample  │  persist+HTTP│   remote-triggered     │  analyze    │
└─────────────┘                         └─────────────┘                         └─────────────┘
```

---

## Repository layout

```text
power-monitor/
├── firmware/                 # ESP-IDF C project, flashed to the ESP32-C3
│   ├── CMakeLists.txt
│   ├── sdkconfig.defaults
│   └── main/
│       ├── project_config.h  # pins, protocol constants, sensor range
│       ├── app_main.c        # entry point + heartbeat (live sample rate + overrun stats)
│       ├── wifi_time.c       # SmartConfig + NVS + SNTP + mDNS
│       ├── ina226_driver.c   # I2C driver + conversion-ready ISR + sampling task
│       ├── ring_buffer.c     # ~100 KB triple-pointer ring buffer (16 B/sample internal)
│       ├── udp_transport.c   # reliable UDP transport (ACK/NACK/RTO) + meta handshake
│       └── led_status.c      # status LED task
├── pc_relay/
│   ├── pc_relay.py           # UDP receiver + persistence + HTTP control server
│   ├── start_pc_relay.bat    # one-shot launcher: conda env + SSH-tunnel self-heal
│   └── requirements.txt      # standard library only
├── server_analysis/
│   ├── analyze_on_server.py  # V/I/P visualization + trend filtering + sampling diagnostics
│   ├── remote_control.py     # drives pc_relay.py over the SSH tunnel
│   ├── test_capture.py       # one-command end-to-end capture + analysis
│   └── requirements.txt
└── docs/images/              # wiring diagram, bench photo, sample output
```

---

## Why this instead of a $10–25k power analyzer

Evaluating *macroscopic* energy-per-inference for an edge AI model — CPU vs. NPU, INT8 vs. FP16, before/after pruning — doesn't need microsecond power-integrity tooling. It needs a stable, sufficiently-resolved current/voltage log over a 50–500 ms inference window, integrated into an energy number. Industry-standard bench gear (Qoitech Otii, Monsoon HVPM, Joulescope) targets chip-level power-rail transients at up to MS/s sampling — excellent instruments, and overkill for this job.

This project samples at ~862 Hz with 25 µA current resolution — enough to resolve a standby-to-inference power step and integrate total energy over a single inference window with the same trapezoidal approach used by commercial loggers. For an individual developer or a small team that needs to A/B model optimizations weekly rather than justify a five-figure capital purchase, that difference is often the difference between measuring at all and not.

This is not a substitute for chip-level power-integrity analysis — if you need nanosecond-scale rail transients, use the professional gear. It is a substitute for *not measuring anything* because the professional gear is out of reach.

---

## 1. Toolchain setup

### 1.1 ESP-IDF (Windows CMD)

Requires **ESP-IDF v5.3+** (developed against v5.5) — native ESP-IDF APIs only, no Arduino framework. Install [Git](https://git-scm.com/download/win) and [Python 3.10+](https://www.python.org/downloads/) first (check *Add Python to PATH*), then:

```cmd
mkdir C:\esp && cd /d C:\esp
git clone -b v5.5 --recursive https://github.com/espressif/esp-idf.git
cd esp-idf
install.bat esp32c3
export.bat          :: affects only the current CMD window — re-run in every new terminal
```

### 1.2 Python environment (Conda)

```cmd
cd /d C:\Your\Path\To\power-monitor
conda create -n pmon python=3.10 -y
conda activate pmon
python -m pip install --upgrade pip
pip install -r pc_relay\requirements.txt
pip install -r server_analysis\requirements.txt
```

### 1.3 Serial driver

The ESP32-C3 Super Mini uses native USB-Serial/JTAG, recognized driver-free on Windows 11. For boards with an external USB-UART bridge, install the [Silicon Labs CP210x VCP driver](https://www.silabs.com/developer-tools/usb-to-uart-bridge-vcp-drivers).

---

## 2. Build and flash

The device runs as a UDP server, listening on `ESP32_LISTEN_PORT` (default 8080) and advertising itself via mDNS as `powermon.local`, so the PC relay discovers it by name — no hardcoded IPs, and DHCP re-leases don't break the pipeline. Change hostname/port in `firmware/main/project_config.h`.

```cmd
cd /d C:\esp\esp-idf && call export.bat
cd /d C:\Your\Path\To\power-monitor\firmware
idf.py add-dependency "espressif/mdns^1.3.0"
idf.py set-target esp32c3
if exist build rmdir /s /q build
idf.py build
idf.py -p COM4 flash monitor    :: replace COM4 with your actual port
```

> On boards without an auto-download circuit: hold **BOOT**, tap **RST**, release **BOOT** before flashing.

### First-boot provisioning (SmartConfig / ESP-TOUCH)

First boot has no stored Wi-Fi credentials and enters **SmartConfig** automatically. Install the [ESP-TOUCH Android app](https://github.com/EspressifApp/EsptouchForAndroid/releases), connect your phone to a 2.4 GHz network, and provision. Credentials persist in NVS; the device re-enters SmartConfig automatically after repeated auth failures (×3) or a long AP-not-found timeout (~2 min), **without erasing the previous credentials** — new credentials are written to NVS only after a successful IP lease.

### Healthy boot prints

```text
WIFI: NTP synced: base_us=...
WIFI: mDNS: powermon.local :8080
INA226: OK mfg=0x5449 die=0x2260 cfg=0x40DF rd=0x40DF expected_period=1160us fs~862Hz
UDP: Listen :8080 (powermon.local)
```

### LED status (onboard GPIO8)

| State | LED | Meaning |
|:---|:---|:---|
| `BOOTING` | slow blink | initializing |
| `SMARTCONFIG` | fast blink | awaiting provisioning |
| `CONNECTING` | medium blink | connecting to saved Wi-Fi |
| `WAITING_RELAY` | intermittent | online, awaiting PC trigger |
| `RUNNING` | solid | streaming |
| `ERROR` | rapid blink | INA226 / I2C fault |

### Heartbeat (every 2 s, two lines)

```text
I MAIN: hb wifi=1 ntp=1 drop=0 sens=1 strm=0 fs=0 Hz
I MAIN: ina ov=0 miss=0 isrdrop=0 i2cerr=0 maxsvc=1053us qhwm=2
```

| Field | Meaning |
|:---|:---|
| `wifi` / `ntp` / `sens` / `strm` | Wi-Fi / NTP / sensor / streaming state (1/0) |
| `drop` | cumulative ring-buffer drops |
| `fs` | measured sample rate over the last 2 s (Hz) |
| `ov` / `miss` / `isrdrop` / `i2cerr` | overrun / missed edges / ISR drops / I2C errors |
| `maxsvc` / `qhwm` | peak per-sample service time / ISR queue high-water mark |

---

## 3. Wiring

SDA on GPIO4, SCL on GPIO3 (both strap-free), ALERT on GPIO6.

![ESP32-C3 Super Mini to INA226 wiring](docs/images/wiring_esp32c3_ina226.png)

| ESP32-C3 Super Mini | CJMCU-226 (INA226) | Notes |
|:---|:---|:---|
| 3.3V | VCC | shared logic domain; pull-ups reference 3.3 V here |
| GND | GND | common ground with the load |
| GPIO4 | SDA | 2.2 kΩ pull-up to 3.3 V |
| GPIO3 | SCL | 2.2 kΩ pull-up to 3.3 V |
| GPIO6 | ALERT | open-drain, internal pull-up on the ESP32 side |
| — | A0/A1 → GND | sets I2C address to 0x40 |
| *(never a GPIO)* | IN+ / IN- / VBUS | high-side measurement input — see power topologies |

> ⚠️ **Never wire the high-side pins (`IN+`/`IN-`/`VBUS`) to any ESP32 GPIO.** Never solder the two boards pin-to-pin in a full row — connect each wire by name.

### Power topologies

The INA226's high-voltage measurement side is electrically independent from its 3.3 V logic supply:

- **Topology A — self-powered from a 5 V load**: the external 5 V rail feeds the ESP32's `5V` pad and is jumpered to `IN+`. Safe only when the 5 V source has ample headroom (≥1 A) and the load draws little.
- **Topology B — high-voltage load (e.g. 12 V)**: never tie >5 V directly to the `5V` pad. Insert an LDO/DC-DC step-down between the load's `IN+` node and the `5V` pad; the INA226 high side itself tolerates up to 36 V.
- **Topology C — independent supply ⭐ (recommended)**: the ESP32 and INA226 logic are powered from a separate, adequately-rated supply; `IN+` only connects to the load under test, with no jumper back to the `5V` pad. Grounds are still tied together everywhere.

**Why independent power matters:** Wi-Fi transmit bursts (especially UDP start/burst) draw current spikes of several hundred mA. The on-board LDO has limited headroom; if the measured load shares that supply (A/B) and draws non-trivial current, the spike can sag the 3.3 V rail enough to disconnect Wi-Fi, corrupt I2C reads, or trigger a brownout — typically visible as *"works at idle, drops the moment streaming starts."* For sustained, reliable capture, prefer Topology C.

### Shunt resistor and range

The bundled CJMCU-226 ships a 100 mΩ shunt (`R100`); the INA226 shunt-voltage range is fixed at ±81.92 mV in hardware:

| Quantity | LSB | Range |
|:---|:---|:---|
| Bus voltage | 1.25 mV | 0 ~ 40.95 V |
| Current | 25 µA | **±819.2 mA** (@100 mΩ) |
| Power | — | V × I (computed on PC/server) |

Loads beyond ±819.2 mA saturate the reading at a constant ±819175 µA — a hardware range-clip, not a software bug. To measure larger loads, swap in a smaller shunt and update the scale factor and metadata fields in firmware (full resistor/range table in the Chinese README §3.2):

| Shunt | Current range | Current LSB |
|:---|:---|:---|
| 100 mΩ (stock) | ±819 mA | 25 µA |
| 50 mΩ | ±1.64 A | 50 µA |
| 20 mΩ | ±4.10 A | 125 µA |
| 10 mΩ | ±8.19 A | 250 µA |

**Never use:** GPIO18/19 (USB D-/D+), GPIO20/21 (UART0), GPIO8 (status LED), GPIO9 (BOOT), GPIO2 (strapping).

---

## 4. Running the PC relay

### One-shot launch (recommended)

```cmd
cd /d C:\Your\Path\To\power-monitor\pc_relay
start_pc_relay.bat
```

Automatically activates the Conda environment, builds and self-heals the reverse SSH tunnel (end-to-end functional health check, not just port-listening), then starts the relay.

### Manual launch

```cmd
python pc_relay.py --out-dir ./data --flush-every 1000
```

| Argument | Default | Description |
|:---|:---|:---|
| `--esp32-host` | `powermon.local` | device mDNS name |
| `--esp32-ip` | — | override IP if mDNS fails |
| `--esp32-port` | `8080` | device UDP port |
| `--local-port` | `0` (random) | local UDP bind port |
| `--out-dir` | `./data` | trace output directory |
| `--flush-every` | `1000` | flush every N pages |
| `--control-port` | `8765` | HTTP control port |
| `--upload-dest` | — | auto `scp` target on stop |
| `--compression` | `gzip` | on-disk compression (`gzip`/`xz`/`none`) |
| `--record-on-start` | off | begin recording on launch |
| `--ssh-tunnel-host` | — | SSH tunnel host alias (e.g. `AI`) |

**How it works:** on start the relay resolves `powermon.local` and sends a 1-byte (`0xCC`) register packet, retrying every second until the device meta handshake arrives. Before each `START/STOP_STREAM` it re-sends a register packet to refresh the device-side 60 s session timeout. Traces are written as `power_trace_<timestamp>_<label>.<ext>` with three layers of timestamp protection (monotonic offset when NTP is unsynced, capture-window rejection, in-page non-monotonic repair). `Ctrl+C` flushes safely.

---

## 5. Remote control and end-to-end capture

The relay's HTTP control endpoint listens on `127.0.0.1:8765`. `start_pc_relay.bat` builds a reverse SSH tunnel (`ssh -R 8765:127.0.0.1:8765 <SSH_HOST>`) so the server can trigger captures via `http://127.0.0.1:8765`.

### SSH config (one-time)

Add an alias to the PC's `~/.ssh/config`:

```text
Host ai-server
    HostName <your-server-ip>
    User <your-username>
    Port <your-ssh-port>
    PubkeyAuthentication yes
```

> Never commit real IPs, ports, or usernames to a public repo. Key-based login is strongly recommended.

### Control endpoints

| Method | Path | Purpose |
|:---|:---|:---|
| GET | `/status` | recording state, sample count, meta, etc. |
| GET | `/health` | tunnel health check |
| POST | `/start` | start recording (`{"label":"...", "upload_on_stop":bool}`) |
| POST | `/stop` | stop recording |
| POST | `/upload` | upload a specific / latest trace |

### Remote control client

```bash
cd server_analysis
python3 remote_control.py health                          # tunnel health check
python3 remote_control.py status                          # query status
python3 remote_control.py start --label run1              # start recording
python3 remote_control.py stop                            # stop recording
python3 remote_control.py capture --duration 10 --upload  # one-shot capture + upload
```

### End-to-end capture

```bash
python3 test_capture.py \
    --duration 10 --label test \
    --server-data-dir /path/to/server_analysis/data \
    --out-dir ./results
```

Chains the full path: `health → status → start → sleep → stop → upload → analyze`, auto-generating capture event markers and analyzing in place.

### Configuration cross-reference

| Variable | Defined in | Must match |
|:---|:---|:---|
| `SSH_HOST` | `start_pc_relay.bat` | the `Host` alias in `~/.ssh/config` |
| `CONTROL_PORT` | `start_pc_relay.bat` | the port in `remote_control.py` / `test_capture.py` `--control-url` |
| path after the colon in `UPLOAD_DEST` | `start_pc_relay.bat` | `test_capture.py` `--server-data-dir` |

---

## 6. Data transfer

```bash
# Offline batch sync
scp pc_relay/data/*.csv.gz user@ai-server:/data/power_analysis/

# Incremental sync
rsync -avz --progress pc_relay/data/ user@ai-server:/data/power_analysis/
```

Or set `upload_on_stop` at `start` time for automatic upload on stop. Event logs (CSV/JSON) should be uploaded to the same directory.

---

## 7. Server-side analysis

```bash
cd server_analysis
python3 analyze_on_server.py /data/power_analysis \
    --events /data/power_analysis/model_events.csv \
    --out-dir ./results
```

`--events` may be omitted; the script then skips per-phase energy computation and still emits global statistics, sampling diagnostics, and full data.

| Argument | Default | Description |
|:---|:---|:---|
| `input` | required | trace file or directory (`.csv`/`.csv.gz`/`.csv.xz`) |
| `--events` | — | event log (CSV or JSON) |
| `--out-dir` | `./results` | output directory |
| `--expected-fs` | auto | expected sample rate (Hz) |
| `--session` | `latest` | `latest` / `longest` / `all` / index |
| `--no-filter` | off | disable trend-filter overlay |
| `--filter-window-s` | `0.05` | median-filter window (seconds) |

### Outputs

| File | Contents |
|:---|:---|
| `trace_data.csv` | per-sample V/I/P with timestamps; `*_filt` columns when filtering is on |
| `phase_summary.csv` | mean/peak power, duration, integrated energy (mJ) per phase |
| `sampling_summary.csv` | sample-rate diagnostics: dt stats, overrun gaps, estimated drops |
| `power_profile.png` | stacked V/I/P plot, relative + absolute UTC axes, event windows highlighted |

Trend filtering (median + moving-average cascade, zero-phase) serves visualization and the appended columns only — it never enters the statistics. All plotting uses Matplotlib's headless `Agg` backend; no X11 or Jupyter required.

---

## 8. Protocol notes

| Item | Specification |
|:---|:---|
| Wire sample format | 10-byte packed LE: `voltage_mv`(u16) + `current_ua`(i32) + `reserved`(i16) + `delta_time_10us`(u16) |
| Timestamping | `sample_us = base_abs_time_us + delta_time_10us × 10` (in-page offset, not cumulative), frozen against NTP re-sync during a capture |
| UDP framing | 19-byte header (`<BIHQI`) + N×10 B samples, default 100 samples/packet (~1019 B, no fragmentation) |
| meta handshake | JSON: `fs_hz`, `v_lsb`, `i_lsb`, `i_type:"int32"`, `shunt_mohm:100`, `session_id`, `next_page` |
| Reliability | RTO starts at 200 ms, adapts via Jacobson SRTT/RTTVAR, backs off exponentially to a 1 s cap; server may NACK specific pages |
| Ring buffer | triple-pointer (write/unacked/read), ~100 KB; drops only if the network is down >2 s, always logging the drop count |
| Connection self-heal | PC initiates, ESP32 listens; either side restarting or re-leasing its IP recovers automatically |
| Compression | none on-device (differential-encoded telemetry is near-incompressible and CPU is scarce); gzip/xz at rest on the PC relay |

---

## 9. Troubleshooting

The full troubleshooting table (Wi-Fi reconnection reason codes, INA226 saturation, SSH tunnel recovery, I2C edge quality, etc.) is in the [Chinese README](README.md#9-故障排查速查表) — most entries are unambiguous even without translation, as log strings are in English. A few of the most common:

| Symptom | Likely cause | Fix |
|:---|:---|:---|
| Current stuck at ±819175 µA | Load exceeds ±819.2 mA, shunt saturated | Reduce the shunt resistor (§3) |
| Current negative but sensible | `IN+`/`IN-` swapped | Swap the two wires |
| Drops / disconnects once streaming starts | Self-powered (A/B) LDO sag under TX spikes | Use Topology C independent supply |
| Remote control times out / refused | SSH tunnel stale or never built | Re-run `start_pc_relay.bat`; or `fuser -k 8765/tcp` on the server |
| Stuck at `Connecting...` while flashing | Board lacks auto-download circuit | Hold BOOT, tap RST, release BOOT |

---

## License

[MIT](LICENSE) — Copyright (c) 2026 Gaobin. The wiring diagram, bench photos, and sample charts in `docs/images/` are original works by the author, released under the same license.
