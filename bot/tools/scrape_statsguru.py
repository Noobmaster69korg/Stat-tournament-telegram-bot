"""Download every page of a Statsguru results table into one CSV (run on YOUR computer).

    pip install pandas lxml requests
    python tools/scrape_statsguru.py "<statsguru url>" stat_database_folder/ipl_bowlers.csv

Then clean it:  python tools/clean_data.py stat_database_folder/ipl_bowlers.csv
"""
import sys
import time

import pandas as pd
import requests

HEADERS = {"User-Agent": "Mozilla/5.0 (personal hobby project; low volume)"}


def fetch_page(url: str, page: int) -> pd.DataFrame | None:
    r = requests.get(f"{url};page={page}", headers=HEADERS, timeout=30)
    r.raise_for_status()
    for t in pd.read_html(r.text):            # pick the table that has a Player column
        if "Player" in t.columns:
            return t
    return None


def main(url: str, out: str) -> None:
    url = url.split(";page=")[0]
    frames, page, last_first = [], 1, None
    while True:
        t = fetch_page(url, page)
        if t is None or t.empty:
            break
        first = tuple(t.iloc[0].astype(str))
        if first == last_first:               # site repeated the last page -> done
            break
        frames.append(t)
        print(f"page {page}: {len(t)} rows")
        last_first, page = first, page + 1
        time.sleep(3)                          # be polite
    df = pd.concat(frames, ignore_index=True)
    df.to_csv(out, index=False)
    print(f"saved {len(df)} rows -> {out}")
    print(df.head())


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
