# Zwift FIT Coach (`zwift_fit_coach`)

A fast, pure-Python telemetry pipeline and longitudinal health & fitness analysis suite for raw Zwift `.fit` files (2019–2026). Produces a compact two-tier JSON archive, post-ride peer diagnostics, multi-year aging/trend evaluations, a self-contained HTML report, and NotebookLM-ready Markdown briefings.

All outputs use **metric units exclusively** (`km`, `km/h`, `m`, `watts`, `bpm`, `rpm`), **active timer time** (`total_timer_time_sec`), and ISO-8601 UTC timestamps.

---

## Directory Structure

```text
zwift_fit_coach/
├── zwift_fit_files/                 # Read-only raw .fit binaries (gitignored)
├── data/
│   ├── rides/                       # Compact per-ride 1s telemetry JSONs (gitignored)
│   ├── rides_summary.json           # Enriched chronological master summary (gitignored)
│   └── milestones.json              # Optional health/training event markers (gitignored)
├── reports/                         # Generated HTML & Markdown reports (gitignored)
│   ├── health_report.html           # Interactive Chart.js report (print-to-PDF ready)
│   ├── notebooklm_summary.md        # Longitudinal briefing for LLM / NotebookLM analysis
│   └── longterm_trend.md            # Multi-year aging & fixed-workload report
├── download_fit.py                  # Incremental downloader for ZwiftPower S3 .fit URLs
├── audit_fitfiles.py                # Archive integrity & date-range verifier
├── parse_fits.py                    # Parallel .fit -> JSON telemetry extractor
├── inspect_hr_anomalies.py          # Read-only HR spike (>=190 bpm) & coverage auditor
├── analyze_rides.py                 # Longitudinal analyzer & HTML/Markdown report generator
├── evaluate_latest.py               # Post-ride diagnostic vs. 90d norm & matched peers
├── evaluate_longterm.py             # Multi-year aging & fixed-workload trend evaluator
├── requirements.txt                 # Minimal dependencies (fitdecode, pandas)
└── README.md
```

---

## Setup

Requires **Python 3.10+**.

```bash
pip install -r requirements.txt
```

> **Note:** `download_fit.py` also uses `requests` (`pip install requests`). The analysis and evaluation scripts (`inspect_hr_anomalies.py`, `analyze_rides.py`, `evaluate_latest.py`, `evaluate_longterm.py`) run cleanly with the Python 3 standard library and optionally use `numpy` if installed.

---

## Pulling Raw `.fit` Files from ZwiftPower

Zwift does not sync cloud ride history down to local devices (`~/Documents/Zwift/Activities` only holds rides recorded on that specific Mac, not Apple TV or iOS sessions). ZwiftPower provides the cleanest single source for bulk-exporting historical `.fit` files.

> **Why not use ZwiftPower's ZIP export?**  
> ZwiftPower's built-in **Create ZIP / Download Archive** feature frequently fails silently (no email notification) and returns an S3 `AccessDenied` XML error when clicking the download link. Instead, export the plain-text list of raw S3 URLs and download them locally with `download_fit.py`.

### Routine Update Workflow

1. **Refresh and export the URL list from ZwiftPower**
   - Log in to [zwiftpower.com](https://zwiftpower.com) and open your **Profile → Activities** tab.
   - Click **Update Activity List** to pull in your most recent Zwift rides.
   - Click the **Text File** export button (ignore the ZIP archive button).
   - Move the downloaded file (`Zwift Fit Files for ID 1082357.txt`) into the root of this repository, replacing the previous version.

2. **Download only the new `.fit` files**
   - Confirm `URL_LIST_FILE` at the top of `download_fit.py` matches the exported `.txt` filename.
   - Run the downloader:
     ```bash
     python3 download_fit.py
     ```
   - The script checks `os.path.exists(filepath)` before fetching each URL from `s3-fit-prd-uswest2-zwift.s3.amazonaws.com`, skipping any `.fit` file already stored in `zwift_fit_files/` and downloading only new rides.

3. **Audit the local `.fit` archive**
   - Verify that all downloaded files are readable and check the updated date range and total hours:
     ```bash
     python3 audit_fitfiles.py
     ```

4. **Update the JSON telemetry dataset**
   - Run the parser to process newly downloaded rides and rebuild `data/rides_summary.json`:
     ```bash
     python3 parse_fits.py
     ```

5. **Refresh longitudinal metrics, reports, and post-ride check**
   ```bash
   python3 analyze_rides.py
   python3 evaluate_latest.py
   python3 evaluate_longterm.py
   ```

### Notes & Troubleshooting

* **Activity count vs. URL count (missing rides):** The **Text File** export only includes rides that have an attached S3 `.fit` URL. Activities saved as **Private** in Zwift, or very short warmups without uploaded `.fit` files, are omitted. To include a missing ride, change its privacy setting to **Public** in the Zwift Companion app, click **Update Activity List** on ZwiftPower, and re-export the text file.
* **Inspecting omitted activities (Safari):** ZwiftPower loads the entire Activities table in a single JSON request behind the scenes. To inspect rows without `.fit` URLs, open **Develop → Show Web Inspector** (`Cmd + Option + I`) in Safari, select the **Network** tab filtered to **XHR/Fetch**, reload the **Activities** tab, and copy the largest JSON response (`api3.php` / your ZwiftPower ID) to compare against the exported `.txt` file.
* **Version control:** Raw `.fit` binaries (`zwift_fit_files/`), extracted JSONs & personal milestones (`data/rides/`, `data/rides_summary.json`, `data/milestones.json`), and generated reports (`reports/`) are excluded via `.gitignore`. Only scripts, configuration, and documentation are tracked in Git.

---

## Script Reference

### 1. Parallel FIT Parser (`parse_fits.py`)

Decodes `.fit` binaries across all CPU cores using `fitdecode` (with CRC checks disabled for speed) and `ProcessPoolExecutor`. Each file is isolated in a `try/except` block, and `zwift_fit_files/` is never modified.

```bash
python3 parse_fits.py                      # Incremental update (skips existing rides)
python3 parse_fits.py --limit 5            # Quick test on the first 5 .fit files
python3 parse_fits.py --force              # Full re-parse of all .fit files
python3 parse_fits.py --input DIR --output DIR
```

| Argument | Default | Description |
| :--- | :--- | :--- |
| `--input` | `zwift_fit_files` | Input directory containing raw `.fit` files. |
| `--output` | `data` | Base output directory for `rides/` and `rides_summary.json`. |
| `--force` | `False` | Re-parse all `.fit` files even if a matching JSON already exists. |
| `--limit N` | `None` | Process only the first `N` `.fit` files (sorted alphabetically). |

---

### 2. HR Anomaly & Quality Auditor (`inspect_hr_anomalies.py`)

Read-only diagnostic that scans all per-ride JSONs in `data/rides/` to inspect high-HR events (`raw max_hr >= 190 bpm`), print 1-second telemetry traces (`t - 5s` to `t + 10s`), classify sensor glitches vs. sustained efforts, audit HR coverage (`0%`, `1%–84%`, `>=85%`), and flag paused rides (`elapsed - timer > 30 min`).

```bash
python3 inspect_hr_anomalies.py
```

---

### 3. Longitudinal Health & Fitness Analyzer (`analyze_rides.py`)

Reads `data/rides/*.json` and `data/rides_summary.json`, applies data hygiene rules, enriches `data/rides_summary.json`, and builds both visual and LLM-ready reports.

```bash
python3 analyze_rides.py
python3 analyze_rides.py --data-dir data --reports-dir reports --milestones data/milestones.json
```

#### Optional Health & Training Milestones (`data/milestones.json`)
If `data/milestones.json` exists, `analyze_rides.py` overlays each event as a labeled vertical dashed marker on all 4 charts in `reports/health_report.html` (plus a Milestones table card) and inserts a **Health & Training Milestones Timeline** section into `reports/notebooklm_summary.md`. If the file is absent, `analyze_rides.py` runs cleanly without error.

```json
[
  {
    "date": "2022-08-11",
    "label": "Example Event",
    "category": "health",
    "notes": "Brief context explaining the event or training shift."
  }
]
```

Supported `category` styles: `health` / `injury` / `medical` (red), `illness` (amber), `training` / other (indigo).

#### Data Hygiene & Derived Metrics
- **Active Time Only:** Uses `total_timer_time_sec` everywhere so overnight paused rides never distort averages.
- **HR Artifact Filter:** Computes `hr_coverage_pct` (% of active 1s records with `hr > 40 bpm`), applies a 5-second centered rolling median to the HR stream, and masks readings `>= 190 bpm` (2019–2021 chest-strap artifacts) to produce `clean_avg_hr` and `clean_max_hr` while preserving `raw_max_hr`.
- **Cardiovascular Trend Gate (`hr_valid_for_trends`):** `True` only when `hr_coverage_pct >= 85%` **and** `total_timer_time_sec >= 1200s` (20 min). Rides under 20 minutes are tagged `WARMUP_FLUSH` — kept in total rides/hours/volume rollups, but excluded from cardiovascular baselines and `EF_DROP_FLAG`.
- **Efficiency Factor (`efficiency_factor`):** `normalized_power / clean_avg_hr` (falling back to `avg_power / clean_avg_hr`), or `null` when `hr_valid_for_trends` is `False`.
- **Peak Power (`peak_1m_power`, `peak_5m_power`):** Best rolling 60-second and 300-second active-segment power (never crossing pauses).
- **Post-Climb Heart Rate Recovery (`hrr_60`):** On valid HR rides, finds peak cleaned HR followed by a >=40% power drop over the next 60s vs. prior 60s (minimum 50 W prior effort) and computes `peak_hr - hr_60s_later`.
- **Anomaly Tags (`anomalies`):** `WARMUP_FLUSH`, `NO_HR`, `PARTIAL_HR`, `HR_SENSOR_SPIKE`, `PAUSED_RIDE`, and `EF_DROP_FLAG` (>12% below 90-day rolling baseline EF across valid HR rides).

#### Generated Reports
- **`reports/health_report.html`:** Self-contained Chart.js report with 30-day vs. 1-year KPI cards, four 7-year trend charts (EF, Power & HR, Cadence & HRR-60, Quarterly Peak 1m/5m Power), recent `EF_DROP_FLAG` watchlist, historical `HR_SENSOR_SPIKE` summary, and Safari `@media print` PDF styling.
- **`reports/notebooklm_summary.md`:** Structured Markdown briefing with data hygiene notes, yearly rollup (2019–2026), last-12-quarter rollup, last 30 rides detail table, and recent `EF_DROP_FLAG` log.

---

### 4. Post-Ride Diagnostic CLI (`evaluate_latest.py`)

Read-only tool that compares a single ride (or the last `N` rides) against both your **90-day rolling norm** (valid HR rides `>= 20 min` strictly prior) and **like-for-like historical peers** (past 2 years, matched within `±15W` & `±35%` duration, widening to `±25W` & `±50%` if fewer than 5 peers match).

```bash
python3 evaluate_latest.py                       # Detailed check on the latest ride
python3 evaluate_latest.py --date 2026-11-24     # Inspect a specific date
python3 evaluate_latest.py --last 5              # Compact summary table of last 5 rides
```

- Classifies each metric as `[NORMAL]` (within ±1.0 SD / ±8%), `[WATCH]` (1.0–1.8 SD / 8–12%), or `[FLAG]` (>1.8 SD / >12%).
- Automatically annotates `< 20 min` rides with `[SHORT_RIDE_CONTEXT]` and `WARMUP_FLUSH` so easy spins aren't misread as health alerts.
- Prints a 2–3 bullet plain-English verdict accounting for power-proportional HR scaling, aerobic efficiency, and HRR-60 recovery.

---

### 5. Long-Term Aging & Decline Evaluator (`evaluate_longterm.py`)

Read-only multi-year trend evaluator (2019–2026) designed to separate normal aging drift from training volume/intensity shifts or accelerated decline.

```bash
python3 evaluate_longterm.py
python3 evaluate_longterm.py --input data/rides_summary.json --output-md reports/longterm_trend.md
```

Produces both a terminal report and **`reports/longterm_trend.md`** containing:
1. **Yearly Physiological Scorecard (2019–2026):** Volume, valid HR rides, Median EF, Median HRR-60, P90 Peak 5m & 1m Power, P95 Clean Max HR (excluding `HR_SENSOR_SPIKE` rides), and Median Cadence.
2. **Annualized Rate of Change (OLS Linear Regression):** 7-year (2019–2026) vs. recent 3-year (2024–2026) slopes (skipping years with `< 10` valid rides), classified into `[STABLE / IMPROVING]`, `[NORMAL AGING DRIFT]`, `[MODERATE DECLINE]`, or `[ACCELERATED / REVIEW]`.
3. **Controlled Fixed-Workload Stress Test:** Automatically identifies the most common 20W band spanning 2019–2026 among valid HR rides (e.g., `120–140W`) to measure exact heart-rate cost at fixed wattage over time.
4. **Plain-English Clinical Context:** 3–4 bullet synthesis ready for NotebookLM or a physician visit.

---

## Output Data Specification

### 1. Per-Ride Telemetry (`data/rides/YYYY-MM-DD_<ride_id>.json`)

Stored as compact single-line JSON (`separators=(",", ":")`) with null fields omitted per record:

| Record Key | Description | Unit |
| :--- | :--- | :--- |
| `t` | Elapsed time from ride `start_time` | seconds (int) |
| `hr` | Heart rate | bpm |
| `cad` | Cadence | rpm |
| `pwr` | Power | watts |
| `spd` | Speed (converted from `m/s`) | km/h |
| `alt` | Altitude | m |
| `dist` | Cumulative distance | m |

### 2. Enriched Master Summary (`data/rides_summary.json`)

Pretty-printed JSON array (`indent=2`), sorted chronologically oldest-to-newest. Each ride object includes:
- **Session metadata (`parse_fits.py`):** `ride_id`, `file`, `start_time`, `total_timer_time_sec`, `total_elapsed_time_sec`, `total_distance_km`, `total_ascent_m`, `avg_power`, `max_power`, `normalized_power`, `avg_hr`, `max_hr`, `avg_cadence`, `max_cadence`, `avg_speed_kmh`.
- **Hygiene & derived metrics (`analyze_rides.py`):** `hr_coverage_pct`, `raw_max_hr`, `clean_max_hr`, `clean_avg_hr`, `hr_valid_for_trends`, `efficiency_factor`, `peak_1m_power`, `peak_5m_power`, `hrr_60`, `anomalies`.
