"""Player database: load cleaned CSVs, fuzzy-find players, fetch a player's season."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
from rapidfuzz import fuzz, process

ROOT = Path(__file__).resolve().parent.parent


class StatDB:
    def __init__(self, registry_path: Path | str = ROOT / "datasets.json", root: Path = ROOT):
        self.root = Path(root)
        self.registry = json.loads(Path(registry_path).read_text())
        self.frames: dict[str, pd.DataFrame] = {}
        for key, meta in self.registry.items():
            f = self.root / meta["file"]
            if f.exists():                      # datasets you haven't added yet are skipped
                self.frames[key] = pd.read_csv(f)

    def datasets(self) -> list[str]:
        return list(self.frames)

    def search_players(self, dataset: str, query: str, limit: int = 6, min_score: int = 60) -> list[str]:
        """Fuzzy match 'virat kohli' / 'kohli' / 'V Kohli' -> ['V Kohli', ...]."""
        names = self.frames[dataset]["Player"].unique().tolist()
        hits = process.extract(query, names, scorer=fuzz.WRatio, limit=limit, score_cutoff=min_score)
        return [n for n, _score, _i in hits]

    def years_for(self, dataset: str, player: str) -> list[int]:
        df = self.frames[dataset]
        return sorted(df.loc[df.Player == player, "Year"].astype(int).tolist())

    def get(self, dataset: str, player: str, year: int) -> dict | None:
        df = self.frames[dataset]
        row = df[(df.Player == player) & (df.Year == int(year))]
        if row.empty:
            return None
        rec = row.iloc[0].to_dict()
        return {k: (None if pd.isna(v) else v) for k, v in rec.items()}
