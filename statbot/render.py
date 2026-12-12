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


# ---------- full-match story (list of chat messages, sent one by one) ----------

def picks_announcement(a_team, b_team, legs, a_by_stage, b_by_stage) -> str:
    def block(team, by_stage):
        lines = [f"Players sent by {team}"]
        for leg, picks in zip(legs, by_stage):
            lines.append(f"{leg.name}: " + " and ".join(f"{p.player} {p.year}" for p in picks))
        return "\n".join(lines)
    return block(a_team, a_by_stage) + "\n\n" + block(b_team, b_by_stage)


def leg_messages(lr: LegResult, a_team: str, b_team: str, before: tuple[int, int]) -> list[str]:
    """One message per round; the last one also carries the leg summary and running score."""
    msgs = []
    for i, r in enumerate(lr.rounds):
        text = render_round(r, a_team, b_team)
        if i == 0:
            text = f"{lr.leg.name.upper()}\n{text}"
        msgs.append(text)
    x, y = lr.a_pts, lr.b_pts
    ta, tb = before[0] + x, before[1] + y
    if x == y:
        summary = f"{lr.leg.name} tied {x}-{y}."
    else:
        w, hi, lo = (a_team, x, y) if x > y else (b_team, y, x)
        summary = f"{w} win the {lr.leg.name} {hi}-{lo}."
    msgs[-1] += f"\n\n{summary}\nScore: {a_team} {ta}-{tb} {b_team}"
    return msgs
