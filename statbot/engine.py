"""Match engine: compares players stat-by-stat according to a format definition.

A FORMAT is a list of ROUNDS.  A round has one or more COMPONENTS (e.g. "batters" and "bowlers").
Each component says which dataset to use, how many players each team sends and which
CRITERIA (stats) to compare.  Pick #1 of team A meets pick #1 of team B in each component, and so on.
Every criterion won = 1 point; equal values = no point.  A round's result is the combined points of
all its components.

Rounds are played in order. The match ends as soon as a round is NOT tied (the team with more points in
that round wins). If a round is tied, the next round is played; if the last round is tied too, the match is tied.
Points of every round that is played add up; the higher total wins the match.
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
class Component:
    name: str
    dataset: str
    picks_per_team: int
    criteria: list[Criterion]


@dataclass
class Round:
    name: str
    components: list[Component]


@dataclass
class MatchFormat:
    name: str
    rounds: list[Round]
    defaults: dict = field(default_factory=dict)   # default tournament settings
    reveal: str = "each_round"   # a tied round with more to come: "each_round" shows its players now,
                                 # "at_end" keeps them hidden until the match is over

    @property
    def main_rounds(self) -> list[int]:
        return [0]

    @property
    def extra_rounds(self) -> list[int]:
        """Rounds that are only played when every round before them was tied."""
        return list(range(1, len(self.rounds)))

    def stages(self) -> list[tuple[int, Component]]:
        """Every component in order as (round index, component). A pick's 'stage' is its position here."""
        return [(ri, c) for ri, r in enumerate(self.rounds) for c in r.components]

    @classmethod
    def from_dict(cls, d: dict) -> "MatchFormat":
        comp = lambda c, fallback: Component(c.get("name", fallback), c["dataset"], c["picks_per_team"],
                                             [Criterion(**x) for x in c["criteria"]])
        if "rounds" in d:
            rounds = [Round(r["name"], [comp(c, c["dataset"]) for c in r["components"]])
                      for r in d["rounds"]]
        else:                                    # older files: "legs" (+ optional "tiebreak")
            rounds = [Round(l["name"], [comp(l, l["name"])]) for l in d["legs"]]
            if d.get("tiebreak"):
                tb = d["tiebreak"]
                rounds.append(Round(tb["name"], [comp(tb, tb["name"])]))
        return cls(d["name"], rounds, d.get("defaults", {}), d.get("reveal", "each_round"))

    @classmethod
    def load(cls, path: Path | str) -> "MatchFormat":
        return cls.from_dict(json.loads(Path(path).read_text()))

    def to_dict(self) -> dict:
        comp = lambda c: {"name": c.name, "dataset": c.dataset, "picks_per_team": c.picks_per_team,
                          "criteria": [vars(x).copy() for x in c.criteria]}
        return {"name": self.name, "defaults": dict(self.defaults), "reveal": self.reveal,
                "rounds": [{"name": r.name, "components": [comp(c) for c in r.components]}
                           for r in self.rounds]}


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
class DuelResult:
    """One pick of team A against one pick of team B."""
    a: Pick
    b: Pick
    results: list[CriterionResult]

    @property
    def a_pts(self) -> int: return sum(r.winner == "A" for r in self.results)
    @property
    def b_pts(self) -> int: return sum(r.winner == "B" for r in self.results)


@dataclass
class ComponentResult:
    component: Component
    duels: list[DuelResult] = field(default_factory=list)

    @property
    def a_pts(self) -> int: return sum(d.a_pts for d in self.duels)
    @property
    def b_pts(self) -> int: return sum(d.b_pts for d in self.duels)


@dataclass
class RoundResult:
    round: Round
    components: list[ComponentResult] = field(default_factory=list)

    @property
    def a_pts(self) -> int: return sum(c.a_pts for c in self.components)
    @property
    def b_pts(self) -> int: return sum(c.b_pts for c in self.components)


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


def play_duel(db: StatDB, comp: Component, a: Pick, b: Pick) -> DuelResult:
    ra, rb = db.get(comp.dataset, a.player, a.year), db.get(comp.dataset, b.player, b.year)
    if ra is None or rb is None:
        raise ValueError(f"Missing stats: {a if ra is None else b}")
    res = [CriterionResult(c, ra.get(c.stat), rb.get(c.stat), compare_values(c, ra.get(c.stat), rb.get(c.stat)))
           for c in comp.criteria]
    return DuelResult(a, b, res)


def play_component(db: StatDB, comp: Component, a_picks: list[Pick], b_picks: list[Pick]) -> ComponentResult:
    if len(a_picks) != comp.picks_per_team or len(b_picks) != comp.picks_per_team:
        raise ValueError("Wrong number of picks for this comparison")
    return ComponentResult(comp, [play_duel(db, comp, a, b) for a, b in zip(a_picks, b_picks)])
