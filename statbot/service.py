"""All tournament rules live here (no Telegram code), so they can be tested offline.

Hierarchy: owner -> hosts -> team owners.  A match goes
  scheduled -> picking -> (tiebreak_picking) -> done
Picks are stored in the DB one at a time, so a restart never loses progress.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import render
from .db import DB
from .errors import UserError
from .engine import ComponentResult, MatchFormat, Pick, RoundResult, play_component
from .stages import PLAYOFF_SIZE, PRIORITY_KEYS, StageMixin
from .stats import ROOT, StatDB

SETTINGS = {  # command name -> column
    "maxyear_match": "max_year_match",
    "maxyear_tourn": "max_year_tourn",
    "squad_size": "squad_size",
    "win_pts": "win_pts",
    "tie_pts": "tie_pts",
}


@dataclass
class Outcome:
    messages: list[str] = field(default_factory=list)
    finished: bool = False
    needs_tiebreak: bool = False     # an extra round is waiting for picks


class Service(StageMixin):
    def __init__(self, db: DB, statdb: StatDB, owner_id: int, formats_dir: Path = ROOT / "formats"):
        self.db, self.stats, self.owner_id, self.formats_dir = db, statdb, int(owner_id), Path(formats_dir)
        # formats made by the owner are permanent; give older formats from others a fresh 7-day clock once
        self.db.run("UPDATE formats SET permanent=1 WHERE owner_id=?", self.owner_id)
        self.db.run("UPDATE formats SET created_at=? WHERE created_at=0", int(time.time()))
        self.purge_temporary_formats()
        self.purge_temporary_tformats()
        self._fix_test_allrounder_sr()
        # every team has its owner(s) in team_owners (teams.owner_id stays as the first, "main" owner)
        self.db.run("INSERT OR IGNORE INTO team_owners(team_id,user_id) SELECT id, owner_id FROM teams")

    def _fix_test_allrounder_sr(self) -> None:
        """Formats saved before v20 treat the Test all-rounder 'SR' (a BOWLING strike rate) as higher-is-better."""
        for r in self.db.all("SELECT id, spec FROM formats"):
            spec, changed = json.loads(r["spec"]), False
            for rnd in spec.get("rounds", []):
                for comp in rnd.get("components", []):
                    if comp.get("dataset") != "test_allrounder":
                        continue
                    for c in comp.get("criteria", []):
                        if c.get("stat") == "SR" and c.get("better") != "low":
                            c["better"] = "low"
                            if c.get("label") in (None, "Strike rate"):
                                c["label"] = "Bowling strike rate"
                            changed = True
            if changed:
                self.db.run("UPDATE formats SET spec=? WHERE id=?", json.dumps(spec), r["id"])

    # ---------------- users & roles ----------------
    def upsert_user(self, uid: int, username: str | None, name: str) -> None:
        self.db.run("INSERT INTO users(id,username,name) VALUES(?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name",
                    uid, (username or "").lower() or None, name)

    def mark_dm(self, uid: int, ok: bool) -> None:
        """Remember whether the bot can message this person privately (they started it / they blocked it)."""
        self.db.run("UPDATE users SET dm_ok=? WHERE id=?", 1 if ok else 0, uid)

    def note_chat(self, chat_id: int, title: str | None, active: bool = True) -> None:
        """Remember a group the bot is in (or has left), so announcements can reach it."""
        self.db.run("INSERT INTO chats(chat_id,title,active) VALUES(?,?,?) "
                    "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, active=excluded.active",
                    chat_id, title or "", 1 if active else 0)

    def broadcast_targets(self) -> tuple[list[int], list[int]]:
        """(group chat ids, user ids) an announcement goes to. The owner is left out (they wrote it)."""
        gone = {r["chat_id"] for r in self.db.all("SELECT chat_id FROM chats WHERE active=0")}
        groups = {r["chat_id"] for r in self.db.all("SELECT chat_id FROM chats WHERE active=1")}
        groups |= {r["chat_id"] for r in self.db.all("SELECT chat_id FROM groups")}
        groups |= {r["chat_id"] for r in self.db.all("SELECT chat_id FROM challenges")}
        users = {r["id"] for r in self.db.all("SELECT id FROM users WHERE dm_ok IS NULL OR dm_ok=1")}
        return sorted(groups - gone), sorted(users - {self.owner_id})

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
        """Owner, or a host of at least one tournament (used for 'can build formats' and the help text)."""
        return self.is_owner(uid) or self.db.one(
            "SELECT 1 FROM tournament_hosts WHERE user_id=?", uid) is not None

    def is_host_of(self, uid: int, tid: int) -> bool:
        return self.is_owner(uid) or self.db.one(
            "SELECT 1 FROM tournament_hosts WHERE tournament_id=? AND user_id=?", tid, uid) is not None

    def host_ids(self, tid: int) -> list[int]:
        return [r["user_id"] for r in self.db.all(
            "SELECT user_id FROM tournament_hosts WHERE tournament_id=? ORDER BY rowid", tid)]

    def notify_ids(self, tid: int) -> list[int]:
        """Who to message about a tournament: its hosts, or the owner if it has none yet."""
        return self.host_ids(tid) or [self.owner_id]

    def add_tournament_host(self, tid: int, uid: int) -> None:
        self.tournament(tid)
        self.db.run("INSERT OR IGNORE INTO tournament_hosts(tournament_id,user_id) VALUES(?,?)", tid, uid)

    def remove_tournament_host(self, tid: int, uid: int) -> None:
        if not self.db.one("SELECT 1 FROM tournament_hosts WHERE tournament_id=? AND user_id=?", tid, uid):
            raise UserError(f"{self.user_label(uid)} isn't a host of that tournament.")
        self.db.run("DELETE FROM tournament_hosts WHERE tournament_id=? AND user_id=?", tid, uid)

    # ---------------- tournaments ----------------
    # ---------------- formats (built-in files + custom ones saved in the DB) ----------------
    def list_formats(self, uid: int) -> list[tuple[str, str]]:
        """[(ref, display name)] this user may use: built-in files + the owner's permanent formats (for everyone)
        + their own temporary ones (the owner also sees the hosts' temporary ones, to pick them for tournaments)."""
        out = []
        hidden = {r["ref"] for r in self.db.all("SELECT ref FROM hidden_formats")}
        for f in sorted(self.formats_dir.glob("*.json")):
            if f.name not in hidden:
                out.append((f.name, MatchFormat.load(f).name))
        rows = self.db.all("SELECT id, name, owner_id, permanent FROM formats ORDER BY id")
        for r in rows:
            if r["permanent"]:
                out.append((f"db:{r['id']}", f"⭐ {r['name']}"))
            elif r["owner_id"] == uid or self.is_owner(uid):
                by = "" if r["owner_id"] == uid else f", by {self.user_label(r['owner_id'])}"
                out.append((f"db:{r['id']}", f"{r['name']} (temporary{by})"))
        return out

    def available_formats(self) -> list[tuple[str, str]]:
        """[(name, description)] of every permanent format: built-ins and the ones the owner made."""
        out = []
        for ref, _label in self.list_formats(self.owner_id):
            fmt = self.format_by_ref(ref)
            if ref.startswith("db:") and not self.db.one("SELECT permanent FROM formats WHERE id=?", int(ref[3:]))["permanent"]:
                continue
            out.append((fmt.name, self.describe_format(fmt)))
        return out

    def purge_temporary_formats(self, days: int = 7) -> int:
        """Delete non-owner formats that nobody used within `days`. Ones attached to a tournament/match stay
        (old matches need them) but are never shown to other people."""
        cutoff = int(time.time()) - days * 86400
        cur = self.db.c.execute(
            "DELETE FROM formats WHERE permanent=0 AND created_at < ? "
            "AND 'db:' || id NOT IN (SELECT format_file FROM tournaments)", (cutoff,))
        self.db.c.commit()
        return cur.rowcount

    def format_by_ref(self, ref: str) -> MatchFormat:
        if ref.startswith("db:"):
            r = self.db.one("SELECT spec FROM formats WHERE id=?", int(ref[3:]))
            if not r:
                raise UserError("That custom format no longer exists.")
            return MatchFormat.from_dict(json.loads(r["spec"]))
        path = self.formats_dir / ref
        if not path.exists():
            raise UserError(f"Format file {ref} not found.")
        return MatchFormat.load(path)

    def load_format(self, t) -> MatchFormat:
        return self.format_by_ref(t["format_file"])

    def stat_options(self, dataset: str) -> list[tuple[str, dict]]:
        return list(self.stats.registry[dataset].get("stats", {}).items())

    def validate_format(self, spec: dict) -> None:
        if not str(spec.get("name", "")).strip():
            raise UserError("The format needs a name.")
        if spec.get("reveal", "each_round") not in ("each_round", "at_end"):
            raise UserError("'reveal' must be 'each_round' or 'at_end'.")
        rounds = spec.get("rounds") or []
        if not rounds:
            raise UserError("The format needs at least one round.")
        for r in rounds:
            if not str(r.get("name", "")).strip():
                raise UserError("Every round needs a name.")
            comps = r.get("components") or []
            if not 1 <= len(comps) <= 4:
                raise UserError(f"'{r['name']}' needs between 1 and 4 comparisons.")
            for c in comps:
                if c["dataset"] not in self.stats.frames:
                    raise UserError(f"Unknown dataset {c['dataset']}.")
                if not 1 <= int(c["picks_per_team"]) <= 5:
                    raise UserError("Picks per team must be between 1 and 5.")
                if not c["criteria"]:
                    raise UserError(f"'{r['name']}' needs at least one stat to compare.")
                cols = set(self.stats.frames[c["dataset"]].columns)
                for k in c["criteria"]:
                    if k["stat"] not in cols or k.get("better") not in ("high", "low"):
                        raise UserError(f"Bad stat '{k['stat']}' in '{r['name']}'.")

    def save_format(self, owner_id: int, spec: dict) -> str:
        self.validate_format(spec)
        self.purge_temporary_formats()
        fid = self.db.run("INSERT INTO formats(owner_id,name,spec,permanent,created_at) VALUES(?,?,?,?,?)",
                          owner_id, spec["name"].strip(), json.dumps(spec),
                          1 if self.is_owner(owner_id) else 0, int(time.time()))
        return f"db:{fid}"

    def my_formats(self, uid: int) -> list[tuple[str, str]]:
        """[(ref, label)] of formats this user may delete. The owner may delete every format, built-ins included."""
        out = []
        if self.is_owner(uid):
            hidden = {r["ref"] for r in self.db.all("SELECT ref FROM hidden_formats")}
            for f in sorted(self.formats_dir.glob("*.json")):
                if f.name not in hidden:
                    out.append((f.name, f"{MatchFormat.load(f).name} (built-in)"))
            rows = self.db.all("SELECT id, name, owner_id, permanent FROM formats ORDER BY id")
        else:
            rows = self.db.all("SELECT id, name, owner_id, permanent FROM formats WHERE owner_id=? ORDER BY id", uid)
        for r in rows:
            by = "" if r["owner_id"] == uid else f" (by {self.user_label(r['owner_id'])})"
            out.append((f"db:{r['id']}", f"{r['name']}{by}{'' if r['permanent'] else ' (temporary)'}"))
        return out

    def delete_format(self, uid: int, ref: str) -> str:
        """Delete a custom format (its owner or the bot owner) or hide a built-in one (bot owner only)."""
        if ref.startswith("db:"):
            r = self.db.one("SELECT * FROM formats WHERE id=?", int(ref[3:]))
            if not r:
                raise UserError("That format doesn't exist (anymore).")
            if r["owner_id"] != uid and not self.is_owner(uid):
                raise UserError("That format isn't yours.")
            name = r["name"]
        else:
            if not self.is_owner(uid):
                raise UserError("Only the owner can remove the built-in formats.")
            if not (self.formats_dir / ref).exists():
                raise UserError("That format doesn't exist (anymore).")
            name = MatchFormat.load(self.formats_dir / ref).name
        if ref.startswith("db:"):
            used = self.tournaments_using_format(ref)
            if used:
                ids = ", ".join(f"#{t['id']}" for t in used[:8])
                raise UserError(f"'{name}' is used by tournament(s) or a match in progress ({ids}), so it can't be "
                                f"deleted. The owner can remove a tournament with /delete_tournament <id> first.")
            self.db.run("DELETE FROM formats WHERE id=?", int(ref[3:]))
        else:
            # a built-in is only hidden from the lists; tournaments already using it keep working
            self.db.run("INSERT OR IGNORE INTO hidden_formats(ref) VALUES(?)", ref)
        return name

    def make_format_permanent(self, uid: int, ref: str) -> str:
        """Owner only: keep a user-made format for good and list it in /available_formats."""
        if not self.is_owner(uid):
            raise UserError("Only the owner can make a format permanent.")
        if not ref.startswith("db:"):
            raise UserError("Built-in formats are already permanent.")
        r = self.db.one("SELECT * FROM formats WHERE id=?", int(ref[3:]))
        if not r:
            raise UserError("That format doesn't exist (anymore).")
        self.db.run("UPDATE formats SET permanent=1 WHERE id=?", r["id"])
        return r["name"]

    def tournaments_using_format(self, ref: str):
        return self.db.all(
            "SELECT t.id, t.name FROM tournaments t WHERE t.format_file=? AND (t.id NOT IN "
            "(SELECT tournament_id FROM challenges) OR t.id IN "
            "(SELECT tournament_id FROM challenges WHERE status IN ('open','playing'))) ORDER BY t.id", ref)

    def restore_builtin_formats(self, uid: int) -> int:
        if not self.is_owner(uid):
            raise UserError("Only the owner can do that.")
        n = len(self.db.all("SELECT ref FROM hidden_formats"))
        self.db.run("DELETE FROM hidden_formats")
        return n

    def describe_format(self, fmt: MatchFormat) -> str:
        lines = []
        for i, r in enumerate(fmt.rounds):
            parts = [f"{c.name} ({c.picks_per_team} each: {', '.join(k.label for k in c.criteria)})" for c in r.components]
            prefix = f"Round {i + 1}" if i == 0 else f"Round {i + 1} (only if the previous round is tied)"
            lines.append(f"- {prefix} - {r.name}: " + " + ".join(parts))
        if len(fmt.rounds) > 1:
            lines.append("Players of a tied round are shown " + (
                "only at the end of the match." if fmt.reveal == "at_end" else "right after that round."))
        return "\n".join(lines)

    # ---------------- tournaments ----------------
    def create_tournament(self, name: str, creator_id: int, format_ref: str) -> int:
        if not self.is_owner(creator_id):
            raise UserError("Only the owner creates tournaments (then assigns hosts with /add_host).")
        fmt = self.format_by_ref(format_ref)
        d = fmt.defaults
        return self.db.run(
            "INSERT INTO tournaments(name,host_id,format_file,max_year_match,max_year_tourn,squad_size) "
            "VALUES(?,?,?,?,?,?)", name, creator_id, format_ref,
            d.get("max_year_match", 1), d.get("max_year_tourn", 0), d.get("squad_size", 15))

    def tournament(self, tid: int):
        t = self.db.one("SELECT * FROM tournaments WHERE id=?", tid)
        if not t:
            raise UserError(f"No tournament with id {tid}.")
        return t

    def tournaments_for_host(self, uid: int):
        not_single = "id NOT IN (SELECT tournament_id FROM challenges)"
        if self.is_owner(uid):
            return self.db.all(f"SELECT * FROM tournaments WHERE {not_single} ORDER BY id")
        return self.db.all(f"SELECT * FROM tournaments WHERE {not_single} AND id IN "
                           f"(SELECT tournament_id FROM tournament_hosts WHERE user_id=?) ORDER BY id", uid)

    def set_match_format(self, uid: int, tid: int, ref: str) -> str:
        """Switch a tournament's match format. Only while no match has started, so past picks always fit their format."""
        self.require_host_of(uid, tid)
        if self.is_single(tid):
            raise UserError("A friendly match keeps the format it was created with.")
        if self.db.one("SELECT 1 FROM matches WHERE tournament_id=? AND status!='scheduled'", tid):
            raise UserError("A match has already started or finished, so the match format can't change any more.")
        fmt = self.format_by_ref(ref)
        self.db.run("UPDATE tournaments SET format_file=? WHERE id=?", ref, tid)
        return fmt.name

    def ongoing_tournaments(self):
        """[(tournament, [host labels without the owner])] for every real (non-friendly) tournament that isn't finished."""
        out = []
        for t in self.db.all("SELECT * FROM tournaments WHERE id NOT IN (SELECT tournament_id FROM challenges) ORDER BY id"):
            if self.tspec(t) and t["tstage"] >= self.stage_count(t):
                continue                                     # structured and finished
            hosts = [self.user_label(h) for h in self.host_ids(t["id"]) if not self.is_owner(h)]
            out.append((t, hosts))
        return out

    def require_host_of(self, uid: int, tid: int):
        t = self.tournament(tid)
        if not self.is_host_of(uid, tid):
            raise UserError("You are not a host of that tournament.")
        return t

    def set_setting(self, tid: int, key: str, value: str) -> None:
        if key == "priority":
            keys = [k.strip() for k in value.lower().replace(">", ",").split(",") if k.strip()]
            if sorted(keys) != sorted(PRIORITY_KEYS):
                raise UserError("Give the three in your order, e.g. /settings <id> priority pts,deficit,nrr")
            self.db.run("UPDATE tournaments SET priority=? WHERE id=?", ",".join(keys), tid)
            return
        if key == "categories":
            if value.lower() not in ("free", "single"):
                raise UserError("categories must be 'free' (a player-year can be used in any category) or "
                                "'single' (one category per player-year, /shape_shift asks the host to allow more).")
            self.db.run("UPDATE tournaments SET categories=? WHERE id=?", value.lower(), tid)
            return
        if key not in SETTINGS:
            raise UserError("Unknown setting. Options: " + ", ".join(list(SETTINGS) + ["priority", "categories"]))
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
        team_id = self.db.run("INSERT INTO teams(tournament_id,name,owner_id) VALUES(?,?,?)", tid, name, owner_id)
        self.db.run("INSERT OR IGNORE INTO team_owners(team_id,user_id) VALUES(?,?)", team_id, owner_id)
        return team_id

    def team(self, team_id: int):
        t = self.db.one("SELECT * FROM teams WHERE id=?", team_id)
        if not t:
            raise UserError(f"No team with id {team_id}.")
        return t

    def teams_of(self, tid: int):
        return self.db.all("SELECT * FROM teams WHERE tournament_id=? ORDER BY id", tid)

    def teams_owned_by(self, uid: int):
        return self.db.all("SELECT * FROM teams WHERE id IN (SELECT team_id FROM team_owners WHERE user_id=?) ORDER BY id", uid)

    def owners_of(self, team_id: int) -> list[int]:
        """All owners of a team, the main one first."""
        main = self.team(team_id)["owner_id"]
        rest = [r["user_id"] for r in self.db.all("SELECT user_id FROM team_owners WHERE team_id=? ORDER BY rowid", team_id)]
        return [main] + [u for u in rest if u != main]

    def is_team_owner(self, team_id: int, uid: int) -> bool:
        return uid in self.owners_of(team_id)

    def owners_label(self, team_id: int) -> str:
        return ", ".join(self.user_label(u) for u in self.owners_of(team_id))

    def add_team_owner(self, uid: int, team_id: int, new_owner: int) -> None:
        tm = self.team(team_id)
        if not self.is_owner(uid):
            self.require_host_of(uid, tm["tournament_id"])
        if self.is_single(tm["tournament_id"]):
            raise UserError("Friendly-match teams have a single owner.")
        if self.is_team_owner(team_id, new_owner):
            raise UserError("That person already owns the team.")
        self.db.run("INSERT OR IGNORE INTO team_owners(team_id,user_id) VALUES(?,?)", team_id, new_owner)

    def remove_team_owner(self, uid: int, team_id: int, who: int) -> None:
        tm = self.team(team_id)
        if not self.is_owner(uid):
            self.require_host_of(uid, tm["tournament_id"])
        owners = self.owners_of(team_id)
        if who not in owners:
            raise UserError("That person doesn't own the team.")
        if len(owners) == 1:
            raise UserError("A team needs at least one owner. Add the new owner first, or use /remove_team.")
        self.db.run("DELETE FROM team_owners WHERE team_id=? AND user_id=?", team_id, who)
        if tm["owner_id"] == who:                 # the main owner left: the next one takes over
            self.db.run("UPDATE teams SET owner_id=? WHERE id=?", [u for u in owners if u != who][0], team_id)

    def set_locked(self, team_id: int, locked: bool) -> None:
        self.db.run("UPDATE teams SET locked=? WHERE id=?", int(locked), team_id)

    def squad_of(self, team_id: int):
        return self.db.all("SELECT * FROM squad WHERE team_id=? ORDER BY player", team_id)

    def dataset_label(self, key: str) -> str:
        return self.stats.registry[key]["label"]

    def dataset_groups(self) -> list[tuple[str, list[str]]]:
        """[(group, [dataset keys])] in the order of datasets.json, e.g. ('Test', ['test_batting', ...])."""
        out: dict[str, list[str]] = {}
        for k in self.stats.datasets():
            out.setdefault(self.stats.registry[k].get("group", "Other"), []).append(k)
        return list(out.items())

    def dataset_short(self, key: str) -> str:
        return self.stats.registry[key].get("short", key)

    def format_datasets(self, tid: int) -> list[str]:
        fmt = self.load_format(self.tournament(tid))
        return sorted({c.dataset for _, c in fmt.stages()})

    def player_roles(self, tid: int, player: str) -> str:
        return ", ".join(self.dataset_short(d) for d in self.stats.datasets_with(player, self.format_datasets(tid)))

    def add_to_squad(self, team_id: int, player: str) -> None:
        """A squad holds PLAYERS: every season of that player becomes available to pick."""
        team = self.team(team_id)
        if team["locked"]:
            raise UserError("Your squad is submitted and locked. Ask the host to unlock it.")
        t = self.tournament(team["tournament_id"])
        if not self.stats.datasets_with(player, self.format_datasets(t["id"])):
            raise UserError(f"No stats found for {player} in this tournament's data.")
        if len(self.squad_of(team_id)) >= t["squad_size"]:
            raise UserError(f"Squad is full ({t['squad_size']} players).")
        if self.db.one("SELECT 1 FROM squad WHERE team_id=? AND player=?", team_id, player):
            raise UserError(f"{player} is already in your squad.")
        self.db.run("INSERT INTO squad(team_id,player) VALUES(?,?)", team_id, player)

    def remove_from_squad(self, team_id: int, squad_id: int) -> None:
        if self.team(team_id)["locked"]:
            raise UserError("Your squad is submitted and locked. Ask the host to unlock it.")
        self.db.run("DELETE FROM squad WHERE id=? AND team_id=?", squad_id, team_id)

    def submit_squad(self, team_id: int) -> None:
        team = self.team(team_id)
        fmt = self.load_format(self.tournament(team["tournament_id"]))
        sq = self.squad_of(team_id)
        for _, comp in fmt.stages():
            have = sum(1 for s in sq if self.stats.years_for(comp.dataset, s["player"]))
            if have < comp.picks_per_team:
                raise UserError(f"You need at least {comp.picks_per_team} players with "
                                f"'{self.dataset_label(comp.dataset)}' stats for '{comp.name}' (you have {have}).")
        self.set_locked(team_id, True)

    # ---------------- matches & picks ----------------
    def create_match(self, tid: int, team_a: int, team_b: int) -> int:
        if team_a == team_b:
            raise UserError("A team can't play itself.")
        for t in (team_a, team_b):
            if self.team(t)["tournament_id"] != tid:
                raise UserError("Both teams must belong to this tournament.")
        t = self.tournament(tid)
        return self.db.run("INSERT INTO matches(tournament_id,team_a,team_b,stage) VALUES(?,?,?,?)",
                           tid, team_a, team_b, self.current_stage(t))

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

    def _fmt_of(self, m) -> MatchFormat:
        return self.load_format(self.tournament(m["tournament_id"]))

    def _active_stage_indexes(self, m) -> list[int]:
        fmt = self._fmt_of(m)
        if m["status"] == "picking":            # round 1 is picked up front
            return [i for i, (ri, _) in enumerate(fmt.stages()) if ri == 0]
        if m["status"] == "tiebreak_picking":   # later rounds (only after a tie) are picked one round at a time
            return [i for i, (ri, _) in enumerate(fmt.stages()) if ri == m["cur_round"]]
        return []

    def stage_round_name(self, mid: int, stage: int) -> str:
        fmt = self._fmt_of(self.match(mid))
        return fmt.rounds[fmt.stages()[stage][0]].name

    def next_need(self, mid: int, team_id: int):
        """-> (stage_index, slot, Component) for the next pick this team must make, or None."""
        m = self.match(mid)
        stages = self._fmt_of(m).stages()
        for si in self._active_stage_indexes(m):
            comp = stages[si][1]
            done = self.db.one("SELECT COUNT(*) n FROM picks WHERE match_id=? AND team_id=? AND stage=?",
                               mid, team_id, si)["n"]
            if done < comp.picks_per_team:
                return si, done, comp
        return None

    def _year_use(self, player: str, year: int, team_id: int, dataset: str,
                  match_id: int | None, tid: int | None = None) -> int:
        """How often this team used exactly this player-season (e.g. Kohli 2026 as a batter).
        Batting and bowling are separate, and other players' seasons never count."""
        if match_id is not None:
            return self.db.one("SELECT COUNT(*) n FROM picks WHERE match_id=? AND team_id=? AND year=? "
                               "AND dataset=? AND player=?", match_id, team_id, year, dataset, player)["n"]
        return self.db.one("SELECT COUNT(*) n FROM picks p JOIN matches m ON m.id=p.match_id "
                           "WHERE m.tournament_id=? AND p.team_id=? AND p.year=? AND p.dataset=? AND p.player=?",
                           tid, team_id, year, dataset, player)["n"]

    def year_allowed(self, mid: int, team_id: int, year: int, dataset: str, player: str) -> str | None:
        """None if one more pick of this player-season is fine, else the reason it isn't. Applies to every round."""
        m = self.match(mid)
        t = self.tournament(m["tournament_id"])
        role = self.stats.registry[dataset].get("players", dataset).lower().rstrip("s")      # "batters" -> "batter"
        what = f"{player} {year} as a {role}"
        lim = t["max_year_match"]
        if lim and self._year_use(player, year, team_id, dataset, mid) >= lim:
            return f"{what} was already used {lim}x in this match"
        lim = t["max_year_tourn"]
        if lim and self._year_use(player, year, team_id, dataset, None, t["id"]) >= lim:
            return f"{what} was already used {lim}x in this tournament"
        return self.rule_block(m, t, team_id, year, dataset, player, what)

    def year_options(self, mid: int, team_id: int, dataset: str, player: str) -> list[tuple[int, str | None]]:
        """Every season the player has, each with None (pickable) or the reason it is blocked."""
        return [(y, self.year_allowed(mid, team_id, y, dataset, player)) for y in self.stats.years_for(dataset, player)]

    def year_stats_text(self, mid: int, team_id: int, player: str, opts) -> str:
        """One line per season with only the stats of the comparison being picked for right now."""
        need = self.next_need(mid, team_id)
        if not need:
            return ""
        comp = need[2]
        recs = self.stats.season_rows(comp.dataset, player)
        lines = ["Season: " + " | ".join(c.label for c in comp.criteria)]
        for year, why in opts:
            rec = recs.get(year, {})
            vals = []
            for c in comp.criteria:
                v = rec.get("HS") if c.stat == "HS_num" and rec.get("HS") is not None else rec.get(c.stat)
                vals.append("-" if v is None else (str(v) if isinstance(v, str) else f"{v:.{c.decimals}f}"))
            lines.append(("🚫" if why else "") + f"{year}: " + " | ".join(vals))
        return "\n".join(lines)

    def allowed_years(self, mid: int, team_id: int, dataset: str, player: str) -> list[int]:
        return [y for y in self.stats.years_for(dataset, player) if not self.year_allowed(mid, team_id, y, dataset, player)]

    def eligible(self, mid: int, team_id: int):
        """Squad players that can still be picked for the team's next slot (at least one allowed year)."""
        need = self.next_need(mid, team_id)
        if not need:
            return []
        leg = need[2]
        return [s for s in self.squad_of(team_id) if self.allowed_years(mid, team_id, leg.dataset, s["player"])]

    def record_pick(self, mid: int, team_id: int, squad_id: int, year: int) -> None:
        need = self.next_need(mid, team_id)
        if not need:
            raise UserError("You have no picks left to make for this match right now.")
        si, slot, leg = need
        s = self.db.one("SELECT * FROM squad WHERE id=? AND team_id=?", squad_id, team_id)
        if not s:
            raise UserError("That player isn't in your squad.")
        if year not in self.stats.years_for(leg.dataset, s["player"]):
            raise UserError(f"{s['player']} has no {year} stats for the {leg.name}.")
        why = self.year_allowed(mid, team_id, year, leg.dataset, s["player"])
        if why:
            raise UserError(f"Can't pick {s['player']} {year}: {why}.")
        self.db.run("INSERT INTO picks(match_id,team_id,stage,slot,dataset,player,year) VALUES(?,?,?,?,?,?,?)",
                    mid, team_id, si, slot, leg.dataset, s["player"], int(year))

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
            return self._resolve_extra(m)
        raise UserError("This match isn't waiting for picks.")

    def _play_round(self, m, fmt: MatchFormat, ri: int, a, b) -> RoundResult:
        rnd = fmt.rounds[ri]
        stage_ids = [si for si, (r, _) in enumerate(fmt.stages()) if r == ri]
        comps = [play_component(self.stats, fmt.stages()[si][1],
                                self._picks(m["id"], a["id"], si), self._picks(m["id"], b["id"], si))
                 for si in stage_ids]
        rr = RoundResult(rnd, comps)
        self.db.run("INSERT OR REPLACE INTO round_results(match_id,round_idx,a_pts,b_pts) VALUES(?,?,?,?)",
                    m["id"], ri, rr.a_pts, rr.b_pts)
        return rr

    def _totals(self, m) -> tuple[int, int]:
        r = self.match(m["id"])
        return r["a_pts"] or 0, r["b_pts"] or 0

    def _resolve_main(self, m) -> Outcome:
        t = self.tournament(m["tournament_id"])
        fmt = self.load_format(t)
        a, b = self.team(m["team_a"]), self.team(m["team_b"])
        an, bn = a["name"], b["name"]
        stages = fmt.stages()
        main = fmt.main_rounds
        a_picks = {si: self._picks(m["id"], a["id"], si) for si, (ri, _) in enumerate(stages) if ri in main}
        b_picks = {si: self._picks(m["id"], b["id"], si) for si, (ri, _) in enumerate(stages) if ri in main}
        msgs = [f"🏏 {t['name']} · Match {m['id']}\n{an}  vs  {bn}",
                render.picks_announcement(an, bn, fmt, main, a_picks, b_picks)]
        ta = tb = 0
        for ri in main:
            rr = self._play_round(m, fmt, ri, a, b)
            msgs += render.round_messages(rr, an, bn, (0, 0), show_score=False)
            ta, tb = ta + rr.a_pts, tb + rr.b_pts
        self.db.run("UPDATE matches SET a_pts=?, b_pts=? WHERE id=?", ta, tb, m["id"])
        return self._advance(self.match(m["id"]), main[-1], msgs)

    def _resolve_extra(self, m) -> Outcome:
        fmt = self._fmt_of(m)
        a, b = self.team(m["team_a"]), self.team(m["team_b"])
        ri = m["cur_round"]
        rr = self._play_round(m, fmt, ri, a, b)
        msgs = render.round_messages(rr, a["name"], b["name"], (0, 0), show_score=False)
        self.db.run("UPDATE matches SET a_pts=?, b_pts=? WHERE id=?", rr.a_pts, rr.b_pts, m["id"])
        return self._advance(self.match(m["id"]), ri, msgs)

    _resolve_tiebreak = _resolve_extra          # older name

    def _advance(self, m, after: int, msgs: list[str]) -> Outcome:
        """Round `after` is finished: a decided round ends the match, a tied one moves on to the next round."""
        fmt = self._fmt_of(m)
        a, b = self.team(m["team_a"]), self.team(m["team_b"])
        ta, tb = self._totals(m)
        for j in range(after + 1, len(fmt.rounds)):
            r = fmt.rounds[j]
            if ta == tb:
                nxt = (f"It's time for the {r.name.upper()}!!!!\n"
                       f"{a['name']} and {b['name']}: check your DMs and send your players.")
                if fmt.reveal == "at_end":      # keep this round's players secret until the match is over
                    for text in msgs:
                        self.db.run("INSERT INTO held_messages(match_id,text) VALUES(?,?)", m["id"], text)
                    msgs = [f"⚖️ {fmt.rounds[after].name} ended level at {ta}-{tb}!\n"
                            f"🤫 Its players stay hidden until the match is over.\n\n{nxt}"]
                else:
                    msgs.append(f"⚖️ Level at {ta}-{tb}!\n\n{nxt}")
                self.db.run("UPDATE matches SET status='tiebreak_picking', cur_round=? WHERE id=?", j, m["id"])
                return Outcome(msgs, needs_tiebreak=True)
        return self._finish(m, a, b, ta, tb, msgs, after + 1)

    def _finish(self, m, a, b, ta, tb, msgs, dec_round: int = 1) -> Outcome:
        winner = a["id"] if ta > tb else b["id"] if tb > ta else None
        if winner is None:
            result = f"Match TIED {ta}-{tb} between {a['name']} and {b['name']}."
        else:
            w = a if winner == a["id"] else b
            result = f"{w['name']} win the match {max(ta, tb)}-{min(ta, tb)}!"
        held = [r["text"] for r in self.db.all("SELECT text FROM held_messages WHERE match_id=? ORDER BY id", m["id"])]
        if held:                                 # reveal the rounds that were kept secret, in order
            self.db.run("DELETE FROM held_messages WHERE match_id=?", m["id"])
            msgs = ["🔓 Time to reveal the players of the earlier rounds!"] + held + msgs
        msgs.append(("🏆 " if winner else "🤝 ") + result)
        self.db.run("UPDATE matches SET status='done', winner_id=?, result=?, n_rounds=?, dec_round=? WHERE id=?",
                    winner, result, len(self._fmt_of(m).rounds), dec_round, m["id"])
        return Outcome(msgs, finished=True)

    # ---------------- stopping a match / correcting a result ----------------
    def _managed_match(self, uid: int, mid: int):
        m = self.match(mid)
        if self.is_single(m["tournament_id"]):
            raise UserError("Friendly matches aren't managed by hosts.")
        self.require_host_of(uid, m["tournament_id"])
        return m

    def stop_match(self, uid: int, mid: int) -> None:
        """Host: call off a match that is being picked or played; it goes back to 'scheduled' with no picks."""
        m = self._managed_match(uid, mid)
        if m["status"] not in ("picking", "tiebreak_picking"):
            raise UserError(f"Only a match in progress can be stopped (match {mid} is '{m['status']}'). "
                            f"To change a finished match use /set_result, to remove one use /delete_match.")
        self.db.run("DELETE FROM picks WHERE match_id=?", mid)
        self.db.run("DELETE FROM held_messages WHERE match_id=?", mid)
        self.db.run("DELETE FROM round_results WHERE match_id=?", mid)
        self.db.run("UPDATE matches SET status='scheduled', cur_round=0, a_pts=NULL, b_pts=NULL, winner_id=NULL, "
                    "result=NULL, n_rounds=0, dec_round=0 WHERE id=?", mid)

    def set_result(self, uid: int, mid: int, winner: int | None) -> list[str]:
        """Host: correct the winner (or make it a tie) of a finished match. -> messages to announce."""
        m = self._managed_match(uid, mid)
        if m["status"] != "done":
            raise UserError(f"Match {mid} isn't finished yet (it is '{m['status']}').")
        if winner is not None and winner not in (m["team_a"], m["team_b"]):
            raise UserError("The winner must be one of the two teams of that match.")
        t = self.tournament(m["tournament_id"])
        spec = self.tspec(t)
        if spec:
            if t["tstage"] >= len(spec["stages"]):
                raise UserError("The tournament is already over, so its results are locked. "
                                "The owner can still /delete_match and replay it.")
            if m["stage"] < t["tstage"]:
                raise UserError(f"Stage {m['stage'] + 1} is already over and the next stage was built from it. "
                                f"The result is locked.")
            if spec["stages"][m["stage"]]["type"] in PLAYOFF_SIZE and self.db.one(
                    "SELECT 1 FROM matches WHERE tournament_id=? AND stage=? AND id>?", t["id"], m["stage"], mid):
                raise UserError("Later playoff matches were created from this result. Delete them first with "
                                "/delete_match (latest first), then change the result.")
        a, b = self.team(m["team_a"]), self.team(m["team_b"])
        if winner is None:
            text = f"Match TIED between {a['name']} and {b['name']} (result set by the host)."
        else:
            text = f"{self.team(winner)['name']} win the match (result set by the host)."
        self.db.run("UPDATE matches SET winner_id=?, result=? WHERE id=?", winner, text, mid)
        return [f"✏️ Match {mid} ({a['name']} vs {b['name']}): result corrected. {text}"] + self.progress_tournament(t["id"])

    # ---------------- removing things ----------------
    def _drop_matches(self, mids: list[int]) -> None:
        for mid in mids:
            self.db.run("DELETE FROM picks WHERE match_id=?", mid)
            self.db.run("DELETE FROM held_messages WHERE match_id=?", mid)
            self.db.run("DELETE FROM round_results WHERE match_id=?", mid)
            self.db.run("DELETE FROM matches WHERE id=?", mid)

    def delete_tournament(self, uid: int, tid: int) -> str:
        if not self.is_owner(uid):
            raise UserError("Only the owner can delete a tournament.")
        t = self.tournament(tid)
        if self.is_single(tid):
            raise UserError("That is a friendly match, not a tournament.")
        self._drop_matches([m["id"] for m in self.matches_of(tid)])
        for tm in self.teams_of(tid):
            self.db.run("DELETE FROM squad WHERE team_id=?", tm["id"])
            self.db.run("DELETE FROM team_owners WHERE team_id=?", tm["id"])
        for table in ("teams", "groups", "tournament_hosts", "stage_teams", "limits", "shapeshifts"):
            self.db.run(f"DELETE FROM {table} WHERE tournament_id=?", tid)
        self.db.run("DELETE FROM tournaments WHERE id=?", tid)
        return t["name"]

    def _team_matches(self, team_id: int):
        return self.db.all("SELECT * FROM matches WHERE team_a=? OR team_b=?", team_id, team_id)

    def remove_team(self, uid: int, team_id: int) -> tuple[str, int]:
        """The owner may remove any team; a host only a team that has no matches yet. -> (team name, matches removed)."""
        tm = self.team(team_id)
        ms = self._team_matches(team_id)
        if not self.is_owner(uid):
            self.require_host_of(uid, tm["tournament_id"])
            if ms:
                raise UserError(f"{tm['name']} already has matches. Only the owner can remove it "
                                f"(its matches are removed too).")
        self._drop_matches([m["id"] for m in ms])
        self.db.run("DELETE FROM squad WHERE team_id=?", team_id)
        self.db.run("DELETE FROM team_owners WHERE team_id=?", team_id)
        self.db.run("DELETE FROM stage_teams WHERE team_id=?", team_id)
        self.db.run("DELETE FROM shapeshifts WHERE team_id=?", team_id)
        self.db.run("DELETE FROM teams WHERE id=?", team_id)
        return tm["name"], len(ms)

    def set_team_owner(self, uid: int, team_id: int, new_owner: int) -> int:
        """Give the team to somebody else. -> the previous owner's id."""
        tm = self.team(team_id)
        if not self.is_owner(uid):
            self.require_host_of(uid, tm["tournament_id"])
        if self.owners_of(team_id) == [new_owner]:
            raise UserError("That person already is the only owner of the team.")
        if self.is_single(tm["tournament_id"]):
            raise UserError("Friendly-match teams can't be reassigned.")
        old = self.owners_of(team_id)
        self.db.run("DELETE FROM team_owners WHERE team_id=?", team_id)
        self.db.run("INSERT INTO team_owners(team_id,user_id) VALUES(?,?)", team_id, new_owner)
        self.db.run("UPDATE teams SET owner_id=? WHERE id=?", new_owner, team_id)
        return old[0]

    def delete_match(self, uid: int, mid: int) -> None:
        m = self.match(mid)
        if not self.is_owner(uid):
            self.require_host_of(uid, m["tournament_id"])
            if m["status"] != "scheduled":
                raise UserError("That match has already started. Only the owner can delete it.")
        self._drop_matches([mid])

    # ---------------- squad details ----------------
    def find_team_by_name(self, tid: int, name: str):
        want = " ".join(name.split()).casefold()
        for tm in self.teams_of(tid):
            if " ".join(tm["name"].split()).casefold() == want:
                return tm
        names = ", ".join(tm["name"] for tm in self.teams_of(tid)) or "(no teams yet)"
        raise UserError(f"No squad named '{name}' in this tournament. Teams: {names}")

    def can_see_squad(self, uid: int, chat_id: int, chat_is_group: bool, tid: int) -> bool:
        """Members of a group linked to the tournament; the owner, its hosts and its team owners anywhere."""
        if chat_is_group:
            return chat_id in self.group_ids(tid)
        return (self.is_owner(uid) or self.is_host_of(uid, tid)
                or any(self.is_team_owner(tm["id"], uid) for tm in self.teams_of(tid)))

    def squad_usage(self, tid: int, team_id: int) -> list[dict]:
        """Seasons this team has used in finished matches: [{player, dataset, year, n}], by player then year.
        Matches still running are left out so nothing is revealed early."""
        rows = self.db.all(
            "SELECT p.player, p.dataset, p.year, COUNT(*) n FROM picks p JOIN matches m ON m.id=p.match_id "
            "WHERE m.tournament_id=? AND p.team_id=? AND m.status='done' "
            "GROUP BY p.player, p.dataset, p.year ORDER BY p.player, p.dataset, p.year", tid, team_id)
        t = self.tournament(tid)
        out = []
        for r in rows:
            d = dict(r)
            d["left"] = self.usage_left(t, team_id, d["player"], d["year"], d["dataset"])   # None = no limit applies
            out.append(d)
        return out

    # ---------------- single matches (no squads; anyone can play) ----------------
    def is_single(self, tid: int) -> bool:
        return self.db.one("SELECT 1 FROM challenges WHERE tournament_id=?", tid) is not None

    def challenge(self, tid: int):
        c = self.db.one("SELECT * FROM challenges WHERE tournament_id=?", tid)
        if not c:
            raise UserError("That challenge doesn't exist.")
        return c

    def create_challenge(self, creator_id: int, chat_id: int, chat_title: str, format_ref: str,
                         invited_id: int | None) -> int:
        fmt = self.format_by_ref(format_ref)
        if invited_id == creator_id:
            raise UserError("You can't invite yourself.")
        tid = self.db.run(
            "INSERT INTO tournaments(name,host_id,format_file,max_year_match,max_year_tourn,squad_size) "
            "VALUES(?,?,?,?,0,0)", f"Friendly: {fmt.name}", creator_id, format_ref, fmt.defaults.get("max_year_match", 1))
        self.db.run("INSERT INTO challenges(tournament_id,creator_id,invited_id,chat_id) VALUES(?,?,?,?)",
                    tid, creator_id, invited_id, chat_id)
        self.link_group(tid, chat_id, chat_title)
        self.add_team(tid, self._team_name_for(tid, creator_id), creator_id)
        return tid

    def _team_name_for(self, tid: int, uid: int) -> str:
        r = self.db.one("SELECT name FROM users WHERE id=?", uid)
        name = (r["name"] if r else str(uid)).strip() or str(uid)
        taken = {t["name"] for t in self.teams_of(tid)}
        return name if name not in taken else f"{name} (2)"

    def accept_challenge(self, tid: int, uid: int) -> int:
        c = self.challenge(tid)
        if c["status"] != "open":
            raise UserError("This challenge is no longer open.")
        if uid == c["creator_id"]:
            raise UserError("You can't accept your own challenge. Wait for an opponent!")
        if c["invited_id"] and c["invited_id"] != uid:
            raise UserError(f"This challenge is for {self.user_label(c['invited_id'])}.")
        creator_team = self.teams_of(tid)[0]
        opp = self.add_team(tid, self._team_name_for(tid, uid), uid)
        mid = self.create_match(tid, creator_team["id"], opp)
        self.db.run("UPDATE challenges SET status='playing' WHERE tournament_id=?", tid)
        self.db.run("UPDATE teams SET locked=1 WHERE tournament_id=?", tid)
        self.db.run("UPDATE matches SET status='picking' WHERE id=?", mid)
        return mid

    def cancel_challenge(self, tid: int, uid: int) -> None:
        c = self.challenge(tid)
        if uid != c["creator_id"] and not self.is_owner(uid):
            raise UserError("Only the person who made the challenge can cancel it.")
        if c["status"] != "open":
            raise UserError("It has already started.")
        self.db.run("UPDATE challenges SET status='cancelled' WHERE tournament_id=?", tid)

    # free picks: any player in the database, no squad
    def free_candidates(self, mid: int, team_id: int, query: str) -> list[str]:
        need = self.next_need(mid, team_id)
        if not need:
            return []
        return self.stats.search_players(need[2].dataset, query)

    def free_allowed_years(self, mid: int, team_id: int, player: str) -> list[int]:
        need = self.next_need(mid, team_id)
        return self.allowed_years(mid, team_id, need[2].dataset, player) if need else []

    def free_year_options(self, mid: int, team_id: int, player: str) -> list[tuple[int, str | None]]:
        need = self.next_need(mid, team_id)
        return self.year_options(mid, team_id, need[2].dataset, player) if need else []

    def year_block_reason(self, mid: int, team_id: int, year: int, player: str) -> str | None:
        need = self.next_need(mid, team_id)
        return self.year_allowed(mid, team_id, year, need[2].dataset, player) if need else None

    def record_pick_free(self, mid: int, team_id: int, player: str, year: int) -> None:
        need = self.next_need(mid, team_id)
        if not need:
            raise UserError("You have no picks left to make for this match right now.")
        si, slot, leg = need
        if int(year) not in self.stats.years_for(leg.dataset, player):
            raise UserError(f"{player} has no {year} stats for the {leg.name}.")
        why = self.year_allowed(mid, team_id, int(year), leg.dataset, player)
        if why:
            raise UserError(f"Can't pick {player} {year}: {why}.")
        self.db.run("INSERT INTO picks(match_id,team_id,stage,slot,dataset,player,year) VALUES(?,?,?,?,?,?,?)",
                    mid, team_id, si, slot, leg.dataset, player, int(year))

    # ---------------- standings ----------------
