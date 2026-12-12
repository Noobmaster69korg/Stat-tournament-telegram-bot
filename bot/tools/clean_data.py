"""Clean a raw Statsguru-style CSV so the bot can read it.

Usage:
    python tools/clean_data.py stat_database_folder/ipl_batters.csv
    -> writes stat_database_folder/clean/ipl_batters.csv

What it does:
  * drops empty / 'Unnamed: N' columns
  * trims whitespace in text columns
  * turns '-' (Statsguru's "no value") into an empty cell
  * keeps HS as text ("93*") and adds HS_num (93) for comparisons
  * converts every other column to numbers
  * if the same Player+Year appears twice, keeps the row with more data
    and prints a warning so you can check it by hand
"""
import argparse
import sys
from pathlib import Path

import pandas as pd

TEXT_COLS = {"Player", "HS", "BBI", "Team"}


def clean(path: Path, require: list[str] | None = None) -> pd.DataFrame:
    df = pd.read_csv(path, dtype=str, encoding="utf-8-sig")
    df = df.loc[:, [c for c in df.columns if not c.startswith("Unnamed")]]
    df.columns = [c.strip() for c in df.columns]
    for c in df.columns:
        df[c] = df[c].str.strip().replace({"-": None, "": None})

    if "HS" in df.columns:
        df["HS_num"] = pd.to_numeric(df["HS"].str.replace("*", "", regex=False), errors="coerce")

    for c in df.columns:
        if c not in TEXT_COLS:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    df = df.dropna(subset=["Player", "Year"])
    if require:                      # e.g. drop seasons where the player never bowled
        before = len(df)
        df = df.dropna(subset=require)
        print(f"dropped {before - len(df)} rows with no {require}")
    df["Year"] = df["Year"].astype(int)

    # duplicates: keep the row with the most filled-in cells
    df["_filled"] = df.notna().sum(axis=1)
    dups = df[df.duplicated(["Player", "Year"], keep=False)]
    if len(dups):
        print("WARNING: duplicate Player+Year rows (kept the fuller one):", file=sys.stderr)
        print(dups.drop(columns="_filled").to_string(), file=sys.stderr)
    df = (df.sort_values("_filled", ascending=False)
            .drop_duplicates(["Player", "Year"], keep="first")
            .drop(columns="_filled")
            .sort_values(["Year", "Player"])
            .reset_index(drop=True))
    return df


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv", type=Path)
    ap.add_argument("--out-dir", type=Path, default=None)
    ap.add_argument("--require", nargs="*", default=None, help="columns that must have a value, e.g. --require Overs")
    a = ap.parse_args()
    out_dir = a.out_dir or a.csv.parent / "clean"
    out_dir.mkdir(parents=True, exist_ok=True)
    df = clean(a.csv, a.require)
    out = out_dir / a.csv.name
    df.to_csv(out, index=False)
    print(f"{len(df)} rows -> {out}")


if __name__ == "__main__":
    main()
