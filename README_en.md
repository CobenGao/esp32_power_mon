# ESP32-C3 On-Device Power Monitor for Edge AI Benchmarking

A sub-$3 hardware + software stack for measuring the real energy cost of on-device AI inference — built around an ESP32-C3, an INA226 current/voltage sensor, and a three-tier (device → PC relay → server) pipeline for reliable high-rate telemetry and phase-level energy analysis.

> 中文版说明见 [`README.md`](README.md).

This project pairs with a companion article on the network/orchestration side of edge-AI benchmarking: *[Seamless Remote-to-Edge AI Benchmarking: Overcoming the 3-Tier Network Bottleneck](https://medium.com/towards-artificial-intelligence/seamless-remote-to-edge-ai-benchmarking-overcoming-the-3-tier-network-bottleneck-aeb766b5f558)*. That article covers the SSH reverse-tunnel + incremental-sync engine that lets a remote GPU server trigger a benchmark run on physical edge hardware; this repo is the power-measurement layer that runs alongside it.

## What it does

The ESP32-C3 samples an INA226 on every conversion-ready interrupt (~862 Hz), timestamps each sample at the ISR, and streams it over a small reliable-UDP protocol (ACK/NACK/RTO, à la a miniature TCP) to a PC relay. The relay persists raw traces and exposes an HTTP control endpoint that a remote AI server can drive through an SSH reverse tunnel — start/stop a capture, pull the trace, and hand it to the analysis script, which produces a 3-panel voltage/current/power plot and per-phase energy integration (mJ) with zero manual cable-swapping per iteration.

```text
power-monitor/
├── firmware/                 # ESP-IDF project, flashed to the ESP32-C3
│   └── main/
│       ├── project_config.h  # pins, protocol constants, sensor range
│       ├── app_main.c        # entry point + heartbeat
│       ├── wifi_time.c       # SmartConfig + NVS + SNTP + mDNS
│       ├── ina226_driver.c   # I2C driver + conversion-ready ISR
│       ├── ring_buffer.c     # ~100 KB triple-pointer ring buffer
│       ├── udp_transport.c   # reliable UDP transport (ACK/NACK/RTO)
│       └── led_status.c      # status LED
├── pc_relay/
│   ├── pc_relay.py           # UDP receiver + persistence + HTTP control server
│   ├── start_pc_relay.bat    # one-shot launcher: conda env + SSH-tunnel self-heal
│   └── requirements.txt      # standard library only
├── server_analysis/
│   ├── analyze_on_server.py  # V/I/P visualization + trend filtering + sampling diagnostics
│   ├── remote_control.py     # drives pc_relay.py over the SSH tunnel
│   ├── test_capture.py       # one-command end-to-end capture + analysis
│   └── requirements.txt
└── docs/images/               # wiring diagram, bench photo, sample output
```

## Why this instead of a $10–25k power analyzer

Evaluating *macroscopic* energy-per-inference for an edge AI model — CPU vs. NPU, INT8 vs. FP16, before/after pruning — doesn't need microsecond power-integrity tooling. It needs a stable, sufficiently-resolved current/voltage log over a 50–500 ms inference window, integrated into an energy number. Industry-standard bench gear (Qoitech Otii, Monsoon HVPM, Joulescope) targets chip-level power-rail transients at up to MS/s sampling — excellent instruments, and overkill for this job.

This project uses an **INA226** breakout (~$1) and an **ESP32-C3 Super Mini** (~$2) — together well under **$3** in parts — sampling at ~862 Hz with 1–10 mA current resolution. That's enough to resolve a standby-to-inference power step and integrate total energy over a single inference window with the same trapezoidal-integration approach used by commercial loggers, at roughly 1/3000th of the hardware cost. For an individual developer or a small team that needs to A/B model optimizations weekly rather than justify a five-figure capital purchase, that difference is often the difference between measuring at all and not.

This is not a substitute for chip-level power-integrity analysis — if you need nanosecond-scale rail transients, use the professional gear. It is a substitute for *not measuring anything* because the professional gear is out of reach.

## 1. Toolchain setup

### 1.1 ESP-IDF (Windows CMD)

Requires **ESP-IDF v5.3+** (developed against v5.5) — native ESP-IDF APIs only, no Arduino framework. Install Git and Python 3.8+ first (check "Add Python to PATH"), then:

```cmd
mkdir C:\esp && cd /d C:\esp
git clone -b v5.5 --recursive https://github.com/espressif/esp-idf.git
cd esp-idf
install.bat esp32c3
export.bat
```

`export.bat` only affects the current CMD window — re-run it in every new terminal before building.

### 1.2 Serial driver

The ESP32-C3 Super Mini uses native USB-Serial/JTAG, recognized driver-free on Windows 11. If you're on a board with an external USB-UART bridge, install the [Silicon Labs CP210x VCP driver](https://www.silabs.com/developer-tools/usb-to-uart-bridge-vcp-drivers).

### 1.3 Python environment (Conda)

```cmd
cd /d C:\Your\Path\To\esp32_power_mon
conda create -n pmon python=3.10 -y
conda activate pmon
python -m pip install --upgrade pip
pip install -r pc_relay\requirements.txt
pip install -r server_analysis\requirements.txt
```

## 2. Build and flash

The device runs as a UDP server, listening on `ESP32_LISTEN_PORT` (default 8080) and advertising itself via mDNS as `powermon.local`, so the PC relay discovers it by name — no hardcoded IPs, and DHCP re-leases don't break the pipeline. Change hostname/port in `firmware/main/project_config.h`.

```cmd
cd /d C:\esp\esp-idf && call export.bat
cd /d C:\Your\Path\To\esp32_power_mon\firmware
idf.py add-dependency "espressif/mdns^1.3.0"
idf.py set-target esp32c3
if exist build rmdir /s /q build
idf.py build
idf.py -p COM4 flash monitor
```

On boards without an auto-download circuit: hold **BOOT**, tap **RST**, release **BOOT** before flashing.

First boot has no stored Wi-Fi credentials and enters **SmartConfig** (ESP-TOUCH) automatically — install the [ESP-TOUCH Android app](https://github.com/EspressifApp/EsptouchForAndroid/releases), connect your phone to a 2.4 GHz network, and provision. Credentials persist in NVS; the device re-enters SmartConfig automatically after repeated auth failures or a long AP-not-found timeout, without erasing the previous credentials.

A healthy boot prints:

```text
WIFI: NTP synced: base_us=...
WIFI: mDNS: powermon.local :8080
INA226: OK mfg=0x5449 die=0x2260 cfg=0x40DF rd=0x40DF expected_period=1160us fs~862Hz
UDP: Listen :8080 (powermon.local)
```

## 3. Wiring

SDA on GPIO4, SCL on GPIO3 (both strap-free), ALERT on GPIO6.

![ESP32-C3 Super Mini to INA226 wiring](docs/images/wiring_esp32c3_ina226.png)
*Figure — jumper-wire connections between the ESP32-C3 Super Mini and a CJMCU-226 (INA226) breakout. Wire colors are for visual tracing only and carry no fixed meaning; follow the table below and the board silkscreen. Photo by the author.*

| ESP32-C3 Super Mini | CJMCU-226 (INA226) | Notes |
| :--- | :--- | :--- |
| 3.3V | VCC | shared logic domain; pull-ups also reference 3.3 V here |
| GND | GND | common ground with the load |
| GPIO4 | SDA | 2.2 kΩ pull-up to 3.3 V |
| GPIO3 | SCL | 2.2 kΩ pull-up to 3.3 V |
| GPIO6 | ALERT | open-drain, internal pull-up on the ESP32 side |
| — | A0/A1 → GND | sets I2C address to 0x40 |
| *(never a GPIO)* | IN+ / IN- / VBUS | high-side measurement input — see power topologies below |

**Never wire the high-side measurement pins (`IN+`/`IN-`/`VBUS`) to any ESP32 GPIO.**

![Assembled bench setup](docs/images/esp32c3_ina226.jpg)
*Figure — assembled ESP32-C3 + INA226 bench unit, USB-powered. Photo by the author.*

### Power topologies

The INA226's high-voltage measurement side is electrically independent from its 3.3 V logic supply — how the measured circuit is wired and how the ESP32/INA226 logic is powered are two separate decisions:

- **Topology A — self-powered from a 5 V load** (used in the photos above): the external 5 V rail feeds the ESP32's `5V` pad (which also derives 3.3 V via the on-board LDO) and is jumpered to `IN+`, so the same supply powers both the system and the measurement. Only safe when the 5 V source has ample current headroom (≥1 A recommended) and the load draws little.
- **Topology B — high-voltage load (e.g. 12 V), powered from the load rail**: never tie >5 V directly to the ESP32's `5V` pad. Insert an LDO/DC-DC step-down between the load's `IN+` node and the ESP32's `5V` pad; the INA226 high side itself tolerates up to 36 V.
- **Topology C — independent supply (recommended)**: the ESP32 and INA226 logic are powered from a separate, adequately-rated supply; `IN+` only connects to the load under test, with no jumper back to the ESP32's `5V` pad. Grounds are still tied together everywhere.

**Why independent power matters:** Wi-Fi transmit bursts (especially UDP start/burst) draw current spikes of several hundred mA. The ESP32-C3 Super Mini's on-board LDO has limited headroom; if the measured load also shares that supply (Topologies A/B) and draws non-trivial current, the transmit spike can sag the 3.3 V rail enough to disconnect Wi-Fi, corrupt I2C reads, or trigger a brownout — typically visible as "works at idle, drops the moment streaming starts." For sustained, reliable capture, prefer Topology C.

### Shunt resistor and range

The bundled CJMCU-226 module ships a 100 mΩ shunt (`R100`), giving a current range of **±819.2 mA** at 25 µA resolution (INA226's shunt-voltage range is fixed at ±81.92 mV in hardware). Loads beyond that saturate the reading at a constant ±819175 µA — a hardware range-clip, not a software bug. To measure larger loads, swap in a smaller shunt and update the corresponding scale factor and metadata fields in firmware (see the design notes in the code and the Chinese README §3.2 for the full resistor/range table).

**Never use:** GPIO18/19 (USB D-/D+), GPIO20/21 (UART0), GPIO8 (status LED / strapping), GPIO9 (BOOT / strapping), GPIO2 (strapping).

## 4–7. Running the pipeline

### SSH config (one-time setup)

The reverse tunnel that lets the server reach the PC relay depends on an alias in the PC's `~/.ssh/config` (on Windows, typically `C:\Users\<you>\.ssh\config`). `start_pc_relay.bat` refers to this alias as `SSH_HOST` (`ai-server` in this repo's defaults). Add an entry like:

```text
Host ai-server
    HostName <your-server-ip-or-domain>
    User <your-username>
    Port <your-ssh-port>
    PubkeyAuthentication yes
    ForwardX11 yes
    ForwardX11Trusted yes
```

Replace the `<...>` placeholders with your own server's address, login, and port — **never commit real IPs, ports, or usernames to a public repo.** Key-based login (`PubkeyAuthentication yes` with a pre-installed public key) is strongly recommended so no password ever needs to appear in a script. `ForwardX11`/`ForwardX11Trusted` are unrelated to the data path itself (only useful if you also want to forward a GUI tool over the same connection) — keep or drop them as you like.

Once this alias exists, `start_pc_relay.bat` builds and self-heals a reverse tunnel (`ssh -R 8765:127.0.0.1:8765 ai-server`) automatically; the server side then only ever talks to `http://127.0.0.1:8765` and never needs to know the PC's real address.

### Configuration reference: where the SSH alias and directories are actually used

To avoid "changed it in one place, forgot the other," here's every place in the repo that references the SSH alias or a directory path, and how they relate:

| Variable | Defined in | Default | Used by / purpose |
| :--- | :--- | :--- | :--- |
| `SSH_HOST` | `pc_relay/start_pc_relay.bat`, line 16 | `ai-server` (must match the `Host` alias in your `~/.ssh/config`) | Every `ssh ... %SSH_HOST% "..."` call in that script — health check, `fuser -k` to release a stale port, the `-N -R` reverse-tunnel command itself, and the manual-troubleshooting commands printed on failure. Six references total. |
| `CONTROL_PORT` | same file, line 13 | `8765` | 1) The reverse tunnel `-R %CONTROL_PORT%:127.0.0.1:%CONTROL_PORT%`. 2) Passed to `pc_relay.py` as `--control-port`. 3) Must match the port in `remote_control.py`'s / `test_capture.py`'s `--control-url` default (`http://127.0.0.1:8765`) — change one, change the other. |
| `UPLOAD_DEST` | same file, line 14 | `ai-server:/path/to/esp32_power_mon/server_analysis/data/` (placeholder — **replace with your own server alias and real directory**) | Passed as `pc_relay.py --upload-dest`. On stop-and-upload, `pc_relay.py` runs `scp <local trace file> %UPLOAD_DEST%`. The alias before the colon must point to the same server as `SSH_HOST` (can be the same alias, or a separate one scoped just for `scp`); the path after the colon must match `--server-data-dir` below, or the analysis script won't find the file it just received. |
| `ESP32_HOST` | same file, line 9 | `powermon.local` | Passed to `pc_relay.py --esp32-host` for mDNS discovery. Only change this if you also changed `MDNS_HOSTNAME` in `firmware/main/project_config.h`. |
| `OUT_DIR` | same file, line 8 | `%SCRIPT_DIR%data` (i.e. `pc_relay/data/`) | Passed to `pc_relay.py --out-dir` — where the PC keeps raw traces locally. Purely local, unrelated to the server. |
| `--server-data-dir` | `server_analysis/test_capture.py` CLI arg | `/data/power_analysis` (example) | Where the server-side script looks for uploaded traces (`power_trace_*.csv*`). **Must equal the path after the colon in `UPLOAD_DEST`** — same directory, described from the sending and receiving ends. |
| `--control-url` | `server_analysis/remote_control.py` / `test_capture.py` CLI arg | `http://127.0.0.1:8765` | The server reaches the PC relay's HTTP control endpoint over its own loopback address — this works only because the `SSH_HOST` tunnel already maps the server's `127.0.0.1:8765` onto the PC's `127.0.0.1:8765`. This URL never contains the PC's real address. |

**Checklist when pointing this at your own server:**

1. Add a `Host ai-server` (or your preferred alias) entry to the PC's `~/.ssh/config` — see above.
2. Set `SSH_HOST` in `start_pc_relay.bat` to that same alias.
3. Set the alias before the colon in `UPLOAD_DEST` to the same alias, and the path after the colon to wherever you want traces stored on the server.
4. Pass the same directory to `--server-data-dir` when running `test_capture.py`.
5. If you change `CONTROL_PORT` (default 8765), update the port in `--control-url` on the server side too.

Outside the table above, the repo contains **no** hardcoded real IP address, real username, or real domain name — every network-facing field is injected through one of these variables/CLI arguments, and every default is either a placeholder or the local loopback address (`127.0.0.1`).

### Launch

```cmd
:: PC relay (Windows, one-shot launcher handles conda + SSH tunnel)
cd pc_relay
start_pc_relay.bat
```

```bash
# Server side — health check, manual control, or one-shot capture+analyze
cd server_analysis
python3 remote_control.py health
python3 remote_control.py capture --duration 10 --label run1 --upload
python3 test_capture.py --duration 10 --label test \
    --server-data-dir /path/to/server_analysis/data --out-dir ./results
```

`analyze_on_server.py` writes, per run:

| File | Contents |
| :--- | :--- |
| `trace_data.csv` | full per-sample V/I/P with timestamps (raw + optional filtered columns) |
| `phase_summary.csv` | mean/peak power, duration, and integrated energy (mJ) per labeled event window |
| `sampling_summary.csv` | sample-rate diagnostics: dt statistics, dropped-sample estimate, overrun count |
| `power_profile.png` | stacked V/I/P plot, relative + absolute UTC time axes, event windows highlighted |

![Sample power trace](docs/images/power_profile.png)
*Figure — example V/I/P trace captured with this setup: a standby-to-active power step recorded at ~862 Hz and rendered with trapezoidal energy integration overlaid. Chart generated by the author's own analysis script from data collected on the author's bench; not sourced from any third party.*

Everything renders via Matplotlib's headless `Agg` backend — no X11 or Jupyter needed on the server.

## 8. Protocol notes (short version)

- **Wire sample format:** 10-byte packed struct, little-endian — `voltage_mv (u16)`, `current_ua (i32)`, `reserved (i16)`, `delta_time_10us (u16)`.
- **Timestamping:** `sample_timestamp_us = base_abs_time_us + delta_time_10us × 10`, frozen against NTP re-sync during a capture to avoid timestamp jumps.
- **UDP framing:** 19-byte header (magic, page id, sample count, base time, drop count) + up to 100 samples/packet, sized to stay under typical MTU.
- **Reliability:** RTO starts at 200 ms, adapts via a Jacobson-style SRTT/RTTVAR estimator, backs off exponentially to a 1 s cap; the server can NACK specific missing pages.
- **Ring buffer:** triple-pointer (write/unacked/read) design, ~100 KB capacity; only drops samples if the network is down long enough (>2 s unacked) to overflow it, and always logs the drop count.
- No on-device compression — differential-encoded telemetry is already near-incompressible, and CPU spent compressing on a single-core 160 MHz part costs more in Wi-Fi jitter than it saves in bytes. Compression happens at rest on the PC relay (gzip/xz).

Full troubleshooting table (Wi-Fi reconnection reason codes, INA226 saturation symptoms, SSH tunnel recovery, etc.) is in the [Chinese README](README.md#9-故障排查速查表) — most entries are unambiguous even without translation (log strings are in English).

## License

MIT — see [`LICENSE`](LICENSE). Wiring diagram, bench photos, and the sample power-trace chart in `docs/images/` are original works by the author, released under the same license as the rest of this repository.
