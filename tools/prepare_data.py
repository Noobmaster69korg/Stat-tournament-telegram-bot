"""Clean ALL the raw Statsguru files (stat_*.csv / stat_*.xlsx) in one go, so the bot can read them.

Usage (from the repo folder):
    python tools/prepare_data.py
    -> reads  stat_database_folder/stat_*.csv|xlsx
    -> writes stat_database_folder/clean/<name>.csv      (stat_test_batting.csv -> clean/test_batting.csv)
    (needs `pip install openpyxl pandas` for the .xlsx files)

What it does, for every file:
  * names:  "V Kohli (IND)" -> Player "V Kohli", Team "IND". The SAME player id always gets the SAME name in every
            file. If two different players share a name (five different "Imran Khan"s!) the name keeps the country,
            e.g. "Imran Khan (PAK)", and if that still clashes it also gets the id: "Asif Iqbal (PAK) #39898".
  * merged files (all-rounders, keepers): the "_Batting" / "_Bowling" / "_Fielding" suffixes are turned into
            clear names (Mat, Inns, Runs, Ave, SR for batting; Bowl_Mat, Bowl_Ave ... for bowling; Field_Mat ...)
  * '-' / blanks -> empty;  numbers -> numbers;  HS "93*" -> also HS_num 93;  MD "2 (2ct 0st)" -> also MD_num 2
  * drops rows that have no statistics at all (e.g. a season where the player didn't bat)
  * one row per player + year (duplicates: the fuller row wins, and it is reported)
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd

TEXT_COLS = {"Player", "Team", "HS", "BBI", "BBM", "MD"}
NOT_STATS = {"Player", "Team", "PlayerID", "Year", "Mat", "Inns", "Bowl_Mat", "Bowl_Inns", "Field_Mat", "Field_Inns"}
NON_COUNTRY = {"ICC", "Asia", "Afr", "World", "AFR", "ASIA"}      # labels that are not a national team

RENAMES = {
    "Mat_Batting": "Mat", "Inns_Batting": "Inns", "Runs_Batting": "Runs", "Ave_Batting": "Ave", "SR_Batting": "SR",
    "Mat_Bowling": "Bowl_Mat", "Inns_Bowling": "Bowl_Inns", "Runs_Bowling": "Bowl_Runs",
    "Ave_Bowling": "Bowl_Ave", "SR_Bowling": "Bowl_SR",
    "Mat_Fielding": "Field_Mat", "Inns_Fielding": "Field_Inns",
    "Ct Wk": "Ct_Wk", "Ct Fi": "Ct_Fi", "D/I": "DisPerInns",
}


def read_raw(path: Path) -> pd.DataFrame:
    if path.suffix.lower() == ".xlsx":
        df = pd.read_excel(path, dtype=str)
    else:
        df = pd.read_csv(path, dtype=str, encoding="utf-8-sig")
    df = df.loc[:, [c for c in df.columns if not str(c).startswith("Unnamed")]]
    df.columns = [str(c).strip() for c in df.columns]
    return df.rename(columns=RENAMES)


def split_player(raw: str) -> tuple[str, str]:
    m = re.match(r"^(.*?)\s*\(([^()]*)\)\s*$", str(raw).strip())
    return (m.group(1).strip(), m.group(2).strip()) if m else (str(raw).strip(), "")


def national(label: str) -> str:
    parts = [p for p in label.split("/") if p and p not in NON_COUNTRY]
    return parts[-1] if parts else ""          # e.g. "Asia/SL" -> SL, "Afr/ICC/SA" -> SA


def build_name_map(frames: dict[str, pd.DataFrame]) -> tuple[dict[str, str], dict]:
    """PlayerID -> unique, stable display name (the same in every file)."""
    base: dict[str, str] = {}
    countries: dict[str, Counter] = defaultdict(Counter)
    for df in frames.values():
        for pid, raw in zip(df["PlayerID"], df["Player"]):
            name, label = split_player(raw)
            base[pid] = name
            countries[pid][national(label)] += 1
    by_name = defaultdict(list)
    for pid, n in base.items():
        by_name[n].append(pid)
    names, stats = {}, {"shared_names": 0, "with_country": 0, "with_id": 0}
    for n, pids in by_name.items():
        if len(pids) == 1:
            names[pids[0]] = n
            continue
        stats["shared_names"] += 1
        for pid in pids:
            c = countries[pid].most_common(1)[0][0]
            names[pid] = f"{n} ({c})" if c else n
        dup = Counter(names[p] for p in pids)
        for pid in pids:
            if dup[names[pid]] > 1:
                names[pid] = f"{names[pid]} #{pid}"
                stats["with_id"] += 1
            else:
                stats["with_country"] += 1
    return names, stats


def clean_frame(df: pd.DataFrame, names: dict[str, str], label: str) -> pd.DataFrame:
    df = df.copy()
    for c in df.columns:
        df[c] = df[c].astype("string").str.strip().replace({"-": pd.NA, "": pd.NA})
    parsed = df["Player"].map(split_player)
    df["Team"] = parsed.map(lambda t: t[1])
    df["Player"] = df["PlayerID"].map(names)
    if "HS" in df.columns:
        df["HS_num"] = pd.to_numeric(df["HS"].str.replace("*", "", regex=False), errors="coerce")
    if "MD" in df.columns:
        df["MD_num"] = pd.to_numeric(df["MD"].str.extract(r"^(\d+)")[0], errors="coerce")
    for c in df.columns:
        if c not in TEXT_COLS:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["Player", "Year", "PlayerID"])
    df["Year"], df["PlayerID"] = df["Year"].astype(int), df["PlayerID"].astype(int)
    stat_cols = [c for c in df.columns if c not in NOT_STATS and c not in TEXT_COLS]
    before = len(df)
    df = df[df[stat_cols].notna().any(axis=1)]
    dropped = before - len(df)
    df["_filled"] = df.notna().sum(axis=1)
    dups = int(df.duplicated(["PlayerID", "Year"]).sum())
    df = (df.sort_values("_filled", ascending=False).drop_duplicates(["PlayerID", "Year"], keep="first")
            .drop(columns="_filled").sort_values(["Year", "Player"]).reset_index(drop=True))
    lead = ["Player", "Team", "PlayerID", "Year"]
    df = df[lead + [c for c in df.columns if c not in lead]]
    print(f"  {label:22s} rows kept {len(df):6d}  (dropped {dropped} empty, {dups} duplicates)")
    return df


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default="stat_database_folder")
    ap.add_argument("--out", default=None, help="default: <raw>/clean")
    args = ap.parse_args()
    raw_dir = Path(args.raw)
    out_dir = Path(args.out) if args.out else raw_dir / "clean"
    files = sorted(p for p in raw_dir.glob("stat_*") if p.suffix.lower() in (".csv", ".xlsx"))
    if not files:
        sys.exit(f"No stat_*.csv / stat_*.xlsx files in {raw_dir}")
    frames = {p.stem: read_raw(p) for p in files}
    names, st = build_name_map(frames)
    print(f"{len(names)} different players. {st['shared_names']} names are shared by several players "
          f"({st['with_country']} got a country tag, {st['with_id']} also needed the id).")
    out_dir.mkdir(parents=True, exist_ok=True)
    for stem, df in frames.items():
        key = stem[len("stat_"):]
        clean_frame(df, names, key).to_csv(out_dir / f"{key}.csv", index=False)
    print(f"Wrote {len(frames)} files to {out_dir}")


if __name__ == "__main__":
    main()
