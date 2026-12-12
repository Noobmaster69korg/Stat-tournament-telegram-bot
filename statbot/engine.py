"""Match engine: compares players stat-by-stat according to a format definition.

A FORMAT (see formats/*.json) is a list of LEGS. Each leg says which dataset to use,
how many players each team sends, and which CRITERIA (stats) to compare.
Pick #1 of team A is compared with pick #1 of team B, #2 with #2, and so on.
Every criterion won = 1 point. Equal values = no point to either side.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .stats import StatDB


@dataclass
class Criterion:
    stat: str                 # CSV column name, e.g. "Runs"
    label: str                # shown in chat, e.g. "Average"
    better: str = "high"      # "high" or "low" (low is better for bowling avg/econ/SR)
    decimals: int = 0


@dataclass
class Leg:
    name: str
    dataset: str
    picks_per_team: int
    criteria: list[Criterion]
    intro: str = ""


@dataclass
class MatchFormat:
    name: str
    legs: list[Leg]
    tiebreak: Leg | None = None
    defaults: dict = field(default_factory=dict)   # default tournament settings

    @classmethod
    def load(cls, path: Path | str) -> "MatchFormat":
        d = json.loads(Path(path).read_text())
        mk = lambda l: Leg(l["name"], l["dataset"], l["picks_per_team"],
                           [Criterion(**c) for c in l["criteria"]], l.get("intro", ""))
        return cls(d["name"], [mk(l) for l in d["legs"]], mk(d["tiebreak"]) if d.get("tiebreak") else None,
                   d.get("defaults", {}))


@dataclass
class Pick:
    player: str
    year: int


@dataclass
class CriterionResult:
    criterion: Criterion
    a_value: float | None
    b_value: float | None
    winner: str | None        # "A", "B" or None for a tie


@dataclass
class RoundResult:
    a: Pick
    b: Pick
    results: list[CriterionResult]

    @property
    def a_pts(self) -> int: return sum(r.winner == "A" for r in self.results)
    @property
    def b_pts(self) -> int: return sum(r.winner == "B" for r in self.results)


@dataclass
class LegResult:
    leg: Leg
    rounds: list[RoundResult] = field(default_factory=list)

    @property
    def a_pts(self) -> int: return sum(r.a_pts for r in self.rounds)
    @property
    def b_pts(self) -> int: return sum(r.b_pts for r in self.rounds)


def compare_values(c: Criterion, a: float | None, b: float | None) -> str | None:
    # a missing value (e.g. average when never dismissed) counts as the worst possible
    if a is None and b is None:
        return None
    if a is None:
        return "B"
    if b is None:
        return "A"
    a, b = round(a, c.decimals), round(b, c.decimals)
    if a == b:
        return None
    a_better = a > b if c.better == "high" else a < b
    return "A" if a_better else "B"


def play_round(db: StatDB, leg: Leg, a: Pick, b: Pick) -> RoundResult:
    ra, rb = db.get(leg.dataset, a.player, a.year), db.get(leg.dataset, b.player, b.year)
    if ra is None or rb is None:
        raise ValueError(f"Missing stats: {a if ra is None else b}")
    res = [CriterionResult(c, ra.get(c.stat), rb.get(c.stat), compare_values(c, ra.get(c.stat), rb.get(c.stat)))
           for c in leg.criteria]
    return RoundResult(a, b, res)


def play_leg(db: StatDB, leg: Leg, a_picks: list[Pick], b_picks: list[Pick]) -> LegResult:
    if len(a_picks) != leg.picks_per_team or len(b_picks) != leg.picks_per_team:
        raise ValueError("Wrong number of picks for this leg")
    return LegResult(leg, [play_round(db, leg, a, b) for a, b in zip(a_picks, b_picks)])
