#!/usr/bin/env python3
"""
pc_relay.py — PC-side UDP relay.
Receives the ESP32 telemetry stream, persists it to disk on start/stop,
and exposes an HTTP control endpoint for remote (SSH-tunneled) triggering.
Standard library only, Python 3.10+.
Timestamp encoding:
    sample_timestamp_us = base_abs_time_us + delta_time_10us * 10
SPDX-License-Identifier: MIT
Copyright (c) 2026 Gaobin. See LICENSE for details.
"""

import argparse
import csv
import gzip
import json
import logging
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("pc_relay")

# ───────────────────────── 协议常量 ─────────────────────────

MAGIC_DATA = 0xAA
MAGIC_CTRL = 0xBB
MAGIC_REGISTER = 0xCC

CMD_ACK = 0x01
CMD_NACK = 0x02
CMD_STOP = 0x03
CMD_START_STREAM = 0x04
CMD_STOP_STREAM = 0x05

HEADER_FMT = "<BIHQI"
HEADER_LEN = struct.calcsize(HEADER_FMT)

# 线上 10 字节样本布局（little-endian，packed）：
#   voltage_mv=uint16(H) current_ua=int32(i) reserved=int16(h) delta_time_10us=uint16(H)
# current_ua 用 int32：固件侧 |I| 可超 32.767 mA，旧 int16(h) 会绕回溢出。
# 顺序与宽度须与固件 PowerSample_t 严格一致；改一侧时另一侧必须同步。
SAMPLE_FMT = "<HihH"
SAMPLE_BYTES = struct.calcsize(SAMPLE_FMT)

CTRL_FMT = "<BBI"
CTRL_LEN = struct.calcsize(CTRL_FMT)

CSV_FIELDS = [
    "timestamp",
    "timestamp_us",
    "voltage_mv",
    "current_ua",
    "power_uw",
]

# 2001-09-09 01:46:40 UTC = 1_000_000_000 seconds
# 小于这个值基本不可能是真实 UTC，通常说明设备 NTP 未同步。
MONOTONIC_BASE_THRESHOLD_US = 1_000_000_000_000

# ───────────────────────── 采集窗口保护 ─────────────────────────

# 显式 capture start 时允许少量时钟偏差。
CAPTURE_PRE_ROLL_US = 2_000_000
# 显式 capture end 后允许少量收尾样本。
CAPTURE_POST_ROLL_US = 2_000_000
# 无显式 capture start 时，拒绝早于当前 trace 文件 30s 以上的旧缓冲样本。
STALE_PAST_LIMIT_US = 30_000_000

# ───────────────────────── 重连策略 ─────────────────────────

# 疑似离线时的快速重试间隔：发出 register 后设备未回应（awaiting_register_ack），
# 按此间隔补发 register 探测，直至设备回 meta。
# ESP32 侧 REGISTER_TIMEOUT_MS=60s，此处远小于该值以确保会话不过期。
RE_REGISTER_INTERVAL_S = 5.0
# 设备已确认在线后的空闲再确认间隔：
# 设备空闲时不主动发任何报文（仅在收到 register/CTRL 时回 meta），
# 若以 RE_REGISTER_INTERVAL_S 为周期持续注册，会形成"注册→meta→注册"稳态刷屏。
# 改为长间隔再确认，既保活会话（< 设备 60s 超时）、保留离线自动探测/恢复能力，
# 又避免空闲刷屏。须 < 设备侧 REGISTER_TIMEOUT_MS。
IDLE_REPROBE_INTERVAL_S = 30.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("pc_relay")


# ───────────────────────── 基础函数 ─────────────────────────


def parse_header(data: bytes):
    """TelemetryHeader_t:
        uint8  magic
        uint32 page_id
        uint16 sample_count
        uint64 base_abs_time_us
        uint32 drop_count
    total 19 bytes, little endian, packed
    """
    if len(data) < HEADER_LEN:
        return None
    magic, page_id, sample_count, base_abs_time_us, drop_count = struct.unpack_from(
        HEADER_FMT,
        data,
        0,
    )
    return magic, page_id, sample_count, base_abs_time_us, drop_count


def resolve_esp32_host(hostname: str, retries: int = 10, delay_s: float = 2.0) -> str:
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            ip = socket.gethostbyname(hostname)
            log.info("Resolved %s -> %s", hostname, ip)
            return ip
        except socket.gaierror as e:
            last_err = e
            log.warning(
                "Resolve %s failed (%d/%d): %s",
                hostname,
                attempt,
                retries,
                e,
            )
            time.sleep(delay_s)
    log.error("Cannot resolve %s: %s", hostname, last_err)
    return None


# ───────────────────────── SSH 反向隧道 ─────────────────────────

# 反向隧道使服务器侧 127.0.0.1:<port> 映射到本机 127.0.0.1:<port>，
# 服务器据此经 http://127.0.0.1:<port> 远程触发本机采集。
# 隧道生命周期绑定本进程：启动时建立并端到端验证，退出时 terminate；
# 以 CREATE_NO_WINDOW 隐藏运行，不另开窗口、不污染本控制台，
# 故 Ctrl+C 后无残留进程、方向键亦不受影响。
#
# 与 ~/.ssh/config 的兼容约定（重要）：
#   - 隧道连接 start() 不清除继承转发，故 config 中的 RemoteForward
#     （如 2222 -> 内网:8022）会与命令行 -R <port> 叠加共存，得以保留。
#   - 因 config 可能带 RemoteForward，其目标端口若已被占用会绑定失败；
#     故 start() 必须用 ExitOnForwardFailure=no，否则该失败会误杀整条
#     隧道（连 -R <port> 一并丢失）。<port> 的可用性改由 health() 兜底。
#   - 一次性命令 _ssh() 不需要任何转发，用 ClearAllForwardings=yes
#     清除继承的 RemoteForward，避免短连接去抢 config 的转发端口。
class SshTunnel:
    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.proc = None

    @staticmethod
    def _no_window_flag():
        # Windows 下阻止 ssh 分配/共享控制台，避免污染本窗口与方向键异常。
        return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    def _ssh(self, remote_cmd: str, timeout: float) -> str:
        """执行一条远端命令，返回 stdout 文本；任何失败均返回空串。
        ClearAllForwardings 仅清除 config 继承的转发（本命令行无 -R/-L，
        故不会误伤自有转发），使健康检查/端口释放不抢占 config 的端口。
        """
        try:
            r = subprocess.run(
                [
                    "ssh",
                    "-o", "BatchMode=yes",
                    "-o", "ConnectTimeout=5",
                    "-o", "StrictHostKeyChecking=accept-new",
                    "-o", "ClearAllForwardings=yes",
                    self.host,
                    remote_cmd,
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=self._no_window_flag(),
            )
            return r.stdout or ""
        except Exception as e:
            log.warning("ssh exec failed: %s", e)
            return ""

    def health(self, timeout: float = 8.0) -> bool:
        """经隧道自服务器侧回探本机 control 端口，端到端功能性检查。"""
        out = self._ssh(
            f"curl -s --connect-timeout 3 --max-time 5 "
            f"http://127.0.0.1:{self.port}/health 2>/dev/null",
            timeout,
        )
        return "ok" in out

    def release_remote_port(self):
        """释放服务器侧残留端口，避免 stale sshd 占用。"""
        self._ssh(
            f"fuser -k {self.port}/tcp 2>/dev/null; sleep 1",
            timeout=10.0,
        )

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        self.stop()
        # 不可加 ClearAllForwardings=yes：它会连同本命令行 -R 与 config
        # 的 RemoteForward 一并清除，导致隧道无端口映射、用户转发丢失。
        # ExitOnForwardFailure 必须为 no：config 的 RemoteForward 目标端口
        # 若被占用会绑定失败，yes 将使整条 ssh 退出而误杀 -R 隧道；
        # 本端口的可用性由 ensure()->health() 端到端验证兜底。
        cmd = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=no",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "TCPKeepAlive=yes",
            "-n", "-N",
            "-R", f"{self.port}:127.0.0.1:{self.port}",
            self.host,
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=self._no_window_flag(),
        )

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None

    def ensure(self, attempts: int = 5, delay: float = 2.0) -> bool:
        """启动时一次性自愈：通则直接用，不通则释放+重建+轮询验证。"""
        if self.health():
            log.info("SSH tunnel verified functional.")
            return True
        log.info("SSH tunnel not functional or absent, rebuilding...")
        self.release_remote_port()
        self.start()
        log.info("SSH tunnel starting...")
        for i in range(1, attempts + 1):
            time.sleep(delay)
            if not self.alive():
                log.warning("SSH tunnel process exited unexpectedly.")
                return False
            if self.health():
                log.info(
                    "SSH tunnel established and verified (attempt %d).",
                    i,
                )
                return True
        log.warning(
            "SSH tunnel could not be verified after %ds.",
            attempts * delay,
        )
        log.warning("Remote control from server will likely fail.")
        log.warning("Manual check:")
        log.warning(
            '  ssh %s "curl -s http://127.0.0.1:%d/health"',
            self.host,
            self.port,
        )
        log.warning(
            '  ssh %s "ss -tlnp | grep %d"',
            self.host,
            self.port,
        )
        return False


# ───────────────────────── RelayServer ─────────────────────────


class RelayServer:
    def __init__(
        self,
        esp32_host: str,
        esp32_port: int,
        local_port: int,
        out_dir: Path,
        flush_every: int,
        esp32_ip_override=None,
        control_host="127.0.0.1",
        control_port=8765,
        upload_dest="",
        upload_timeout=600.0,
        compression="gzip",
        compress_level=6,
        record_on_start=False,
    ):
        self.esp32_host = esp32_host
        self.esp32_port = esp32_port
        self.esp32_ip_override = esp32_ip_override
        self.out_dir = Path(out_dir)
        self.flush_every = max(1, flush_every)
        self.out_dir.mkdir(parents=True, exist_ok=True)

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", local_port))
        self.sock.settimeout(1.0)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 * 1024 * 1024)
        except OSError as e:
            log.warning("Socket buf: %s", e)

        self.esp32_addr = None
        self.expected_page = 0
        self.pending_pages = {}
        self.rows_buffer = []
        self.pages_since_flush = 0
        self.meta = None
        self.session_id = None
        self.client_addr = None
        self.last_nack_time = 0.0
        self.last_register_sent = 0.0
        self.last_page_id = None
        self.lock = threading.Lock()
        self.recording = False
        self.upload_on_stop = False
        self.current_file = None
        self.fileobj = None
        self.csv_writer = None
        self.samples_in_file = 0
        self.first_sample_us = None
        self.last_sample_us = None
        self.latest_file = None
        self.control_host = control_host
        self.control_port = control_port
        self.upload_dest = upload_dest
        self.upload_timeout = upload_timeout
        self.upload_last = None
        self.compression = compression
        self.compress_level = compress_level
        self.record_on_start = record_on_start
        self.httpd = None
        self.running = False
        self._last_drop = 0
        self._await_stream_sync = False

        # 当设备 NTP 未同步时，base_abs_time_us 可能是设备启动后的单调时间。
        # 此时用 PC 当前时间建立偏移，避免 CSV 时间戳全部为 1970 年。
        self.monotonic_offset_us = None

        # 采集窗口与时间戳保护。
        self.file_start_us = 0
        self.capture_start_us = None
        self.capture_end_us = None
        self.stale_drop_count = 0
        self.future_drop_count = 0
        self.repaired_timestamp_count = 0
        self.last_good_step_us = 0

        # 最近一次收到设备任何有效响应（遥测包或 meta）的时刻。
        # 用于在日志中表征"设备已沉默多久"。
        self.last_any_response = 0.0
        # 发出注册包后是否在等待设备 meta 回应（重连状态机核心标志）：
        #   True  = 已发 register 但设备未回应，疑似离线，按 RE_REGISTER_INTERVAL_S 快速重试；
        #   False = 设备已确认在线（收到 meta/数据），按 IDLE_REPROBE_INTERVAL_S 长间隔再确认。
        # 设备空闲时不主动发报文，故不能以短周期持续注册，否则形成稳态刷屏。
        self.awaiting_register_ack = False
        # 是否已就"设备失联"打印过 No response 日志。
        # 用于区分空闲保活的成功回应（静默）与离线后的恢复回应（打印）：
        # 仅当本标志为真（即经历过失联探测）时，恢复 meta 才视为有意义而打印；
        # 空闲保活直接成功的 meta 因 next_page 不变且本标志为假而被静默，避免刷屏。
        # 该标志仅在主循环线程读写，无锁竞争。
        self._reconnect_logged = False

    # ───────────────────────── ESP32 通信 ─────────────────────────

    def resolve_esp32(self):
        ip = self.esp32_ip_override or resolve_esp32_host(
            self.esp32_host,
            retries=3,
            delay_s=0.2,
        )
        if ip:
            self.esp32_addr = (ip, self.esp32_port)

    def send_register(self):
        if self.esp32_addr is None:
            self.resolve_esp32()
        if self.esp32_addr is None:
            return
        try:
            self.sock.sendto(bytes([MAGIC_REGISTER]), self.esp32_addr)
            self.last_register_sent = time.time()
        except OSError as e:
            log.warning("REGISTER fail: %s", e)
            self.esp32_addr = None

    def send_ctrl(self, cmd: int, page_id: int, addr):
        pkt = struct.pack(CTRL_FMT, MAGIC_CTRL, cmd, page_id)
        try:
            self.sock.sendto(pkt, addr)
        except OSError as e:
            log.warning("CTRL fail: %s", e)

    def send_stream_cmd(self, cmd: int):
        """向 ESP32 发送 START/STOP STREAM。
        先补发 REGISTER，防止 ESP32 侧 s_have_cli 已因
        REGISTER_TIMEOUT_MS (60s) 超时清除，导致 CTRL 包被静默丢弃。
        """
        if self.esp32_addr is None:
            self.resolve_esp32()
        if self.esp32_addr is None:
            log.warning("ESP32 address unresolved, stream cmd not sent")
            return
        # REGISTER，刷新 ESP32 侧 s_have_cli 与 s_last_act
        try:
            self.sock.sendto(bytes([MAGIC_REGISTER]), self.esp32_addr)
            self.last_register_sent = time.time()
        except OSError as e:
            log.warning("Pre-stream REGISTER fail: %s", e)
        # 发送 CTRL 指令
        pkt = struct.pack(CTRL_FMT, MAGIC_CTRL, cmd, 0)
        try:
            self.sock.sendto(pkt, self.esp32_addr)
        except OSError as e:
            log.warning("STREAM CMD fail: %s", e)
        # 控制命令会触发设备二次 meta，其 next_page 可能回退；
        # 置位后由下一数据包以自身 page_id 重新对齐，避免重复 / 陈旧 ingest。
        self._await_stream_sync = True
        # 已发出注册，进入等待回应状态：设备在线则很快回 meta 并清除该标志；
        # 设备离线则按 RE_REGISTER_INTERVAL_S 快速重试探测。
        self.awaiting_register_ack = True

    # ───────────────────────── HTTP 控制 ─────────────────────────

    def start_control_server(self):
        handler = make_control_handler(self)
        self.httpd = ThreadingHTTPServer(
            (self.control_host, self.control_port),
            handler,
        )
        th = threading.Thread(
            target=self.httpd.serve_forever,
            daemon=True,
        )
        th.start()
        log.info(
            "HTTP control server listening on %s:%d",
            self.control_host,
            self.control_port,
        )

    # ───────────────────────── 录制控制 ─────────────────────────

    def start_recording(self, payload: dict):
        with self.lock:
            if self.recording:
                return {
                    "ok": True,
                    "already_recording": True,
                    "file": str(self.current_file),
                }
            label = payload.get("label", "trace")
            self.upload_on_stop = bool(payload.get("upload_on_stop", False))
            self._begin_capture_window()
            self._open_trace_file(label)
            self.recording = True
        # 在 lock 外发送，避免阻塞
        self.send_stream_cmd(CMD_START_STREAM)
        log.info("Recording started: %s", self.current_file)
        return {
            "ok": True,
            "file": str(self.current_file),
        }

    def stop_recording(self, payload: dict):
        self.send_stream_cmd(CMD_STOP_STREAM)
        with self.lock:
            if not self.recording:
                return {
                    "ok": True,
                    "already_stopped": True,
                }
            self._end_capture_window()
            self._flush_locked()
            self._close_trace_file()
            self.recording = False
            if self.upload_on_stop:
                self._upload_latest_locked()
        log.info("Recording stopped: %s", self.latest_file)
        return {
            "ok": True,
            "file": str(self.latest_file),
        }

    def upload_latest(self, payload: dict):
        with self.lock:
            return self._upload_latest_locked(payload)

    # ───────────────────────── 文件管理 ─────────────────────────

    def _open_trace_file(self, label: str):
        ts = datetime.now(timezone.utc)
        safe_label = "".join(
            c if c.isalnum() or c in ("-", "_") else "_"
            for c in str(label or "trace")
        )[:32] or "trace"

        if self.compression == "gzip":
            ext = ".csv.gz"
        elif self.compression == "xz":
            ext = ".csv.xz"
        else:
            ext = ".csv"

        self.current_file = self.out_dir / (
            f"power_trace_{ts:%Y%m%d_%H%M%S}_{safe_label}{ext}"
        )

        if self.compression == "gzip":
            self.fileobj = gzip.open(
                self.current_file,
                "wt",
                newline="",
                encoding="utf-8",
                compresslevel=self.compress_level,
            )
        elif self.compression == "xz":
            import lzma
            self.fileobj = lzma.open(
                self.current_file,
                "wt",
                newline="",
                encoding="utf-8",
                preset=self.compress_level,
            )
        else:
            self.fileobj = open(
                self.current_file,
                "w",
                newline="",
                encoding="utf-8",
            )

        self.csv_writer = csv.DictWriter(
            self.fileobj,
            fieldnames=CSV_FIELDS,
        )
        self.csv_writer.writeheader()
        self.file_start_us = int(ts.timestamp() * 1_000_000)
        self.rows_buffer = []
        self.pages_since_flush = 0
        self.samples_in_file = 0
        self.first_sample_us = None
        self.last_sample_us = None
        self.stale_drop_count = 0
        self.future_drop_count = 0
        self.repaired_timestamp_count = 0
        self.last_good_step_us = 0

    def _close_trace_file(self):
        self._flush_locked()
        if self.fileobj is not None:
            try:
                self.fileobj.close()
            except Exception:
                log.exception("Close trace file failed")
        if self.stale_drop_count or self.future_drop_count:
            log.warning(
                "Capture guard dropped %d stale samples and %d post-window samples in %s",
                self.stale_drop_count,
                self.future_drop_count,
                self.current_file,
            )
        if self.repaired_timestamp_count:
            log.warning(
                "Repaired %d overflow/non-monotonic timestamps in %s",
                self.repaired_timestamp_count,
                self.current_file,
            )
        self.latest_file = self.current_file
        self.current_file = None
        self.fileobj = None
        self.csv_writer = None

    def _upload_latest_locked(self, payload: dict = None):
        payload = payload or {}
        path = payload.get("path")
        if not path:
            path = self.latest_file
        if not path:
            return {
                "ok": False,
                "error": "no trace file",
            }
        if not self.upload_dest:
            return {
                "ok": False,
                "error": "upload_dest not configured",
            }
        cmd = [
            "scp",
            str(path),
            self.upload_dest,
        ]
        try:
            subprocess.run(
                cmd,
                timeout=self.upload_timeout,
                check=True,
            )
        except Exception as e:
            log.exception("Upload failed")
            self.upload_last = f"FAILED: {e}"
            return {
                "ok": False,
                "error": str(e),
            }
        self.upload_last = str(path)
        log.info("Uploaded %s -> %s", path, self.upload_dest)
        return {
            "ok": True,
            "file": str(path),
            "dest": self.upload_dest,
        }

    # ───────────────────────── 采集窗口 ─────────────────────────

    def _begin_capture_window(self):
        """标记 capture 开始，拒绝此前的旧缓冲样本。"""
        self.capture_start_us = int(
            datetime.now(timezone.utc).timestamp() * 1_000_000
        )
        self.capture_end_us = None
        self.stale_drop_count = 0
        self.future_drop_count = 0
        self.repaired_timestamp_count = 0
        log.info("Capture window start: %d", self.capture_start_us)

    def _end_capture_window(self):
        """标记 capture 结束，拒绝此后的样本。"""
        self.capture_end_us = int(
            datetime.now(timezone.utc).timestamp() * 1_000_000
        )
        log.info("Capture window end: %d", self.capture_end_us)

    # ───────────────────────── 状态 / 刷盘 ─────────────────────────

    def status(self):
        with self.lock:
            return {
                "ok": True,
                "recording": self.recording,
                "current_file": str(self.current_file) if self.current_file else None,
                "samples_in_file": self.samples_in_file,
                "first_sample_us": self.first_sample_us,
                "last_sample_us": self.last_sample_us,
                "latest_file": str(self.latest_file) if self.latest_file else None,
                "esp32_addr": (
                    f"{self.esp32_addr[0]}:{self.esp32_addr[1]}"
                    if self.esp32_addr
                    else None
                ),
                "meta": self.meta,
                "expected_page": self.expected_page,
                "pending_pages": len(self.pending_pages),
                "last_page_id": self.last_page_id,
                "upload_dest": self.upload_dest,
                "upload_last": self.upload_last,
                "compression": self.compression,
                "monotonic_offset_us": self.monotonic_offset_us,
                "capture_start_us": self.capture_start_us,
                "capture_end_us": self.capture_end_us,
                "stale_drop_count": self.stale_drop_count,
                "future_drop_count": self.future_drop_count,
                "repaired_timestamp_count": self.repaired_timestamp_count,
            }

    def _flush_locked(self):
        if not self.rows_buffer:
            return
        if self.csv_writer is None:
            self.rows_buffer.clear()
            return
        try:
            self.csv_writer.writerows(self.rows_buffer)
            self.fileobj.flush()
        except Exception:
            log.exception("Flush CSV failed")
        self.rows_buffer.clear()
        self.pages_since_flush = 0

    def flush(self):
        with self.lock:
            self._flush_locked()

    # ───────────────────────── 数据包处理 ─────────────────────────

    def handle_data_packet(self, data: bytes, addr):
        parsed = parse_header(data)
        if parsed is None:
            return
        magic, page_id, sample_count, base_time_us, drop_count = parsed
        if magic != MAGIC_DATA:
            return
        expected_len = HEADER_LEN + sample_count * SAMPLE_BYTES
        if len(data) < expected_len:
            return

        self.client_addr = addr
        self.esp32_addr = addr
        self.last_any_response = time.time()
        # 收到遥测数据即确认设备在线，清除等待回应标志。
        self.awaiting_register_ack = False
        samples = data[HEADER_LEN:expected_len]

        with self.lock:
            # 首包同步。
            if self.last_page_id is None or self._await_stream_sync:
                self.expected_page = page_id
                self.pending_pages.clear()
                self._await_stream_sync = False

            self.last_page_id = page_id

            # 重复页。
            if page_id < self.expected_page:
                self.send_ctrl(CMD_ACK, page_id, addr)
                return

            # 乱序页。
            if page_id > self.expected_page:
                if len(self.pending_pages) < 256:
                    self.pending_pages[page_id] = (base_time_us, samples)
                now = time.monotonic()
                if now - self.last_nack_time > 0.05:
                    self.send_ctrl(CMD_NACK, self.expected_page, addr)
                    self.last_nack_time = now
                return

            # 期望页。
            self.expected_page = page_id + 1
            self._ingest_samples(samples, base_time_us)
            self.send_ctrl(CMD_ACK, page_id, addr)

            # 连续处理已缓存的后续页。
            while self.expected_page in self.pending_pages:
                b, s = self.pending_pages.pop(self.expected_page)
                self.expected_page += 1
                self._ingest_samples(s, b)
                self.send_ctrl(CMD_ACK, self.expected_page - 1, addr)

            self.pages_since_flush += 1
            if self.pages_since_flush >= self.flush_every:
                self._flush_locked()

    def _ingest_samples(self, samples: bytes, base_time_us: int):
        if not self.recording:
            return
        rows = self._samples_to_rows(samples, base_time_us)
        if not rows:
            return
        self.rows_buffer.extend(rows)
        self.samples_in_file += len(rows)
        if self.first_sample_us is None:
            self.first_sample_us = rows[0]["timestamp_us"]
        self.last_sample_us = rows[-1]["timestamp_us"]
        if len(self.rows_buffer) >= 4096:
            self._flush_locked()

    # ───────────────────────── 样本解析 ─────────────────────────

    def _samples_to_rows(self, samples, base_time_us: int):
        """固件新版编码：
            sample_timestamp_us = base_abs_time_us + delta_time_10us * 10
        本函数同时完成三层保护：
        1. 若 base_abs_time_us 明显不是 UTC，则建立 PC 单调时间偏移。
        2. 若设置了 capture_start_us / capture_end_us，
           只保留 capture 窗口内样本。
        3. 若页内时间戳非单调，则按上一个有效步长顺延修复。
        """
        rows = []
        if isinstance(samples, (bytes, bytearray, memoryview)):
            samples = bytes(samples)
            usable = (len(samples) // SAMPLE_BYTES) * SAMPLE_BYTES
            iterator = struct.iter_unpack(SAMPLE_FMT, samples[:usable])
        else:
            iterator = samples

        # 设备 NTP 未同步时，用 PC 当前时间建立偏移。
        if base_time_us < MONOTONIC_BASE_THRESHOLD_US:
            if self.monotonic_offset_us is None:
                now_us = int(datetime.now(timezone.utc).timestamp() * 1_000_000)
                self.monotonic_offset_us = now_us - int(base_time_us)
                log.warning(
                    "Device time looks monotonic, using PC offset %d us",
                    self.monotonic_offset_us,
                )

        effective_base = int(base_time_us) + int(self.monotonic_offset_us or 0)
        page_last_us = -1
        page_step_us = self.last_good_step_us
        capture_start = self.capture_start_us
        capture_end = self.capture_end_us
        file_start = self.file_start_us

        for item in iterator:
            # 线上格式：voltage_mv, current_ua, reserved, delta_time_10us
            voltage_mv, current_ua, _reserved, offset_10us = item
            abs_us = effective_base + int(offset_10us) * 10

            # ── capture 窗口过滤 ──
            if capture_start is not None:
                if abs_us < int(capture_start) - CAPTURE_PRE_ROLL_US:
                    self.stale_drop_count += 1
                    continue
            if capture_end is not None:
                if abs_us > int(capture_end) + CAPTURE_POST_ROLL_US:
                    self.future_drop_count += 1
                    continue

            # ── 无显式 capture start 时，用文件起始时间防护旧缓冲 ──
            if capture_start is None and file_start > 0:
                if abs_us < file_start - STALE_PAST_LIMIT_US:
                    self.stale_drop_count += 1
                    continue

            # ── 页内时间戳溢出 / 非单调修复 ──
            if page_last_us > 0 and abs_us <= page_last_us:
                if page_step_us <= 0:
                    page_step_us = 1000
                abs_us = page_last_us + page_step_us
                self.repaired_timestamp_count += 1
            else:
                if page_last_us > 0:
                    step = abs_us - page_last_us
                    if step > 0:
                        page_step_us = step
                        self.last_good_step_us = step

            page_last_us = abs_us

            voltage_mv = int(voltage_mv)
            current_ua = int(current_ua)
            power_uw = voltage_mv * current_ua / 1000.0

            dt = datetime.fromtimestamp(abs_us / 1_000_000.0, tz=timezone.utc)
            ts = dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond:06d}"

            rows.append({
                "timestamp": ts,
                "timestamp_us": abs_us,
                "voltage_mv": voltage_mv,
                "current_ua": current_ua,
                "power_uw": round(power_uw, 3),
            })

        return rows

    # ───────────────────────── Meta ─────────────────────────

    def _apply_meta(self, meta: dict):
        meaningful = False
        with self.lock:
            old_meta = self.meta
            old_np = old_meta.get("next_page") if isinstance(old_meta, dict) else None
            new_np = meta.get("next_page")
            self.meta = meta
            self.session_id = meta.get("session_id")
            if "next_page" in meta:
                self.expected_page = int(meta["next_page"])
                self.pending_pages.clear()
                self._await_stream_sync = False
            # 仅"有意义"的 meta 才打印，避免空闲保活回应的 meta 刷屏：
            #   首次握手 / 录制中(start·stop 触发) / next_page 变化
            #   (capture 推进或设备重启归零) / 刚从离线探测恢复。
            # 空闲保活的成功回应 next_page 不变且非录制、非恢复，故静默。
            meaningful = (
                old_meta is None
                or self.recording
                or new_np != old_np
                or self._reconnect_logged
            )
            if meaningful:
                self._reconnect_logged = False
        if meaningful:
            log.info("Meta: %s", json.dumps(meta, ensure_ascii=False))

    # ───────────────────────── 主循环 ─────────────────────────

    def run(self):
        self.running = True
        if self.record_on_start:
            self.start_recording({"label": "auto"})

        log.info("UDP relay listening on %s", self.sock.getsockname())

        try:
            while self.running:
                try:
                    data, addr = self.sock.recvfrom(65535)
                except socket.timeout:
                    data = None
                except OSError:
                    log.exception("UDP recv failed")
                    break

                if data:
                    if data[0] == MAGIC_DATA:
                        self.handle_data_packet(data, addr)
                    else:
                        try:
                            meta = json.loads(data.decode("utf-8"))
                            if meta.get("type") == "meta":
                                self._apply_meta(meta)
                                self.client_addr = addr
                                self.esp32_addr = addr
                                self.last_any_response = time.time()
                                # 设备回应了 register，确认在线，停止快速重试。
                                self.awaiting_register_ack = False
                        except Exception:
                            pass

                # 周期性注册 / 重注册（状态机）：
                # 1. 未拿到 meta（首次握手）：每秒补发 register。
                # 2. 已发 register 但设备未回应（awaiting_register_ack，疑似离线）：
                #    按 RE_REGISTER_INTERVAL_S 快速重试，直至设备回 meta；
                #    设备重启 / 断网恢复后即在此分支自动重连。
                # 3. 设备已确认在线：按 IDLE_REPROBE_INTERVAL_S 长间隔空闲再确认。
                #    设备空闲时不主动发任何报文，若以短周期持续注册会形成
                #    "注册→meta→注册"稳态刷屏；长间隔既保活会话（< 设备 60s 超时）、
                #    保留离线自动探测能力，又避免空闲刷屏。
                now = time.time()
                if self.meta is None:
                    if now - self.last_register_sent > 1.0:
                        self.send_register()
                elif self.awaiting_register_ack:
                    if now - self.last_register_sent > RE_REGISTER_INTERVAL_S:
                        log.info(
                            "No response for %.1fs, re-registering ESP32",
                            now - self.last_any_response,
                        )
                        # 已确认设备失联：其后的恢复 meta 需打印，故置位。
                        self._reconnect_logged = True
                        self.send_register()
                elif now - self.last_register_sent > IDLE_REPROBE_INTERVAL_S:
                    # 空闲保活探测：若直接成功，其 meta 应静默，故清零。
                    self._reconnect_logged = False
                    self.send_register()
                    self.awaiting_register_ack = True

        except KeyboardInterrupt:
            log.info("Interrupted, flushing...")
        finally:
            self.running = False
            self.flush()
            if self.httpd:
                self.httpd.shutdown()
            self.sock.close()
            log.info("Stopped.")


# ───────────────────────── HTTP Handler ─────────────────────────

def make_control_handler(server: RelayServer):
    class ControlHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _send_json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            try:
                length = int(self.headers.get("Content-Length", 0))
            except Exception:
                length = 0
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                obj = json.loads(raw.decode())
                return obj if isinstance(obj, dict) else {}
            except Exception:
                return {}

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/status"):
                self._send_json(server.status())
            elif path == "/health":
                self._send_json({"ok": True})
            else:
                self._send_json({"ok": False, "error": "not found"}, 404)

        def do_POST(self):
            path = urlparse(self.path).path
            payload = self._read_json()
            if path == "/start":
                self._send_json(server.start_recording(payload))
            elif path == "/stop":
                self._send_json(server.stop_recording(payload))
            elif path == "/upload":
                self._send_json(server.upload_latest(payload))
            else:
                self._send_json({"ok": False, "error": "not found"}, 404)

    return ControlHandler


# ───────────────────────── main ─────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--esp32-host", default="powermon.local")
    ap.add_argument("--esp32-ip", default=None)
    ap.add_argument("--esp32-port", type=int, default=8080)
    ap.add_argument("--local-port", type=int, default=0)
    ap.add_argument("--out-dir", default="./data")
    ap.add_argument("--flush-every", type=int, default=1000)
    ap.add_argument("--control-host", default="127.0.0.1")
    ap.add_argument("--control-port", type=int, default=8765)
    ap.add_argument("--upload-dest", default="")
    ap.add_argument("--upload-timeout", type=float, default=600.0)
    ap.add_argument(
        "--compression",
        choices=["gzip", "xz", "none"],
        default="gzip",
    )
    ap.add_argument("--compress-level", type=int, default=6)
    ap.add_argument("--record-on-start", action="store_true")
    # 反向 SSH 隧道宿主别名（如 AI）。提供则于本进程内建立并管理隧道，
    # 退出时自动清理；留空则不启用隧道（纯本地中转，最简形态）。
    ap.add_argument("--ssh-tunnel-host", default="")
    args = ap.parse_args()

    server = RelayServer(
        esp32_host=args.esp32_host,
        esp32_port=args.esp32_port,
        local_port=args.local_port,
        out_dir=Path(args.out_dir),
        flush_every=args.flush_every,
        esp32_ip_override=args.esp32_ip,
        control_host=args.control_host,
        control_port=args.control_port,
        upload_dest=args.upload_dest,
        upload_timeout=args.upload_timeout,
        compression=args.compression,
        compress_level=args.compress_level,
        record_on_start=args.record_on_start,
    )
    # 先起 HTTP 控制服务器，使隧道健康检查回探本机端口时有服务可命中。
    server.start_control_server()

    # 反向隧道：生命周期绑定本进程，隐藏运行，Ctrl+C 即清理。
    tunnel = None
    if args.ssh_tunnel_host:
        tunnel = SshTunnel(args.ssh_tunnel_host, args.control_port)
        tunnel.ensure()

    try:
        server.run()
    finally:
        if tunnel is not None:
            tunnel.stop()


if __name__ == "__main__":
    main()
