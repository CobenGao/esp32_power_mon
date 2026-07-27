
#!/usr/bin/env python3
"""
test_capture.py — end-to-end capture smoke test.

Flow:
    health_check -> status -> start -> sleep -> stop -> upload -> analyze

SPDX-License-Identifier: MIT
Copyright (c) 2026 Gaobin. See LICENSE for details.
"""
import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_on_server as analyzer
import remote_control as rc


def us_to_iso(us: int) -> str:
    return datetime.fromtimestamp(us / 1e6, tz=timezone.utc).isoformat()


def write_auto_events(path: Path, t0: int, t1: int, label: str = "CAPTURE"):
    events = [
        {
            "timestamp_us": int(t0),
            "label": f"{label}_start",
            "iso": us_to_iso(int(t0)),
        },
        {
            "timestamp_us": int(t1),
            "label": f"{label}_stop",
            "iso": us_to_iso(int(t1)),
        },
    ]
    path.write_text(json.dumps(events, indent=2), encoding="utf-8")


def print_diagnostics(control_url: str):
    """输出结构化排障指引。"""
    port = control_url.rstrip("/").split(":")[-1] if ":" in control_url else "8765"
    print()
    print("=" * 60)
    print("  DIAGNOSTICS: Relay unreachable")
    print("=" * 60)
    print()
    print("  The SSH tunnel between this server and the PC relay is")
    print("  likely stale or was never established.")
    print()
    print("  Step-by-step fix:")
    print()
    print(f"  1. On the PC, re-run:")
    print(f"       cd pc_relay")
    print(f"       .\\start_pc_relay.bat")
    print(f"     (It will auto-detect and rebuild the stale tunnel)")
    print()
    print(f"  2. Verify from this server:")
    print(f"       curl -s --connect-timeout 3 http://127.0.0.1:{port}/health")
    print(f"     Expected: {{\"ok\": true}}")
    print()
    print(f"  3. If port is bound but unresponsive (stale sshd):")
    print(f"       fuser -k {port}/tcp")
    print(f"     Then re-run start_pc_relay.bat on the PC.")
    print()
    print(f"  4. Check if pc_relay.py is actually running on the PC:")
    print(f"       Look for: 'HTTP control server listening on 127.0.0.1:{port}'")
    print()
    print("=" * 60)
    print()


def main():
    ap = argparse.ArgumentParser(
        description="End-to-end capture test: trigger recording via relay, "
                    "then analyze the resulting trace."
    )
    ap.add_argument(
        "--control-url",
        default="http://127.0.0.1:8765",
        help="PC relay HTTP control URL (default: http://127.0.0.1:8765)",
    )
    ap.add_argument("--duration", type=float, default=10.0)
    ap.add_argument("--label", default="test")
    ap.add_argument(
        "--server-data-dir",
        default="/data/power_analysis",
        help="Directory on this server where uploaded traces land",
    )
    ap.add_argument("--events", default=None)
    ap.add_argument("--out-dir", default="./results")
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--upload-timeout", type=float, default=600.0)
    ap.add_argument(
        "--http-timeout",
        type=float,
        default=30.0,
        help="Timeout for start/stop/upload HTTP requests (default: 30s)",
    )
    ap.add_argument(
        "--health-timeout",
        type=float,
        default=5.0,
        help="Timeout for pre-flight health check (default: 5s)",
    )
    args = ap.parse_args()

    data_dir = Path(args.server_data_dir).expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)

    run_id = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    out_dir = Path(args.out_dir) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    t0_us = int(time.time() * 1_000_000)
    t1_us = int(t0_us + args.duration * 1_000_000)

    if args.events:
        events_path = Path(args.events).expanduser()
    else:
        events_path = data_dir / f"events_{args.label}_{run_id}.json"
    write_auto_events(events_path, t0_us, t1_us, args.label)

    print(f"[i] Control URL : {args.control_url}")
    print(f"[i] Data dir    : {data_dir}")
    print(f"[i] Results dir : {out_dir}")
    print(f"[i] Events      : {events_path}")
    print(f"[i] Start       : {us_to_iso(t0_us)}")
    print(f"[i] Stop        : {us_to_iso(t1_us)}")
    print()

    # ── Pre-flight: 隧道健康检查（短超时，快速失败） ──
    print("[*] Pre-flight tunnel health check ...")
    health_ok, health_detail = rc.tunnel_health_check(
        args.control_url, timeout=args.health_timeout
    )
    if not health_ok:
        print(f"[ERR] Health check failed: {health_detail}")
        print_diagnostics(args.control_url)
        return 1
    print("[i] Tunnel OK.")
    print()

    # ── status ──
    print("[*] Querying relay status ...")
    st = rc.http_request(
        args.control_url,
        "/status",
        "GET",
        timeout=args.http_timeout,
    )
    print(json.dumps(st, indent=2, ensure_ascii=False))
    if not st.get("ok"):
        print("[ERR] Relay status query failed.")
        print_diagnostics(args.control_url)
        return 1

    # 检查 ESP32 是否已连接
    if st.get("esp32_addr") is None:
        print("[WARN] ESP32 not yet registered with relay. "
              "Data may not be available.")

    print()

    # ── start ──
    print("[*] Starting recording ...")
    r = rc.http_request(
        args.control_url,
        "/start",
        "POST",
        {
            "label": args.label,
            "upload_on_stop": False,
        },
        timeout=args.http_timeout,
    )
    print(json.dumps(r, indent=2, ensure_ascii=False))
    if not r.get("ok"):
        print("[ERR] Failed to start recording.")
        return 1
    print()

    # ── capture ──
    print(f"[*] Capturing for {args.duration:.1f}s ...")
    time.sleep(args.duration)
    print()

    # ── stop ──
    print("[*] Stopping recording ...")
    r = rc.http_request(
        args.control_url,
        "/stop",
        "POST",
        timeout=args.http_timeout,
    )
    print(json.dumps(r, indent=2, ensure_ascii=False))
    if not r.get("ok"):
        print("[ERR] Failed to stop recording.")
        return 1
    print()

    # ── upload ──
    if not args.no_upload:
        print("[*] Uploading trace to server ...")
        r = rc.http_request(
            args.control_url,
            "/upload",
            "POST",
            {"path": r.get("file")},
            timeout=args.upload_timeout,
        )
        print(json.dumps(r, indent=2, ensure_ascii=False))
        if not r.get("ok"):
            print("[WARN] Upload failed, attempting local analysis anyway.")
        print()

    # ── analyze latest raw trace ──
    files = sorted(data_dir.glob("power_trace_*.csv*"))
    if not files:
        print(f"[ERR] No power_trace file found in {data_dir}")
        print("[HINT] If upload succeeded, check --server-data-dir path.")
        print(f"[HINT] Expected pattern: {data_dir}/power_trace_*.csv*")
        return 1

    trace_file = files[-1]
    print(f"[*] Analyzing: {trace_file}")
    print()

    analyzer_argv = [
        str(trace_file),
        "--events",
        str(events_path),
        "--out-dir",
        str(out_dir),
        "--start-us",
        str(t0_us),
        "--capture-window-s",
        str(args.duration + 5.0),
        "--session",
        "latest",
    ]
    return analyzer.main(analyzer_argv)


if __name__ == "__main__":
    sys.exit(main())

