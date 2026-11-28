#!/usr/bin/env python3
"""Read-only post-ride diagnostic CLI tool.

Evaluates the latest ride (or a specified date / last N rides) from
data/rides_summary.json against:
  1. 90-day rolling norm (valid HR rides >=20 min strictly before target ride)
  2. Like-for-like historical peer rides (past 2 years, matched on power & duration)
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from statistics import mean, stdev
import sys
from typing import Any


MIN_FULL_RIDE_SEC = 1200  # 20 minutes
NORM_WINDOW_DAYS = 90
PEER_LOOKBACK_DAYS = 730  # ~2 years
PEER_MIN_COUNT = 5

# Primary & widened peer matching bands
PEER_TIGHT_PWR_W = 15.0
PEER_TIGHT_DUR_FRAC = 0.35
PEER_WIDE_PWR_W = 25.0
PEER_WIDE_DUR_FRAC = 0.50

# Status thresholds
Z_WATCH = 1.0
Z_FLAG = 1.8
PCT_WATCH = 0.08
PCT_FLAG = 0.12

# Metric definitions: (key, label, unit, decimals, direction)
# direction:
#   "lower_better": elevated values (+z / +pct) trigger WATCH/FLAG
#   "higher_better": depressed values (-z / -pct) trigger WATCH/FLAG
#   "two_sided": either direction triggers WATCH/FLAG
METRICS: list[tuple[str, str, str, int, str]] = [
    ("avg_power", "Avg Power", "W", 1, "two_sided"),
    ("clean_avg_hr", "Clean Avg HR", "bpm", 1, "lower_better"),
    ("avg_cadence", "Avg Cadence", "rpm", 1, "two_sided"),
    ("efficiency_factor", "Efficiency Factor", "W/bpm", 2, "higher_better"),
    ("hrr_60", "HRR-60", "bpm", 1, "higher_better"),
    ("peak_1m_power", "Peak 1m Power", "W", 1, "two_sided"),
    ("peak_5m_power", "Peak 5m Power", "W", 1, "two_sided"),
]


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


def _metric_val(ride: dict[str, Any], key: str, allow_short_ef: bool = False) -> float | None:
    val = ride.get(key)
    if key == "avg_cadence":
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
        return None
    if key == "efficiency_factor" and val is None and allow_short_ef:
        # For <20m WARMUP_FLUSH rides with clean HR coverage, compute reference EF for display
        cov = ride.get("hr_coverage_pct")
        hr = ride.get("clean_avg_hr")
        pwr = ride.get("normalized_power") if ride.get("normalized_power") is not None else ride.get("avg_power")
        if (
            isinstance(cov, (int, float))
            and cov >= 85.0
            and isinstance(hr, (int, float))
            and hr > 0
            and isinstance(pwr, (int, float))
            and pwr > 0
        ):
            return round(float(pwr) / float(hr), 2)
        return None
    if isinstance(val, (int, float)):
        return float(val)
    return None


def _compute_stats(rides: list[dict[str, Any]], key: str) -> dict[str, Any]:
    vals = [v for r in rides if (v := _metric_val(r, key)) is not None]
    n = len(vals)
    if n == 0:
        return {"n": 0, "mean": None, "sd": None}
    mu = mean(vals)
    sd = stdev(vals) if n >= 2 else None
    return {"n": n, "mean": mu, "sd": sd}


def _find_baselines(
    all_rides: list[dict[str, Any]],
    all_dates: list[datetime | None],
    target_idx: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    target = all_rides[target_idx]
    target_dt = all_dates[target_idx]
    if target_dt is None:
        return [], [], "no-date"

    norm_cutoff = target_dt - timedelta(days=NORM_WINDOW_DAYS)
    peer_cutoff = target_dt - timedelta(days=PEER_LOOKBACK_DAYS)

    norm_rides: list[dict[str, Any]] = []
    peer_candidates: list[dict[str, Any]] = []

    for idx, (r, dt) in enumerate(zip(all_rides, all_dates)):
        if idx == target_idx or dt is None:
            continue
        if dt >= target_dt:
            continue
        if not r.get("hr_valid_for_trends"):
            continue
        if dt >= norm_cutoff:
            norm_rides.append(r)
        if dt >= peer_cutoff:
            peer_candidates.append(r)

    target_pwr = _metric_val(target, "avg_power")
    target_dur = _metric_val(target, "total_timer_time_sec")

    if target_pwr is None or target_dur is None or target_dur <= 0:
        return norm_rides, [], "unmatched"

    def _match(pwr_tol: float, dur_frac: float) -> list[dict[str, Any]]:
        lo_dur = target_dur * (1.0 - dur_frac)
        hi_dur = target_dur * (1.0 + dur_frac)
        matched = []
        for r in peer_candidates:
            rp = _metric_val(r, "avg_power")
            rd = _metric_val(r, "total_timer_time_sec")
            if rp is None or rd is None:
                continue
            if abs(rp - target_pwr) <= pwr_tol and lo_dur <= rd <= hi_dur:
                matched.append(r)
        return matched

    peers = _match(PEER_TIGHT_PWR_W, PEER_TIGHT_DUR_FRAC)
    band_desc = f"±{int(PEER_TIGHT_PWR_W)}W, ±{int(PEER_TIGHT_DUR_FRAC * 100)}% dur"

    if len(peers) < PEER_MIN_COUNT:
        wide_peers = _match(PEER_WIDE_PWR_W, PEER_WIDE_DUR_FRAC)
        if len(wide_peers) > len(peers):
            peers = wide_peers
            band_desc = f"widened ±{int(PEER_WIDE_PWR_W)}W, ±{int(PEER_WIDE_DUR_FRAC * 100)}% dur"
        else:
            band_desc = f"widened ±{int(PEER_WIDE_PWR_W)}W, ±{int(PEER_WIDE_DUR_FRAC * 100)}% dur"

    return norm_rides, peers, band_desc


def _classify_metric(
    val: float | None,
    ref_stats: dict[str, Any],
    direction: str,
    is_short_ride: bool,
) -> tuple[str, float | None, float | None, float | None]:
    """Return (status, delta, pct_delta, z_score)."""
    if val is None or ref_stats["mean"] is None:
        return "[N/A]", None, None, None

    mu = ref_stats["mean"]
    sd = ref_stats["sd"]
    n = ref_stats["n"]
    delta = val - mu
    pct = (delta / mu) if mu != 0 else None
    z = (delta / sd) if (sd is not None and sd > 0) else None

    use_z = n >= PEER_MIN_COUNT and z is not None

    if direction == "lower_better":
        # Concerning when value is elevated above baseline
        if use_z:
            score = z
            severity = "FLAG" if score > Z_FLAG else ("WATCH" if score > Z_WATCH else "NORMAL")
        elif pct is not None:
            severity = "FLAG" if pct > PCT_FLAG else ("WATCH" if pct > PCT_WATCH else "NORMAL")
        else:
            severity = "NORMAL"
    elif direction == "higher_better":
        # Concerning when value drops below baseline
        if use_z:
            score = -z
            severity = "FLAG" if score > Z_FLAG else ("WATCH" if score > Z_WATCH else "NORMAL")
        elif pct is not None:
            severity = "FLAG" if (-pct) > PCT_FLAG else ("WATCH" if (-pct) > PCT_WATCH else "NORMAL")
        else:
            severity = "NORMAL"
    else:
        # Two-sided effort/biomechanical metric
        if use_z:
            score = abs(z)
            severity = "FLAG" if score > Z_FLAG else ("WATCH" if score > Z_WATCH else "NORMAL")
        elif pct is not None:
            severity = "FLAG" if abs(pct) > PCT_FLAG else ("WATCH" if abs(pct) > PCT_WATCH else "NORMAL")
        else:
            severity = "NORMAL"

    status = f"[{severity}]"
    if is_short_ride and severity in ("WATCH", "FLAG"):
        status = f"[{severity}|SHORT]"
    return status, delta, pct, z


def _fmt_mean_sd(stats: dict[str, Any], dec: int) -> str:
    if stats["mean"] is None:
        return "—"
    if stats["sd"] is not None:
        return f"{stats['mean']:.{dec}f} ± {stats['sd']:.{dec}f}"
    return f"{stats['mean']:.{dec}f} (n={stats['n']})"


def _fmt_delta(delta: float | None, pct: float | None, z: float | None, dec: int, unit: str) -> str:
    if delta is None:
        return "—"
    parts = [f"{delta:+.{dec}f}"]
    if pct is not None:
        parts.append(f"({pct * 100:+.1f}%)")
    if z is not None:
        parts.append(f"[{z:+.1f}σ]")
    return " ".join(parts)


def _evaluate_ride(
    all_rides: list[dict[str, Any]],
    all_dates: list[datetime | None],
    target_idx: int,
) -> dict[str, Any]:
    target = all_rides[target_idx]
    dur_sec = _metric_val(target, "total_timer_time_sec") or 0.0
    is_short = dur_sec < MIN_FULL_RIDE_SEC

    norm_rides, peer_rides, band_desc = _find_baselines(all_rides, all_dates, target_idx)

    rows: list[dict[str, Any]] = []
    for key, label, unit, dec, direction in METRICS:
        val = _metric_val(target, key, allow_short_ef=is_short)
        norm_st = _compute_stats(norm_rides, key)
        peer_st = _compute_stats(peer_rides, key)

        if peer_st["n"] > 0:
            ref_st = peer_st
            ref_source = "peers"
        else:
            ref_st = norm_st
            ref_source = "90d"

        status, delta, pct, z = _classify_metric(val, ref_st, direction, is_short)
        rows.append(
            {
                "key": key,
                "label": label,
                "unit": unit,
                "dec": dec,
                "direction": direction,
                "val": val,
                "norm": norm_st,
                "peers": peer_st,
                "ref_source": ref_source,
                "status": status,
                "delta": delta,
                "pct": pct,
                "z": z,
            }
        )

    return {
        "ride": target,
        "dur_min": dur_sec / 60.0,
        "is_short": is_short,
        "norm_count": len(norm_rides),
        "peer_count": len(peer_rides),
        "band_desc": band_desc,
        "rows": rows,
    }


def _build_verdict(ev: dict[str, Any]) -> list[str]:
    ride = ev["ride"]
    rows_by_key = {row["key"]: row for row in ev["rows"]}
    bullets: list[str] = []

    if ev["is_short"]:
        bullets.append(
            f"[SHORT_RIDE_CONTEXT] Duration is {ev['dur_min']:.1f} min (<20 min warmup/leg-flush threshold). "
            f"Excluded from trend baselines and EF_DROP_FLAG; low wattage during easy spins naturally depresses "
            f"EF compared to full >=20 min rides and should not be read as a cardiovascular alert."
        )

    cov = ride.get("hr_coverage_pct")
    if cov is not None and cov < 85.0:
        bullets.append(
            f"HR coverage was {cov:.1f}% (<85% gate), so cardiovascular metrics (EF, HRR-60) are excluded from trend comparisons."
        )

    # Aerobic / HR vs Power interpretation
    hr_row = rows_by_key["clean_avg_hr"]
    ef_row = rows_by_key["efficiency_factor"]
    pwr_row = rows_by_key["avg_power"]
    hrr_row = rows_by_key["hrr_60"]

    ref_label = (
        f"matched ~{int(round(pwr_row['val']))}W peers (n={ev['peer_count']})"
        if ev["peer_count"] > 0 and pwr_row["val"] is not None
        else f"your 90-day norm (n={ev['norm_count']})"
    )

    if hr_row["val"] is not None and hr_row["delta"] is not None:
        d_hr = hr_row["delta"]
        ef_pct = ef_row["pct"]
        pwr_delta = pwr_row["delta"]
        peer_pwr_mu = pwr_row["peers"]["mean"] if ev["peer_count"] > 0 else pwr_row["norm"]["mean"]

        if hr_row["status"].startswith("[FLAG") or hr_row["status"].startswith("[WATCH"):
            if (
                not ev["is_short"]
                and ef_pct is not None
                and ef_pct >= -0.05
                and pwr_delta is not None
                and pwr_delta >= 5.0
                and peer_pwr_mu is not None
            ):
                bullets.append(
                    f"Heart rate ({hr_row['val']:.1f} bpm, {d_hr:+.1f} bpm vs. {ref_label}) scaled proportionally "
                    f"with higher output ({pwr_row['val']:.0f} W vs. {peer_pwr_mu:.1f} W peer avg), keeping EF right "
                    f"on norm at {ef_row['val']:.2f} ({ef_pct * 100:+.1f}%) — healthy response to a stronger ride."
                )
            else:
                bullets.append(
                    f"Heart rate ({hr_row['val']:.1f} bpm) was elevated {d_hr:+.1f} bpm vs. {ref_label}"
                    + (
                        f", with EF at {ef_row['val']:.2f} ({ef_pct * 100:+.1f}%)."
                        if ef_row["val"] is not None and ef_pct is not None
                        else "."
                    )
                    + (
                        " Worth monitoring if this persists over the next 2–3 full rides."
                        if not ev["is_short"]
                        else " Note short-ride warmup context before drawing conclusions."
                    )
                )
        elif d_hr <= -3.0 and (ef_pct is None or ef_pct >= -0.03):
            bullets.append(
                f"Heart rate ({hr_row['val']:.1f} bpm) was {abs(d_hr):.1f} bpm lower than {ref_label}"
                + (
                    f" with EF at {ef_row['val']:.2f} ({ef_pct * 100:+.1f}%)"
                    if ef_row["val"] is not None and ef_pct is not None
                    else ""
                )
                + " — strong aerobic efficiency."
            )
        elif d_hr <= -3.0 and pwr_delta is not None and pwr_delta <= -15.0:
            bullets.append(
                f"Easy low-intensity effort: power ({pwr_row['val']:.0f} W, {pwr_delta:+.1f} W vs. {ref_label}) "
                f"and HR ({hr_row['val']:.1f} bpm, {d_hr:+.1f} bpm) were both well below typical full-ride averages."
            )
        else:
            bullets.append(
                f"Cardiovascular response was right on target: HR ({hr_row['val']:.1f} bpm, {d_hr:+.1f} bpm vs. {ref_label})"
                + (
                    f" and EF ({ef_row['val']:.2f}, {ef_pct * 100:+.1f}%)"
                    if ef_row["val"] is not None and ef_pct is not None
                    else ""
                )
                + " both tracked within normal range."
            )

    # HRR-60 / Power / Peak highlights
    if hrr_row["val"] is not None and hrr_row["delta"] is not None:
        if hrr_row["status"].startswith("[FLAG") or hrr_row["status"].startswith("[WATCH"):
            bullets.append(
                f"Post-climb HRR-60 was {hrr_row['val']:.1f} bpm ({hrr_row['delta']:+.1f} bpm vs. {ref_label}), "
                f"slower than usual recovery — check fatigue, hydration, or sleep."
            )
        elif hrr_row["delta"] >= 3.0:
            bullets.append(
                f"Post-climb HRR-60 was brisk at {hrr_row['val']:.1f} bpm ({hrr_row['delta']:+.1f} bpm above {ref_label}), "
                f"indicating responsive autonomic recovery."
            )
        elif len(bullets) < 3:
            bullets.append(
                f"Post-climb HRR-60 was {hrr_row['val']:.1f} bpm ({hrr_row['delta']:+.1f} bpm vs. {ref_label}), normal recovery."
            )
    elif len(bullets) < 2 and pwr_row["val"] is not None and pwr_row["delta"] is not None:
        bullets.append(
            f"Average power was {pwr_row['val']:.0f} W ({pwr_row['delta']:+.1f} W vs. {ref_label})."
        )

    # Peak power callout if notable and room for 3rd bullet
    p1 = rows_by_key["peak_1m_power"]
    p5 = rows_by_key["peak_5m_power"]
    if len(bullets) < 3 and p5["val"] is not None and p5["delta"] is not None and abs(p5["pct"] or 0) >= 0.08:
        bullets.append(
            f"Peak 5-min power reached {p5['val']:.1f} W ({p5['delta']:+.1f} W, {p5['pct'] * 100:+.1f}% vs. {ref_label})"
            + (f"; peak 1-min was {p1['val']:.1f} W." if p1["val"] is not None else ".")
        )

    return bullets[:3]


def _print_detailed_report(ev: dict[str, Any]) -> None:
    ride = ev["ride"]
    date_str = (ride.get("start_time") or "unknown")[:10]
    time_str = (ride.get("start_time") or "")[11:19]
    dist_km = ride.get("total_distance_km")
    dist_s = f"{dist_km:.2f} km" if isinstance(dist_km, (int, float)) else "—"
    cov = ride.get("hr_coverage_pct")
    cov_s = f"{cov:.1f}%" if isinstance(cov, (int, float)) else "—"
    anomalies = list(ride.get("anomalies") or [])
    if ev["is_short"] and "SHORT_RIDE_CONTEXT" not in anomalies:
        anomalies_display = anomalies + ["SHORT_RIDE_CONTEXT"]
    else:
        anomalies_display = anomalies
    flags_s = ", ".join(anomalies_display) if anomalies_display else "None"

    print("=" * 108)
    print(f"POST-RIDE DIAGNOSTIC — {date_str} {time_str} UTC  (ride_id: {ride.get('ride_id', '—')})")
    print("=" * 108)
    print(
        f"Duration: {ev['dur_min']:.1f} min (active)  |  Distance: {dist_s}  |  "
        f"HR Coverage: {cov_s}  |  Flags: {flags_s}"
    )
    if ev["peer_count"] > 0:
        print(
            f"Baselines: 90-Day Norm (n={ev['norm_count']} valid HR rides)  |  "
            f"Matched Peers (n={ev['peer_count']}, {ev['band_desc']})"
        )
    else:
        print(
            f"Baselines: 90-Day Norm (n={ev['norm_count']} valid HR rides)  |  "
            f"Matched Peers: n=0 ({ev['band_desc']}) — falling back to 90-Day Norm"
        )
    print("-" * 108)

    peer_col_hdr = f"Matched Peers (n={ev['peer_count']})"
    delta_col_hdr = "Delta vs Peers" if ev["peer_count"] > 0 else "Delta vs 90d Norm"
    print(
        f"{'Metric':<19}  {'This Ride':>11}  {'90d Norm':>16}  {peer_col_hdr:>20}  "
        f"{delta_col_hdr:>22}  {'Status'}"
    )
    print("-" * 108)

    for row in ev["rows"]:
        dec = row["dec"]
        unit = row["unit"]
        if row["val"] is not None:
            suffix = "*" if (row["key"] == "efficiency_factor" and ev["is_short"] and ride.get("efficiency_factor") is None) else ""
            val_s = f"{row['val']:.{dec}f}{suffix} {unit}" if unit != "W/bpm" else f"{row['val']:.{dec}f}{suffix}"
        else:
            val_s = "—"

        norm_s = _fmt_mean_sd(row["norm"], dec)
        peer_s = _fmt_mean_sd(row["peers"], dec)
        delta_s = _fmt_delta(row["delta"], row["pct"], row["z"], dec, unit)
        print(
            f"{row['label']:<19}  {val_s:>11}  {norm_s:>16}  {peer_s:>20}  "
            f"{delta_s:>22}  {row['status']}"
        )

    if ev["is_short"] and ride.get("efficiency_factor") is None:
        print("  * Reference EF shown for <20 min ride (stored as null in rides_summary.json under WARMUP_FLUSH gate).")

    print("-" * 108)
    print("Verdict:")
    for b in _build_verdict(ev):
        print(f"  • {b}")
    print("=" * 108)


def _print_compact_summary(evals: list[dict[str, Any]]) -> None:
    print("=" * 116)
    print(f"POST-RIDE DIAGNOSTIC SUMMARY (Last {len(evals)} Rides)")
    print("=" * 116)
    print(
        f"{'Date':<10}  {'Dur':>6}  {'Pwr':>6}  {'ClnHR':>6}  {'EF':>5}  "
        f"{'HRR60':>5}  {'Peers':>5}  {'HR Status':<15}  {'EF Status':<15}  {'Flags'}"
    )
    print("-" * 116)
    for ev in reversed(evals):
        r = ev["ride"]
        rows_by_key = {row["key"]: row for row in ev["rows"]}
        dt_s = (r.get("start_time") or "")[:10]
        pwr_v = rows_by_key["avg_power"]["val"]
        hr_v = rows_by_key["clean_avg_hr"]["val"]
        ef_v = rows_by_key["efficiency_factor"]["val"]
        hrr_v = rows_by_key["hrr_60"]["val"]
        flags = list(r.get("anomalies") or [])
        if ev["is_short"] and "SHORT_RIDE_CONTEXT" not in flags:
            flags.append("SHORT_RIDE_CONTEXT")
        print(
            f"{dt_s:<10}  {ev['dur_min']:>5.1f}m  "
            f"{(f'{pwr_v:.0f}W' if pwr_v is not None else '—'):>6}  "
            f"{(f'{hr_v:.1f}' if hr_v is not None else '—'):>6}  "
            f"{(f'{ef_v:.2f}' if ef_v is not None else '—'):>5}  "
            f"{(f'{hrr_v:.1f}' if hrr_v is not None else '—'):>5}  "
            f"{ev['peer_count']:>5}  "
            f"{rows_by_key['clean_avg_hr']['status']:<15}  "
            f"{rows_by_key['efficiency_factor']['status']:<15}  "
            f"{', '.join(flags) if flags else '—'}"
        )
    print("=" * 116)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate latest ride (or a specified date / last N rides) against 90-day norm and matched peers."
    )
    parser.add_argument(
        "--input",
        default="data/rides_summary.json",
        help="Path to enriched rides_summary.json (default: data/rides_summary.json)",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Evaluate ride(s) on a specific YYYY-MM-DD date instead of the latest ride",
    )
    parser.add_argument(
        "--last",
        type=int,
        default=1,
        help="Evaluate the last N rides in compact summary mode when N > 1 (default: 1)",
    )
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    if not input_path.is_file():
        print(f"Error: summary file not found: {input_path}", file=sys.stderr)
        return 1

    with input_path.open("r", encoding="utf-8") as fh:
        rides: list[dict[str, Any]] = json.load(fh)

    if not rides:
        print("Error: rides_summary.json is empty.", file=sys.stderr)
        return 1

    # Ensure chronological order
    rides.sort(key=lambda r: (r.get("start_time") is None, r.get("start_time") or "", r.get("ride_id") or ""))
    dates = [_parse_iso_utc(r.get("start_time")) for r in rides]

    if args.date:
        matching_indices = [
            i for i, r in enumerate(rides) if (r.get("start_time") or "").startswith(args.date)
        ]
        if not matching_indices:
            print(f"Error: no ride found on date {args.date}", file=sys.stderr)
            return 1
        for idx in matching_indices:
            ev = _evaluate_ride(rides, dates, idx)
            _print_detailed_report(ev)
        return 0

    if args.last < 1:
        print("Error: --last must be >= 1", file=sys.stderr)
        return 1

    if args.last == 1:
        ev = _evaluate_ride(rides, dates, len(rides) - 1)
        _print_detailed_report(ev)
    else:
        start_idx = max(0, len(rides) - args.last)
        evals = [_evaluate_ride(rides, dates, i) for i in range(start_idx, len(rides))]
        _print_compact_summary(evals)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
