import os
import requests

# 1. Configuration
# Put your file with the URLs here. One URL per line.
URL_LIST_FILE = "Zwift Fit Files for ID 1082357.txt"
DOWNLOAD_DIR = "zwift_fit_files"

# Create the directory if it doesn't exist
if not os.path.exists(DOWNLOAD_DIR):
    os.makedirs(DOWNLOAD_DIR)

def download_files():
    with open(URL_LIST_FILE, 'r') as f:
        urls = [line.strip() for line in f if line.strip()]

    print(f"Found {len(urls)} files to download...")

    for i, url in enumerate(urls):
        # Extract a unique ID from the URL to use as a filename
        # e.g., f412419f-47582860
        unique_id = url.split('/')[-1].split('?')[0]
        filename = f"{unique_id}.fit"
        filepath = os.path.join(DOWNLOAD_DIR, filename)

        # Skip files you already downloaded
        if os.path.exists(filepath):
            continue

        print(f"[{i+1}/{len(urls)}] Downloading {filename}...", end="\r")

        try:
            # We use a User-Agent to look like a browser
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            }
            response = requests.get(url, headers=headers, stream=True)
            
            if response.status_code == 200:
                with open(filepath, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        f.write(chunk)
            else:
                print(f"\nFailed: {filename} (Status: {response.status_code}) - Check permissions.")
                
        except Exception as e:
            print(f"\nError downloading {url}: {e}")

    print("\nProcess complete.")

if __name__ == "__main__":
    download_files()