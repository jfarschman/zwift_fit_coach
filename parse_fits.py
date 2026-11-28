#!/usr/bin/env python3
"""Parallel Zwift .fit telemetry parser producing compact per-ride JSON and a master summary."""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

import fitdecode

EXISTING_JSON_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}|unknown-date)_(.+)\.json$")
MS_TO_KMH = 3.6


def _to_utc_datetime(val: Any) -> datetime | None:
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc)
        return val.astimezone(timezone.utc)
    return None


def _to_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _round_num(val: Any, ndigits: int) -> int | float | None:
    if val is None or not isinstance(val, (int, float)):
        return None
    rounded = round(float(val), ndigits)
    if ndigits == 0:
        return int(rounded)
    return rounded


def _to_int_or_round(val: Any) -> int | float | None:
    if val is None or not isinstance(val, (int, float)):
        return None
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    f = float(val)
    if f.is_integer():
        return int(f)
    return round(f, 1)


def _compute_efficiency_factor(session: dict[str, Any]) -> float | None:
    avg_hr = session.get("avg_hr")
    if avg_hr is None or avg_hr <= 0:
        return None
    power_metric = session.get("normalized_power")
    if power_metric is None:
        power_metric = session.get("avg_power")
    if power_metric is None:
        return None
    return round(float(power_metric) / float(avg_hr), 2)


def _relative_file_path(json_path: Path, output_dir: Path) -> str:
    try:
        return json_path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        try:
            return json_path.resolve().relative_to(output_dir.resolve()).as_posix()
        except ValueError:
            return json_path.as_posix()


def _build_summary_entry(
    ride_id: str,
    session: dict[str, Any],
    json_path: Path,
    output_dir: Path,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "ride_id": ride_id,
        "file": _relative_file_path(json_path, output_dir),
    }
    entry.update(session)
    entry["efficiency_factor"] = _compute_efficiency_factor(session)
    return entry


def parse_single_fit(
    fit_path_str: str,
    rides_dir_str: str,
    old_json_path_str: str | None = None,
) -> dict[str, Any]:
    """Parse one .fit file and write its compact JSON telemetry file.

    Returns a result dict with status ('ok' or 'error'), ride_id, json_path, and session.
    """
    fit_path = Path(fit_path_str)
    rides_dir = Path(rides_dir_str)
    ride_id = fit_path.stem

    try:
        session_raw: dict[str, Any] = {}
        raw_records: list[tuple[datetime | None, dict[str, Any]]] = []

        with fitdecode.FitReader(
            str(fit_path),
            check_crc=fitdecode.CrcCheck.DISABLED,
        ) as fit:
            for frame in fit:
                if not isinstance(frame, fitdecode.FitDataMessage):
                    continue

                if frame.name == "record":
                    ts: datetime | None = None
                    hr = None
                    cad = None
                    pwr = None
                    spd_enh = None
                    spd_std = None
                    alt_enh = None
                    alt_std = None
                    dist = None

                    for fld in frame.fields:
                        val = fld.value
                        if val is None:
                            continue
                        name = fld.name
                        if name == "timestamp":
                            ts = _to_utc_datetime(val)
                        elif name == "heart_rate":
                            hr = val
                        elif name == "cadence":
                            cad = val
                        elif name == "power":
                            pwr = val
                        elif name == "enhanced_speed":
                            spd_enh = val
                        elif name == "speed":
                            spd_std = val
                        elif name == "enhanced_altitude":
                            alt_enh = val
                        elif name == "altitude":
                            alt_std = val
                        elif name == "distance":
                            dist = val

                    rec: dict[str, Any] = {}
                    if hr is not None:
                        rec["hr"] = _to_int_or_round(hr)
                    if cad is not None:
                        rec["cad"] = _to_int_or_round(cad)
                    if pwr is not None:
                        rec["pwr"] = _to_int_or_round(pwr)

                    spd_val = spd_enh if spd_enh is not None else spd_std
                    if spd_val is not None:
                        rec["spd"] = _round_num(float(spd_val) * MS_TO_KMH, 2)

                    alt_val = alt_enh if alt_enh is not None else alt_std
                    if alt_val is not None:
                        rec["alt"] = _round_num(alt_val, 1)

                    if dist is not None:
                        rec["dist"] = _round_num(dist, 2)

                    if ts is not None or rec:
                        raw_records.append((ts, rec))

                elif frame.name == "session":
                    s_map: dict[str, Any] = {}
                    for fld in frame.fields:
                        if fld.value is not None:
                            s_map[fld.name] = fld.value
                    session_raw = s_map

        if not session_raw and not raw_records:
            return {
                "status": "error",
                "file": fit_path.name,
                "error": "No session or record messages found in FIT file",
            }

        # Determine start_time in UTC
        start_dt = _to_utc_datetime(session_raw.get("start_time"))
        if start_dt is None:
            for ts, _ in raw_records:
                if ts is not None:
                    start_dt = ts
                    break

        # Finalize records with integer elapsed seconds `t`
        records: list[dict[str, Any]] = []
        for ts, rec_fields in raw_records:
            out_rec: dict[str, Any] = {}
            if ts is not None and start_dt is not None:
                out_rec["t"] = int(round((ts - start_dt).total_seconds()))
            for key in ("hr", "cad", "pwr", "spd", "alt", "dist"):
                if key in rec_fields and rec_fields[key] is not None:
                    out_rec[key] = rec_fields[key]
            if out_rec:
                records.append(out_rec)

        # Build normalized session metadata (exclusively metric units)
        total_distance_m = session_raw.get("total_distance")
        avg_speed_ms = session_raw.get("enhanced_avg_speed")
        if avg_speed_ms is None:
            avg_speed_ms = session_raw.get("avg_speed")

        # Fallbacks when a FIT file lacks a session summary (e.g., mid-ride crash)
        if not session_raw and records:
            t_vals = [r["t"] for r in records if "t" in r]
            pwr_vals = [r["pwr"] for r in records if "pwr" in r]
            hr_vals = [r["hr"] for r in records if "hr" in r]
            cad_vals = [r["cad"] for r in records if "cad" in r]
            spd_vals = [r["spd"] for r in records if "spd" in r]
            dist_vals = [r["dist"] for r in records if "dist" in r]

            elapsed_fallback = float(max(t_vals) - min(t_vals)) if len(t_vals) >= 2 else None
            session = {
                "start_time": _to_iso_utc(start_dt),
                "total_timer_time_sec": _round_num(elapsed_fallback, 2),
                "total_elapsed_time_sec": _round_num(elapsed_fallback, 2),
                "total_distance_km": _round_num(max(dist_vals) / 1000.0, 3) if dist_vals else None,
                "total_ascent_m": None,
                "avg_power": _round_num(sum(pwr_vals) / len(pwr_vals), 1) if pwr_vals else None,
                "max_power": max(pwr_vals) if pwr_vals else None,
                "normalized_power": None,
                "avg_hr": _round_num(sum(hr_vals) / len(hr_vals), 1) if hr_vals else None,
                "max_hr": max(hr_vals) if hr_vals else None,
                "avg_cadence": _round_num(sum(cad_vals) / len(cad_vals), 1) if cad_vals else None,
                "max_cadence": max(cad_vals) if cad_vals else None,
                "avg_speed_kmh": _round_num(sum(spd_vals) / len(spd_vals), 2) if spd_vals else None,
            }
        else:
            session = {
                "start_time": _to_iso_utc(start_dt),
                "total_timer_time_sec": _round_num(session_raw.get("total_timer_time"), 2),
                "total_elapsed_time_sec": _round_num(session_raw.get("total_elapsed_time"), 2),
                "total_distance_km": (
                    _round_num(float(total_distance_m) / 1000.0, 3)
                    if total_distance_m is not None
                    else None
                ),
                "total_ascent_m": _to_int_or_round(session_raw.get("total_ascent")),
                "avg_power": _to_int_or_round(session_raw.get("avg_power")),
                "max_power": _to_int_or_round(session_raw.get("max_power")),
                "normalized_power": _to_int_or_round(session_raw.get("normalized_power")),
                "avg_hr": _to_int_or_round(session_raw.get("avg_heart_rate")),
                "max_hr": _to_int_or_round(session_raw.get("max_heart_rate")),
                "avg_cadence": _to_int_or_round(session_raw.get("avg_cadence")),
                "max_cadence": _to_int_or_round(session_raw.get("max_cadence")),
                "avg_speed_kmh": (
                    _round_num(float(avg_speed_ms) * MS_TO_KMH, 2)
                    if avg_speed_ms is not None
                    else None
                ),
            }

        date_prefix = start_dt.strftime("%Y-%m-%d") if start_dt is not None else "unknown-date"
        out_path = rides_dir / f"{date_prefix}_{ride_id}.json"

        payload = {
            "ride_id": ride_id,
            "session": session,
            "records": records,
        }

        # Write compact JSON atomically via a temporary file
        tmp_path = rides_dir / f".{out_path.name}.tmp.{os.getpid()}"
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
        tmp_path.replace(out_path)

        # If --force re-parsed a ride whose date prefix changed, remove stale duplicate
        if old_json_path_str:
            old_path = Path(old_json_path_str)
            if old_path != out_path and old_path.exists():
                old_path.unlink()

        return {
            "status": "ok",
            "ride_id": ride_id,
            "json_path": str(out_path),
            "session": session,
        }
    except Exception as exc:
        return {
            "status": "error",
            "file": fit_path.name,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _scan_existing_ride_jsons(rides_dir: Path) -> dict[str, Path]:
    """Map original .fit stem -> existing ride JSON path."""
    existing: dict[str, Path] = {}
    if not rides_dir.exists():
        return existing
    for entry in sorted(rides_dir.iterdir()):
        if not entry.is_file() or entry.suffix.lower() != ".json":
            continue
        match = EXISTING_JSON_RE.match(entry.name)
        if match:
            existing[match.group(1)] = entry
    return existing


def _load_summary_from_existing_json(json_path: Path, output_dir: Path) -> dict[str, Any] | None:
    with json_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    ride_id = data.get("ride_id")
    session = data.get("session")
    if not isinstance(session, dict):
        return None
    if not ride_id:
        match = EXISTING_JSON_RE.match(json_path.name)
        ride_id = match.group(1) if match else json_path.stem
    return _build_summary_entry(ride_id, session, json_path, output_dir)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Parse Zwift .fit files into compact per-ride JSON telemetry and a master summary."
    )
    parser.add_argument(
        "--input",
        default="zwift_fit_files",
        help="Input directory containing raw .fit files (default: zwift_fit_files)",
    )
    parser.add_argument(
        "--output",
        default="data",
        help="Output base directory for rides/ and rides_summary.json (default: data)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-parse all .fit files even if their JSON output already exists",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional limit: process only the first N .fit files for quick testing",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    start_wall = time.perf_counter()
    args = parse_args(argv)

    input_dir = Path(args.input)
    output_dir = Path(args.output)
    rides_dir = output_dir / "rides"
    summary_path = output_dir / "rides_summary.json"

    if not input_dir.is_dir():
        print(f"Error: Input directory not found: {input_dir}", file=sys.stderr)
        return 1

    if args.limit is not None and args.limit < 0:
        print("Error: --limit must be a non-negative integer", file=sys.stderr)
        return 1

    rides_dir.mkdir(parents=True, exist_ok=True)

    all_fit_files = sorted(
        p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() == ".fit"
    )
    total_found = len(all_fit_files)
    selected_files = all_fit_files[: args.limit] if args.limit is not None else all_fit_files

    existing_by_stem = _scan_existing_ride_jsons(rides_dir)

    to_parse: list[tuple[Path, Path | None]] = []
    skipped_count = 0
    for fit_path in selected_files:
        existing_path = existing_by_stem.get(fit_path.stem)
        if existing_path is not None and not args.force:
            skipped_count += 1
        else:
            to_parse.append((fit_path, existing_path))

    newly_parsed_summaries: dict[Path, dict[str, Any]] = {}
    failed: list[tuple[str, str]] = []

    if to_parse:
        max_workers = min(os.cpu_count() or 1, len(to_parse))
        with ProcessPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(
                    parse_single_fit,
                    str(fit_path),
                    str(rides_dir),
                    str(old_path) if old_path is not None else None,
                )
                for fit_path, old_path in to_parse
            ]
            for fut in as_completed(futures):
                result = fut.result()
                if result["status"] == "ok":
                    jp = Path(result["json_path"])
                    newly_parsed_summaries[jp.resolve()] = _build_summary_entry(
                        result["ride_id"],
                        result["session"],
                        jp,
                        output_dir,
                    )
                else:
                    failed.append((result["file"], result["error"]))

    # Rebuild master summary cleanly from all existing + newly parsed rides in rides_dir
    summary_entries: list[dict[str, Any]] = []
    for json_path in sorted(rides_dir.iterdir()):
        if not json_path.is_file() or json_path.suffix.lower() != ".json":
            continue
        if json_path.name.startswith("."):
            continue
        resolved = json_path.resolve()
        if resolved in newly_parsed_summaries:
            summary_entries.append(newly_parsed_summaries[resolved])
        else:
            try:
                entry = _load_summary_from_existing_json(json_path, output_dir)
                if entry is not None:
                    summary_entries.append(entry)
            except Exception as exc:
                failed.append((json_path.name, f"Summary read error ({type(exc).__name__}): {exc}"))

    # Sort oldest-to-newest by start_time (null start_time placed last)
    summary_entries.sort(
        key=lambda item: (
            item.get("start_time") is None,
            item.get("start_time") or "",
            item.get("ride_id") or "",
        )
    )

    tmp_summary = output_dir / f".rides_summary.json.tmp.{os.getpid()}"
    with tmp_summary.open("w", encoding="utf-8") as fh:
        json.dump(summary_entries, fh, indent=2)
        fh.write("\n")
    tmp_summary.replace(summary_path)

    total_seconds = 0.0
    for item in summary_entries:
        sec = item.get("total_timer_time_sec")
        if sec is None:
            sec = item.get("total_elapsed_time_sec")
        if isinstance(sec, (int, float)):
            total_seconds += float(sec)
    total_hours = total_seconds / 3600.0
    runtime_sec = time.perf_counter() - start_wall

    print("=== Zwift FIT Pipeline Report ===")
    print(f"Total .fit files found: {total_found}")
    if args.limit is not None:
        print(f"Selected (--limit):     {len(selected_files)}")
    print(f"Newly parsed:           {len(newly_parsed_summaries)}")
    print(f"Skipped (existing):     {skipped_count}")
    print(f"Failed:                 {len(failed)}")
    if failed:
        for fname, err in sorted(failed):
            print(f"  - {fname}: {err}")
    print(f"Rides in summary:       {len(summary_entries)}")
    print(f"Total dataset hours:    {total_hours:.2f} h")
    print(f"Total runtime:          {runtime_sec:.2f} s")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
