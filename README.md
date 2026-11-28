# Zwift FIT Coach (`zwift_fit_coach`)

A fast, pure-Python telemetry pipeline that downloads and parses raw Zwift `.fit` files into a compact, two-tier JSON dataset for longitudinal cycling analysis and LLM-assisted coaching.

All outputs use **metric units exclusively** (`km`, `km/h`, `m`, `watts`, `bpm`, `rpm`) and ISO-8601 UTC timestamps.

---

## Directory Structure

```text
zwift_fit_coach/
├── zwift_fit_files/               # Read-only raw .fit binaries (gitignored)
├── data/
│   ├── rides/                     # Compact per-ride 1s telemetry JSONs (gitignored)
│   └── rides_summary.json         # Chronological master summary of all rides (tracked)
├── download_fit.py                # Incremental downloader for ZwiftPower S3 .fit URLs
├── audit_fitfiles.py              # Archive integrity & date-range verifier
├── parse_fits.py                  # Parallel .fit -> JSON telemetry extractor
├── requirements.txt               # Core Python dependencies (fitdecode, pandas)
└── README.md
```

---

## Setup

Requires **Python 3.10+**.

```bash
pip install -r requirements.txt
```

> **Note:** `download_fit.py` also uses `requests` (`pip install requests`) if you don't already have it installed.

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

### Notes & Troubleshooting

* **Activity count vs. URL count (missing rides):** The **Text File** export only includes rides that have an attached S3 `.fit` URL. Activities saved as **Private** in Zwift, or very short warmups without uploaded `.fit` files, are omitted. To include a missing ride, change its privacy setting to **Public** in the Zwift Companion app, click **Update Activity List** on ZwiftPower, and re-export the text file.
* **Inspecting omitted activities (Safari):** ZwiftPower loads the entire Activities table in a single JSON request behind the scenes. To inspect rows without `.fit` URLs, open **Develop → Show Web Inspector** (`Cmd + Option + I`) in Safari, select the **Network** tab filtered to **XHR/Fetch**, reload the **Activities** tab, and copy the largest JSON response (`api3.php` / your ZwiftPower ID) to compare against the exported `.txt` file.
* **Version control:** Raw `.fit` binaries (`zwift_fit_files/`) and per-ride telemetry files (`data/rides/`) are excluded via `.gitignore`. Only scripts, configuration, and `data/rides_summary.json` are tracked in Git.

---

## Parsing `.fit` Files (`parse_fits.py`)

`parse_fits.py` decodes `.fit` binaries in parallel across all available CPU cores using `fitdecode` (with CRC checks disabled for speed) and `concurrent.futures.ProcessPoolExecutor`. Each file is parsed in an isolated `try/except` block so a single corrupt file never halts the batch, and files inside `zwift_fit_files/` are never modified or deleted.

### Basic Usage

```bash
# Incremental update (skips rides whose JSON already exists, rebuilds rides_summary.json)
python3 parse_fits.py

# Quick test on the first 5 .fit files
python3 parse_fits.py --limit 5

# Force a full re-parse of all .fit files
python3 parse_fits.py --force

# Custom input/output directories
python3 parse_fits.py --input path/to/fits --output path/to/output
```

### CLI Arguments

| Argument | Default | Description |
| :--- | :--- | :--- |
| `--input` | `zwift_fit_files` | Input directory containing raw `.fit` files. |
| `--output` | `data` | Base output directory where `rides/` and `rides_summary.json` are written. |
| `--force` | `False` | Re-parse all `.fit` files even if a matching JSON already exists in `data/rides/`. |
| `--limit N` | `None` | Process only the first `N` `.fit` files (sorted alphabetically) for quick testing. |

### Behavior & Reporting

- **Incremental / Idempotent:** By default, `parse_fits.py` matches existing files in `data/rides/` by original `.fit` filename stem, skips parsing already-extracted rides, and cleanly rebuilds `data/rides_summary.json` from all existing and newly parsed rides.
- **End-of-Run Report:** Prints counts of total `.fit` files found, newly parsed, skipped, failed (with error details), total rides in summary, total dataset hours, and wall-clock runtime.

---

## Output Data Specification

### 1. Per-Ride Telemetry (`data/rides/YYYY-MM-DD_<ride_id>.json`)

Stored as compact single-line JSON (`separators=(",", ":")`) to minimize disk usage. Null telemetry fields are omitted per record.

```json
{
  "ride_id": "01e6afb3-379713165020146400",
  "session": {
    "start_time": "2019-09-22T17:39:49Z",
    "total_timer_time_sec": 8794.0,
    "total_elapsed_time_sec": 8793.0,
    "total_distance_km": 38.863,
    "total_ascent_m": 1169,
    "avg_power": 164,
    "max_power": 475,
    "normalized_power": null,
    "avg_hr": 127,
    "max_hr": 155,
    "avg_cadence": 0,
    "max_cadence": 0,
    "avg_speed_kmh": 15.91
  },
  "records": [
    {"t": 1, "hr": 79, "cad": 0, "pwr": 156, "spd": 7.05, "alt": 13.2, "dist": 1.98}
  ]
}
```

#### Telemetry Record Fields (`records[]`)

| Key | Description | Unit |
| :--- | :--- | :--- |
| `t` | Elapsed time from ride `start_time` | seconds (int) |
| `hr` | Heart rate | bpm |
| `cad` | Cadence | rpm |
| `pwr` | Power | watts |
| `spd` | Speed (converted from `m/s`) | km/h |
| `alt` | Altitude | m |
| `dist` | Cumulative distance | m |

### 2. Master Summary (`data/rides_summary.json`)

A pretty-printed JSON array (`indent=2`) sorted chronologically from oldest to newest by `start_time`. Each object contains `ride_id`, `file` (relative path to the per-ride JSON), all fields from `session`, and:

- **`efficiency_factor`:** `normalized_power / avg_hr` (falling back to `avg_power / avg_hr` when Zwift omits `normalized_power`), rounded to 2 decimal places, or `null` if `avg_hr` is missing or `0`.
