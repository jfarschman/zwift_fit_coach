#!/usr/bin/env python3
"""Longitudinal health & fitness analyzer for Zwift FIT telemetry.

Reads data/rides/*.json and data/rides_summary.json, computes cleaned HR,
cardiovascular trends, peak 1m/5m power, post-climb HRR-60, and anomaly flags,
then writes:
  1. Enriched data/rides_summary.json
  2. Self-contained local HTML report (reports/health_report.html)
  3. NotebookLM-ready Markdown briefing (reports/notebooklm_summary.md)
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
from statistics import median
import sys
import time
from typing import Any


VALID_HR_MIN = 40
ARTIFACT_HR_MAX = 190
HR_MEDIAN_WINDOW = 5
HR_COVERAGE_GATE_PCT = 85.0
MIN_TREND_DURATION_SEC = 1200  # 20 minutes; shorter rides tagged WARMUP_FLUSH
PAUSE_DELTA_SEC = 1800
EF_DROP_THRESHOLD = 0.12  # >12% below 90-day rolling baseline
EF_BASELINE_MIN_RIDES = 3
MAX_CONTIGUOUS_GAP_SEC = 5
HRR_MIN_PRE_PWR_W = 50.0
HRR_PWR_DROP_RATIO = 0.60  # >=40% power drop
HRR_MIN_SAMPLES_IN_60S = 45


def _parse_iso_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _mean(vals: list[float]) -> float | None:
    if not vals:
        return None
    return sum(vals) / len(vals)


def _fmt(val: float | int | None, fmt: str = ".1f", suffix: str = "", na: str = "—") -> str:
    if val is None:
        return na
    return f"{format(val, fmt)}{suffix}"


def _rolling_median_hr(records: list[dict[str, Any]]) -> tuple[list[float | None], int | None, float]:
    """Compute 5-second centered rolling median on valid HR (>40), then mask >=190 bpm.

    Returns:
        clean_hr: per-record cleaned HR list (None if invalid/masked)
        raw_max_hr: maximum raw HR across records (None if no HR field present)
        hr_coverage_pct: percentage of active records with raw hr > 40
    """
    n = len(records)
    if n == 0:
        return [], None, 0.0

    raw_hrs: list[int | float | None] = [r.get("hr") for r in records]
    present_raw = [h for h in raw_hrs if h is not None]
    raw_max_hr = int(round(max(present_raw))) if present_raw else None

    valid_mask_vals: list[float | None] = [
        float(h) if (h is not None and h > VALID_HR_MIN) else None for h in raw_hrs
    ]
    valid_count = sum(1 for v in valid_mask_vals if v is not None)
    hr_coverage_pct = round(100.0 * valid_count / n, 1)

    half = HR_MEDIAN_WINDOW // 2
    clean_hr: list[float | None] = [None] * n
    for i in range(n):
        if valid_mask_vals[i] is None:
            continue
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        win = [v for v in valid_mask_vals[lo:hi] if v is not None]
        if not win:
            continue
        med = float(median(win))
        if med < ARTIFACT_HR_MAX:
            clean_hr[i] = med

    return clean_hr, raw_max_hr, hr_coverage_pct


def _split_contiguous_segments(records: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """Split record indices into contiguous active segments (break if dt > MAX_CONTIGUOUS_GAP_SEC)."""
    n = len(records)
    if n == 0:
        return []
    segments: list[tuple[int, int]] = []
    seg_start = 0
    for i in range(1, n):
        t_prev = records[i - 1].get("t")
        t_curr = records[i].get("t")
        if t_prev is not None and t_curr is not None:
            dt = t_curr - t_prev
            if dt > MAX_CONTIGUOUS_GAP_SEC or dt < 0:
                segments.append((seg_start, i - 1))
                seg_start = i
    segments.append((seg_start, n - 1))
    return segments


def _best_rolling_power(
    records: list[dict[str, Any]],
    segments: list[tuple[int, int]],
    window_sec: int,
) -> float | None:
    """Compute best rolling average power over `window_sec` seconds without crossing pauses."""
    best: float | None = None

    for seg_start, seg_end in segments:
        t0 = records[seg_start].get("t")
        t1 = records[seg_end].get("t")
        if t0 is None or t1 is None:
            # Fallback to sample index if timestamps missing
            length = seg_end - seg_start + 1
            if length < window_sec:
                continue
            ps = [0.0] * (length + 1)
            pc = [0] * (length + 1)
            for k in range(length):
                p = records[seg_start + k].get("pwr")
                ps[k + 1] = ps[k] + (float(p) if p is not None else 0.0)
                pc[k + 1] = pc[k] + (1 if p is not None else 0)
            for end_k in range(window_sec, length + 1):
                cnt = pc[end_k] - pc[end_k - window_sec]
                if cnt >= int(window_sec * 0.9):
                    avg = (ps[end_k] - ps[end_k - window_sec]) / cnt
                    if best is None or avg > best:
                        best = avg
            continue

        span = int(t1 - t0) + 1
        if span < window_sec:
            continue

        pwr_arr: list[float | None] = [None] * span
        for idx in range(seg_start, seg_end + 1):
            t_val = records[idx].get("t")
            p_val = records[idx].get("pwr")
            if t_val is not None and p_val is not None:
                pos = int(t_val - t0)
                if 0 <= pos < span:
                    pwr_arr[pos] = float(p_val)

        ps = [0.0] * (span + 1)
        pc = [0] * (span + 1)
        for k in range(span):
            v = pwr_arr[k]
            ps[k + 1] = ps[k] + (v if v is not None else 0.0)
            pc[k + 1] = pc[k] + (1 if v is not None else 0)

        min_samples = max(1, int(window_sec * 0.9))
        for end_k in range(window_sec, span + 1):
            cnt = pc[end_k] - pc[end_k - window_sec]
            if cnt >= min_samples:
                # Divide by window_sec (treating missing 1s ticks conservatively) or cnt;
                # since contiguous segments have almost 100% 1s ticks, dividing by cnt is clean.
                avg = (ps[end_k] - ps[end_k - window_sec]) / cnt
                if best is None or avg > best:
                    best = avg

    return round(best, 1) if best is not None else None


def _compute_hrr_60(
    records: list[dict[str, Any]],
    clean_hr: list[float | None],
    segments: list[tuple[int, int]],
) -> float | None:
    """Find peak cleaned HR where avg power drops >=40% over the next 60s vs prior 60s,
    and return (peak_hr - hr_60s_later).
    """
    best_peak_hr: float | None = None
    best_hrr: float | None = None

    for seg_start, seg_end in segments:
        t0 = records[seg_start].get("t")
        t1 = records[seg_end].get("t")
        if t0 is None or t1 is None:
            continue
        span = int(t1 - t0) + 1
        if span < 121:
            continue

        hr_arr: list[float | None] = [None] * span
        pwr_arr: list[float | None] = [None] * span
        for idx in range(seg_start, seg_end + 1):
            t_val = records[idx].get("t")
            if t_val is None:
                continue
            pos = int(t_val - t0)
            if 0 <= pos < span:
                if clean_hr[idx] is not None:
                    hr_arr[pos] = clean_hr[idx]
                p_val = records[idx].get("pwr")
                if p_val is not None:
                    pwr_arr[pos] = float(p_val)

        ps = [0.0] * (span + 1)
        pc = [0] * (span + 1)
        for k in range(span):
            v = pwr_arr[k]
            ps[k + 1] = ps[k] + (v if v is not None else 0.0)
            pc[k + 1] = pc[k] + (1 if v is not None else 0)

        for s in range(60, span - 60):
            hr_peak = hr_arr[s]
            if hr_peak is None:
                continue
            # Require HR at s + 60 (exact, or fallback within +/-2s if single tick dropped)
            hr_after = hr_arr[s + 60]
            if hr_after is None:
                for offset in (-1, 1, -2, 2):
                    pos2 = s + 60 + offset
                    if 0 <= pos2 < span and hr_arr[pos2] is not None:
                        hr_after = hr_arr[pos2]
                        break
            if hr_after is None:
                continue

            # Preceding 60s: [s - 60, s)
            pre_cnt = pc[s] - pc[s - 60]
            # Subsequent 60s: (s, s + 60] -> indices [s + 1, s + 61)
            post_cnt = pc[s + 61] - pc[s + 1]
            if pre_cnt < HRR_MIN_SAMPLES_IN_60S or post_cnt < HRR_MIN_SAMPLES_IN_60S:
                continue

            pre_pwr = (ps[s] - ps[s - 60]) / pre_cnt
            post_pwr = (ps[s + 61] - ps[s + 1]) / post_cnt

            if pre_pwr < HRR_MIN_PRE_PWR_W:
                continue
            if post_pwr <= pre_pwr * HRR_PWR_DROP_RATIO:
                if best_peak_hr is None or hr_peak > best_peak_hr:
                    best_peak_hr = hr_peak
                    best_hrr = hr_peak - hr_after

    return round(best_hrr, 1) if best_hrr is not None else None


def _analyze_single_ride(ride_path_str: str) -> dict[str, Any]:
    ride_path = Path(ride_path_str)
    with ride_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    ride_id = data.get("ride_id") or ride_path.stem
    session = data.get("session") or {}
    records = data.get("records") or []

    clean_hr, raw_max_hr, hr_coverage_pct = _rolling_median_hr(records)
    if raw_max_hr is None and session.get("max_hr") is not None:
        raw_max_hr = int(round(float(session["max_hr"])))

    valid_clean_hrs = [h for h in clean_hr if h is not None]
    clean_max_hr = round(max(valid_clean_hrs), 1) if valid_clean_hrs else None
    clean_avg_hr = round(sum(valid_clean_hrs) / len(valid_clean_hrs), 1) if valid_clean_hrs else None

    timer_sec = session.get("total_timer_time_sec")
    elapsed_sec = session.get("total_elapsed_time_sec")
    active_sec = float(timer_sec) if isinstance(timer_sec, (int, float)) else 0.0

    hr_valid_for_trends = bool(
        hr_coverage_pct >= HR_COVERAGE_GATE_PCT
        and active_sec >= MIN_TREND_DURATION_SEC
        and clean_avg_hr is not None
        and clean_avg_hr > 0
    )

    # Efficiency factor using normalized_power (fallback to avg_power) / clean_avg_hr
    ef: float | None = None
    if hr_valid_for_trends and clean_avg_hr is not None and clean_avg_hr > 0:
        pwr_metric = session.get("normalized_power")
        if pwr_metric is None:
            pwr_metric = session.get("avg_power")
        if pwr_metric is not None:
            ef = round(float(pwr_metric) / float(clean_avg_hr), 2)

    segments = _split_contiguous_segments(records)
    peak_1m_power = _best_rolling_power(records, segments, 60)
    peak_5m_power = _best_rolling_power(records, segments, 300)
    hrr_60 = _compute_hrr_60(records, clean_hr, segments) if hr_valid_for_trends else None

    anomalies: list[str] = []
    if active_sec < MIN_TREND_DURATION_SEC:
        anomalies.append("WARMUP_FLUSH")

    if hr_coverage_pct == 0.0:
        anomalies.append("NO_HR")
    elif hr_coverage_pct < HR_COVERAGE_GATE_PCT:
        anomalies.append("PARTIAL_HR")

    if raw_max_hr is not None and raw_max_hr >= ARTIFACT_HR_MAX:
        anomalies.append("HR_SENSOR_SPIKE")

    if (
        isinstance(timer_sec, (int, float))
        and isinstance(elapsed_sec, (int, float))
        and (float(elapsed_sec) - float(timer_sec)) > PAUSE_DELTA_SEC
    ):
        anomalies.append("PAUSED_RIDE")

    return {
        "ride_id": ride_id,
        "file": f"data/rides/{ride_path.name}",
        "session": session,
        "hr_coverage_pct": hr_coverage_pct,
        "raw_max_hr": raw_max_hr,
        "clean_max_hr": clean_max_hr,
        "clean_avg_hr": clean_avg_hr,
        "hr_valid_for_trends": hr_valid_for_trends,
        "efficiency_factor": ef,
        "peak_1m_power": peak_1m_power,
        "peak_5m_power": peak_5m_power,
        "hrr_60": hrr_60,
        "anomalies": anomalies,
    }


def _rolling_window_mean(
    rides: list[dict[str, Any]],
    dates: list[datetime | None],
    window_days: int,
    value_fn,
    min_count: int = 1,
) -> list[float | None]:
    """Compute time-based rolling window average over [dt - window_days, dt]."""
    out: list[float | None] = [None] * len(rides)
    delta = timedelta(days=window_days)
    left = 0
    for i, dt_i in enumerate(dates):
        if dt_i is None:
            continue
        cutoff = dt_i - delta
        while left < i and (dates[left] is None or dates[left] < cutoff):
            left += 1
        vals: list[float] = []
        for j in range(left, i + 1):
            if dates[j] is None or dates[j] < cutoff:
                continue
            v = value_fn(rides[j])
            if v is not None:
                vals.append(float(v))
        if len(vals) >= min_count:
            out[i] = sum(vals) / len(vals)
    return out


def _quarter_label(dt: datetime) -> str:
    q = (dt.month - 1) // 3 + 1
    return f"{dt.year}-Q{q}"


def _compute_rollup_row(rides: list[dict[str, Any]]) -> dict[str, Any]:
    total_sec = sum(
        float(r["total_timer_time_sec"])
        for r in rides
        if isinstance(r.get("total_timer_time_sec"), (int, float))
    )
    pwrs = [float(r["avg_power"]) for r in rides if isinstance(r.get("avg_power"), (int, float)) and r["avg_power"] > 0]
    p1m = [float(r["peak_1m_power"]) for r in rides if isinstance(r.get("peak_1m_power"), (int, float))]
    p5m = [float(r["peak_5m_power"]) for r in rides if isinstance(r.get("peak_5m_power"), (int, float))]
    cads = [float(r["avg_cadence"]) for r in rides if isinstance(r.get("avg_cadence"), (int, float)) and r["avg_cadence"] > 0]

    valid_hr_rides = [r for r in rides if r.get("hr_valid_for_trends")]
    hrs = [float(r["clean_avg_hr"]) for r in valid_hr_rides if isinstance(r.get("clean_avg_hr"), (int, float))]
    efs = [float(r["efficiency_factor"]) for r in valid_hr_rides if isinstance(r.get("efficiency_factor"), (int, float))]
    hrrs = [float(r["hrr_60"]) for r in valid_hr_rides if isinstance(r.get("hrr_60"), (int, float))]

    return {
        "rides": len(rides),
        "valid_hr_rides": len(valid_hr_rides),
        "hours": round(total_sec / 3600.0, 1),
        "avg_power": round(sum(pwrs) / len(pwrs), 1) if pwrs else None,
        "peak_1m_power": round(max(p1m), 1) if p1m else None,
        "peak_5m_power": round(max(p5m), 1) if p5m else None,
        "clean_avg_hr": round(sum(hrs) / len(hrs), 1) if hrs else None,
        "avg_cadence": round(sum(cads) / len(cads), 1) if cads else None,
        "avg_ef": round(sum(efs) / len(efs), 2) if efs else None,
        "avg_hrr_60": round(sum(hrrs) / len(hrrs), 1) if hrrs else None,
    }


def _load_milestones(milestones_path: Path) -> list[dict[str, Any]]:
    """Load optional health/training milestones from JSON; returns [] if file is absent."""
    if not milestones_path.is_file():
        return []
    try:
        raw = json.loads(milestones_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"Warning: could not parse {milestones_path}: {exc}", file=sys.stderr)
        return []
    if not isinstance(raw, list):
        return []

    parsed: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        date_str = str(item.get("date") or "").strip()
        label = str(item.get("label") or "").strip()
        if not date_str or not label:
            continue
        try:
            dt = datetime.strptime(date_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        parsed.append(
            {
                "date": dt.strftime("%Y-%m-%d"),
                "ts_ms": int(dt.timestamp() * 1000),
                "quarter": _quarter_label(dt),
                "label": label,
                "category": str(item.get("category") or "general").strip().lower(),
                "notes": str(item.get("notes") or "").strip(),
            }
        )
    parsed.sort(key=lambda m: (m["date"], m["label"]))
    return parsed


def _generate_markdown_briefing(
    rides: list[dict[str, Any]],
    dates: list[datetime | None],
    yearly_rollups: list[tuple[str, dict[str, Any]]],
    quarterly_rollups: list[tuple[str, dict[str, Any]]],
    ef_drop_rides_recent: list[dict[str, Any]],
    ef_drop_rides_all: list[dict[str, Any]],
    milestones: list[dict[str, Any]],
    latest_dt: datetime,
    earliest_dt: datetime,
    out_path: Path,
) -> None:
    total_rides = len(rides)
    total_hours = sum(
        float(r["total_timer_time_sec"])
        for r in rides
        if isinstance(r.get("total_timer_time_sec"), (int, float))
    ) / 3600.0
    valid_hr_count = sum(1 for r in rides if r.get("hr_valid_for_trends"))
    no_hr_count = sum(1 for r in rides if "NO_HR" in (r.get("anomalies") or []))
    partial_hr_count = sum(1 for r in rides if "PARTIAL_HR" in (r.get("anomalies") or []))
    warmup_count = sum(1 for r in rides if "WARMUP_FLUSH" in (r.get("anomalies") or []))
    spike_count = sum(1 for r in rides if "HR_SENSOR_SPIKE" in (r.get("anomalies") or []))
    paused_count = sum(1 for r in rides if "PAUSED_RIDE" in (r.get("anomalies") or []))

    cutoff_30d = latest_dt - timedelta(days=30)
    cutoff_1y = latest_dt - timedelta(days=365)
    rides_30d = [r for r, d in zip(rides, dates) if d is not None and d >= cutoff_30d]
    rides_1y = [r for r, d in zip(rides, dates) if d is not None and d >= cutoff_1y]
    m30 = _compute_rollup_row(rides_30d)
    m1y = _compute_rollup_row(rides_1y)

    lines: list[str] = [
        "# Zwift Longitudinal Health & Fitness Briefing (2019–2026)",
        "",
        f"*Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | "
        f"Dataset span: {earliest_dt.strftime('%Y-%m-%d')} to {latest_dt.strftime('%Y-%m-%d')}*",
        "",
        "## 1. Dataset Overview & Data Hygiene",
        "",
        f"- **Total Rides:** {total_rides} ({total_hours:.1f} active hours across all sessions; always using `total_timer_time_sec`, never `total_elapsed_time_sec`).",
        f"- **Cardiovascular Trend Gate (`hr_valid_for_trends`):** **{valid_hr_count}** rides meet the strict criteria (`hr_coverage_pct >= 85%` of active 1s records with `hr > 40 bpm`, and active duration `>= 20 min`).",
        f"- **Warmup / Leg-Flush Separation (`WARMUP_FLUSH`):** {warmup_count} rides under 20 minutes (`total_timer_time_sec < 1200s`) are retained in total ride counts, hours, and volume rollups, but excluded from `EF_DROP_FLAG` and rolling cardiovascular baselines.",
        f"- **HR Coverage Audit:** {no_hr_count} rides with no HR (`NO_HR`), {partial_hr_count} rides with partial dropouts (`PARTIAL_HR`, 1%–84%), and {valid_hr_count} clean >=20m HR rides.",
        f"- **2019–2021 Chest-Strap Artifact Filter:** {spike_count} historical rides had raw HR readings `>= 190 bpm` (all in 2019–2021; 0 in 2022–2026). Every ride's HR stream is filtered with a 5-second rolling median and masked for readings `>= 190 bpm` to produce `clean_avg_hr` and `clean_max_hr` while preserving `raw_max_hr`.",
        f"- **Paused Rides (`PAUSED_RIDE`):** {paused_count} rides had `elapsed - timer > 30 min`; active time and contiguous active segments are enforced for rolling peak power (`peak_1m_power`, `peak_5m_power`) and `hrr_60`.",
        "- **Cadence Hygiene:** Early 2019 rides without a cadence sensor (`avg_cadence == 0`) are excluded from cadence averages.",
        "- **Efficiency Factor (`EF`) & Watchlist:** Computed as `normalized_power / clean_avg_hr` (falling back to `avg_power / clean_avg_hr` when Zwift omits NP) for valid HR rides only. Any valid ride >12% below its 90-day rolling baseline EF (with >=3 valid rides in window) is tagged `EF_DROP_FLAG`.",
        "- **Post-Climb Heart Rate Recovery (`hrr_60`):** Computed on valid HR rides at the peak cleaned HR where average power drops by >=40% over the next 60s compared to the prior 60s (minimum 50 W prior effort), yielding `peak_hr - hr_60s_later` (bpm).",
        "",
        "### Recent Form Snapshot (30-Day vs. 1-Year Average)",
        "",
        "| Metric | Last 30 Days | Last 12 Months |",
        "| :--- | ---: | ---: |",
        f"| Rides (Valid HR) | {m30['rides']} ({m30['valid_hr_rides']}) | {m1y['rides']} ({m1y['valid_hr_rides']}) |",
        f"| Active Hours | {m30['hours']:.1f} h | {m1y['hours']:.1f} h |",
        f"| Efficiency Factor (EF) | {_fmt(m30['avg_ef'], '.2f')} | {_fmt(m1y['avg_ef'], '.2f')} |",
        f"| Average Power | {_fmt(m30['avg_power'], '.1f', ' W')} | {_fmt(m1y['avg_power'], '.1f', ' W')} |",
        f"| Clean Average HR | {_fmt(m30['clean_avg_hr'], '.1f', ' bpm')} | {_fmt(m1y['clean_avg_hr'], '.1f', ' bpm')} |",
        f"| Average Cadence | {_fmt(m30['avg_cadence'], '.1f', ' rpm')} | {_fmt(m1y['avg_cadence'], '.1f', ' rpm')} |",
        f"| Average HRR-60 | {_fmt(m30['avg_hrr_60'], '.1f', ' bpm')} | {_fmt(m1y['avg_hrr_60'], '.1f', ' bpm')} |",
    ]

    sec_num = 2
    if milestones:
        lines.extend([
            "",
            f"## {sec_num}. Health & Training Milestones Timeline",
            "",
            "| Date | Category | Milestone | Notes |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for m in milestones:
            notes_cell = m["notes"].replace("|", "\\|") if m["notes"] else "—"
            label_cell = m["label"].replace("|", "\\|")
            lines.append(f"| {m['date']} | {m['category']} | **{label_cell}** | {notes_cell} |")
        sec_num += 1

    lines.extend([
        "",
        f"## {sec_num}. Yearly Rollup (2019–2026)",
        "",
        "| Year | Rides | Hours | Avg Power (W) | Peak 5m Power (W) | Clean Avg HR (bpm) | Avg Cadence (rpm) | Avg EF | Avg HRR-60 (bpm) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    sec_num += 1

    for yr, row in yearly_rollups:
        lines.append(
            f"| {yr} | {row['rides']} | {row['hours']:.1f} | {_fmt(row['avg_power'], '.1f')} | "
            f"{_fmt(row['peak_5m_power'], '.1f')} | {_fmt(row['clean_avg_hr'], '.1f')} | "
            f"{_fmt(row['avg_cadence'], '.1f')} | {_fmt(row['avg_ef'], '.2f')} | {_fmt(row['avg_hrr_60'], '.1f')} |"
        )

    lines.extend([
        "",
        f"## {sec_num}. Quarterly Rollup (Last 12 Quarters)",
        "",
        "| Quarter | Rides | Hours | Avg Power (W) | Peak 5m Power (W) | Clean Avg HR (bpm) | Avg Cadence (rpm) | Avg EF | Avg HRR-60 (bpm) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    sec_num += 1

    for q_lbl, row in quarterly_rollups[-12:]:
        lines.append(
            f"| {q_lbl} | {row['rides']} | {row['hours']:.1f} | {_fmt(row['avg_power'], '.1f')} | "
            f"{_fmt(row['peak_5m_power'], '.1f')} | {_fmt(row['clean_avg_hr'], '.1f')} | "
            f"{_fmt(row['avg_cadence'], '.1f')} | {_fmt(row['avg_ef'], '.2f')} | {_fmt(row['avg_hrr_60'], '.1f')} |"
        )

    lines.extend([
        "",
        f"## {sec_num}. Last 30 Rides Detail",
        "",
        "| Date | Duration (min) | Avg Power (W) | Clean Avg HR (bpm) | Cadence (rpm) | EF | HRR-60 (bpm) | Flags |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ])
    sec_num += 1

    for r in reversed(rides[-30:]):
        dt_str = (r.get("start_time") or "")[:10]
        dur_min = (float(r["total_timer_time_sec"]) / 60.0) if isinstance(r.get("total_timer_time_sec"), (int, float)) else None
        cad = r.get("avg_cadence")
        cad_disp = cad if (isinstance(cad, (int, float)) and cad > 0) else None
        flags = ", ".join(r.get("anomalies") or []) or "—"
        lines.append(
            f"| {dt_str} | {_fmt(dur_min, '.1f')} | {_fmt(r.get('avg_power'), '.0f')} | "
            f"{_fmt(r.get('clean_avg_hr'), '.1f')} | {_fmt(cad_disp, '.0f')} | "
            f"{_fmt(r.get('efficiency_factor'), '.2f')} | {_fmt(r.get('hrr_60'), '.1f')} | {flags} |"
        )

    lines.extend([
        "",
        f"## {sec_num}. Flagged Anomalies Log",
        "",
        f"- **All-time `EF_DROP_FLAG` rides:** {len(ef_drop_rides_all)} (of {valid_hr_count} valid HR rides)",
        f"- **Recent `EF_DROP_FLAG` rides (last 12 months):** {len(ef_drop_rides_recent)}",
        "",
    ])

    if ef_drop_rides_recent:
        lines.extend([
            "### Recent `EF_DROP_FLAG` Rides (Last 12 Months)",
            "",
            "| Date | Duration (min) | Avg Power (W) | Clean Avg HR (bpm) | EF | 90d Baseline EF | Drop (%) | HRR-60 (bpm) | Flags |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ])
        for r in reversed(ef_drop_rides_recent):
            dt_str = (r.get("start_time") or "")[:10]
            dur_min = (float(r["total_timer_time_sec"]) / 60.0) if isinstance(r.get("total_timer_time_sec"), (int, float)) else None
            ef_val = r.get("efficiency_factor")
            base_val = r.get("_ef_90d_baseline")
            drop_pct = (100.0 * (ef_val - base_val) / base_val) if (ef_val is not None and base_val) else None
            flags = ", ".join(r.get("anomalies") or [])
            lines.append(
                f"| {dt_str} | {_fmt(dur_min, '.1f')} | {_fmt(r.get('avg_power'), '.0f')} | "
                f"{_fmt(r.get('clean_avg_hr'), '.1f')} | {_fmt(ef_val, '.2f')} | "
                f"{_fmt(base_val, '.2f')} | {_fmt(drop_pct, '+.1f', '%')} | "
                f"{_fmt(r.get('hrr_60'), '.1f')} | {flags} |"
            )
    else:
        lines.append("No `EF_DROP_FLAG` rides detected in the last 12 months.")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _generate_html_report(
    rides: list[dict[str, Any]],
    dates: list[datetime | None],
    roll30_ef: list[float | None],
    roll90_ef: list[float | None],
    roll30_pwr: list[float | None],
    roll30_hr: list[float | None],
    roll30_cad: list[float | None],
    roll30_hrr: list[float | None],
    quarterly_rollups: list[tuple[str, dict[str, Any]]],
    ef_drop_rides_recent: list[dict[str, Any]],
    milestones: list[dict[str, Any]],
    latest_dt: datetime,
    earliest_dt: datetime,
    out_path: Path,
) -> None:
    total_rides = len(rides)
    total_hours = sum(
        float(r["total_timer_time_sec"])
        for r in rides
        if isinstance(r.get("total_timer_time_sec"), (int, float))
    ) / 3600.0
    valid_hr_count = sum(1 for r in rides if r.get("hr_valid_for_trends"))

    cutoff_30d = latest_dt - timedelta(days=30)
    cutoff_1y = latest_dt - timedelta(days=365)
    m30 = _compute_rollup_row([r for r, d in zip(rides, dates) if d is not None and d >= cutoff_30d])
    m1y = _compute_rollup_row([r for r, d in zip(rides, dates) if d is not None and d >= cutoff_1y])

    def _delta_badge(v30: float | None, v1y: float | None, unit: str = "", higher_is_better: bool | None = True) -> str:
        if v30 is None or v1y is None or v1y == 0:
            return '<span class="delta neutral">vs 1y: —</span>'
        diff = v30 - v1y
        pct = 100.0 * diff / v1y
        cls = "neutral"
        if higher_is_better is not None and abs(pct) >= 1.5:
            good = (diff > 0) if higher_is_better else (diff < 0)
            cls = "good" if good else "warn"
        return f'<span class="delta {cls}">{diff:+.2f}{unit} ({pct:+.1f}%) vs 1y ({v1y:.2f}{unit})</span>' if unit == "" else f'<span class="delta {cls}">{diff:+.1f}{unit} ({pct:+.1f}%) vs 1y ({v1y:.1f}{unit})</span>'

    # Prepare time-series arrays ({x: epoch_ms, y: val}) for Chart.js linear time axis
    ef_30_pts = []
    ef_90_pts = []
    ef_flag_pts = []
    pwr_30_pts = []
    hr_30_pts = []
    cad_30_pts = []
    hrr_30_pts = []

    for i, (r, dt) in enumerate(zip(rides, dates)):
        if dt is None:
            continue
        ts_ms = int(dt.timestamp() * 1000)
        if roll30_ef[i] is not None:
            ef_30_pts.append({"x": ts_ms, "y": round(roll30_ef[i], 3)})
        if roll90_ef[i] is not None:
            ef_90_pts.append({"x": ts_ms, "y": round(roll90_ef[i], 3)})
        if "EF_DROP_FLAG" in (r.get("anomalies") or []) and r.get("efficiency_factor") is not None:
            ef_flag_pts.append({"x": ts_ms, "y": r["efficiency_factor"]})
        if roll30_pwr[i] is not None:
            pwr_30_pts.append({"x": ts_ms, "y": round(roll30_pwr[i], 1)})
        if roll30_hr[i] is not None:
            hr_30_pts.append({"x": ts_ms, "y": round(roll30_hr[i], 1)})
        if roll30_cad[i] is not None:
            cad_30_pts.append({"x": ts_ms, "y": round(roll30_cad[i], 1)})
        if roll30_hrr[i] is not None:
            hrr_30_pts.append({"x": ts_ms, "y": round(roll30_hrr[i], 1)})

    q_labels = [q for q, _ in quarterly_rollups]
    q_p1m = [row["peak_1m_power"] for _, row in quarterly_rollups]
    q_p5m = [row["peak_5m_power"] for _, row in quarterly_rollups]

    # Build EF_DROP_FLAG table rows (last 12 months)
    if ef_drop_rides_recent:
        ef_rows_html = []
        for r in reversed(ef_drop_rides_recent):
            dt_str = html.escape((r.get("start_time") or "")[:10])
            dur_min = (float(r["total_timer_time_sec"]) / 60.0) if isinstance(r.get("total_timer_time_sec"), (int, float)) else None
            ef_val = r.get("efficiency_factor")
            base_val = r.get("_ef_90d_baseline")
            drop_pct = (100.0 * (ef_val - base_val) / base_val) if (ef_val is not None and base_val) else None
            flags_html = " ".join(
                f'<span class="tag tag-flag">{html.escape(tag)}</span>'
                for tag in (r.get("anomalies") or [])
            )
            ef_rows_html.append(
                f"<tr>"
                f"<td>{dt_str}</td>"
                f"<td class='num'>{_fmt(dur_min, '.1f')}</td>"
                f"<td class='num'>{_fmt(r.get('avg_power'), '.0f')}</td>"
                f"<td class='num'>{_fmt(r.get('clean_avg_hr'), '.1f')}</td>"
                f"<td class='num'><strong>{_fmt(ef_val, '.2f')}</strong></td>"
                f"<td class='num'>{_fmt(base_val, '.2f')}</td>"
                f"<td class='num neg'>{_fmt(drop_pct, '+.1f', '%')}</td>"
                f"<td class='num'>{_fmt(r.get('hrr_60'), '.1f')}</td>"
                f"<td>{flags_html}</td>"
                f"</tr>"
            )
        ef_table_body = "\n".join(ef_rows_html)
    else:
        ef_table_body = '<tr><td colspan="9" class="empty">No EF_DROP_FLAG rides detected in the last 12 months.</td></tr>'

    # Historical HR_SENSOR_SPIKE compact summary by year
    spikes_by_year: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rides:
        if "HR_SENSOR_SPIKE" in (r.get("anomalies") or []):
            yr = (r.get("start_time") or "unknown")[:4]
            spikes_by_year[yr].append(r)

    spike_rows_html = []
    for yr in sorted(spikes_by_year.keys()):
        yr_rides = spikes_by_year[yr]
        max_raw = max((r.get("raw_max_hr") or 0) for r in yr_rides)
        max_clean = max((r.get("clean_max_hr") or 0) for r in yr_rides)
        dates_span = f"{(yr_rides[0].get('start_time') or '')[:10]} → {(yr_rides[-1].get('start_time') or '')[:10]}"
        spike_rows_html.append(
            f"<tr>"
            f"<td>{html.escape(yr)}</td>"
            f"<td class='num'>{len(yr_rides)}</td>"
            f"<td class='num'>{max_raw} bpm</td>"
            f"<td class='num'>{max_clean:.1f} bpm</td>"
            f"<td>{html.escape(dates_span)}</td>"
            f"</tr>"
        )
    spike_table_body = "\n".join(spike_rows_html) if spike_rows_html else '<tr><td colspan="5" class="empty">None</td></tr>'

    # Milestones card HTML (only shown when milestones exist)
    if milestones:
        m_rows_html = []
        for m in milestones:
            cat = m["category"]
            cat_cls = "tag-flag" if cat in ("health", "injury", "medical") else (
                "tag-warn" if cat == "illness" else "tag-info"
            )
            m_rows_html.append(
                f"<tr>"
                f"<td>{html.escape(m['date'])}</td>"
                f"<td><span class='tag {cat_cls}'>{html.escape(cat)}</span></td>"
                f"<td><strong>{html.escape(m['label'])}</strong></td>"
                f"<td>{html.escape(m['notes']) if m['notes'] else '—'}</td>"
                f"</tr>"
            )
        milestones_card_html = (
            '<div class="card">\n'
            '      <h3 style="margin:0 0 8px;font-size:1rem;">Health &amp; Training Milestones (Plotted on Charts Above)</h3>\n'
            '      <table>\n'
            '        <thead><tr><th>Date</th><th>Category</th><th>Milestone</th><th>Notes</th></tr></thead>\n'
            f'        <tbody>\n{"".join(m_rows_html)}\n        </tbody>\n'
            '      </table>\n'
            '    </div>\n'
        )
    else:
        milestones_card_html = ""

    chart_payload = json.dumps(
        {
            "ef30": ef_30_pts,
            "ef90": ef_90_pts,
            "efFlags": ef_flag_pts,
            "pwr30": pwr_30_pts,
            "hr30": hr_30_pts,
            "cad30": cad_30_pts,
            "hrr30": hrr_30_pts,
            "qLabels": q_labels,
            "qP1m": q_p1m,
            "qP5m": q_p5m,
            "minTs": int(earliest_dt.timestamp() * 1000),
            "maxTs": int(latest_dt.timestamp() * 1000),
            "milestones": [
                {
                    "date": m["date"],
                    "tsMs": m["ts_ms"],
                    "quarter": m["quarter"],
                    "label": m["label"],
                    "category": m["category"],
                }
                for m in milestones
            ],
        },
        separators=(",", ":"),
    )

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Zwift Longitudinal Health &amp; Fitness Report (2019–2026)</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js"></script>
<style>
  :root {{
    --bg: #f6f8fb;
    --card: #ffffff;
    --ink: #172033;
    --muted: #5a677d;
    --border: #e2e8f0;
    --accent: #2563eb;
    --good: #0f766e;
    --warn: #b45309;
    --neg: #b91c1c;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    background: var(--bg);
    color: var(--ink);
    line-height: 1.5;
  }}
  .container {{
    max-width: 1180px;
    margin: 0 auto;
    padding: 28px 24px 48px;
  }}
  header {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: baseline;
    gap: 12px;
    border-bottom: 2px solid var(--border);
    padding-bottom: 14px;
    margin-bottom: 24px;
  }}
  header h1 {{
    margin: 0;
    font-size: 1.65rem;
    letter-spacing: -0.02em;
  }}
  .subtitle {{
    color: var(--muted);
    font-size: 0.92rem;
  }}
  h2 {{
    font-size: 1.15rem;
    margin: 28px 0 12px;
    letter-spacing: -0.01em;
  }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(205px, 1fr));
    gap: 14px;
    margin-bottom: 22px;
  }}
  .card {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px 18px;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  }}
  .kpi-label {{
    font-size: 0.78rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
  }}
  .kpi-val {{
    font-size: 1.55rem;
    font-weight: 700;
    margin: 4px 0 4px;
  }}
  .delta {{
    font-size: 0.8rem;
    display: inline-block;
  }}
  .delta.good {{ color: var(--good); }}
  .delta.warn {{ color: var(--warn); }}
  .delta.neutral {{ color: var(--muted); }}
  .chart-grid {{
    display: grid;
    grid-template-columns: 1fr;
    gap: 18px;
  }}
  .chart-card {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 18px 20px;
    break-inside: avoid;
  }}
  .chart-card h3 {{
    margin: 0 0 4px;
    font-size: 1rem;
  }}
  .chart-note {{
    margin: 0 0 12px;
    color: var(--muted);
    font-size: 0.84rem;
  }}
  .chart-wrap {{
    position: relative;
    height: 300px;
    width: 100%;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 0.88rem;
  }}
  th, td {{
    padding: 8px 10px;
    border-bottom: 1px solid var(--border);
    text-align: left;
  }}
  th {{
    font-size: 0.78rem;
    text-transform: uppercase;
    letter-spacing: 0.03em;
    color: var(--muted);
    background: #f8fafc;
  }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  td.neg {{ color: var(--neg); font-weight: 600; }}
  td.empty {{ text-align: center; color: var(--muted); padding: 18px; }}
  .tag {{
    display: inline-block;
    padding: 2px 7px;
    border-radius: 999px;
    font-size: 0.72rem;
    font-weight: 600;
    margin-right: 4px;
  }}
  .tag-flag {{
    background: #fef2f2;
    color: #991b1b;
    border: 1px solid #fecaca;
  }}
  .tag-warn {{
    background: #fffbeb;
    color: #92400e;
    border: 1px solid #fde68a;
  }}
  .tag-info {{
    background: #eef2ff;
    color: #3730a3;
    border: 1px solid #c7d2fe;
  }}
  .table-grid {{
    display: grid;
    grid-template-columns: 1fr;
    gap: 18px;
  }}
  footer {{
    margin-top: 32px;
    font-size: 0.8rem;
    color: var(--muted);
    border-top: 1px solid var(--border);
    padding-top: 12px;
  }}
  @media print {{
    body {{ background: #ffffff; color: #000000; }}
    .container {{ max-width: none; padding: 0; }}
    .card, .chart-card {{
      box-shadow: none;
      border: 1px solid #cbd5e1;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .chart-wrap {{ height: 240px; }}
    header {{ margin-bottom: 16px; }}
    @page {{ margin: 0.5in; }}
  }}
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>Zwift Longitudinal Health &amp; Fitness Report</h1>
      <div class="subtitle">
        {earliest_dt.strftime('%Y-%m-%d')} → {latest_dt.strftime('%Y-%m-%d')} &middot;
        Metric Units &middot; Active Timer Time Only &middot; 5s Median HR Hygiene (&lt;190 bpm)
      </div>
    </div>
    <div class="subtitle">Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</div>
  </header>

  <h2>Executive Summary</h2>
  <div class="kpi-grid">
    <div class="card">
      <div class="kpi-label">Total Rides</div>
      <div class="kpi-val">{total_rides:,}</div>
      <div class="delta neutral">{valid_hr_count:,} valid HR rides (&ge;85% cov, &ge;20m)</div>
    </div>
    <div class="card">
      <div class="kpi-label">Active Hours</div>
      <div class="kpi-val">{total_hours:,.1f} h</div>
      <div class="delta neutral">30d: {m30['hours']:.1f} h &middot; 1y: {m1y['hours']:.1f} h</div>
    </div>
    <div class="card">
      <div class="kpi-label">Efficiency Factor (30d)</div>
      <div class="kpi-val">{_fmt(m30['avg_ef'], '.2f')}</div>
      {_delta_badge(m30['avg_ef'], m1y['avg_ef'], '', True)}
    </div>
    <div class="card">
      <div class="kpi-label">Avg Power (30d)</div>
      <div class="kpi-val">{_fmt(m30['avg_power'], '.1f', ' W')}</div>
      {_delta_badge(m30['avg_power'], m1y['avg_power'], ' W', True)}
    </div>
    <div class="card">
      <div class="kpi-label">Clean Avg HR (30d)</div>
      <div class="kpi-val">{_fmt(m30['clean_avg_hr'], '.1f', ' bpm')}</div>
      {_delta_badge(m30['clean_avg_hr'], m1y['clean_avg_hr'], ' bpm', None)}
    </div>
    <div class="card">
      <div class="kpi-label">Avg Cadence (30d)</div>
      <div class="kpi-val">{_fmt(m30['avg_cadence'], '.1f', ' rpm')}</div>
      {_delta_badge(m30['avg_cadence'], m1y['avg_cadence'], ' rpm', None)}
    </div>
    <div class="card">
      <div class="kpi-label">Post-Climb HRR-60 (30d)</div>
      <div class="kpi-val">{_fmt(m30['avg_hrr_60'], '.1f', ' bpm')}</div>
      {_delta_badge(m30['avg_hrr_60'], m1y['avg_hrr_60'], ' bpm', True)}
    </div>
  </div>

  <h2>7-Year Longitudinal Trends (30-Day Rolling Averages)</h2>
  <div class="chart-grid">
    <div class="chart-card">
      <h3>1. Efficiency Factor (EF = Power / Clean Avg HR)</h3>
      <p class="chart-note">30-day rolling mean vs. 90-day baseline across valid HR rides (&ge;85% coverage, &ge;20 min; excludes WARMUP_FLUSH rides). Red dots mark EF_DROP_FLAG rides (&gt;12% below 90d baseline).</p>
      <div class="chart-wrap"><canvas id="chartEf"></canvas></div>
    </div>
    <div class="chart-card">
      <h3>2. Average Power (W) &amp; Clean Average HR (bpm)</h3>
      <p class="chart-note">30-day rolling active-ride average power (all rides) and cleaned average heart rate (valid HR rides).</p>
      <div class="chart-wrap"><canvas id="chartPwrHr"></canvas></div>
    </div>
    <div class="chart-card">
      <h3>3. Average Cadence (rpm) &amp; Post-Climb HRR-60 (bpm drop)</h3>
      <p class="chart-note">30-day rolling cadence (rides with cadence &gt; 0) and 60-second heart rate recovery after &ge;40% power drops.</p>
      <div class="chart-wrap"><canvas id="chartCadHrr"></canvas></div>
    </div>
    <div class="chart-card">
      <h3>4. Peak 1-Minute &amp; 5-Minute Power by Quarter (W)</h3>
      <p class="chart-note">Highest rolling 60-second and 300-second active-segment power recorded each calendar quarter.</p>
      <div class="chart-wrap"><canvas id="chartPeakPwr"></canvas></div>
    </div>
  </div>

  <h2>Health &amp; Anomaly Watchlist</h2>
  <div class="table-grid">
    {milestones_card_html}
    <div class="card">
      <h3 style="margin:0 0 8px;font-size:1rem;">Recent EF_DROP_FLAG Rides (Last 12 Months)</h3>
      <table>
        <thead>
          <tr>
            <th>Date</th>
            <th class="num">Dur (min)</th>
            <th class="num">Power (W)</th>
            <th class="num">Clean HR</th>
            <th class="num">EF</th>
            <th class="num">90d Base</th>
            <th class="num">Delta</th>
            <th class="num">HRR-60</th>
            <th>Flags</th>
          </tr>
        </thead>
        <tbody>
          {ef_table_body}
        </tbody>
      </table>
    </div>

    <div class="card">
      <h3 style="margin:0 0 8px;font-size:1rem;">Historical HR_SENSOR_SPIKE Summary (Raw HR &ge; 190 bpm — Masked by 5s Median Filter)</h3>
      <table>
        <thead>
          <tr>
            <th>Year</th>
            <th class="num">Flagged Rides</th>
            <th class="num">Max Raw HR</th>
            <th class="num">Max Cleaned HR</th>
            <th>Date Span</th>
          </tr>
        </thead>
        <tbody>
          {spike_table_body}
        </tbody>
      </table>
    </div>
  </div>

  <footer>
    Source: <code>data/rides_summary.json</code> &amp; <code>data/rides/*.json</code> &middot;
    Generated by <code>analyze_rides.py</code>. Print via Safari (Cmd+P &rarr; Save as PDF) for a formatted report.
  </footer>
</div>

<script>
const DATA = {chart_payload};

function fmtDate(ms) {{
  const d = new Date(ms);
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, '0');
  const day = String(d.getUTCDate()).padStart(2, '0');
  return `${{y}}-${{m}}-${{day}}`;
}}

function fmtYearMonth(ms) {{
  const d = new Date(ms);
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, '0');
  return `${{y}}-${{m}}`;
}}

const baseTimeScale = {{
  type: 'linear',
  min: DATA.minTs,
  max: DATA.maxTs,
  ticks: {{
    maxTicksLimit: 10,
    callback: (val) => fmtYearMonth(val),
  }},
  grid: {{ color: '#edf2f7' }},
}};

const baseTooltip = {{
  callbacks: {{
    title: (items) => items.length ? fmtDate(items[0].parsed.x) : '',
  }},
}};

function milestoneColors(cat) {{
  if (cat === 'health' || cat === 'injury' || cat === 'medical') {{
    return {{ line: 'rgba(220,38,38,0.85)', bg: '#fef2f2', border: '#fca5a5', text: '#991b1b' }};
  }}
  if (cat === 'illness') {{
    return {{ line: 'rgba(217,119,6,0.85)', bg: '#fffbeb', border: '#fcd34d', text: '#92400e' }};
  }}
  return {{ line: 'rgba(79,70,229,0.85)', bg: '#eef2ff', border: '#a5b4fc', text: '#3730a3' }};
}}

const milestonePlugin = {{
  id: 'milestoneMarkers',
  afterDatasetsDraw(chart) {{
    const milestones = DATA.milestones || [];
    if (!milestones.length) return;
    const {{ ctx, chartArea, scales }} = chart;
    const xScale = scales.x;
    if (!xScale || !chartArea) return;

    const isCategory = xScale.type === 'category';
    const placedBoxes = [];

    ctx.save();
    ctx.font = '600 11px -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif';
    ctx.textBaseline = 'middle';

    for (const m of milestones) {{
      let xPx;
      if (isCategory) {{
        const idx = DATA.qLabels.indexOf(m.quarter);
        if (idx === -1) continue;
        xPx = xScale.getPixelForValue(idx);
      }} else {{
        xPx = xScale.getPixelForValue(m.tsMs);
      }}
      if (xPx < chartArea.left || xPx > chartArea.right) continue;

      const c = milestoneColors(m.category);

      // Dashed vertical marker line
      ctx.save();
      ctx.strokeStyle = c.line;
      ctx.lineWidth = 1.6;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(xPx, chartArea.top);
      ctx.lineTo(xPx, chartArea.bottom);
      ctx.stroke();
      ctx.restore();

      // Rounded pill label near top of chartArea (staggered if overlapping)
      const text = `${{m.label}} (${{m.date}})`;
      const padX = 6;
      const boxH = 19;
      const textW = ctx.measureText(text).width;
      const boxW = textW + padX * 2;
      let boxX = xPx - boxW / 2;
      boxX = Math.max(chartArea.left + 2, Math.min(boxX, chartArea.right - boxW - 2));
      let boxY = chartArea.top + 6;
      for (const prev of placedBoxes) {{
        if (boxX < prev.x + prev.w + 4 && boxX + boxW + 4 > prev.x && Math.abs(boxY - prev.y) < boxH + 3) {{
          boxY = prev.y + boxH + 4;
        }}
      }}
      placedBoxes.push({{ x: boxX, y: boxY, w: boxW }});

      ctx.save();
      ctx.fillStyle = c.bg;
      ctx.strokeStyle = c.border;
      ctx.lineWidth = 1;
      const r = 4;
      ctx.beginPath();
      ctx.moveTo(boxX + r, boxY);
      ctx.lineTo(boxX + boxW - r, boxY);
      ctx.quadraticCurveTo(boxX + boxW, boxY, boxX + boxW, boxY + r);
      ctx.lineTo(boxX + boxW, boxY + boxH - r);
      ctx.quadraticCurveTo(boxX + boxW, boxY + boxH, boxX + boxW - r, boxY + boxH);
      ctx.lineTo(boxX + r, boxY + boxH);
      ctx.quadraticCurveTo(boxX, boxY + boxH, boxX, boxY + boxH - r);
      ctx.lineTo(boxX, boxY + r);
      ctx.quadraticCurveTo(boxX, boxY, boxX + r, boxY);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();

      ctx.fillStyle = c.text;
      ctx.fillText(text, boxX + padX, boxY + boxH / 2 + 0.5);
      ctx.restore();
    }}

    ctx.restore();
  }},
}};

Chart.register(milestonePlugin);

new Chart(document.getElementById('chartEf'), {{
  type: 'line',
  data: {{
    datasets: [
      {{
        label: '30d Rolling EF',
        data: DATA.ef30,
        borderColor: '#2563eb',
        backgroundColor: 'rgba(37,99,235,0.08)',
        borderWidth: 2,
        pointRadius: 0,
        tension: 0.2,
      }},
      {{
        label: '90d Baseline EF',
        data: DATA.ef90,
        borderColor: '#64748b',
        borderDash: [5, 4],
        borderWidth: 1.5,
        pointRadius: 0,
        tension: 0.2,
      }},
      {{
        label: 'EF_DROP_FLAG Ride',
        type: 'scatter',
        data: DATA.efFlags,
        backgroundColor: '#dc2626',
        borderColor: '#991b1b',
        pointRadius: 4,
      }},
    ],
  }},
  options: {{
    responsive: true,
    maintainAspectRatio: false,
    interaction: {{ mode: 'nearest', intersect: false }},
    plugins: {{ tooltip: baseTooltip }},
    scales: {{
      x: baseTimeScale,
      y: {{ title: {{ display: true, text: 'EF (W / bpm)' }}, grid: {{ color: '#edf2f7' }} }},
    }},
  }},
}});

new Chart(document.getElementById('chartPwrHr'), {{
  type: 'line',
  data: {{
    datasets: [
      {{
        label: '30d Avg Power (W)',
        data: DATA.pwr30,
        borderColor: '#d97706',
        borderWidth: 2,
        pointRadius: 0,
        yAxisID: 'yPwr',
        tension: 0.2,
      }},
      {{
        label: '30d Clean Avg HR (bpm)',
        data: DATA.hr30,
        borderColor: '#dc2626',
        borderWidth: 2,
        pointRadius: 0,
        yAxisID: 'yHr',
        tension: 0.2,
      }},
    ],
  }},
  options: {{
    responsive: true,
    maintainAspectRatio: false,
    interaction: {{ mode: 'nearest', intersect: false }},
    plugins: {{ tooltip: baseTooltip }},
    scales: {{
      x: baseTimeScale,
      yPwr: {{
        type: 'linear',
        position: 'left',
        title: {{ display: true, text: 'Power (W)' }},
        grid: {{ color: '#edf2f7' }},
      }},
      yHr: {{
        type: 'linear',
        position: 'right',
        title: {{ display: true, text: 'Heart Rate (bpm)' }},
        grid: {{ drawOnChartArea: false }},
      }},
    }},
  }},
}});

new Chart(document.getElementById('chartCadHrr'), {{
  type: 'line',
  data: {{
    datasets: [
      {{
        label: '30d Avg Cadence (rpm)',
        data: DATA.cad30,
        borderColor: '#7c3aed',
        borderWidth: 2,
        pointRadius: 0,
        yAxisID: 'yCad',
        tension: 0.2,
      }},
      {{
        label: '30d Avg HRR-60 (bpm drop)',
        data: DATA.hrr30,
        borderColor: '#0f766e',
        borderWidth: 2,
        pointRadius: 0,
        yAxisID: 'yHrr',
        tension: 0.2,
      }},
    ],
  }},
  options: {{
    responsive: true,
    maintainAspectRatio: false,
    interaction: {{ mode: 'nearest', intersect: false }},
    plugins: {{ tooltip: baseTooltip }},
    scales: {{
      x: baseTimeScale,
      yCad: {{
        type: 'linear',
        position: 'left',
        title: {{ display: true, text: 'Cadence (rpm)' }},
        grid: {{ color: '#edf2f7' }},
      }},
      yHrr: {{
        type: 'linear',
        position: 'right',
        title: {{ display: true, text: 'HRR-60 (bpm drop)' }},
        grid: {{ drawOnChartArea: false }},
      }},
    }},
  }},
}});

new Chart(document.getElementById('chartPeakPwr'), {{
  type: 'bar',
  data: {{
    labels: DATA.qLabels,
    datasets: [
      {{
        label: 'Peak 1-min Power (W)',
        data: DATA.qP1m,
        backgroundColor: 'rgba(37,99,235,0.75)',
        borderRadius: 3,
      }},
      {{
        label: 'Peak 5-min Power (W)',
        data: DATA.qP5m,
        backgroundColor: 'rgba(15,118,110,0.8)',
        borderRadius: 3,
      }},
    ],
  }},
  options: {{
    responsive: true,
    maintainAspectRatio: false,
    scales: {{
      x: {{ grid: {{ display: false }}, ticks: {{ maxRotation: 45, minRotation: 45 }} }},
      y: {{ title: {{ display: true, text: 'Power (W)' }}, grid: {{ color: '#edf2f7' }} }},
    }},
  }},
}});
</script>
</body>
</html>
"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_doc, encoding="utf-8")


def main() -> int:
    t_start = time.perf_counter()
    parser = argparse.ArgumentParser(
        description="Analyze Zwift ride telemetry and generate enriched summary, HTML report, and NotebookLM briefing."
    )
    parser.add_argument("--data-dir", default="data", help="Data directory (default: data)")
    parser.add_argument("--reports-dir", default="reports", help="Reports output directory (default: reports)")
    parser.add_argument(
        "--milestones",
        default=None,
        help="Optional milestones JSON path (default: <data-dir>/milestones.json)",
    )
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    rides_dir = data_dir / "rides"
    summary_path = data_dir / "rides_summary.json"
    milestones_path = Path(args.milestones) if args.milestones else (data_dir / "milestones.json")
    reports_dir = Path(args.reports_dir)
    milestones = _load_milestones(milestones_path)

    if not rides_dir.is_dir():
        print(f"Error: rides directory not found: {rides_dir}", file=sys.stderr)
        return 1

    # Load existing summary (if present) so any extra fields are preserved
    existing_by_id: dict[str, dict[str, Any]] = {}
    if summary_path.is_file():
        with summary_path.open("r", encoding="utf-8") as fh:
            for item in json.load(fh):
                if isinstance(item, dict) and item.get("ride_id"):
                    existing_by_id[item["ride_id"]] = item

    ride_files = sorted(
        p
        for p in rides_dir.iterdir()
        if p.is_file() and p.suffix.lower() == ".json" and not p.name.startswith(".")
    )
    if not ride_files:
        print(f"Error: no ride JSON files found in {rides_dir}", file=sys.stderr)
        return 1

    # Parallel per-ride analysis across CPU cores
    results: list[dict[str, Any]] = []
    max_workers = min(os.cpu_count() or 1, len(ride_files))
    with ProcessPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(_analyze_single_ride, str(p)) for p in ride_files]
        for fut in as_completed(futures):
            results.append(fut.result())

    # Merge into enriched summary records
    enriched: list[dict[str, Any]] = []
    for res in results:
        ride_id = res["ride_id"]
        entry: dict[str, Any] = {}
        if ride_id in existing_by_id:
            entry.update(existing_by_id[ride_id])
        entry["ride_id"] = ride_id
        entry["file"] = res["file"]
        entry.update(res["session"])
        entry["hr_coverage_pct"] = res["hr_coverage_pct"]
        entry["raw_max_hr"] = res["raw_max_hr"]
        entry["clean_max_hr"] = res["clean_max_hr"]
        entry["clean_avg_hr"] = res["clean_avg_hr"]
        entry["hr_valid_for_trends"] = res["hr_valid_for_trends"]
        entry["efficiency_factor"] = res["efficiency_factor"]
        entry["peak_1m_power"] = res["peak_1m_power"]
        entry["peak_5m_power"] = res["peak_5m_power"]
        entry["hrr_60"] = res["hrr_60"]
        entry["anomalies"] = list(res["anomalies"])
        enriched.append(entry)

    # Sort chronologically oldest-to-newest
    enriched.sort(
        key=lambda item: (
            item.get("start_time") is None,
            item.get("start_time") or "",
            item.get("ride_id") or "",
        )
    )

    dates = [_parse_iso_utc(r.get("start_time")) for r in enriched]
    valid_dates = [d for d in dates if d is not None]
    earliest_dt = min(valid_dates)
    latest_dt = max(valid_dates)

    # Compute 90-day rolling EF baseline across valid HR rides & apply EF_DROP_FLAG
    roll90_ef = _rolling_window_mean(
        enriched,
        dates,
        90,
        lambda r: r["efficiency_factor"] if r.get("hr_valid_for_trends") else None,
        min_count=EF_BASELINE_MIN_RIDES,
    )

    ef_drop_all: list[dict[str, Any]] = []
    for r, base_ef in zip(enriched, roll90_ef):
        ef_val = r.get("efficiency_factor")
        if r.get("hr_valid_for_trends") and ef_val is not None and base_ef is not None and base_ef > 0:
            if ef_val < base_ef * (1.0 - EF_DROP_THRESHOLD):
                if "EF_DROP_FLAG" not in r["anomalies"]:
                    r["anomalies"].append("EF_DROP_FLAG")
                r["_ef_90d_baseline"] = round(base_ef, 3)
                ef_drop_all.append(r)

    # Compute 30-day rolling trends for HTML charts
    roll30_ef = _rolling_window_mean(
        enriched,
        dates,
        30,
        lambda r: r["efficiency_factor"] if r.get("hr_valid_for_trends") else None,
    )
    roll30_pwr = _rolling_window_mean(
        enriched,
        dates,
        30,
        lambda r: r["avg_power"] if isinstance(r.get("avg_power"), (int, float)) and r["avg_power"] > 0 else None,
    )
    roll30_hr = _rolling_window_mean(
        enriched,
        dates,
        30,
        lambda r: r["clean_avg_hr"] if r.get("hr_valid_for_trends") else None,
    )
    roll30_cad = _rolling_window_mean(
        enriched,
        dates,
        30,
        lambda r: r["avg_cadence"] if isinstance(r.get("avg_cadence"), (int, float)) and r["avg_cadence"] > 0 else None,
    )
    roll30_hrr = _rolling_window_mean(
        enriched,
        dates,
        30,
        lambda r: r["hrr_60"] if r.get("hr_valid_for_trends") else None,
    )

    # Build yearly & quarterly rollups
    by_year: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_quarter: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r, dt in zip(enriched, dates):
        if dt is None:
            continue
        by_year[str(dt.year)].append(r)
        by_quarter[_quarter_label(dt)].append(r)

    yearly_rollups = [(yr, _compute_rollup_row(by_year[yr])) for yr in sorted(by_year.keys())]
    quarterly_rollups = [(q, _compute_rollup_row(by_quarter[q])) for q in sorted(by_quarter.keys())]

    cutoff_12m = latest_dt - timedelta(days=365)
    ef_drop_recent = [
        r for r in ef_drop_all if (_parse_iso_utc(r.get("start_time")) or earliest_dt) >= cutoff_12m
    ]

    # Generate reports BEFORE stripping internal helper key `_ef_90d_baseline`
    html_path = reports_dir / "health_report.html"
    md_path = reports_dir / "notebooklm_summary.md"

    _generate_html_report(
        rides=enriched,
        dates=dates,
        roll30_ef=roll30_ef,
        roll90_ef=roll90_ef,
        roll30_pwr=roll30_pwr,
        roll30_hr=roll30_hr,
        roll30_cad=roll30_cad,
        roll30_hrr=roll30_hrr,
        quarterly_rollups=quarterly_rollups,
        ef_drop_rides_recent=ef_drop_recent,
        milestones=milestones,
        latest_dt=latest_dt,
        earliest_dt=earliest_dt,
        out_path=html_path,
    )

    _generate_markdown_briefing(
        rides=enriched,
        dates=dates,
        yearly_rollups=yearly_rollups,
        quarterly_rollups=quarterly_rollups,
        ef_drop_rides_recent=ef_drop_recent,
        ef_drop_rides_all=ef_drop_all,
        milestones=milestones,
        latest_dt=latest_dt,
        earliest_dt=earliest_dt,
        out_path=md_path,
    )

    # Prepare clean JSON payload for enriched data/rides_summary.json
    ef_2026 = [
        (r, r.get("_ef_90d_baseline"))
        for r in ef_drop_all
        if (r.get("start_time") or "").startswith("2026")
    ]
    for r in enriched:
        r.pop("_ef_90d_baseline", None)

    tmp_summary = data_dir / f".rides_summary.json.tmp.{os.getpid()}"
    with tmp_summary.open("w", encoding="utf-8") as fh:
        json.dump(enriched, fh, indent=2)
        fh.write("\n")
    tmp_summary.replace(summary_path)

    elapsed_wall = time.perf_counter() - t_start
    valid_hr_total = sum(1 for r in enriched if r["hr_valid_for_trends"])
    hrr_total = sum(1 for r in enriched if r["hrr_60"] is not None)

    print("=== Zwift Longitudinal Analysis Complete ===")
    print(f"Rides analyzed:          {len(enriched)}")
    print(f"Valid HR trend rides:    {valid_hr_total}")
    print(f"Rides with HRR-60:       {hrr_total}")
    print(f"All-time EF_DROP_FLAG:   {len(ef_drop_all)}")
    print(f"2026 EF_DROP_FLAG:       {len(ef_2026)}")
    print(f"Milestones loaded:       {len(milestones)}")
    print(f"Runtime:                 {elapsed_wall:.2f} s")
    print("\nGenerated files:")
    for p in (summary_path, html_path, md_path):
        size_kb = p.stat().st_size / 1024.0
        print(f"  - {p.as_posix()} ({size_kb:.1f} KB)")

    print("\n2026 EF_DROP_FLAG Rides:")
    if ef_2026:
        print(
            f"  {'Date':<10}  {'Dur(m)':>6}  {'Pwr(W)':>6}  {'ClnHR':>6}  "
            f"{'EF':>5}  {'90dBase':>7}  {'Drop%':>7}  {'HRR60':>6}  {'Flags'}"
        )
        for r, base_ef in ef_2026:
            dt_str = (r.get("start_time") or "")[:10]
            dur_m = (float(r["total_timer_time_sec"]) / 60.0) if isinstance(r.get("total_timer_time_sec"), (int, float)) else 0.0
            ef_val = r["efficiency_factor"]
            drop_pct = 100.0 * (ef_val - base_ef) / base_ef if base_ef else 0.0
            print(
                f"  {dt_str:<10}  {dur_m:>6.1f}  {_fmt(r.get('avg_power'), '.0f', na='-'):>6}  "
                f"{_fmt(r.get('clean_avg_hr'), '.1f', na='-'):>6}  {ef_val:>5.2f}  "
                f"{base_ef:>7.2f}  {drop_pct:>+6.1f}%  {_fmt(r.get('hrr_60'), '.1f', na='-'):>6}  "
                f"{', '.join(r['anomalies'])}"
            )
    else:
        print("  None.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
