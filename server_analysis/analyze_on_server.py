
#!/usr/bin/env python3
"""
analyze_on_server.py — headless power-trace analysis (server side).

Outputs:
    trace_data.csv       cleaned V/I/P samples
    phase_summary.csv    per-phase energy integration
    sampling_summary.csv effective sample-rate diagnostics
    power_profile.png    3-panel V/I/P visualization

SPDX-License-Identifier: MIT
Copyright (c) 2026 Gaobin. See LICENSE for details.
"""
import argparse
import glob
import io
import json
import os
import re
import sys

import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.ticker import AutoMinorLocator, MultipleLocator, FuncFormatter
from matplotlib.lines import Line2D

plt.rcParams.update({
    "figure.dpi": 150,
    "axes.grid": True,
    "grid.alpha": 0.3,
    "lines.linewidth": 0.9,
    "font.size": 9,
})

# ───────────────────────── 常量 ─────────────────────────
DERIVED_BASENAMES = {
    "trace_data.csv",
    "phase_summary.csv",
    "sampling_summary.csv",
    "power_profile.png",
}

HEADER_CELLS = {
    "timestamp",
    "timestamp_us",
    "voltage_mv",
    "voltage_v",
    "current_ua",
    "current_ma",
    "power_mw",
    "power_uw",
    "rel_time_s",
}

# 用于修复行分隔符缺失的 CSV。
_TIMESTAMP_PATTERN = (
    r"20\d{2}-\d{2}-\d{2} "
    r"\d{2}:\d{2}:\d{2}\.\d{1,6}"
    r"(?:[+-]\d{2}:\d{2}|Z)?"
)


# ───────────────────────── 基础工具 ─────────────────────────
def _is_header_cell(x):
    """判断单元格是否为表头字段。"""
    return str(x).strip().lower() in HEADER_CELLS


def _to_datetime_utc(series):
    """统一解析 UTC 时间。"""
    try:
        return pd.to_datetime(series, errors="coerce", utc=True, format="mixed")
    except TypeError:
        return pd.to_datetime(series, errors="coerce", utc=True)


def _repair_missing_newlines(text):
    """修复行分隔符缺失的 CSV 文本。

    仅在文本前 8KB 无换行、但包含多个时间戳时启用。
    """
    if not text:
        return text
    head = text[:8192]
    if "\n" in head or "\r" in head:
        return text
    if len(re.findall(_TIMESTAMP_PATTERN, head)) < 2:
        return text
    return re.sub(
        rf"(?<=[^\n])(?={_TIMESTAMP_PATTERN})",
        "\n",
        text,
    )


def _read_text(path):
    """读取普通 / gzip / xz 文本。"""
    lower = path.lower()
    try:
        if lower.endswith(".gz"):
            import gzip
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
                return f.read()
        if lower.endswith(".xz"):
            import lzma
            with lzma.open(path, "rt", encoding="utf-8", errors="replace") as f:
                return f.read()
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception as e:
        print(f"[WARN] read {path} failed: {e}")
        return ""


def _is_derived_file(path):
    """判断是否为分析派生文件，避免再次作为 raw 输入。"""
    base = os.path.basename(path).lower()
    if base in DERIVED_BASENAMES:
        return True
    if base.startswith("trace_data"):
        return True
    if base.startswith("phase_summary"):
        return True
    if base.startswith("sampling_summary"):
        return True
    return False


def _list_trace_files(input_path):
    """列出 raw trace 文件。"""
    if os.path.isdir(input_path):
        files = []
        raw_patterns = [
            "power_trace_*.csv",
            "power_trace_*.csv.gz",
            "power_trace_*.csv.xz",
        ]
        for pat in raw_patterns:
            files.extend(glob.glob(os.path.join(input_path, pat)))
        # 若目录中没有 power_trace_*，则退回扫描普通 CSV。
        if not files:
            fallback_patterns = [
                "*.csv",
                "*.csv.gz",
                "*.csv.xz",
            ]
            for pat in fallback_patterns:
                files.extend(glob.glob(os.path.join(input_path, pat)))
            files = [f for f in files if not _is_derived_file(f)]
        # 排除 results 目录。
        files = [
            f for f in files
            if "/results/" not in os.path.abspath(f).replace("\\", "/")
        ]
        return sorted(set(files))
    if any(ch in input_path for ch in "*?["):
        files = glob.glob(input_path)
        return sorted(set(files))
    return [input_path]


def _read_one(path):
    """读取单个 CSV，并兼容无表头 / 派生列 / 行分隔异常。"""
    text = _read_text(path)
    if not text:
        return pd.DataFrame()
    text = _repair_missing_newlines(text)
    try:
        df = pd.read_csv(
            io.StringIO(text),
            header=None,
            na_filter=False,
            engine="c",
        )
    except Exception as e:
        print(f"[WARN] parse {path} failed: {e}")
        return pd.DataFrame()
    if df.empty:
        return df

    # 识别表头。
    if any(_is_header_cell(x) for x in df.iloc[0]):
        df.columns = [str(x).strip() for x in df.iloc[0]]
        df = df.iloc[1:].reset_index(drop=True)
    else:
        n = df.shape[1]
        if n == 5:
            df.columns = [
                "timestamp",
                "timestamp_us",
                "voltage_mv",
                "current_ua",
                "power_uw",
            ]
        elif n == 6:
            df.columns = [
                "timestamp",
                "timestamp_us",
                "voltage_mv",
                "current_ua",
                "power_uw",
                "rel_time_s",
            ]
        elif n == 7:
            df.columns = [
                "timestamp",
                "timestamp_us",
                "voltage_mv",
                "voltage_v",
                "current_ua",
                "current_ma",
                "power_mw",
            ]
        else:
            base_cols = [
                "timestamp",
                "timestamp_us",
                "voltage_mv",
                "voltage_v",
                "current_ua",
                "current_ma",
                "power_mw",
                "power_uw",
                "rel_time_s",
            ]
            if n <= len(base_cols):
                df.columns = base_cols[:n]
            else:
                df.columns = base_cols + [
                    f"extra_{i}" for i in range(n - len(base_cols))
                ]

    numeric_cols = [
        "timestamp_us",
        "voltage_mv",
        "voltage_v",
        "current_ua",
        "current_ma",
        "power_mw",
        "power_uw",
        "rel_time_s",
    ]
    for c in numeric_cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


# ───────────────────────── session 安全过滤 ─────────────────────────
def _apply_capture_window(df, args):
    """按显式 capture 窗口过滤数据。"""
    if df.empty or args is None:
        return df, 0
    pre_roll_us = 2_000_000
    post_roll_us = 2_000_000
    start_us = int(getattr(args, "start_us", 0) or 0)
    end_us = int(getattr(args, "end_us", 0) or 0)
    window_s = float(getattr(args, "capture_window_s", 0.0) or 0.0)
    if start_us > 0 and end_us <= 0 and window_s > 0.0:
        end_us = int(start_us + window_s * 1_000_000.0)
    before = len(df)
    if start_us > 0:
        df = df[df["timestamp_us"] >= start_us - pre_roll_us]
    if end_us > 0:
        df = df[df["timestamp_us"] <= end_us + post_roll_us]
    return df, before - len(df)


def _split_sessions(df, gap_us):
    """按时间空窗切分会话。"""
    if df.empty:
        return []
    ts = df["timestamp_us"].to_numpy()
    starts = [0]
    for i in range(1, len(ts)):
        if ts[i] - ts[i - 1] > gap_us:
            starts.append(i)
    ends = starts[1:] + [len(ts)]
    sessions = []
    for idx, (s, e) in enumerate(zip(starts, ends)):
        if e <= s:
            continue
        st = int(ts[s])
        en = int(ts[e - 1])
        n = int(e - s)
        duration_s = (en - st) / 1_000_000.0
        sessions.append({
            "session": idx,
            "start_us": st,
            "end_us": en,
            "n_samples": n,
            "duration_s": duration_s,
            "slice": (s, e),
        })
    return sessions


def _select_session_df(df, sessions, mode):
    """选择要分析的 session。"""
    if df.empty or not sessions:
        return df, None
    if mode == "all":
        return df, {
            "session": "all",
            "n_sessions": len(sessions),
        }
    if mode == "longest":
        best = max(
            sessions,
            key=lambda x: (x["duration_s"], x["start_us"]),
        )
    elif mode == "latest":
        best = max(
            sessions,
            key=lambda x: x["start_us"],
        )
    else:
        try:
            idx = int(mode)
        except Exception:
            idx = -1
        best = None
        for s in sessions:
            if s["session"] == idx:
                best = s
                break
        if best is None:
            best = sessions[-1]
    s, e = best["slice"]
    return df.iloc[s:e].copy(), best


# ───────────────────────── trace 加载 ─────────────────────────
def load_traces(input_path, args=None):
    files = _list_trace_files(input_path)
    frames = []
    for f in files:
        if _is_derived_file(f):
            print(f"[WARN] Using derived file as input: {f}")
        frame = _read_one(f)
        if not frame.empty:
            frames.append(frame)
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    raw_n = len(df)

    # timestamp_us 与 timestamp 互补。
    if "timestamp" in df.columns:
        dt = _to_datetime_utc(df["timestamp"])
    else:
        dt = pd.Series([pd.NaT] * len(df))
    if "timestamp_us" not in df.columns:
        df["timestamp_us"] = np.nan
    df["timestamp_us"] = pd.to_numeric(df["timestamp_us"], errors="coerce")
    bad_ts_mask = df["timestamp_us"].isna() | (df["timestamp_us"] <= 0)
    if dt.notna().any():
        us_from_dt = pd.Series(np.nan, index=df.index, dtype="float64")
        mask = bad_ts_mask & dt.notna()
        if mask.any():
            us_from_dt[mask] = dt[mask].apply(
                lambda x: int(x.timestamp() * 1_000_000.0)
            )
            df.loc[mask, "timestamp_us"] = us_from_dt[mask]

    bad_timestamp = int(
        df["timestamp_us"].isna().sum() + (df["timestamp_us"] <= 0).sum()
    )

    # 原始非单调 / 重复统计。
    raw_diff = df["timestamp_us"].diff()
    n_nonmonotonic = int((raw_diff <= 0).sum())
    n_duplicate = int(df["timestamp_us"].duplicated().sum())

    # 删除无效时间戳。
    df = df.dropna(subset=["timestamp_us"]).copy()
    df = df[df["timestamp_us"] > 0]

    # 补齐 voltage / current。
    before = len(df)
    if "voltage_mv" not in df.columns:
        if "voltage_v" in df.columns:
            df["voltage_mv"] = pd.to_numeric(df["voltage_v"], errors="coerce") * 1000.0
        else:
            df["voltage_mv"] = np.nan
    if "current_ua" not in df.columns:
        if "current_ma" in df.columns:
            df["current_ua"] = pd.to_numeric(df["current_ma"], errors="coerce") * 1000.0
        else:
            df["current_ua"] = np.nan
    df["voltage_mv"] = pd.to_numeric(df["voltage_mv"], errors="coerce")
    df["current_ua"] = pd.to_numeric(df["current_ua"], errors="coerce")
    df = df.dropna(subset=["voltage_mv", "current_ua"]).copy()
    invalid_measurements = before - len(df)

    if df.empty:
        out = pd.DataFrame()
        out.attrs["raw_metrics"] = {
            "raw_samples": raw_n,
            "bad_timestamp": bad_timestamp,
            "invalid_measurements": invalid_measurements,
            "duplicate_timestamps": n_duplicate,
            "nonmonotonic_samples": n_nonmonotonic,
            "repaired_timestamps": 0,
            "files": len(files),
            "sessions_detected": 0,
            "selected_session": None,
        }
        return out

    # 按时间排序。
    df.sort_values("timestamp_us", inplace=True, kind="mergesort")
    df.reset_index(drop=True, inplace=True)

    # 显式 capture 窗口过滤。
    df, dropped_window = _apply_capture_window(df, args)
    if df.empty:
        out = pd.DataFrame()
        out.attrs["raw_metrics"] = {
            "raw_samples": raw_n,
            "bad_timestamp": bad_timestamp,
            "invalid_measurements": invalid_measurements,
            "duplicate_timestamps": n_duplicate,
            "nonmonotonic_samples": n_nonmonotonic,
            "repaired_timestamps": 0,
            "files": len(files),
            "sessions_detected": 0,
            "selected_session": None,
            "dropped_by_window": dropped_window,
        }
        return out
    df.reset_index(drop=True, inplace=True)

    # session 检测与选择。
    if args is not None:
        session_gap_ms = float(getattr(args, "session_gap_ms", 1000.0) or 1000.0)
        session_mode = str(getattr(args, "session", "latest") or "latest")
    else:
        session_gap_ms = 1000.0
        session_mode = "latest"
    session_gap_us = int(session_gap_ms * 1000.0)
    sessions = _split_sessions(df, session_gap_us)
    if len(sessions) > 1:
        print("[WARN] Multiple trace sessions detected:")
        for s in sessions:
            st = pd.to_datetime(s["start_us"], unit="us", utc=True)
            en = pd.to_datetime(s["end_us"], unit="us", utc=True)
            print(
                f"  session={s['session']} "
                f"start={st} "
                f"end={en} "
                f"duration={s['duration_s']:.3f}s "
                f"samples={s['n_samples']}"
            )
    df, selected = _select_session_df(df, sessions, session_mode)
    if selected is not None and session_mode != "all":
        if "start_us" in selected:
            st = pd.to_datetime(selected["start_us"], unit="us", utc=True)
            en = pd.to_datetime(selected["end_us"], unit="us", utc=True)
            print(
                f"[i] Selected session={selected['session']} "
                f"start={st} "
                f"end={en} "
                f"duration={selected['duration_s']:.3f}s "
                f"samples={selected['n_samples']}"
            )
        else:
            print(f"[i] Selected session mode={selected.get('session')}")
    df.reset_index(drop=True, inplace=True)

    if df.empty:
        out = pd.DataFrame()
        out.attrs["raw_metrics"] = {
            "raw_samples": raw_n,
            "bad_timestamp": bad_timestamp,
            "invalid_measurements": invalid_measurements,
            "duplicate_timestamps": n_duplicate,
            "nonmonotonic_samples": n_nonmonotonic,
            "repaired_timestamps": 0,
            "files": len(files),
            "sessions_detected": len(sessions),
            "selected_session": selected,
            "dropped_by_window": dropped_window,
        }
        return out

    # 在单个 session 内修复重复 / 非单调时间戳。
    dt_raw = df["timestamp_us"].diff().dropna().astype("float64")
    dt_pos = dt_raw[dt_raw > 0]
    if len(dt_pos):
        step_us = int(round(float(dt_pos.median())))
    else:
        step_us = 1000
    if step_us <= 0:
        step_us = 1000

    ts = df["timestamp_us"].astype(np.int64).copy()
    last = -1
    repaired = 0
    for i, v in enumerate(ts):
        if v > last:
            last = v
        else:
            last = last + step_us
            ts[i] = last
            repaired += 1
    df["timestamp_us_raw"] = df["timestamp_us"].astype(np.int64)
    df["timestamp_us"] = ts

    # 派生物理量。
    df["voltage_v"] = df["voltage_mv"] / 1000.0
    df["current_ma"] = df["current_ua"] / 1000.0
    df["power_mw"] = df["voltage_mv"] * df["current_ua"] / 1e6
    df["power_uw"] = df["voltage_mv"] * df["current_ua"] / 1e3

    base_us = int(df["timestamp_us"].iloc[0])
    df["rel_time_s"] = (df["timestamp_us"] - base_us) / 1_000_000.0

    dt_utc = pd.to_datetime(df["timestamp_us"], unit="us", utc=True)
    df["timestamp"] = dt_utc.dt.strftime("%Y-%m-%d %H:%M:%S.%f") + "+00:00"
    df["timestamp_dt"] = dt_utc.dt.tz_localize(None)

    df.attrs["raw_metrics"] = {
        "raw_samples": raw_n,
        "bad_timestamp": bad_timestamp,
        "invalid_measurements": invalid_measurements,
        "duplicate_timestamps": n_duplicate,
        "nonmonotonic_samples": n_nonmonotonic,
        "repaired_timestamps": repaired,
        "files": len(files),
        "sessions_detected": len(sessions),
        "selected_session": selected,
        "dropped_by_window": dropped_window,
    }
    return df


# ───────────────────────── 趋势滤波（绘图叠加用） ─────────────────────────
def _odd(n):
    """取不小于 n 的奇数：中值/均值窗口需对称，center 才真正零相位。"""
    n = int(max(3, n))
    return n if n % 2 == 1 else n + 1


def _filter_series(s, median_win, smooth_win):
    """中值剔除单向脉冲/毛刺，再移动平均抹平中值的阶梯残留。

    center=True 让趋势线与原始波形时间对齐（无相位延迟）；
    min_periods=1 使首尾边缘也有输出，避免叠加线断头。
    """
    med = s.rolling(window=median_win, center=True, min_periods=1).median()
    return med.rolling(window=smooth_win, center=True, min_periods=1).mean()


def apply_filter(df, args):
    """按实测采样率自适应窗口，为 V/I/P 各加一列 *_filt 趋势线。

    为何中值+均值串联：本 trace 毛刺是密集单向脉冲，均值会被脉冲
    拉偏、纯中值留阶梯感，二者串联最稳。滤波仅服务于趋势叠加与
    落盘附加列，不进入 phase/sampling 统计，原有指标保持不变。
    返回是否真正施加滤波，供 main 决定落盘与叠加。
    """
    if getattr(args, "no_filter", False):
        return False
    dt = df["timestamp_us"].diff().dropna().astype("float64")
    dt = dt[dt > 0]
    median_dt = float(dt.median()) if len(dt) else 0.0
    fs = 1_000_000.0 / median_dt if median_dt > 0.0 else 862.0
    win_s = float(getattr(args, "filter_window_s", 0.05) or 0.05)
    median_win = _odd(round(fs * win_s))
    smooth_win = _odd(max(3, median_win // 2))
    for src, dst in (
        ("voltage_v", "voltage_v_filt"),
        ("current_ma", "current_ma_filt"),
        ("power_mw", "power_mw_filt"),
    ):
        if src in df.columns:
            df[dst] = _filter_series(df[src], median_win, smooth_win)
    print(
        f"[i] filter: fs~{fs:.0f}Hz median_win={median_win} "
        f"smooth_win={smooth_win} (window={win_s:.3f}s)"
    )
    return True


# ───────────────────────── 采样率诊断 ─────────────────────────
def _auto_thresholds(df, args=None):
    """计算采样周期、overrun 阈值、绘图断线阈值。"""
    dt_us = df["timestamp_us"].diff().dropna().astype("float64")
    dt_us = dt_us[dt_us > 0]
    median_dt_us = float(dt_us.median()) if len(dt_us) else 0.0

    if args is not None and getattr(args, "expected_fs", 0.0) > 0.0:
        expected_period_us = 1_000_000.0 / float(args.expected_fs)
    else:
        expected_period_us = median_dt_us

    if args is not None and getattr(args, "overrun_threshold_ms", 0.0) > 0.0:
        overrun_threshold_us = float(args.overrun_threshold_ms) * 1000.0
    else:
        overrun_threshold_us = (
            expected_period_us * 1.5 if expected_period_us > 0.0 else 0.0
        )

    if args is not None and getattr(args, "plot_max_gap_ms", 0.0) > 0.0:
        plot_gap_threshold_us = float(args.plot_max_gap_ms) * 1000.0
    else:
        plot_gap_threshold_us = max(
            100_000.0,
            100.0 * median_dt_us if median_dt_us > 0.0 else 100_000.0,
        )
    return expected_period_us, overrun_threshold_us, plot_gap_threshold_us


def sampling_summary(df, out_dir, args=None):
    metrics = {}
    if df.empty:
        out = pd.DataFrame([metrics])
        out.to_csv(os.path.join(out_dir, "sampling_summary.csv"), index=False)
        print("[ERR] Empty trace")
        return metrics

    raw = df.attrs.get("raw_metrics", {})
    n_samples = len(df)
    first_us = int(df["timestamp_us"].iloc[0])
    last_us = int(df["timestamp_us"].iloc[-1])
    duration_s = (last_us - first_us) / 1_000_000.0

    dt_us = df["timestamp_us"].diff().dropna().astype("float64")
    n_negative_dt = int((dt_us < 0).sum())
    n_zero_dt = int((dt_us == 0).sum())
    dt_pos = dt_us[dt_us > 0]

    if len(dt_pos):
        dt_mean_us = float(dt_pos.mean())
        dt_median_us = float(dt_pos.median())
        dt_min_us = float(dt_pos.min())
        dt_max_us = float(dt_pos.max())
        dt_p99_us = float(np.percentile(dt_pos, 99))
        dt_std_us = float(dt_pos.std())
        fs_mean_hz = 1_000_000.0 / dt_mean_us if dt_mean_us > 0.0 else 0.0
        fs_median_hz = 1_000_000.0 / dt_median_us if dt_median_us > 0.0 else 0.0
        fs_min_hz = 1_000_000.0 / dt_max_us if dt_max_us > 0.0 else 0.0
        fs_max_hz = 1_000_000.0 / dt_min_us if dt_min_us > 0.0 else 0.0
    else:
        dt_mean_us = 0.0
        dt_median_us = 0.0
        dt_min_us = 0.0
        dt_max_us = 0.0
        dt_p99_us = 0.0
        dt_std_us = 0.0
        fs_mean_hz = 0.0
        fs_median_hz = 0.0
        fs_min_hz = 0.0
        fs_max_hz = 0.0

    expected_period_us, overrun_threshold_us, plot_gap_threshold_us = \
        _auto_thresholds(df, args)

    if overrun_threshold_us > 0.0 and expected_period_us > 0.0:
        overrun_gaps = dt_pos[dt_pos > overrun_threshold_us]
        n_overrun_gaps = int(len(overrun_gaps))
        if len(overrun_gaps):
            periods = np.rint(overrun_gaps.to_numpy() / expected_period_us)
            missed = np.maximum(periods.astype(np.int64) - 1, 0)
            estimated_missed_samples = int(np.sum(missed))
        else:
            estimated_missed_samples = 0
    else:
        n_overrun_gaps = 0
        estimated_missed_samples = 0

    if plot_gap_threshold_us > 0.0:
        n_plot_gap_breaks = int((dt_pos > plot_gap_threshold_us).sum())
    else:
        n_plot_gap_breaks = 0

    selected = raw.get("selected_session")
    if isinstance(selected, dict):
        selected_session = selected.get("session")
        sessions_detected = raw.get("sessions_detected", 0)
    else:
        selected_session = None
        sessions_detected = raw.get("sessions_detected", 0)

    metrics.update({
        "raw_samples": int(raw.get("raw_samples", 0)),
        "bad_timestamp": int(raw.get("bad_timestamp", 0)),
        "invalid_measurements": int(raw.get("invalid_measurements", 0)),
        "duplicate_timestamps": int(raw.get("duplicate_timestamps", 0)),
        "nonmonotonic_samples": int(raw.get("nonmonotonic_samples", 0)),
        "repaired_timestamps": int(raw.get("repaired_timestamps", 0)),
        "sessions_detected": int(sessions_detected),
        "selected_session": selected_session,
        "n_samples": n_samples,
        "first_timestamp": str(df["timestamp"].iloc[0]),
        "last_timestamp": str(df["timestamp"].iloc[-1]),
        "duration_s": round(duration_s, 6),
        "dt_mean_ms": round(dt_mean_us / 1000.0, 6),
        "dt_median_ms": round(dt_median_us / 1000.0, 6),
        "dt_min_ms": round(dt_min_us / 1000.0, 6),
        "dt_max_ms": round(dt_max_us / 1000.0, 6),
        "dt_p99_ms": round(dt_p99_us / 1000.0, 6),
        "dt_std_ms": round(dt_std_us / 1000.0, 6),
        "fs_mean_hz": round(fs_mean_hz, 3),
        "fs_median_hz": round(fs_median_hz, 3),
        "fs_min_hz": round(fs_min_hz, 3),
        "fs_max_hz": round(fs_max_hz, 3),
        "expected_period_us": round(expected_period_us, 3),
        "overrun_threshold_us": round(overrun_threshold_us, 3),
        "overrun_gaps": n_overrun_gaps,
        "estimated_missed_samples": estimated_missed_samples,
        "max_gap_ms": round(dt_max_us / 1000.0, 6),
        "plot_gap_threshold_us": round(plot_gap_threshold_us, 3),
        "plot_gap_breaks": n_plot_gap_breaks,
    })

    out = pd.DataFrame([metrics])
    out.to_csv(os.path.join(out_dir, "sampling_summary.csv"), index=False)
    print(
        f"[i] {n_samples} samples | "
        f"{df['timestamp'].iloc[0]} -> {df['timestamp'].iloc[-1]} | "
        f"fs={fs_median_hz:.1f}Hz(median) {fs_mean_hz:.1f}Hz(mean) | "
        f"overrun_gaps={n_overrun_gaps} missed≈{estimated_missed_samples} | "
        f"repaired_ts={metrics['repaired_timestamps']}"
    )
    df.attrs["plot_gap_threshold_us"] = plot_gap_threshold_us
    return metrics


# ───────────────────────── events ─────────────────────────
def _coerce_event_us(value, column_name=""):
    """将事件时间统一转换为 timestamp_us。"""
    if value is None:
        return None
    if isinstance(value, (int, float, np.integer, np.floating)):
        v = float(value)
        col = str(column_name).lower()
        if "us" in col:
            return int(v)
        if "ms" in col:
            return int(v * 1_000.0)
        if "s" in col:
            return int(v * 1_000_000.0)
        if abs(v) >= 1_000_000_000_000.0:
            return int(v)
        if abs(v) >= 1_000_000_000.0:
            return int(v * 1_000_000.0)
        return int(v)
    s = str(value).strip()
    if not s:
        return None
    try:
        if s.lstrip("+-").isdigit():
            v = float(s)
            if abs(v) >= 1_000_000_000_000.0:
                return int(v)
            if abs(v) >= 1_000_000_000.0:
                return int(v * 1_000_000.0)
            return int(v)
    except Exception:
        pass
    dt = _to_datetime_utc(pd.Series([s])).iloc[0]
    if pd.isna(dt):
        return None
    return int(dt.timestamp() * 1_000_000.0)


def load_events(path):
    if not path:
        return pd.DataFrame()
    if not os.path.exists(path):
        print(f"[WARN] events file not found: {path}")
        return pd.DataFrame()
    records = []
    if path.lower().endswith(".json"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as e:
            print(f"[WARN] load events failed: {e}")
            return pd.DataFrame()
        if isinstance(raw, dict):
            raw = raw.get("events", [raw])
        if not isinstance(raw, list):
            raw = [raw]
        for item in raw:
            if not isinstance(item, dict):
                continue
            ts = None
            for k in ("timestamp_us", "us", "timestamp", "time", "t"):
                if k in item:
                    ts = _coerce_event_us(item[k], k)
                    if ts is not None:
                        break
            label = (
                item.get("label")
                or item.get("phase")
                or item.get("event")
                or item.get("name")
                or ""
            )
            if ts is not None:
                records.append({
                    "timestamp_us": int(ts),
                    "label": str(label),
                })
    else:
        try:
            ev = pd.read_csv(path)
        except Exception as e:
            print(f"[WARN] load events failed: {e}")
            return pd.DataFrame()
        ev.columns = [str(c).strip().lower() for c in ev.columns]
        ts_col = None
        for c in ("timestamp_us", "us", "timestamp", "time", "t"):
            if c in ev.columns:
                ts_col = c
                break
        label_col = None
        for c in ("label", "phase", "event", "name"):
            if c in ev.columns:
                label_col = c
                break
        if ts_col is None:
            print("[WARN] events file has no timestamp column")
            return pd.DataFrame()
        for _, row in ev.iterrows():
            ts = _coerce_event_us(row[ts_col], ts_col)
            label = "" if label_col is None else row[label_col]
            if ts is not None:
                records.append({
                    "timestamp_us": int(ts),
                    "label": str(label),
                })
    if not records:
        return pd.DataFrame()
    events = pd.DataFrame(records)
    events.sort_values("timestamp_us", inplace=True, kind="mergesort")
    events.reset_index(drop=True, inplace=True)
    return events


def pair_events(events):
    if events is None or events.empty:
        return []
    records = events.to_dict("records")
    start_kw = ("start", "begin", "on", "rise", "press")
    stop_kw = ("stop", "end", "off", "fall", "release")
    pairs = []
    open_start = None
    open_label = ""
    for r in records:
        label = str(r.get("label", "")).lower()
        ts = r.get("timestamp_us")
        if ts is None:
            continue
        if any(k in label for k in start_kw):
            open_start = int(ts)
            open_label = label
        elif any(k in label for k in stop_kw):
            if open_start is not None:
                pairs.append((open_start, int(ts), open_label or label))
                open_start = None
                open_label = ""
    if pairs:
        return pairs
    # 若无明确 start/stop 语义，则按相邻事件配对。
    for i in range(0, len(records) - 1, 2):
        t0 = records[i].get("timestamp_us")
        t1 = records[i + 1].get("timestamp_us")
        if t0 is None or t1 is None:
            continue
        label = str(records[i].get("label", "") or f"phase{i // 2}")
        pairs.append((int(t0), int(t1), label))
    return pairs


def phase_summary(df, pairs):
    cols = [
        "phase",
        "avg_voltage_v",
        "avg_current_ma",
        "avg_power_mw",
        "peak_power_mw",
        "duration_ms",
        "energy_mj",
        "n_samples",
    ]
    if df.empty or not pairs:
        return pd.DataFrame(columns=cols)
    rows = []
    for idx, p in enumerate(pairs):
        t0, t1, label = p
        if t0 is None or t1 is None:
            continue
        t0 = int(t0)
        t1 = int(t1)
        if t1 < t0:
            t0, t1 = t1, t0
        sub = df[(df["timestamp_us"] >= t0) & (df["timestamp_us"] <= t1)]
        n = len(sub)
        if n == 0:
            continue
        duration_ms = (t1 - t0) / 1000.0
        avg_voltage_v = float(sub["voltage_v"].mean())
        avg_current_ma = float(sub["current_ma"].mean())
        avg_power_mw = float(sub["power_mw"].mean())
        peak_power_mw = float(sub["power_mw"].max())
        energy_mj = avg_power_mw * duration_ms / 1000.0
        rows.append({
            "phase": str(label or f"phase{idx}")[:32],
            "avg_voltage_v": round(avg_voltage_v, 6),
            "avg_current_ma": round(avg_current_ma, 6),
            "avg_power_mw": round(avg_power_mw, 6),
            "peak_power_mw": round(peak_power_mw, 6),
            "duration_ms": round(duration_ms, 3),
            "energy_mj": round(energy_mj, 6),
            "n_samples": n,
        })
    return pd.DataFrame(rows, columns=cols)


# ───────────────────────── 绘图 ─────────────────────────
def _plot_chunks(df, threshold_us):
    """按空窗切分绘图数据，避免跨 session 连线。"""
    if threshold_us <= 0 or len(df) < 2:
        yield df
        return
    diffs = df["timestamp_us"].diff().fillna(0).to_numpy()
    start = 0
    for i in range(1, len(df)):
        if diffs[i] > threshold_us:
            yield df.iloc[start:i]
            start = i
    yield df.iloc[start:]


def _format_rel_time(seconds):
    """根据 trace 时长自适应格式化相对时间刻度标签。"""
    abs_s = abs(seconds)
    if abs_s < 1.0:
        return f"{seconds * 1000:.1f} ms"
    elif abs_s < 60.0:
        return f"{seconds:.3f} s"
    elif abs_s < 3600.0:
        m = int(seconds // 60)
        s = seconds - m * 60
        return f"{m}:{s:06.3f}"
    else:
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = seconds % 60
        return f"{h}:{m:02d}:{s:06.3f}"


def _choose_major_interval(duration_s):
    """根据 trace 总时长选择主刻度间隔（秒）。"""
    if duration_s <= 0.2:
        return 0.02
    elif duration_s <= 0.5:
        return 0.05
    elif duration_s <= 2.0:
        return 0.2
    elif duration_s <= 5.0:
        return 0.5
    elif duration_s <= 10.0:
        return 1.0
    elif duration_s <= 30.0:
        return 2.0
    elif duration_s <= 60.0:
        return 5.0
    elif duration_s <= 300.0:
        return 30.0
    elif duration_s <= 600.0:
        return 60.0
    elif duration_s <= 3600.0:
        return 300.0
    else:
        return 600.0


def plot_profile(df, pairs, out, plot_gap_threshold_us=0):
    """绘制 V / I / P 三通道时间序列图。

    改进：
    - 主 X 轴使用相对时间（秒），自适应刻度格式；
    - 顶部 X 轴显示绝对 UTC 时间（HH:MM:SS.mmm）；
    - 主/次双层网格；
    - 事件区间标注；
    - 标题含起止时间、时长、样本数；
    - 若存在 *_filt 列，则原始波形淡化作背景、滤波趋势线加粗叠加。
    """
    if df.empty:
        return

    duration_s = float(df["rel_time_s"].iloc[-1])
    if duration_s <= 0:
        duration_s = 1.0

    fig, axes = plt.subplots(
        3, 1, sharex=True, figsize=(13, 7.5),
        gridspec_kw={"hspace": 0.06},
    )

    C_V = "#1f77b4"
    C_I = "#d62728"
    C_P = "#2ca02c"
    C_EVT = "#7f7f7f"

    # 有趋势线时把原始毛刺淡化为背景，凸显滤波曲线；无则保持原样。
    has_filt = "voltage_v_filt" in df.columns
    raw_lw = 0.6 if has_filt else 0.8
    raw_alpha = 0.40 if has_filt else 1.0

    # ── 绘制数据（按空窗分段） ──
    for chunk in _plot_chunks(df, plot_gap_threshold_us):
        if chunk.empty:
            continue
        x = chunk["rel_time_s"]
        axes[0].plot(x, chunk["voltage_v"],  color=C_V, linewidth=raw_lw, alpha=raw_alpha)
        axes[1].plot(x, chunk["current_ma"], color=C_I, linewidth=raw_lw, alpha=raw_alpha)
        axes[2].plot(x, chunk["power_mw"],   color=C_P, linewidth=raw_lw, alpha=raw_alpha)
        if has_filt:
            # 同色加粗、不透明，浮于毛刺云之上作为趋势线。
            axes[0].plot(x, chunk["voltage_v_filt"],  color=C_V, linewidth=1.7, alpha=1.0)
            axes[1].plot(x, chunk["current_ma_filt"], color=C_I, linewidth=1.7, alpha=1.0)
            axes[2].plot(x, chunk["power_mw_filt"],   color=C_P, linewidth=1.7, alpha=1.0)

    axes[0].set_ylabel("Voltage (V)",  fontsize=9)
    axes[1].set_ylabel("Current (mA)", fontsize=9)
    axes[2].set_ylabel("Power (mW)",   fontsize=9)

    # ── 事件标注 ──
    base_us = int(df["timestamp_us"].iloc[0])
    for t0, t1, label in pairs:
        if t0 is None or t1 is None:
            continue
        r0 = (int(t0) - base_us) / 1_000_000.0
        r1 = (int(t1) - base_us) / 1_000_000.0
        for ax in axes:
            ax.axvspan(r0, r1, color=C_EVT, alpha=0.08, linewidth=0)
            ax.axvline(r0, color=C_EVT, linestyle="--", linewidth=0.8)
        if label:
            axes[0].annotate(
                str(label)[:20],
                xy=(r0, axes[0].get_ylim()[1]),
                fontsize=7, color=C_EVT, fontweight="bold",
                xytext=(3, -2), textcoords="offset points",
            )

    # ── 趋势线图例（按通道色自洽，线宽/透明度区分 raw 与 filtered） ──
    if has_filt:
        for ax, color in zip(axes, (C_V, C_I, C_P)):
            h_raw = Line2D([0], [0], color=color, lw=raw_lw, alpha=raw_alpha, label="raw")
            h_fil = Line2D([0], [0], color=color, lw=1.7, alpha=1.0, label="filtered")
            ax.legend(
                handles=[h_raw, h_fil],
                loc="upper right",
                fontsize=6.5,
                framealpha=0.9,
                handlelength=1.6,
                borderpad=0.3,
            )

    # ── 主 X 轴：相对时间 ──
    ax_bottom = axes[-1]
    ax_bottom.set_xlabel("Relative Time", fontsize=9)

    major_s = _choose_major_interval(duration_s)
    ax_bottom.xaxis.set_major_locator(MultipleLocator(major_s))
    ax_bottom.xaxis.set_minor_locator(MultipleLocator(major_s / 5.0))
    ax_bottom.xaxis.set_major_formatter(
        FuncFormatter(lambda v, _: _format_rel_time(v))
    )

    # ── 顶部 X 轴：绝对 UTC 时间 ──
    ax_top = axes[0].twiny()
    ax_top.set_xlim(ax_bottom.get_xlim())

    # 在主刻度位置标注绝对时间
    major_ticks = ax_bottom.get_xticks()
    abs_labels = []
    for t in major_ticks:
        abs_us = base_us + int(t * 1_000_000)
        dt_tick = pd.to_datetime(abs_us, unit="us", utc=True)
        abs_labels.append(
            dt_tick.strftime("%H:%M:%S.") + f"{dt_tick.microsecond // 1000:03d}"
        )

    ax_top.set_xticks(major_ticks)
    ax_top.set_xticklabels(abs_labels, fontsize=7, color="#555555")
    ax_top.set_xlabel("UTC (HH:MM:SS.mmm)", fontsize=8, color="#555555")
    ax_top.tick_params(axis="x", colors="#555555", labelsize=7)

    # ── 网格与样式 ──
    for ax in axes:
        ax.grid(True, which="major", alpha=0.35, linewidth=0.6)
        ax.grid(True, which="minor", alpha=0.15, linewidth=0.4)
        ax.tick_params(labelsize=8)
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)

    # 顶部轴保留 top spine 以显示刻度
    axes[0].spines["top"].set_visible(True)
    axes[0].spines["top"].set_color("#999999")

    # ── 标题 ──
    t0_str = df["timestamp"].iloc[0][:23]
    fig.suptitle(
        f"Power Trace  ·  {t0_str} UTC  ·  {duration_s:.3f} s  ·  {len(df)} samples",
        fontsize=10, fontweight="bold", y=0.998,
    )

    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)


# ───────────────────────── main ─────────────────────────
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("--events", default=None)
    ap.add_argument("--out-dir", default="./results")
    ap.add_argument(
        "--expected-fs",
        type=float,
        default=0.0,
        help="Expected sampling frequency (Hz). 0=auto from median dt.",
    )
    ap.add_argument(
        "--overrun-threshold-ms",
        type=float,
        default=0.0,
        help="dt above this is counted as overrun/missed-sample gap. 0=1.5*expected period.",
    )
    ap.add_argument(
        "--plot-max-gap-ms",
        type=float,
        default=0.0,
        help="Break plot line across gaps larger than this. 0=auto.",
    )
    ap.add_argument(
        "--start-us",
        type=int,
        default=0,
        help="Capture start timestamp in us. Used to reject stale samples.",
    )
    ap.add_argument(
        "--end-us",
        type=int,
        default=0,
        help="Capture end timestamp in us.",
    )
    ap.add_argument(
        "--capture-window-s",
        type=float,
        default=0.0,
        help="Capture duration in seconds. Used with --start-us.",
    )
    ap.add_argument(
        "--session",
        default="latest",
        help="latest | longest | all | session_index",
    )
    ap.add_argument(
        "--session-gap-ms",
        type=float,
        default=1000.0,
        help="Gap threshold to split sessions. Default 1000 ms.",
    )
    ap.add_argument(
        "--no-filter",
        action="store_true",
        help="Disable trend-filter overlay; plot raw only.",
    )
    ap.add_argument(
        "--filter-window-s",
        type=float,
        default=0.05,
        help="Median-filter window in seconds (smooth window = half of it); "
             "auto-scaled by measured fs. Larger = smoother trend. Default 0.05.",
    )
    args = ap.parse_args(argv)

    os.makedirs(args.out_dir, exist_ok=True)

    df = load_traces(args.input, args)
    if df.empty:
        print("[ERR] Empty trace")
        return 1

    # 趋势滤波：仅追加 *_filt 列，不改原有统计逻辑。
    filtered = apply_filter(df, args)

    sampling_summary(df, args.out_dir, args)

    events = load_events(args.events)
    pairs = pair_events(events)

    # 导出 trace_data.csv（前 9 列不变；滤波列追加于末尾，便于后续复用）。
    trace_cols = [
        "timestamp",
        "timestamp_us",
        "voltage_mv",
        "voltage_v",
        "current_ua",
        "current_ma",
        "power_mw",
        "power_uw",
        "rel_time_s",
    ]
    if filtered:
        trace_cols += ["voltage_v_filt", "current_ma_filt", "power_mw_filt"]
    trace_out = os.path.join(args.out_dir, "trace_data.csv")
    df[trace_cols].to_csv(trace_out, index=False)

    # 导出 phase_summary.csv。
    phase_cols = [
        "phase",
        "avg_voltage_v",
        "avg_current_ma",
        "avg_power_mw",
        "peak_power_mw",
        "duration_ms",
        "energy_mj",
        "n_samples",
    ]
    ph = phase_summary(df, pairs)
    phase_out = os.path.join(args.out_dir, "phase_summary.csv")
    ph.to_csv(phase_out, index=False)

    if not ph.empty:
        print(
            f"{'phase':<12} "
            f"{'V':>6} "
            f"{'mA':>7} "
            f"{'mW':>7} "
            f"{'pk_mW':>7} "
            f"{'ms':>7} "
            f"{'mJ':>7} "
            f"{'N':>6}"
        )
        print("-" * 68)
        for _, r in ph.iterrows():
            print(
                f"{r['phase']:<12} "
                f"{r['avg_voltage_v']:>6.3f} "
                f"{r['avg_current_ma']:>7.3f} "
                f"{r['avg_power_mw']:>7.3f} "
                f"{r['peak_power_mw']:>7.3f} "
                f"{r['duration_ms']:>7.1f} "
                f"{r['energy_mj']:>7.4f} "
                f"{r['n_samples']:>6}"
            )
    else:
        print(
            f"[i] No events. "
            f"V={df['voltage_v'].mean():.3f}V "
            f"I={df['current_ma'].mean():.3f}mA "
            f"P={df['power_mw'].mean():.3f}mW"
        )

    plot_gap_threshold_us = df.attrs.get("plot_gap_threshold_us", 0)
    fig_out = os.path.join(args.out_dir, "power_profile.png")
    plot_profile(df, pairs, fig_out, plot_gap_threshold_us)
    print(f"[i] Figure -> {fig_out}")
    print(f"[i] Results -> {args.out_dir}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())

