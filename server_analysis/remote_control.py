
#!/usr/bin/env python3
"""
remote_control.py — remote control client for pc_relay.py.

Drives health/start/stop/upload/capture over the SSH reverse tunnel
described in the companion article on the 3-tier benchmarking pipeline.

SPDX-License-Identifier: MIT
Copyright (c) 2026 Gaobin. See LICENSE for details.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def http_request(base_url, path, method="GET", payload=None, timeout=30.0):
    """向 PC Relay HTTP 控制接口发起请求。

    返回值始终为 dict：
      成功: {"ok": True, ...}
      失败: {"ok": False, "error": "..."}
    """
    url = base_url.rstrip("/") + path
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode(errors="replace")
            return json.loads(body) if body else {"ok": True}
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode(errors="replace"))
        except Exception:
            return {"ok": False, "http_code": e.code, "error": f"HTTP {e.code}"}
    except (TimeoutError, OSError) as e:
        err_str = str(e)
        hint = ""
        if "timed out" in err_str or "timeout" in err_str.lower():
            hint = (
                " [HINT: SSH tunnel may be stale. "
                "On PC re-run start_pc_relay.bat; "
                "or verify: ssh <server> 'curl -s http://127.0.0.1:8765/health']"
            )
        elif "refused" in err_str.lower():
            hint = (
                " [HINT: Port not listening. "
                "Ensure pc_relay.py is running and SSH tunnel is established.]"
            )
        return {"ok": False, "error": err_str + hint}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def tunnel_health_check(base_url="http://127.0.0.1:8765", timeout=5.0):
    """快速健康检查，返回 (ok: bool, detail: str)。"""
    r = http_request(base_url, "/health", "GET", timeout=timeout)
    if r.get("ok"):
        return True, "tunnel OK"
    return False, r.get("error", "unknown error")


def main():
    ap = argparse.ArgumentParser(
        description="PC Relay remote control client"
    )
    ap.add_argument(
        "--control-url",
        default="http://127.0.0.1:8765",
        help="PC relay HTTP control base URL (default: http://127.0.0.1:8765)",
    )
    ap.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="HTTP request timeout in seconds (default: 30)",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Query relay status")
    sub.add_parser("health", help="Quick tunnel health check (5s timeout)")

    p = sub.add_parser("start", help="Start recording")
    p.add_argument("--label", default="trace")
    p.add_argument("--upload-on-stop", action="store_true")

    sub.add_parser("stop", help="Stop recording")

    p = sub.add_parser("upload", help="Upload latest trace file")
    p.add_argument("--path", default=None)

    p = sub.add_parser("capture", help="Start + wait + stop + optional upload")
    p.add_argument("--duration", type=float, default=10.0)
    p.add_argument("--label", default="capture")
    p.add_argument("--upload", action="store_true")
    p.add_argument("--upload-timeout", type=float, default=600.0)

    args = ap.parse_args()

    # ── health (快速诊断) ──
    if args.cmd == "health":
        ok, detail = tunnel_health_check(args.control_url, timeout=5.0)
        obj = {"ok": ok, "detail": detail}
        print(json.dumps(obj, indent=2, ensure_ascii=False))
        sys.exit(0 if ok else 1)

    # ── status ──
    if args.cmd == "status":
        obj = http_request(args.control_url, "/status", timeout=args.timeout)

    # ── start ──
    elif args.cmd == "start":
        obj = http_request(
            args.control_url,
            "/start",
            "POST",
            {"label": args.label, "upload_on_stop": args.upload_on_stop},
            timeout=args.timeout,
        )

    # ── stop ──
    elif args.cmd == "stop":
        obj = http_request(args.control_url, "/stop", "POST", timeout=args.timeout)

    # ── upload ──
    elif args.cmd == "upload":
        obj = http_request(
            args.control_url,
            "/upload",
            "POST",
            {"path": args.path},
            timeout=args.timeout,
        )

    # ── capture ──
    elif args.cmd == "capture":
        # Pre-flight health check
        ok, detail = tunnel_health_check(args.control_url, timeout=5.0)
        if not ok:
            print(f"[ERR] Relay unreachable before capture: {detail}")
            sys.exit(1)

        r = http_request(
            args.control_url,
            "/start",
            "POST",
            {"label": args.label, "upload_on_stop": False},
            timeout=args.timeout,
        )
        print(json.dumps(r, indent=2, ensure_ascii=False))
        if not r.get("ok"):
            sys.exit(1)

        print(f"[i] Recording {args.duration:.1f}s ...")
        time.sleep(args.duration)

        r = http_request(args.control_url, "/stop", "POST", timeout=args.timeout)
        print(json.dumps(r, indent=2, ensure_ascii=False))
        if not r.get("ok"):
            sys.exit(1)

        if args.upload:
            r = http_request(
                args.control_url,
                "/upload",
                "POST",
                {"path": r.get("file")},
                timeout=args.upload_timeout,
            )
            print(json.dumps(r, indent=2, ensure_ascii=False))
            obj = r
        else:
            obj = r
    else:
        obj = {"ok": False, "error": "unknown command"}

    print(json.dumps(obj, indent=2, ensure_ascii=False))
    sys.exit(0 if obj.get("ok") else 1)


if __name__ == "__main__":
    main()

