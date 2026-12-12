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

    def search_players(self, dataset: str, query: str, limit: int = 6, min_score: int = 70) -> list[str]:
        """Fuzzy match 'virat kohli' / 'kohli' / 'V Kohli' -> ['V Kohli', ...]."""
        names = self.frames[dataset]["Player"].unique().tolist()
        q = query.strip()
        qt = q.lower().split()

        def score(query_, name, **_):
            base = fuzz.WRatio(query_, name)
            nt = name.split()
            if len(qt) == 1:       # a single word: compare with the surname or the first name only
                return max(fuzz.ratio(qt[0], nt[-1].lower()), fuzz.ratio(qt[0], nt[0].lower()))
            # Statsguru writes "HV Patel"; people type "Harshal Patel": match surname + first initial
            if len(qt) >= 2 and len(nt) >= 2 and nt[0].isupper() and len(nt[0]) <= 3:
                if fuzz.ratio(qt[-1], nt[-1].lower()) >= 85:
                    return max(base, 97 if qt[0][0] == nt[0][0].lower() else 65)
            return base

        hits = process.extract(q, names, scorer=score, limit=limit, score_cutoff=min_score)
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
