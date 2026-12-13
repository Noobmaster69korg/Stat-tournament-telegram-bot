"""Turn results into chat text. Plain text, short lines, one stat per line."""
from __future__ import annotations

from .engine import DuelResult, MatchFormat, RoundResult

WIN, LOSE, DRAW = "🌟", "🥚", "🤝"
LINE = "━━━━━━━━━━━━━━"


def _fmt(cr, v: float | None) -> str:
    return "-" if v is None else f"{v:.{cr.criterion.decimals}f}"


def render_duel(r: DuelResult) -> str:
    lines = [f"🏏 {r.a.player} {r.a.year}  vs  {r.b.player} {r.b.year}", ""]
    for cr in r.results:
        a_mark = WIN if cr.winner == "A" else (LOSE if cr.winner == "B" else DRAW)
        b_mark = WIN if cr.winner == "B" else (LOSE if cr.winner == "A" else DRAW)
        lines.append(f"{cr.criterion.label}:  {a_mark} {_fmt(cr, cr.a_value)}  vs  {_fmt(cr, cr.b_value)} {b_mark}")
    a, b = r.a_pts, r.b_pts
    lines.append("")
    if a == b:
        lines.append(f"➡️ Drawn {a}-{b}")
    else:
        w, hi, lo = (r.a, a, b) if a > b else (r.b, b, a)
        lines.append(f"➡️ {w.player} wins {hi}-{lo}")
    return "\n".join(lines)


def picks_announcement(a_team: str, b_team: str, fmt: MatchFormat, round_indexes: list[int],
                       a_picks: dict[int, list], b_picks: dict[int, list]) -> str:
    """a_picks / b_picks map a stage index -> that team's picks for the component."""
    stage_of = {id(c): si for si, (_, c) in enumerate(fmt.stages())}

    def block(team, picks):
        lines = [f"📋 Players sent by {team}"]
        for ri in round_indexes:
            rnd = fmt.rounds[ri]
            if len(round_indexes) > 1:
                lines.append(f"\n{rnd.name}")
            for c in rnd.components:
                lines.append(f"• {c.name}: " + ", ".join(f"{p.player} {p.year}" for p in picks[stage_of[id(c)]]))
        return "\n".join(lines)
    return block(a_team, a_picks) + "\n\n" + block(b_team, b_picks)


def round_messages(rr: RoundResult, a_team: str, b_team: str, before: tuple[int, int],
                   show_score: bool = True) -> list[str]:
    """One message per duel. The first has the round heading, the last has the round summary and running score."""
    multi = len(rr.round.components) > 1
    msgs = []
    for comp in rr.components:
        for i, duel in enumerate(comp.duels):
            text = render_duel(duel)
            if i == 0 and multi:
                text = f"🔹 {comp.component.name}\n\n{text}"
            if not msgs:
                text = f"{LINE}\n🔥 {rr.round.name.upper()}\n{LINE}\n\n{text}"
            msgs.append(text)
    x, y = rr.a_pts, rr.b_pts
    if x == y:
        summary = f"📊 {rr.round.name} tied {x}-{y}"
    else:
        w, hi, lo = (a_team, x, y) if x > y else (b_team, y, x)
        summary = f"📊 {w} win the {rr.round.name} {hi}-{lo}"
    msgs[-1] += f"\n\n{summary}"
    if show_score:
        msgs[-1] += f"\n🧮 Score: {a_team} {before[0] + x} - {before[1] + y} {b_team}"
    return msgs
