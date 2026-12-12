"""Turn results into chat text in the same style as your manual matches."""
from __future__ import annotations

from .engine import CriterionResult, LegResult, RoundResult

WIN, LOSE = "🌟", "🥚"


def _fmt(cr: CriterionResult, v: float | None) -> str:
    return "-" if v is None else f"{v:.{cr.criterion.decimals}f}"


def render_round(r: RoundResult, a_team: str, b_team: str) -> str:
    lines = [f"{r.a.player} {r.a.year} vs {r.b.player} {r.b.year}"]
    for cr in r.results:
        a_mark = WIN if cr.winner == "A" else (LOSE if cr.winner == "B" else "🤝")
        b_mark = WIN if cr.winner == "B" else (LOSE if cr.winner == "A" else "🤝")
        lines += [f"{cr.criterion.label}:", f"{a_mark}{_fmt(cr, cr.a_value)} vs {_fmt(cr, cr.b_value)}{b_mark}"]
    a, b = r.a_pts, r.b_pts
    if a == b:
        lines.append(f"Drawn {a}-{b}.")
    else:
        w, l, hi, lo = (r.a, r.b, a, b) if a > b else (r.b, r.a, b, a)
        lines.append(f"{w.player} beats {l.player} {hi}-{lo}.")
    return "\n".join(lines)


def render_leg(lr: LegResult, a_team: str, b_team: str, score_before: tuple[int, int] = (0, 0)) -> str:
    out = [f"{lr.leg.name}"]
    out += [render_round(r, a_team, b_team) + "\n" for r in lr.rounds]
    ta, tb = score_before[0] + lr.a_pts, score_before[1] + lr.b_pts
    out.append(f"{a_team} {lr.a_pts}-{lr.b_pts} {b_team} in this leg. Overall: {a_team} {ta}-{tb} {b_team}")
    return "\n".join(out)
