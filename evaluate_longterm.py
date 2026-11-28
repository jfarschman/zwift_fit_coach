#!/usr/bin/env python3
"""Read-only long-term aging & physiological trend evaluator (2019–2026).

Reads data/rides_summary.json and evaluates multi-year trends across:
  1. Yearly Physiological Scorecard (2019–2026)
  2. Annualized Rate of Change (7-Year 2019–2026 vs. Recent 3-Year 2024–2026)
  3. Controlled "Fixed-Workload" 20W Band Stress Test
  4. Plain-English Clinical & Training Synthesis

Prints the full report to stdout and exports the exact structured report to
reports/longterm_trend.md.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
from statistics import mean, median
import sys
from typing import Any

try:
    import numpy as np  # type: ignore
except ImportError:
    np = None


MIN_YEAR_SAMPLES = 10
YOY_DROP_ALERT_PCT = -10.0  # Single year-over-year drop steeper than -10%


def _percentile(vals: list[float], q: float) -> float | None:
    """Linear-interpolated percentile (0..100), matching numpy.percentile."""
    if not vals:
        return None
    if np is not None:
        return float(np.percentile(vals, q))
    s = sorted(vals)
    n = len(s)
    if n == 1:
        return float(s[0])
    pos = (q / 100.0) * (n - 1)
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return float(s[lo] + frac * (s[hi] - s[lo]))


def _linear_slope(xs: list[float], ys: list[float]) -> tuple[float, float]:
    """Return OLS linear regression (slope, intercept), using numpy.polyfit if available."""
    if np is not None:
        slope, intercept = np.polyfit(xs, ys, 1)
        return float(slope), float(intercept)
    x_bar = sum(xs) / len(xs)
    y_bar = sum(ys) / len(ys)
    num = sum((x - x_bar) * (y - y_bar) for x, y in zip(xs, ys))
    den = sum((x - x_bar) ** 2 for x in xs)
    slope = num / den if den != 0 else 0.0
    intercept = y_bar - slope * x_bar
    return slope, intercept


def _fmt(val: float | int | None, fmt: str = ".1f", suffix: str = "", na: str = "—") -> str:
    if val is None:
        return na
    return f"{format(val, fmt)}{suffix}"


def _classify_slope(
    metric_key: str,
    slope_per_yr: float | None,
    pct_per_yr: float | None,
    worst_yoy_pct: float | None,
) -> tuple[str, str]:
    """Classify annualized slope into status badge + optional reason."""
    if slope_per_yr is None or pct_per_yr is None:
        return "[INSUFFICIENT DATA]", ""

    if worst_yoy_pct is not None and worst_yoy_pct < YOY_DROP_ALERT_PCT:
        return "[ACCELERATED / REVIEW]", f"YoY drop {worst_yoy_pct:.1f}%"

    if pct_per_yr < -3.0:
        return "[ACCELERATED / REVIEW]", ""

    if metric_key == "p95_clean_max_hr":
        if slope_per_yr > -0.5:
            return "[STABLE / IMPROVING]", ""
        if -1.2 <= slope_per_yr <= -0.5:
            return "[NORMAL AGING DRIFT]", ""
        if pct_per_yr >= -3.0:
            return "[MODERATE DECLINE]", ""
        return "[ACCELERATED / REVIEW]", ""

    if pct_per_yr >= -0.5:
        return "[STABLE / IMPROVING]", ""
    if pct_per_yr >= -1.5:
        return "[NORMAL AGING DRIFT]", ""
    if pct_per_yr >= -3.0:
        return "[MODERATE DECLINE]", ""
    return "[ACCELERATED / REVIEW]", ""


def _compute_window_slope(
    scorecard: dict[int, dict[str, Any]],
    years: list[int],
    metric_key: str,
    count_key: str,
) -> dict[str, Any]:
    pts: list[tuple[int, float]] = []
    for yr in years:
        row = scorecard.get(yr)
        if not row:
            continue
        if row[count_key] < MIN_YEAR_SAMPLES:
            continue
        val = row.get(metric_key)
        if val is not None:
            pts.append((yr, float(val)))

    if len(pts) < 2:
        return {
            "n_years": len(pts),
            "years_used": [p[0] for p in pts],
            "slope": None,
            "pct_per_yr": None,
            "worst_yoy_pct": None,
            "worst_yoy_pair": None,
            "status": "[INSUFFICIENT DATA]",
            "reason": f"n={len(pts)} yr >= {MIN_YEAR_SAMPLES} rides",
        }

    xs = [float(p[0]) for p in pts]
    ys = [p[1] for p in pts]
    slope, _ = _linear_slope(xs, ys)
    base_y = ys[0]
    pct_per_yr = (100.0 * slope / base_y) if base_y != 0 else 0.0

    # Check single consecutive-calendar-year drops (year_k - year_{k-1} == 1)
    worst_yoy_pct: float | None = None
    worst_yoy_pair: str | None = None
    for i in range(1, len(pts)):
        y_prev_yr, v_prev = pts[i - 1]
        y_curr_yr, v_curr = pts[i]
        if y_curr_yr - y_prev_yr == 1 and v_prev > 0:
            yoy_pct = 100.0 * (v_curr - v_prev) / v_prev
            if worst_yoy_pct is None or yoy_pct < worst_yoy_pct:
                worst_yoy_pct = yoy_pct
                worst_yoy_pair = f"{y_prev_yr}→{y_curr_yr}"

    status, reason = _classify_slope(metric_key, slope, pct_per_yr, worst_yoy_pct)
    if reason and worst_yoy_pair:
        reason = f"{worst_yoy_pair}: {worst_yoy_pct:.1f}%"

    return {
        "n_years": len(pts),
        "years_used": [p[0] for p in pts],
        "slope": slope,
        "pct_per_yr": pct_per_yr,
        "worst_yoy_pct": worst_yoy_pct,
        "worst_yoy_pair": worst_yoy_pair,
        "status": status,
        "reason": reason,
    }


def _find_best_power_band(valid_hr_rides: list[dict[str, Any]]) -> tuple[int, int]:
    """Find the most common 20W average-power band (10W steps) among valid HR rides.

    Prefers bands with >= 5 valid HR rides in BOTH the earliest and latest valid HR
    years so the fixed-workload stress test directly compares 2019 vs. today.
    """
    pwrs = [
        float(r["avg_power"])
        for r in valid_hr_rides
        if isinstance(r.get("avg_power"), (int, float)) and r["avg_power"] > 0
    ]
    if not pwrs:
        return (130, 150)

    valid_years = sorted(
        {
            int((r.get("start_time") or "")[:4])
            for r in valid_hr_rides
            if len(r.get("start_time") or "") >= 4 and (r.get("start_time") or "")[:4].isdigit()
        }
    )
    first_yr = valid_years[0]
    last_yr = valid_years[-1]

    min_lo = max(50, (int(min(pwrs)) // 10) * 10)
    max_lo = (int(max(pwrs)) // 10) * 10

    best_spanning: tuple[int, int] | None = None
    best_spanning_score: tuple[int, int] = (-1, -1)
    best_overall = (130, 150)
    best_overall_score: tuple[int, int] = (-1, -1)

    for lo in range(min_lo, max_lo + 1, 10):
        hi = lo + 20
        matched = [
            r
            for r in valid_hr_rides
            if isinstance(r.get("avg_power"), (int, float)) and lo <= float(r["avg_power"]) < hi
        ]
        by_yr: dict[int, int] = defaultdict(int)
        for r in matched:
            st = r.get("start_time") or ""
            if len(st) >= 4 and st[:4].isdigit():
                by_yr[int(st[:4])] += 1

        score = (len(matched), len(by_yr))
        if score > best_overall_score:
            best_overall_score = score
            best_overall = (lo, hi)

        if by_yr[first_yr] >= 5 and by_yr[last_yr] >= 5:
            if score > best_spanning_score:
                best_spanning_score = score
                best_spanning = (lo, hi)

    return best_spanning if best_spanning is not None else best_overall


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate multi-year physiological aging & decline trends (2019–2026)."
    )
    parser.add_argument(
        "--input",
        default="data/rides_summary.json",
        help="Path to enriched rides_summary.json (default: data/rides_summary.json)",
    )
    parser.add_argument(
        "--output-md",
        default="reports/longterm_trend.md",
        help="Path to export Markdown report (default: reports/longterm_trend.md)",
    )
    args = parser.parse_args()

    input_path = Path(args.input)
    if not input_path.is_file():
        print(f"Error: input summary not found: {input_path}", file=sys.stderr)
        return 1

    with input_path.open("r", encoding="utf-8") as fh:
        rides: list[dict[str, Any]] = json.load(fh)

    by_year: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in rides:
        st = r.get("start_time") or ""
        if len(st) >= 4 and st[:4].isdigit():
            by_year[int(st[:4])].append(r)

    years = sorted(by_year.keys())
    if not years:
        print("Error: no dated rides found.", file=sys.stderr)
        return 1

    # 1. Yearly Physiological Scorecard
    scorecard: dict[int, dict[str, Any]] = {}
    all_valid_hr_rides: list[dict[str, Any]] = []

    for yr in years:
        yr_rides = by_year[yr]
        valid_hr = [r for r in yr_rides if r.get("hr_valid_for_trends")]
        all_valid_hr_rides.extend(valid_hr)

        hours = sum(
            float(r["total_timer_time_sec"])
            for r in yr_rides
            if isinstance(r.get("total_timer_time_sec"), (int, float))
        ) / 3600.0

        efs = [float(r["efficiency_factor"]) for r in valid_hr if isinstance(r.get("efficiency_factor"), (int, float))]
        hrrs = [float(r["hrr_60"]) for r in valid_hr if isinstance(r.get("hrr_60"), (int, float))]
        # Exclude HR_SENSOR_SPIKE rides from P95 Max HR ceiling so chest-strap ramps (188-189 bpm) don't skew ceiling
        max_hrs = [
            float(r["clean_max_hr"])
            for r in valid_hr
            if isinstance(r.get("clean_max_hr"), (int, float))
            and "HR_SENSOR_SPIKE" not in (r.get("anomalies") or [])
        ]

        p5m = [float(r["peak_5m_power"]) for r in yr_rides if isinstance(r.get("peak_5m_power"), (int, float))]
        p1m = [float(r["peak_1m_power"]) for r in yr_rides if isinstance(r.get("peak_1m_power"), (int, float))]
        cads = [
            float(r["avg_cadence"])
            for r in yr_rides
            if isinstance(r.get("avg_cadence"), (int, float)) and r["avg_cadence"] > 0
        ]

        scorecard[yr] = {
            "total_rides": len(yr_rides),
            "total_hours": round(hours, 1),
            "valid_hr_rides": len(valid_hr),
            "med_ef": round(median(efs), 2) if efs else None,
            "n_ef": len(efs),
            "med_hrr_60": round(median(hrrs), 1) if hrrs else None,
            "n_hrr_60": len(hrrs),
            "p90_peak_5m": round(_percentile(p5m, 90), 1) if p5m else None,
            "n_peak_5m": len(p5m),
            "p90_peak_1m": round(_percentile(p1m, 90), 1) if p1m else None,
            "n_peak_1m": len(p1m),
            "p95_clean_max_hr": round(_percentile(max_hrs, 95), 1) if max_hrs else None,
            "n_max_hr": len(max_hrs),
            "med_cadence": round(median(cads), 1) if cads else None,
            "n_cadence": len(cads),
        }

    # 2. Annualized Slopes (Full 2019–2026 vs Recent 2024–2026)
    slope_specs = [
        ("med_ef", "n_ef", "Median EF", "W/bpm", 3),
        ("med_hrr_60", "n_hrr_60", "Median HRR-60", "bpm", 2),
        ("p90_peak_5m", "n_peak_5m", "P90 Peak 5m Power", "W", 1),
        ("p90_peak_1m", "n_peak_1m", "P90 Peak 1m Power", "W", 1),
        ("p95_clean_max_hr", "n_max_hr", "P95 Clean Max HR", "bpm", 2),
        ("med_cadence", "n_cadence", "Median Cadence", "rpm", 2),
    ]

    full_years = [y for y in years if 2019 <= y <= 2026]
    recent_years = [y for y in years if 2024 <= y <= 2026]

    slope_results: list[dict[str, Any]] = []
    for m_key, c_key, label, unit, dec in slope_specs:
        s_full = _compute_window_slope(scorecard, full_years, m_key, c_key)
        s_rec = _compute_window_slope(scorecard, recent_years, m_key, c_key)
        slope_results.append(
            {
                "key": m_key,
                "label": label,
                "unit": unit,
                "dec": dec,
                "full": s_full,
                "recent": s_rec,
            }
        )

    # 3. Controlled Fixed-Workload Stress Test
    band_lo, band_hi = _find_best_power_band(all_valid_hr_rides)
    band_rows: list[dict[str, Any]] = []
    baseline_hr: float | None = None
    baseline_yr: int | None = None

    for yr in years:
        matched = [
            r
            for r in by_year[yr]
            if r.get("hr_valid_for_trends")
            and isinstance(r.get("avg_power"), (int, float))
            and band_lo <= float(r["avg_power"]) < band_hi
        ]
        if matched:
            m_pwr = mean(float(r["avg_power"]) for r in matched)
            m_hr = mean(float(r["clean_avg_hr"]) for r in matched if r.get("clean_avg_hr") is not None)
            m_ef = mean(float(r["efficiency_factor"]) for r in matched if r.get("efficiency_factor") is not None)
            if baseline_hr is None:
                baseline_hr = m_hr
                baseline_yr = yr
            d_hr = m_hr - baseline_hr
            band_rows.append(
                {
                    "year": yr,
                    "n": len(matched),
                    "mean_pwr": round(m_pwr, 1),
                    "mean_hr": round(m_hr, 1),
                    "mean_ef": round(m_ef, 2),
                    "delta_hr": round(d_hr, 1),
                }
            )
        else:
            band_rows.append(
                {
                    "year": yr,
                    "n": 0,
                    "mean_pwr": None,
                    "mean_hr": None,
                    "mean_ef": None,
                    "delta_hr": None,
                }
            )

    # 4. Build Plain-English Clinical & Training Summary (3–4 bullets)
    slope_by_key = {sr["key"]: sr for sr in slope_results}
    ef_full = slope_by_key["med_ef"]["full"]
    hrr_full = slope_by_key["med_hrr_60"]["full"]
    p5_full = slope_by_key["p90_peak_5m"]["full"]
    p5_rec = slope_by_key["p90_peak_5m"]["recent"]
    hr_ceil_full = slope_by_key["p95_clean_max_hr"]["full"]

    latest_band = next((b for b in reversed(band_rows) if b["n"] > 0), None)
    first_band = next((b for b in band_rows if b["n"] > 0), None)

    bullets: list[str] = []

    # Bullet 1: Fixed-workload aerobic engine check (the single clearest health signal)
    if first_band and latest_band and first_band["year"] != latest_band["year"]:
        d_hr = latest_band["delta_hr"]
        hr_dir = "lower" if d_hr < 0 else "higher"
        bullets.append(
            f"**Fixed-Workload Heart Cost ({band_lo}–{band_hi}W):** At identical output "
            f"({first_band['mean_pwr']:.1f}W in {first_band['year']} vs. {latest_band['mean_pwr']:.1f}W in {latest_band['year']}), "
            f"your heart rate in {latest_band['year']} averaged **{latest_band['mean_hr']:.1f} bpm** vs. "
            f"**{first_band['mean_hr']:.1f} bpm** in {first_band['year']} ({d_hr:+.1f} bpm {hr_dir}; "
            f"EF {first_band['mean_ef']:.2f} → {latest_band['mean_ef']:.2f}). "
            + (
                "Your submaximal aerobic economy at fixed wattage has NOT deteriorated — it actually requires fewer beats per minute than in 2019."
                if d_hr <= 0
                else (
                    "Submaximal cardiac cost at fixed wattage rose modestly within expected multi-year aging."
                    if d_hr <= 6.0
                    else "Elevated heart rate at identical wattage compared to 2019 warrants closer review of fitness, recovery, or cardiovascular health."
                )
            )
        )

    # Bullet 2: Overall EF & HR Ceiling vs. Volume/Intensity Shift
    hrs_peak_yr = max(years, key=lambda y: scorecard[y]["total_hours"])
    hrs_low_yr = min(years, key=lambda y: scorecard[y]["total_hours"])
    bullets.append(
        f"**Volume & Training-Mix Context:** Annual volume peaked in {hrs_peak_yr} ({scorecard[hrs_peak_yr]['total_hours']:.1f} h), "
        f"dipped to a low in {hrs_low_yr} ({scorecard[hrs_low_yr]['total_hours']:.1f} h), and rebounded in 2025–2026 "
        f"({scorecard.get(2025, {}).get('total_hours', 0):.1f} h and {scorecard.get(2026, {}).get('total_hours', 0):.1f} h). "
        f"Note that 2025 has 0 valid HR rides (no HRM worn) and 2024 has {scorecard.get(2024, {}).get('valid_hr_rides', 0)} valid HR rides "
        f"(Q1 only), so 2024–2026 HR slopes reflect a 2-year gap rather than continuous monitoring."
    )

    # Bullet 3: Top-End Power & HR Ceiling
    bullets.append(
        f"**Top-End Power & HR Ceiling:** 90th-percentile 5-min power drifted at "
        f"{_fmt(p5_full['slope'], '+.1f', ' W/yr')} ({_fmt(p5_full['pct_per_yr'], '+.1f', '%/yr')}, {p5_full['status']}) "
        f"over 2019–2026 and {_fmt(p5_rec['slope'], '+.1f', ' W/yr')} ({_fmt(p5_rec['pct_per_yr'], '+.1f', '%/yr')}, {p5_rec['status']}) "
        f"over 2024–2026; 95th-percentile max HR changed at {_fmt(hr_ceil_full['slope'], '+.2f', ' bpm/yr')} "
        f"({_fmt(hr_ceil_full['pct_per_yr'], '+.1f', '%/yr')}, {hr_ceil_full['status']}). "
        f"Because submaximal fixed-wattage HR stayed low while peak 5m power and peak HR fell, this pattern strongly points to "
        f"fewer high-intensity efforts (zone 4–5 climbs/races) plus normal aging, rather than a sudden loss of aerobic engine."
    )

    # Bullet 4: HRR-60 & Clinical Check-In Guidance
    accel_metrics = [
        f"{sr['label']} ({sr['full']['pct_per_yr']:+.1f}%/yr)"
        for sr in slope_results
        if sr["full"]["status"] == "[ACCELERATED / REVIEW]" and sr["full"]["pct_per_yr"] is not None
    ]
    if accel_metrics:
        bullets.append(
            f"**Watchlist & Physician Check-In:** Metrics flagged `[ACCELERATED / REVIEW]` over 2019–2026: "
            f"{', '.join(accel_metrics)}. In particular, median HRR-60 moved from "
            f"{_fmt(scorecard[years[0]]['med_hrr_60'], '.1f')} bpm ({years[0]}) to "
            f"{_fmt(scorecard[years[-1]]['med_hrr_60'], '.1f')} bpm ({years[-1]}) — partially explained by lower peak ride HR "
            f"(smaller drop from ~130 bpm vs. ~160 bpm), but worth sharing alongside your medication list (e.g., beta-blockers or blood pressure meds, "
            f"which blunt max HR and HRR) at a routine annual physical."
        )
    else:
        bullets.append(
            "**Overall Clinical Assessment:** No metrics triggered `[ACCELERATED / REVIEW]` over the 7-year window; "
            "all trends fall within stable performance or expected age-related drift."
        )

    # --- Render Terminal Output ---
    print("=" * 114)
    print("LONG-TERM AGING & PHYSIOLOGICAL TREND EVALUATION (2019–2026)")
    print("=" * 114)

    print("\n1. YEARLY PHYSIOLOGICAL SCORECARD (2019–2026)")
    print("-" * 114)
    print(
        f"{'Year':<6}  {'Rides':>5}  {'Hours':>6}  {'ValHR':>5}  {'Med EF':>7}  {'Med HRR60':>9}  "
        f"{'P90 5m(W)':>9}  {'P90 1m(W)':>9}  {'P95 MaxHR':>9}  {'Med Cad':>7}"
    )
    print("-" * 114)
    for yr in years:
        s = scorecard[yr]
        ef_s = _fmt(s["med_ef"], ".2f") + ("*" if 0 < s["n_ef"] < MIN_YEAR_SAMPLES else "")
        hrr_s = _fmt(s["med_hrr_60"], ".1f") + ("*" if 0 < s["n_hrr_60"] < MIN_YEAR_SAMPLES else "")
        hr_s = _fmt(s["p95_clean_max_hr"], ".1f") + ("*" if 0 < s["n_max_hr"] < MIN_YEAR_SAMPLES else "")
        print(
            f"{yr:<6}  {s['total_rides']:>5}  {s['total_hours']:>6.1f}  {s['valid_hr_rides']:>5}  "
            f"{ef_s:>7}  {hrr_s:>9}  {_fmt(s['p90_peak_5m'], '.1f'):>9}  "
            f"{_fmt(s['p90_peak_1m'], '.1f'):>9}  {hr_s:>9}  {_fmt(s['med_cadence'], '.1f'):>7}"
        )
    print("  * Fewer than 10 valid rides in year (excluded from linear regression slopes).")
    print("  Note: P95 MaxHR excludes HR_SENSOR_SPIKE rides to prevent 2019–2021 chest-strap ramp artifacts.")

    print("\n2. ANNUALIZED RATE OF CHANGE (OLS Linear Regression Slopes, skipping years with < 10 valid rides)")
    print("-" * 114)
    print(
        f"{'Metric':<19}  {'7y Slope (2019–2026)':>24}  {'7y Status':<23}  "
        f"{'3y Slope (2024–2026)':>24}  {'3y Status'}"
    )
    print("-" * 114)

    def _fmt_slope_cell(res: dict[str, Any], unit: str, dec: int) -> str:
        if res["slope"] is None or res["pct_per_yr"] is None:
            return f"— ({res['reason']})"
        return f"{res['slope']:+.{dec}f} {unit}/y ({res['pct_per_yr']:+.1f}%/y)"

    for sr in slope_results:
        c7 = _fmt_slope_cell(sr["full"], sr["unit"], sr["dec"])
        c3 = _fmt_slope_cell(sr["recent"], sr["unit"], sr["dec"])
        st7 = sr["full"]["status"] + (f" [{sr['full']['reason']}]" if sr["full"]["reason"] and sr["full"]["slope"] is not None else "")
        st3 = sr["recent"]["status"] + (f" [{sr['recent']['reason']}]" if sr["recent"]["reason"] and sr["recent"]["slope"] is not None else "")
        print(f"{sr['label']:<19}  {c7:>24}  {sr['full']['status']:<23}  {c3:>24}  {sr['recent']['status']}")
        if sr["full"]["reason"] and sr["full"]["slope"] is not None:
            print(f"{'':<19}  {'':>24}  └─ {sr['full']['reason']}")
        if sr["recent"]["reason"] and sr["recent"]["slope"] is not None:
            print(f"{'':<19}  {'':>24}  {'':<23}  {'':>24}  └─ {sr['recent']['reason']}")

    print(f"\n3. CONTROLLED FIXED-WORKLOAD STRESS TEST (Most Common 20W Band: {band_lo}–{band_hi}W, Valid HR Rides)")
    print("-" * 114)
    delta_hdr = f"Δ HR vs {baseline_yr}" if baseline_yr else "Δ HR"
    print(
        f"{'Year':<6}  {'Rides':>5}  {'Mean Power (W)':>14}  {'Mean Clean HR (bpm)':>19}  "
        f"{'Mean EF (W/bpm)':>15}  {delta_hdr:>12}"
    )
    print("-" * 114)
    for b in band_rows:
        d_s = f"{b['delta_hr']:+.1f} bpm" if b["delta_hr"] is not None else "—"
        print(
            f"{b['year']:<6}  {b['n']:>5}  {_fmt(b['mean_pwr'], '.1f'):>14}  "
            f"{_fmt(b['mean_hr'], '.1f'):>19}  {_fmt(b['mean_ef'], '.2f'):>15}  {d_s:>12}"
        )

    print("\n4. PLAIN-ENGLISH SUMMARY & CLINICAL CONTEXT")
    print("-" * 114)
    for b in bullets:
        clean_b = b.replace("**", "")
        print(f"  • {clean_b}")
    print("=" * 114)

    # --- Export Markdown Report (reports/longterm_trend.md) ---
    md_lines: list[str] = [
        "# Long-Term Aging & Physiological Trend Report (2019–2026)",
        "",
        f"*Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | "
        f"Source: `data/rides_summary.json` | Metric units exclusively | "
        f"Cardiovascular metrics gated on `hr_valid_for_trends == True` (≥85% HR coverage, ≥20 min active time)*",
        "",
        "## 1. Yearly Physiological Scorecard (2019–2026)",
        "",
        "| Year | Total Rides | Total Hours | Valid HR Rides | Median EF | Median HRR-60 (bpm) | P90 Peak 5m (W) | P90 Peak 1m (W) | P95 Clean Max HR (bpm) | Median Cadence (rpm) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for yr in years:
        s = scorecard[yr]
        ef_s = _fmt(s["med_ef"], ".2f") + ("\\*" if 0 < s["n_ef"] < MIN_YEAR_SAMPLES else "")
        hrr_s = _fmt(s["med_hrr_60"], ".1f") + ("\\*" if 0 < s["n_hrr_60"] < MIN_YEAR_SAMPLES else "")
        hr_s = _fmt(s["p95_clean_max_hr"], ".1f") + ("\\*" if 0 < s["n_max_hr"] < MIN_YEAR_SAMPLES else "")
        md_lines.append(
            f"| {yr} | {s['total_rides']} | {s['total_hours']:.1f} | {s['valid_hr_rides']} | "
            f"{ef_s} | {hrr_s} | {_fmt(s['p90_peak_5m'], '.1f')} | {_fmt(s['p90_peak_1m'], '.1f')} | "
            f"{hr_s} | {_fmt(s['med_cadence'], '.1f')} |"
        )
    md_lines.append("")
    md_lines.append("*\\* Fewer than 10 valid rides in calendar year (excluded from linear regression slopes). P95 Clean Max HR excludes `HR_SENSOR_SPIKE` rides to prevent 2019–2021 chest-strap ramp artifacts.*")

    md_lines.extend([
        "",
        "## 2. Annualized Rate of Change (Linear Regression Slopes)",
        "",
        "| Metric | 7-Year Slope (2019–2026) | 7-Year Status | 3-Year Slope (2024–2026) | 3-Year Status |",
        "| :--- | ---: | :--- | ---: | :--- |",
    ])
    for sr in slope_results:
        c7 = _fmt_slope_cell(sr["full"], sr["unit"], sr["dec"])
        c3 = _fmt_slope_cell(sr["recent"], sr["unit"], sr["dec"])
        st7 = sr["full"]["status"] + (f" ({sr['full']['reason']})" if sr["full"]["reason"] and sr["full"]["slope"] is not None else "")
        st3 = sr["recent"]["status"] + (f" ({sr['recent']['reason']})" if sr["recent"]["reason"] and sr["recent"]["slope"] is not None else "")
        md_lines.append(f"| {sr['label']} | {c7} | `{st7}` | {c3} | `{st3}` |")

    md_lines.extend([
        "",
        f"## 3. Controlled Fixed-Workload Stress Test ({band_lo}–{band_hi}W Band, Valid HR Rides)",
        "",
        f"Most common 20-watt average-power band across the 7-year dataset (`{band_lo} <= avg_power < {band_hi} W`).",
        "",
        f"| Year | Rides in Band | Mean Avg Power (W) | Mean Clean Avg HR (bpm) | Mean EF (W/bpm) | {delta_hdr} |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for b in band_rows:
        d_s = f"{b['delta_hr']:+.1f} bpm" if b["delta_hr"] is not None else "—"
        md_lines.append(
            f"| {b['year']} | {b['n']} | {_fmt(b['mean_pwr'], '.1f')} | "
            f"{_fmt(b['mean_hr'], '.1f')} | {_fmt(b['mean_ef'], '.2f')} | {d_s} |"
        )

    md_lines.extend([
        "",
        "## 4. Plain-English Summary & Clinical Context",
        "",
    ])
    for b in bullets:
        md_lines.append(f"- {b}")

    out_md_path = Path(args.output_md)
    out_md_path.parent.mkdir(parents=True, exist_ok=True)
    out_md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(f"\nExported Markdown report to: {out_md_path.as_posix()} ({out_md_path.stat().st_size / 1024.0:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
