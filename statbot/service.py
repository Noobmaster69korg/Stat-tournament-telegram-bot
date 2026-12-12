"""All tournament rules live here (no Telegram code), so they can be tested offline.

Hierarchy: owner -> hosts -> team owners.  A match goes
  scheduled -> picking -> (tiebreak_picking) -> done
Picks are stored in the DB one at a time, so a restart never loses progress.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import render
from .db import DB
from .engine import Leg, MatchFormat, Pick, play_leg
from .stats import ROOT, StatDB

SETTINGS = {  # command name -> column
    "maxyear_match": "max_year_match",
    "maxyear_tourn": "max_year_tourn",
    "squad_size": "squad_size",
    "win_pts": "win_pts",
    "tie_pts": "tie_pts",
}


class UserError(Exception):
    """A problem to show the user in plain words."""


@dataclass
class Outcome:
    messages: list[str] = field(default_factory=list)
    finished: bool = False
    needs_tiebreak: bool = False


class Service:
    def __init__(self, db: DB, statdb: StatDB, owner_id: int, formats_dir: Path = ROOT / "formats"):
        self.db, self.stats, self.owner_id, self.formats_dir = db, statdb, int(owner_id), Path(formats_dir)

    # ---------------- users & roles ----------------
    def upsert_user(self, uid: int, username: str | None, name: str) -> None:
        self.db.run("INSERT INTO users(id,username,name) VALUES(?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name",
                    uid, (username or "").lower() or None, name)

    def find_user(self, ref: str):
        ref = ref.strip()
        if ref.lstrip("@").isdigit():
            row = self.db.one("SELECT * FROM users WHERE id=?", int(ref.lstrip("@")))
        else:
            row = self.db.one("SELECT * FROM users WHERE username=?", ref.lstrip("@").lower())
        if not row:
            raise UserError(f"I don't know {ref} yet. They need to open a chat with me and press /start first.")
        return row

    def user_label(self, uid: int) -> str:
        r = self.db.one("SELECT * FROM users WHERE id=?", uid)
        if not r:
            return str(uid)
        return f"@{r['username']}" if r["username"] else r["name"]

    def is_owner(self, uid: int) -> bool:
        return int(uid) == self.owner_id

    def is_host(self, uid: int) -> bool:
        return self.is_owner(uid) or self.db.one("SELECT 1 FROM hosts WHERE user_id=?", uid) is not None

    def add_host(self, uid: int) -> None:
        self.db.run("INSERT OR IGNORE INTO hosts(user_id) VALUES(?)", uid)

    def remove_host(self, uid: int) -> None:
        self.db.run("DELETE FROM hosts WHERE user_id=?", uid)

    def list_hosts(self) -> list[int]:
        return [r["user_id"] for r in self.db.all("SELECT user_id FROM hosts")]

    # ---------------- tournaments ----------------
    def format_files(self) -> list[str]:
        return sorted(p.name for p in self.formats_dir.glob("*.json"))

    def load_format(self, t) -> MatchFormat:
        return MatchFormat.load(self.formats_dir / t["format_file"])

    def create_tournament(self, name: str, host_id: int, format_file: str) -> int:
        if not self.is_host(host_id):
            raise UserError("Only hosts can create tournaments.")
        fmt = MatchFormat.load(self.formats_dir / format_file)
        d = fmt.defaults
        return self.db.run(
            "INSERT INTO tournaments(name,host_id,format_file,max_year_match,max_year_tourn,squad_size) "
            "VALUES(?,?,?,?,?,?)", name, host_id, format_file,
            d.get("max_year_match", 1), d.get("max_year_tourn", 0), d.get("squad_size", 15))

    def tournament(self, tid: int):
        t = self.db.one("SELECT * FROM tournaments WHERE id=?", tid)
        if not t:
            raise UserError(f"No tournament with id {tid}.")
        return t

    def tournaments_for_host(self, uid: int):
        if self.is_owner(uid):
            return self.db.all("SELECT * FROM tournaments ORDER BY id")
        return self.db.all("SELECT * FROM tournaments WHERE host_id=? ORDER BY id", uid)

    def require_host_of(self, uid: int, tid: int):
        t = self.tournament(tid)
        if not (self.is_owner(uid) or t["host_id"] == uid):
            raise UserError("You are not the host of that tournament.")
        return t

    def set_setting(self, tid: int, key: str, value: str) -> None:
        if key not in SETTINGS:
            raise UserError("Unknown setting. Options: " + ", ".join(SETTINGS))
        if not value.lstrip("-").isdigit() or int(value) < 0:
            raise UserError("The value must be a whole number (0 means no limit for the year limits).")
        self.db.run(f"UPDATE tournaments SET {SETTINGS[key]}=? WHERE id=?", int(value), tid)

    def link_group(self, tid: int, chat_id: int, title: str) -> None:
        self.db.run("INSERT OR REPLACE INTO groups(tournament_id,chat_id,title) VALUES(?,?,?)", tid, chat_id, title)

    def unlink_group(self, tid: int, chat_id: int) -> None:
        self.db.run("DELETE FROM groups WHERE tournament_id=? AND chat_id=?", tid, chat_id)

    def group_ids(self, tid: int) -> list[int]:
        return [r["chat_id"] for r in self.db.all("SELECT chat_id FROM groups WHERE tournament_id=?", tid)]

    # ---------------- teams & squads ----------------
    def add_team(self, tid: int, name: str, owner_id: int) -> int:
        if self.db.one("SELECT 1 FROM teams WHERE tournament_id=? AND name=?", tid, name):
            raise UserError("That tournament already has a team with this name.")
        return self.db.run("INSERT INTO teams(tournament_id,name,owner_id) VALUES(?,?,?)", tid, name, owner_id)

    def team(self, team_id: int):
        t = self.db.one("SELECT * FROM teams WHERE id=?", team_id)
        if not t:
            raise UserError(f"No team with id {team_id}.")
        return t

    def teams_of(self, tid: int):
        return self.db.all("SELECT * FROM teams WHERE tournament_id=? ORDER BY id", tid)

    def teams_owned_by(self, uid: int):
        return self.db.all("SELECT * FROM teams WHERE owner_id=? ORDER BY id", uid)

    def set_locked(self, team_id: int, locked: bool) -> None:
        self.db.run("UPDATE teams SET locked=? WHERE id=?", int(locked), team_id)

    def squad_of(self, team_id: int):
        return self.db.all("SELECT * FROM squad WHERE team_id=? ORDER BY dataset, player, year", team_id)

    def dataset_label(self, key: str) -> str:
        return self.stats.registry[key]["label"]

    def add_to_squad(self, team_id: int, dataset: str, player: str, year: int) -> None:
        team = self.team(team_id)
        if team["locked"]:
            raise UserError("Your squad is submitted and locked. Ask the host to unlock it.")
        if self.stats.get(dataset, player, year) is None:
            raise UserError(f"No {self.dataset_label(dataset)} stats for {player} {year}.")
        t = self.tournament(team["tournament_id"])
        if len(self.squad_of(team_id)) >= t["squad_size"]:
            raise UserError(f"Squad is full ({t['squad_size']} entries).")
        if self.db.one("SELECT 1 FROM squad WHERE team_id=? AND dataset=? AND player=? AND year=?",
                       team_id, dataset, player, year):
            raise UserError("That player-year is already in your squad.")
        self.db.run("INSERT INTO squad(team_id,dataset,player,year) VALUES(?,?,?,?)", team_id, dataset, player, year)

    def remove_from_squad(self, team_id: int, squad_id: int) -> None:
        if self.team(team_id)["locked"]:
            raise UserError("Your squad is submitted and locked. Ask the host to unlock it.")
        self.db.run("DELETE FROM squad WHERE id=? AND team_id=?", squad_id, team_id)

    def submit_squad(self, team_id: int) -> None:
        team = self.team(team_id)
        fmt = self.load_format(self.tournament(team["tournament_id"]))
        sq = self.squad_of(team_id)
        for leg in fmt.legs + ([fmt.tiebreak] if fmt.tiebreak else []):
            have = sum(1 for s in sq if s["dataset"] == leg.dataset)
            if have < leg.picks_per_team:
                raise UserError(f"You need at least {leg.picks_per_team} entries from "
                                f"'{self.dataset_label(leg.dataset)}' for the {leg.name} (you have {have}).")
        self.set_locked(team_id, True)

    # ---------------- matches & picks ----------------
    def create_match(self, tid: int, team_a: int, team_b: int) -> int:
        if team_a == team_b:
            raise UserError("A team can't play itself.")
        for t in (team_a, team_b):
            if self.team(t)["tournament_id"] != tid:
                raise UserError("Both teams must belong to this tournament.")
        return self.db.run("INSERT INTO matches(tournament_id,team_a,team_b) VALUES(?,?,?)", tid, team_a, team_b)

    def match(self, mid: int):
        m = self.db.one("SELECT * FROM matches WHERE id=?", mid)
        if not m:
            raise UserError(f"No match with id {mid}.")
        return m

    def matches_of(self, tid: int):
        return self.db.all("SELECT * FROM matches WHERE tournament_id=? ORDER BY id", tid)

    def start_match(self, mid: int) -> None:
        m = self.match(mid)
        if m["status"] != "scheduled":
            raise UserError(f"Match {mid} is already '{m['status']}'.")
        for tid_ in (m["team_a"], m["team_b"]):
            tm = self.team(tid_)
            if not tm["locked"]:
                raise UserError(f"{tm['name']} hasn't submitted its squad yet.")
        self.db.run("UPDATE matches SET status='picking' WHERE id=?", mid)

    def _stages(self, m) -> list[Leg]:
        fmt = self.load_format(self.tournament(m["tournament_id"]))
        return fmt.legs + ([fmt.tiebreak] if fmt.tiebreak else [])

    def _active_stage_indexes(self, m) -> list[int]:
        fmt = self.load_format(self.tournament(m["tournament_id"]))
        if m["status"] == "picking":
            return list(range(len(fmt.legs)))
        if m["status"] == "tiebreak_picking":
            return [len(fmt.legs)]
        return []

    def next_need(self, mid: int, team_id: int):
        """-> (stage_index, slot, Leg) for the next pick this team must make, or None."""
        m = self.match(mid)
        stages = self._stages(m)
        for si in self._active_stage_indexes(m):
            leg = stages[si]
            done = self.db.one("SELECT COUNT(*) n FROM picks WHERE match_id=? AND team_id=? AND stage=?",
                               mid, team_id, si)["n"]
            if done < leg.picks_per_team:
                return si, done, leg
        return None

    def _year_use(self, year: int, team_id: int, match_id: int | None, tid: int | None = None) -> int:
        if match_id is not None:
            return self.db.one("SELECT COUNT(*) n FROM picks WHERE match_id=? AND team_id=? AND year=?",
                               match_id, team_id, year)["n"]
        return self.db.one("SELECT COUNT(*) n FROM picks p JOIN matches m ON m.id=p.match_id "
                           "WHERE m.tournament_id=? AND p.team_id=? AND p.year=?", tid, team_id, year)["n"]

    def year_allowed(self, mid: int, team_id: int, year: int) -> str | None:
        """None if one more pick of this year is fine, else the reason it isn't."""
        m = self.match(mid)
        if m["status"] == "tiebreak_picking":      # Super Over is exempt, otherwise a tied match could get stuck
            return None
        t = self.tournament(m["tournament_id"])
        lim = t["max_year_match"]
        if lim and self._year_use(year, team_id, mid) >= lim:
            return f"{year} was already used {lim}x in this match"
        lim = t["max_year_tourn"]
        if lim and self._year_use(year, team_id, None, t["id"]) >= lim:
            return f"{year} was already used {lim}x in this tournament"
        return None

    def eligible(self, mid: int, team_id: int):
        need = self.next_need(mid, team_id)
        if not need:
            return []
        return [s for s in self.squad_of(team_id)
                if s["dataset"] == need[2].dataset and not self.year_allowed(mid, team_id, s["year"])]

    def record_pick(self, mid: int, team_id: int, squad_id: int) -> None:
        need = self.next_need(mid, team_id)
        if not need:
            raise UserError("You have no picks left to make for this match right now.")
        si, slot, leg = need
        s = self.db.one("SELECT * FROM squad WHERE id=? AND team_id=?", squad_id, team_id)
        if not s or s["dataset"] != leg.dataset:
            raise UserError("That player isn't an option for this round.")
        why = self.year_allowed(mid, team_id, s["year"])
        if why:
            raise UserError(f"Can't pick {s['player']} {s['year']}: {why}.")
        self.db.run("INSERT INTO picks(match_id,team_id,stage,slot,dataset,player,year) VALUES(?,?,?,?,?,?,?)",
                    mid, team_id, si, slot, s["dataset"], s["player"], s["year"])

    def all_picked(self, mid: int) -> bool:
        m = self.match(mid)
        return all(self.next_need(mid, t) is None for t in (m["team_a"], m["team_b"]))

    def _picks(self, mid: int, team_id: int, stage: int) -> list[Pick]:
        rows = self.db.all("SELECT * FROM picks WHERE match_id=? AND team_id=? AND stage=? ORDER BY slot",
                           mid, team_id, stage)
        return [Pick(r["player"], r["year"]) for r in rows]

    # ---------------- resolving ----------------
    def resolve(self, mid: int) -> Outcome:
        """Call once all picks for the current phase are in. Returns messages to broadcast."""
        m = self.match(mid)
        if not self.all_picked(mid):
            raise UserError("Picks are still missing.")
        if m["status"] == "picking":
            return self._resolve_main(m)
        if m["status"] == "tiebreak_picking":
            return self._resolve_tiebreak(m)
        raise UserError("This match isn't waiting for picks.")

    def _resolve_main(self, m) -> Outcome:
        t = self.tournament(m["tournament_id"])
        fmt = self.load_format(t)
        a, b = self.team(m["team_a"]), self.team(m["team_b"])
        an, bn = a["name"], b["name"]
        a_by = [self._picks(m["id"], a["id"], i) for i in range(len(fmt.legs))]
        b_by = [self._picks(m["id"], b["id"], i) for i in range(len(fmt.legs))]
        msgs = [f"🏏 {t['name']} - Match {m['id']}\n{an} vs {bn}",
                render.picks_announcement(an, bn, fmt.legs, a_by, b_by)]
        ta = tb = 0
        for leg, ap, bp in zip(fmt.legs, a_by, b_by):
            lr = play_leg(self.stats, leg, ap, bp)
            msgs += render.leg_messages(lr, an, bn, (ta, tb))
            ta, tb = ta + lr.a_pts, tb + lr.b_pts
        self.db.run("UPDATE matches SET a_pts=?, b_pts=? WHERE id=?", ta, tb, m["id"])
        if ta != tb:
            return self._finish(m, a, b, ta, tb, msgs, winner=a["id"] if ta > tb else b["id"])
        if fmt.tiebreak:
            msgs.append(f"Match TIED {ta}-{tb}. It's time for the SUPERRR OVERRRR!!!!\n"
                        f"{an} and {bn}, check your DMs and send your pick!")
            self.db.run("UPDATE matches SET status='tiebreak_picking' WHERE id=?", m["id"])
            return Outcome(msgs, finished=False, needs_tiebreak=True)
        return self._finish(m, a, b, ta, tb, msgs, winner=None)

    def _resolve_tiebreak(self, m) -> Outcome:
        t = self.tournament(m["tournament_id"])
        fmt = self.load_format(t)
        a, b = self.team(m["team_a"]), self.team(m["team_b"])
        si = len(fmt.legs)
        ap, bp = self._picks(m["id"], a["id"], si), self._picks(m["id"], b["id"], si)
        lr = play_leg(self.stats, fmt.tiebreak, ap, bp)
        msgs = render.leg_messages(lr, a["name"], b["name"], (0, 0))
        # the tie-break score is shown on its own; it only decides the winner
        msgs[-1] = msgs[-1].rsplit("\n\nScore:", 1)[0]
        winner = a["id"] if lr.a_pts > lr.b_pts else b["id"] if lr.b_pts > lr.a_pts else None
        return self._finish(m, a, b, m["a_pts"], m["b_pts"], msgs, winner, tiebreak=(lr.a_pts, lr.b_pts))

    def _finish(self, m, a, b, ta, tb, msgs, winner, tiebreak=None) -> Outcome:
        if winner is None:
            result = f"Match TIED {ta}-{tb} between {a['name']} and {b['name']}."
        else:
            w = a if winner == a["id"] else b
            if tiebreak:
                result = f"{w['name']} win the Super Over {max(tiebreak)}-{min(tiebreak)} after the match was tied {ta}-{tb}!"
            else:
                result = f"{w['name']} win the match {max(ta, tb)}-{min(ta, tb)}!"
        msgs.append("🏆 " + result if winner else "🤝 " + result)
        self.db.run("UPDATE matches SET status='done', winner_id=?, result=? WHERE id=?", winner, result, m["id"])
        return Outcome(msgs, finished=True)

    # ---------------- standings ----------------
    def standings(self, tid: int) -> list[dict]:
        t = self.tournament(tid)
        rows = {tm["id"]: dict(team=tm["name"], p=0, w=0, l=0, t=0, pts=0, sf=0, sa=0) for tm in self.teams_of(tid)}
        for m in self.db.all("SELECT * FROM matches WHERE tournament_id=? AND status='done'", tid):
            for me, other, mine, theirs in ((m["team_a"], m["team_b"], m["a_pts"], m["b_pts"]),
                                            (m["team_b"], m["team_a"], m["b_pts"], m["a_pts"])):
                r = rows[me]
                r["p"] += 1
                r["sf"] += mine
                r["sa"] += theirs
                if m["winner_id"] is None:
                    r["t"] += 1
                    r["pts"] += t["tie_pts"]
                elif m["winner_id"] == me:
                    r["w"] += 1
                    r["pts"] += t["win_pts"]
                else:
                    r["l"] += 1
        return sorted(rows.values(), key=lambda r: (-r["pts"], -(r["sf"] - r["sa"]), -r["sf"], r["team"]))

    def format_table(self, tid: int) -> str:
        t = self.tournament(tid)
        lines = [f"📊 {t['name']} - standings", "Team | P W L T | Pts | Stat pts +/-"]
        for i, r in enumerate(self.standings(tid), 1):
            lines.append(f"{i}. {r['team']} | {r['p']} {r['w']} {r['l']} {r['t']} | {r['pts']} | "
                         f"{r['sf']}-{r['sa']} ({r['sf'] - r['sa']:+d})")
        return "\n".join(lines)
