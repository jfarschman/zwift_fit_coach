import glob
import os
import fitdecode

FIT_DIR = "zwift_fit_files"
files = sorted(glob.glob(os.path.join(FIT_DIR, "*.fit")))

dates = []
total_seconds = 0
bad_files = []

for path in files:
    try:
        with fitdecode.FitReader(path) as fit:
            found_session = False
            for frame in fit:
                if frame.frame_type == fitdecode.FIT_FRAME_DATA and frame.name == "session":
                    start = frame.get_value("start_time", fallback=None)
                    elapsed = frame.get_value("total_timer_time", fallback=0) or 0
                    if start:
                        dates.append(start)
                    total_seconds += elapsed
                    found_session = True
                    break
            if not found_session:
                bad_files.append((os.path.basename(path), "no session record"))
    except Exception as e:
        bad_files.append((os.path.basename(path), str(e)))

print(f"Total .fit files: {len(files)}")
print(f"Valid rides:      {len(dates)}")
print(f"Unreadable/empty: {len(bad_files)}")
if dates:
    print(f"Earliest ride:    {min(dates)}")
    print(f"Latest ride:      {max(dates)}")
    print(f"Total hours:      {total_seconds / 3600:.1f} hrs")
if bad_files:
    print("First 5 problem files:", bad_files[:5])