"""Tournament structure for the Service: stages, fixtures, points tables, limits, categories and stats.

A tournament format is a list of stages:
  {"type": "rr1" | "rr2", "qualify": Y}                          single / double round robin, top Y go on
  {"type": "groups", "groups": X, "inner": "rr1"|"rr2", "qualify": Y}   X equal groups, top Y of each go on
  {"type": "ipl" | "classic" | "super3"}                          playoffs (always the last stage)
A tournament with no tournament format ("") is in free mode: the host creates every match by hand.
"""
from __future__ import annotations

import json
import random
import time

from .errors import UserError
from .stats import ROOT

TFORMATS_DIR = ROOT / "tformats"
KIND_NAMES = {"rr1": "Single Round Robin", "rr2": "Double Round Robin", "groups": "Group Stage",
              "ipl": "IPL Playoffs", "classic": "Classic Knockouts", "super3": "Super 3 Knockouts"}
PLAYOFF_SIZE = {"ipl": 4, "classic": 4, "super3": 3}
PRIORITY_KEYS = ("pts", "deficit", "nrr")
REPLAY = " (replay)"


def chunk(header: str, lines: list[str], limit: int = 3500) -> list[str]:
    """Split a long list into several messages that fit Telegram's size limit."""
    out, cur = [], header
    for ln in lines:
        if len(cur) + len(ln) + 1 > limit:
            out.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + ln
    out.append(cur)
    return out


def playoff_plan(kind: str, seeds: list[int], dec: dict) -> list[tuple[str, int, int]]:
    """Matches [(label, team a, team b)] that can be played, given the decided ones {label: (winner, loser)}."""
    s = seeds
    out: list[tuple[str, int, int]] = []
    if kind == "ipl":
        out += [("Qualifier 1", s[0], s[1]), ("Eliminator", s[2], s[3])]
        if "Qualifier 1" in dec and "Eliminator" in dec:
            out.append(("Qualifier 2", dec["Qualifier 1"][1], dec["Eliminator"][0]))
        if "Qualifier 1" in dec and "Qualifier 2" in dec:
            out.append(("Final", dec["Qualifier 1"][0], dec["Qualifier 2"][0]))
    elif kind == "classic":
        out += [("Semi-final 1", s[0], s[3]), ("Semi-final 2", s[1], s[2])]
        if "Semi-final 1" in dec and "Semi-final 2" in dec:
            out.append(("Final", dec["Semi-final 1"][0], dec["Semi-final 2"][0]))
    elif kind == "super3":
        out.append(("Semi-final", s[1], s[2]))
        if "Semi-final" in dec:
            out.append(("Final", s[0], dec["Semi-final"][0]))
    return out


class StageMixin:
    rng = random.Random()                          # tests can seed it: svc.rng.seed(1)

    # ------------------------------------------------------------ tournament formats (structures)
    def available_tformats(self, uid: int | None = None) -> list[tuple[str, str]]:
        """[(ref, name)]: built-ins, the owner's permanent ones, and the asker's own temporary ones."""
        out = []
        for f in sorted(TFORMATS_DIR.glob("*.json")):
            out.append((f.name, json.loads(f.read_text())["name"]))
        for r in self.db.all("SELECT id, name, owner_id, permanent FROM tformats ORDER BY id"):
            if r["permanent"]:
                out.append((f"db:{r['id']}", f"⭐ {r['name']}"))
            elif uid is not None and (r["owner_id"] == uid or self.is_owner(uid)):
                out.append((f"db:{r['id']}", f"{r['name']} (temporary)"))
        return out

    def public_tformats(self) -> list[tuple[str, dict]]:
        out = [(f.name, json.loads(f.read_text())) for f in sorted(TFORMATS_DIR.glob("*.json"))]
        for r in self.db.all("SELECT id, spec FROM tformats WHERE permanent=1 ORDER BY id"):
            out.append((f"db:{r['id']}", json.loads(r["spec"])))
        return out

    def tformat_by_ref(self, ref: str) -> dict | None:
        if not ref:
            return None
        if ref.startswith("db:"):
            r = self.db.one("SELECT spec FROM tformats WHERE id=?", int(ref[3:]))
            if not r:
                raise UserError("That tournament format no longer exists.")
            return json.loads(r["spec"])
        path = TFORMATS_DIR / ref
        if not path.exists():
            raise UserError(f"Tournament format {ref} not found.")
        return json.loads(path.read_text())

    def tspec(self, t) -> dict | None:
        """The stage list of a tournament, or None in free mode."""
        return self.tformat_by_ref(t["tformat"])

    def validate_tformat(self, spec: dict) -> None:
        if not str(spec.get("name", "")).strip():
            raise UserError("The tournament format needs a name.")
        stages = spec.get("stages") or []
        if not 1 <= len(stages) <= 5:
            raise UserError("A tournament format needs between 1 and 5 stages.")
        prev_out = None                                   # how many teams the previous stage sends on
        for i, st in enumerate(stages):
            kind, last = st.get("type"), i == len(stages) - 1
            if kind not in KIND_NAMES:
                raise UserError(f"Unknown stage type {kind}.")
            if kind in PLAYOFF_SIZE:
                if not last:
                    raise UserError("Playoffs can only be the last stage.")
                if prev_out is not None and prev_out != PLAYOFF_SIZE[kind]:
                    raise UserError(f"{KIND_NAMES[kind]} needs exactly {PLAYOFF_SIZE[kind]} teams, but the stage before "
                                    f"sends on {prev_out}.")
                continue
            if kind == "groups":
                if last:
                    raise UserError("Group Stage can't be the last stage: add a stage after it.")
                if int(st.get("groups", 0)) < 2:
                    raise UserError("A group stage needs at least 2 groups.")
                if st.get("inner") not in ("rr1", "rr2"):
                    raise UserError("Each group plays a single or a double round robin.")
            q = int(st.get("qualify") or 0)
            if not last and q < 1:
                raise UserError(f"Stage {i + 1} must say how many teams qualify.")
            prev_out = q * int(st["groups"]) if kind == "groups" else q

    def describe_tformat(self, spec: dict) -> str:
        lines = []
        for i, st in enumerate(spec["stages"]):
            k = st["type"]
            if k in ("rr1", "rr2"):
                nm = KIND_NAMES[k] if i == 0 or spec["stages"][i - 1]["type"] != "groups" else "Super round (round robin)"
                tail = f"top {st['qualify']} go on" if st.get("qualify") and i < len(spec["stages"]) - 1 \
                    else "the table topper wins"
                lines.append(f"Stage {i + 1} - {nm}: every team plays every other team "
                             f"{'twice' if k == 'rr2' else 'once'}; {tail}.")
            elif k == "groups":
                inner = "twice" if st["inner"] == "rr2" else "once"
                lines.append(f"Stage {i + 1} - Group Stage: {st['groups']} equal groups; inside a group everyone plays "
                             f"everyone {inner}; top {st['qualify']} of each group go on.")
            else:
                text = {"ipl": "Qualifier 1 (1st v 2nd, winner to the Final), Eliminator (3rd v 4th), Qualifier 2 "
                               "(loser of Q1 v winner of the Eliminator), then the Final.",
                        "classic": "Semi-finals 1st v 4th and 2nd v 3rd, then the Final.",
                        "super3": "1st goes straight to the Final; 2nd v 3rd in the semi-final decides its opponent."}[k]
                lines.append(f"Stage {i + 1} - {KIND_NAMES[k]}: {text}")
        return "\n".join(lines)

    def purge_temporary_tformats(self, days: int = 7) -> None:
        self.db.run("DELETE FROM tformats WHERE permanent=0 AND created_at>0 AND created_at<? "
                    "AND ('db:'||id) NOT IN (SELECT tformat FROM tournaments)", int(time.time()) - days * 86400)

    def save_tformat(self, owner_id: int, spec: dict) -> str:
        self.validate_tformat(spec)
        self.purge_temporary_tformats()
        fid = self.db.run("INSERT INTO tformats(owner_id,name,spec,permanent,created_at) VALUES(?,?,?,?,?)",
                          owner_id, spec["name"].strip(), json.dumps(spec),
                          1 if self.is_owner(owner_id) else 0, int(time.time()))
        return f"db:{fid}"

    def my_tformats(self, uid: int) -> list[tuple[str, str, bool]]:
        """[(ref, label, permanent)] of the custom structures this person may delete."""
        rows = self.db.all("SELECT * FROM tformats ORDER BY id") if self.is_owner(uid) else \
            self.db.all("SELECT * FROM tformats WHERE owner_id=? ORDER BY id", uid)
        return [(f"db:{r['id']}", f"{r['name']}" + ("" if r["permanent"] else " (temporary)"), bool(r["permanent"]))
                for r in rows]

    def delete_tformat(self, uid: int, ref: str) -> str:
        if not ref.startswith("db:"):
            raise UserError("Built-in tournament formats can't be deleted.")
        r = self.db.one("SELECT * FROM tformats WHERE id=?", int(ref[3:]))
        if not r:
            raise UserError("That tournament format doesn't exist (anymore).")
        if r["owner_id"] != uid and not self.is_owner(uid):
            raise UserError("That format isn't yours.")
        used = self.db.all("SELECT id FROM tournaments WHERE tformat=?", ref)
        if used:
            raise UserError(f"'{r['name']}' is used by tournament #{used[0]['id']}, so it can't be deleted.")
        self.db.run("DELETE FROM tformats WHERE id=?", r["id"])
        return r["name"]

    def make_tformat_permanent(self, uid: int, ref: str) -> str:
        if not self.is_owner(uid):
            raise UserError("Only the owner can make a tournament format permanent.")
        r = self.db.one("SELECT * FROM tformats WHERE id=?", int(ref[3:])) if ref.startswith("db:") else None
        if not r:
            raise UserError("That tournament format doesn't exist (anymore).")
        self.db.run("UPDATE tformats SET permanent=1 WHERE id=?", r["id"])
        return r["name"]

    def set_tformat(self, uid: int, tid: int, ref: str) -> str:
        t = self.require_host_of(uid, tid)
        if self.is_single(tid):
            raise UserError("Friendly matches have no tournament format.")
        spec = self.tformat_by_ref(ref)
        if spec:
            self.validate_tformat(spec)
        if t["tstage"] >= 0:                              # already started: only allowed while nothing was played
            if self.db.one("SELECT 1 FROM matches WHERE tournament_id=? AND status!='scheduled'", tid):
                raise UserError("Matches have already been played, so the structure can't change any more.")
            for m in self.matches_of(tid):
                self._drop_matches([m["id"]])
            self.db.run("DELETE FROM stage_teams WHERE tournament_id=?", tid)
            self.db.run("UPDATE tournaments SET tstage=-1, champion=NULL WHERE id=?", tid)
        self.db.run("UPDATE tournaments SET tformat=? WHERE id=?", ref, tid)
        return spec["name"] if spec else "Free fixtures"

    # ------------------------------------------------------------ stage names and tables
    def stage_count(self, t) -> int:
        spec = self.tspec(t)
        return len(spec["stages"]) if spec else 1

    def stage_title(self, t, idx: int) -> str:
        spec = self.tspec(t)
        if not spec:
            return "League"
        st = spec["stages"][idx]
        if st["type"] in ("rr1", "rr2") and idx > 0 and spec["stages"][idx - 1]["type"] == "groups":
            n = self.db.one("SELECT COUNT(*) n FROM stage_teams WHERE tournament_id=? AND stage=? AND forced=0",
                            t["id"], idx)["n"]
            n = n or int(spec["stages"][idx - 1]["groups"]) * int(spec["stages"][idx - 1]["qualify"])
            return f"Super {n}"
        return KIND_NAMES[st["type"]]

    def _priority(self, t) -> list[str]:
        keys = [k for k in (t["priority"] or "").split(",") if k in PRIORITY_KEYS]
        return keys + [k for k in PRIORITY_KEYS if k not in keys]

    def _stage_team_rows(self, tid: int, stage: int, grp: int = 0):
        sql, args = "SELECT * FROM stage_teams WHERE tournament_id=? AND stage=? AND forced=0", [tid, stage]
        if grp:
            sql, args = sql + " AND grp=?", args + [grp]
        return self.db.all(sql + " ORDER BY seed, team_id", *args)

    def stage_table(self, tid: int, stage: int, grp: int = 0) -> list[dict]:
        """Points table of one stage (or one group of it), best team first."""
        t = self.tournament(tid)
        rows_in = self._stage_team_rows(tid, stage, grp)
        ids = [r["team_id"] for r in rows_in] or [tm["id"] for tm in self.teams_of(tid)]
        teams = {tm["id"]: tm for tm in self.teams_of(tid)}
        rows = {i: dict(id=i, team=teams[i]["name"], dq=teams[i]["dq"], p=0, w=0, l=0, t=0, pts=0, deficit=0, nrr=0)
                for i in ids if i in teams}
        sql, args = "SELECT * FROM matches WHERE tournament_id=? AND stage=? AND status='done'", [tid, stage]
        if grp:
            sql, args = sql + " AND grp=?", args + [grp]
        for m in self.db.all(sql, *args):
            if m["team_a"] not in rows or m["team_b"] not in rows:
                continue
            rounds, dec = max(m["n_rounds"], 1), m["dec_round"] or max(m["n_rounds"], 1)
            deficit = rounds - dec + 1
            margin = abs((m["a_pts"] or 0) - (m["b_pts"] or 0))
            for me, mine, theirs in ((m["team_a"], m["a_pts"] or 0, m["b_pts"] or 0),
                                     (m["team_b"], m["b_pts"] or 0, m["a_pts"] or 0)):
                r = rows[me]
                r["p"] += 1
                if m["winner_id"] is None:
                    r["t"] += 1
                    r["pts"] += t["tie_pts"]
                elif m["winner_id"] == me:
                    r["w"] += 1
                    r["pts"] += t["win_pts"]
                    r["deficit"] += deficit
                    r["nrr"] += margin
                else:
                    r["l"] += 1
                    r["deficit"] -= deficit
                    r["nrr"] -= margin
        pri = self._priority(t)
        return sorted(rows.values(), key=lambda r: (r["dq"],) + tuple(-r[k] for k in pri) + (r["team"],))

    def standings(self, tid: int) -> list[dict]:
        """Table of the current stage (compatibility helper)."""
        t = self.tournament(tid)
        return self.stage_table(tid, self.current_stage(t))

    def current_stage(self, t) -> int:
        last = self.stage_count(t) - 1
        return max(0, min(t["tstage"], last))

    def table_data(self, tid: int, stage: int | None = None) -> dict:
        """Everything needed to draw a stage's tables: title, subtitle, [(heading, rows, qualify)], champion."""
        t = self.tournament(tid)
        spec = self.tspec(t)
        idx = self.current_stage(t) if stage is None else stage
        if not 0 <= idx < self.stage_count(t):
            raise UserError(f"This tournament has stages 1 to {self.stage_count(t)}.")
        st = spec["stages"][idx] if spec else None
        last = bool(spec) and idx == len(spec["stages"]) - 1
        qualify = None if (not st or last or st["type"] in PLAYOFF_SIZE) else int(st.get("qualify") or 0) or None
        title = t["name"] + (f" - Stage {idx + 1}: {self.stage_title(t, idx)}" if spec else " - standings")
        pri = " > ".join({"pts": "Points", "deficit": "Deficit", "nrr": "NRR"}[k] for k in self._priority(t))
        groups = sorted({r["grp"] for r in self._stage_team_rows(tid, idx)} - {0})
        out = [((f"Group {chr(64 + g)}" if g else ""), self.stage_table(tid, idx, g), qualify) for g in groups or [0]]
        champ = self.team(t["champion"])["name"] if t["champion"] else None
        stage_text = f"Stage {idx + 1}: {self.stage_title(t, idx)}" if spec else "Standings"
        return dict(title=title, tournament=t["name"], stage=stage_text, subtitle=f"Ranked by {pri}",
                    groups=out, champion=champ)

    def format_table(self, tid: int, stage: int | None = None) -> str:
        t = self.tournament(tid)
        spec = self.tspec(t)
        idx = self.current_stage(t) if stage is None else stage
        if not 0 <= idx < self.stage_count(t):
            raise UserError(f"This tournament has stages 1 to {self.stage_count(t)}.")
        head = f"📊 {t['name']}" + (f" - Stage {idx + 1}: {self.stage_title(t, idx)}" if spec else " - standings")
        pri = " > ".join({"pts": "Points", "deficit": "Deficit", "nrr": "NRR"}[k] for k in self._priority(t))
        out = [head, f"(ranked by {pri})"]
        groups = sorted({r["grp"] for r in self._stage_team_rows(tid, idx)} - {0})
        for g in groups or [0]:
            if g:
                out.append(f"\nGroup {chr(64 + g)}")
            out.append("Team | P W L T | Pts | Def | NRR")
            for i, r in enumerate(self.stage_table(tid, idx, g), 1):
                out.append(f"{i}. {r['team']}{' ❌' if r['dq'] else ''} | {r['p']} {r['w']} {r['l']} {r['t']} | "
                           f"{r['pts']} | {r['deficit']:+d} | {r['nrr']:+d}")
        if t["champion"]:
            out.append(f"\n🏆 Champion: {self.team(t['champion'])['name']}")
        return "\n".join(out)

    # ------------------------------------------------------------ creating stages and fixtures
    def _new_match(self, tid: int, a: int, b: int, stage: int, label: str = "", grp: int = 0) -> int:
        return self.db.run("INSERT INTO matches(tournament_id,team_a,team_b,stage,label,grp) VALUES(?,?,?,?,?,?)",
                           tid, a, b, stage, label, grp)

    def _rr_pairs(self, ids: list[int], double: bool) -> list[tuple[int, int]]:
        pairs = [(a, b) for i, a in enumerate(ids) for b in ids[i + 1:]]
        if double:
            pairs = pairs + [(b, a) for a, b in pairs]
        self.rng.shuffle(pairs)                           # fixtures are in random order
        return pairs

    def _check_stage_size(self, st: dict, n: int, idx: int) -> None:
        k = st["type"]
        who = f"Stage {idx + 1} ({KIND_NAMES[k]}) has {n} team(s)"
        if k in PLAYOFF_SIZE:
            if n != PLAYOFF_SIZE[k]:
                raise UserError(f"{who} but {KIND_NAMES[k]} needs exactly {PLAYOFF_SIZE[k]}.")
        elif k == "groups":
            x, q = int(st["groups"]), int(st["qualify"])
            if n % x or n // x < 2:
                raise UserError(f"{who}: they must split into {x} equal groups of at least 2, so use a multiple of {x}.")
            if q >= n // x:
                raise UserError(f"{who}: groups of {n // x} can't send {q} teams on. Lower the qualifiers.")
        else:
            if n < 2:
                raise UserError(f"{who}: at least 2 teams are needed.")
            q = int(st.get("qualify") or 0)
            if q and q >= n:
                raise UserError(f"{who} but {q} must qualify. Lower the qualifiers.")

    def _enter_stage(self, tid: int, idx: int, ids: list[int]) -> list[str]:
        """Make stage idx the current one with these teams (best seed first) and create its fixtures."""
        t = self.tournament(tid)
        spec = self.tspec(t)
        st = spec["stages"][idx]
        self._check_stage_size(st, len(ids), idx)
        forced = self.db.all("SELECT team_id FROM stage_teams WHERE tournament_id=? AND stage=? AND forced=1",
                             tid, idx)
        self.db.run("DELETE FROM stage_teams WHERE tournament_id=? AND stage=?", tid, idx)
        self.db.run("UPDATE tournaments SET tstage=? WHERE id=?", idx, tid)
        kind = st["type"]
        lines: list[str] = []
        if kind in ("rr1", "rr2"):
            for pos, i in enumerate(ids, 1):
                self.db.run("INSERT INTO stage_teams(tournament_id,stage,team_id,seed) VALUES(?,?,?,?)", tid, idx, i, pos)
            for a, b in self._rr_pairs(list(ids), kind == "rr2"):
                lines.append(f"Match {self._new_match(tid, a, b, idx)}: {self.team(a)['name']} vs {self.team(b)['name']}")
            teams_line = ", ".join(self.team(i)["name"] for i in ids)
            lines.insert(0, f"Teams: {teams_line}")
        elif kind == "groups":
            shuffled = list(ids)
            self.rng.shuffle(shuffled)
            x = int(st["groups"])
            size = len(shuffled) // x
            for g in range(1, x + 1):
                members = shuffled[(g - 1) * size: g * size]
                for pos, i in enumerate(members, 1):
                    self.db.run("INSERT INTO stage_teams(tournament_id,stage,team_id,grp,seed) VALUES(?,?,?,?,?)",
                                tid, idx, i, g, pos)
                lines.append(f"\nGroup {chr(64 + g)}: " + ", ".join(self.team(i)["name"] for i in members))
                for a, b in self._rr_pairs(members, st["inner"] == "rr2"):
                    lines.append(f"Match {self._new_match(tid, a, b, idx, f'Group {chr(64 + g)}', g)}: "
                                 f"{self.team(a)['name']} vs {self.team(b)['name']}")
        else:
            for pos, i in enumerate(ids, 1):
                self.db.run("INSERT INTO stage_teams(tournament_id,stage,team_id,seed) VALUES(?,?,?,?)", tid, idx, i, pos)
            lines.append("Seeds: " + ", ".join(f"{p}. {self.team(i)['name']}" for p, i in enumerate(ids, 1)))
            lines += self._playoff_step(tid, idx)[0]
        title = f"🏁 Stage {idx + 1}: {self.stage_title(self.tournament(tid), idx)} begins!"
        return chunk(title, lines)

    def _playoff_step(self, tid: int, idx: int) -> tuple[list[str], int | None]:
        """Create the playoff matches that became possible (and replays of tied ones). -> (lines, champion)."""
        spec = self.tspec(self.tournament(tid))
        kind = spec["stages"][idx]["type"]
        seeds = [r["team_id"] for r in self._stage_team_rows(tid, idx)]
        ms = self.db.all("SELECT * FROM matches WHERE tournament_id=? AND stage=? ORDER BY id", tid, idx)
        base = lambda m: m["label"].removesuffix(REPLAY)             # noqa: E731
        dec, pending, tied = {}, set(), {}
        for m in ms:
            if m["status"] != "done":
                pending.add(base(m))
            elif m["winner_id"] is not None:
                loser = m["team_b"] if m["winner_id"] == m["team_a"] else m["team_a"]
                dec[base(m)] = (m["winner_id"], loser)
            else:
                tied[base(m)] = m
        lines = []
        for lab, m in tied.items():
            if lab not in dec and lab not in pending:
                mid = self._new_match(tid, m["team_a"], m["team_b"], idx, lab + REPLAY)
                pending.add(lab)
                lines.append(f"🔁 {lab} ended level, so it is replayed. Match {mid}: "
                             f"{self.team(m['team_a'])['name']} vs {self.team(m['team_b'])['name']}")
        have = {base(m) for m in ms} | pending
        for lab, a, b in playoff_plan(kind, seeds, dec):
            if lab not in have:
                mid = self._new_match(tid, a, b, idx, lab)
                lines.append(f"{lab} - Match {mid}: {self.team(a)['name']} vs {self.team(b)['name']}")
        return lines, (dec["Final"][0] if "Final" in dec else None)

    def start_tournament(self, uid: int, tid: int) -> list[str]:
        t = self.require_host_of(uid, tid)
        spec = self.tspec(t)
        if not spec:
            raise UserError("This tournament uses free fixtures: create each match with /fixture. "
                            "Pick a structure with /tournament_format first if you want automatic fixtures.")
        if t["tstage"] >= 0:
            raise UserError("The tournament has already started.")
        ids = [tm["id"] for tm in self.teams_of(tid) if not tm["dq"]]
        return self._enter_stage(tid, 0, ids)

    # ------------------------------------------------------------ progress between stages
    def _qualifiers(self, tid: int, idx: int) -> list[int]:
        """The teams that go on from stage idx, best first (manual promotions included)."""
        t = self.tournament(tid)
        st = self.tspec(t)["stages"][idx]
        pri = self._priority(t)
        q = int(st.get("qualify") or 0)
        natural: list[int] = []
        if st["type"] == "groups":
            ranked = []
            for g in range(1, int(st["groups"]) + 1):
                alive = [r for r in self.stage_table(tid, idx, g) if not r["dq"]]
                for pos, r in enumerate(alive[:q]):
                    ranked.append((pos,) + tuple(-r[k] for k in pri) + (r["team"],) + (r["id"],))
            natural = [x[-1] for x in sorted(ranked)]
            size = int(st["groups"]) * q
        else:
            natural = [r["id"] for r in self.stage_table(tid, idx) if not r["dq"]][:q]
            size = q
        forced = [r["team_id"] for r in self.db.all(
            "SELECT team_id FROM stage_teams WHERE tournament_id=? AND stage=? AND forced=1 ORDER BY rowid", tid, idx + 1)
            if not self.team(r["team_id"])["dq"]]
        if not forced:
            return natural
        keep = set(forced) | set([i for i in natural if i not in forced][:max(size - len(forced), 0)])
        return [i for i in natural if i in keep] + [f for f in forced if f not in natural]

    def progress_tournament(self, tid: int) -> list[str]:
        """Call after a match finishes (or a host action): move playoffs on, end a finished stage, start the next."""
        t = self.tournament(tid)
        spec = self.tspec(t)
        if not spec or t["tstage"] < 0 or t["tstage"] >= len(spec["stages"]):
            return []
        idx, st = t["tstage"], spec["stages"][t["tstage"]]
        msgs: list[str] = []
        if st["type"] in PLAYOFF_SIZE:
            lines, champ = self._playoff_step(tid, idx)
            if lines:
                msgs.append("\n".join(lines))
            if champ:
                self.db.run("UPDATE tournaments SET tstage=?, champion=? WHERE id=?", len(spec["stages"]), champ, tid)
                msgs.append(f"🏆🏆 {self.team(champ)['name']} win {t['name']}! 🏆🏆")
            return msgs
        ms = self.db.all("SELECT status FROM matches WHERE tournament_id=? AND stage=?", tid, idx)
        if not ms or any(m["status"] != "done" for m in ms):
            return []
        if idx == len(spec["stages"]) - 1:                # last stage is a table: the topper wins
            alive = [r for r in self.stage_table(tid, idx) if not r["dq"]]
            champ = alive[0]["id"]
            self.db.run("UPDATE tournaments SET tstage=?, champion=? WHERE id=?", len(spec["stages"]), champ, tid)
            return [self.format_table(tid, idx), f"🏆 {self.team(champ)['name']} win {t['name']}!"]
        quals = self._qualifiers(tid, idx)
        msgs.append(self.format_table(tid, idx))
        msgs.append(f"✅ Stage {idx + 1} is over. Qualified: " + ", ".join(self.team(i)["name"] for i in quals))
        return msgs + self._enter_stage(tid, idx + 1, quals)

    def advance_stage(self, uid: int, tid: int) -> list[str]:
        """Host: end the current round-robin stage now (unplayed fixtures are dropped) and move on."""
        t = self.require_host_of(uid, tid)
        spec = self.tspec(t)
        if not spec or t["tstage"] < 0 or t["tstage"] >= len(spec["stages"]):
            raise UserError("There is no running stage to end.")
        idx = t["tstage"]
        if spec["stages"][idx]["type"] in PLAYOFF_SIZE:
            raise UserError("Playoffs move on by themselves as matches finish. Use /disqualify to remove a team.")
        if self.db.one("SELECT 1 FROM matches WHERE tournament_id=? AND stage=? AND status NOT IN ('scheduled','done')",
                       tid, idx):
            raise UserError("A match of this stage is in progress. Let it finish (or /delete_match it) first.")
        if not self.db.one("SELECT 1 FROM matches WHERE tournament_id=? AND stage=? AND status='done'", tid, idx):
            raise UserError("No match of this stage has been played yet.")
        for m in self.db.all("SELECT id FROM matches WHERE tournament_id=? AND stage=? AND status='scheduled'", tid, idx):
            self._drop_matches([m["id"]])
        return self.progress_tournament(tid)

    def promote_team(self, uid: int, tid: int, team_id: int) -> str:
        """Host: make sure a team goes through to the next stage, whatever the table says."""
        t = self.require_host_of(uid, tid)
        spec = self.tspec(t)
        tm = self.team(team_id)
        if tm["tournament_id"] != tid:
            raise UserError("That team isn't in this tournament.")
        if not spec or not 0 <= t["tstage"] < len(spec["stages"]) - 1:
            raise UserError("There is no later stage to promote a team to.")
        if spec["stages"][t["tstage"]]["type"] in PLAYOFF_SIZE:
            raise UserError("The playoffs are the last stage.")
        if tm["dq"]:
            raise UserError(f"{tm['name']} is disqualified.")
        nxt = t["tstage"] + 1
        self.db.run("INSERT OR REPLACE INTO stage_teams(tournament_id,stage,team_id,forced) VALUES(?,?,?,1)", tid, nxt, team_id)
        return f"{tm['name']} will go through to Stage {nxt + 1} ({self.stage_title(t, nxt)})."

    def disqualify_team(self, uid: int, tid: int, team_id: int, undo: bool = False) -> list[str]:
        t = self.require_host_of(uid, tid)
        tm = self.team(team_id)
        if tm["tournament_id"] != tid:
            raise UserError("That team isn't in this tournament.")
        if undo:
            if not tm["dq"]:
                raise UserError(f"{tm['name']} isn't disqualified.")
            self.db.run("UPDATE teams SET dq=0 WHERE id=?", team_id)
            return [f"✅ {tm['name']} is back in the tournament."]
        if tm["dq"]:
            raise UserError(f"{tm['name']} is already disqualified.")
        self.db.run("UPDATE teams SET dq=1 WHERE id=?", team_id)
        msgs = [f"🚫 {tm['name']} has been disqualified."]
        spec = self.tspec(t)
        idx = self.current_stage(t)
        for m in self.db.all("SELECT * FROM matches WHERE tournament_id=? AND status='scheduled' "
                             "AND (team_a=? OR team_b=?)", tid, team_id, team_id):
            knockout = spec and t["tstage"] >= 0 and spec["stages"][m["stage"]]["type"] in PLAYOFF_SIZE
            if knockout:                                  # the opponent gets a walkover
                other = m["team_b"] if m["team_a"] == team_id else m["team_a"]
                self.db.run("UPDATE matches SET status='done', winner_id=?, a_pts=0, b_pts=0, n_rounds=1, dec_round=1, "
                            "result=? WHERE id=?", other, f"{self.team(other)['name']} advance by walkover.", m["id"])
                msgs.append(f"{self.team(other)['name']} advance by walkover ({m['label'] or 'match ' + str(m['id'])}).")
            else:
                self._drop_matches([m["id"]])
        return msgs + self.progress_tournament(tid)

    # ------------------------------------------------------------ limits per stage and category
    def limits_of(self, tid: int):
        return self.db.all("SELECT * FROM limits WHERE tournament_id=? ORDER BY id", tid)

    def describe_limit(self, t, r) -> str:
        spec = self.tspec(t)
        stages = [int(x) for x in r["stages"].split(",") if x != ""]
        if not stages:
            where = "all stages"
        else:
            names = [f"{i + 1}" + (f" ({self.stage_title(t, i)})" if spec else "") for i in stages]
            where = ("stage " if len(names) == 1 else "stages ") + " + ".join(names) + (" combined" if len(names) > 1 else "")
        cat = self.dataset_label(r["dataset"]) if r["dataset"] else "every category"
        return f"{cat}: each player-year at most {r['n']}x in {where}"

    def add_limit(self, uid: int, tid: int, stages: list[int], dataset: str, n: int) -> None:
        t = self.require_host_of(uid, tid)
        if n < 1:
            raise UserError("A limit must be at least 1.")
        if dataset and dataset not in self.stats.registry:
            raise UserError("Unknown category.")
        top = self.stage_count(t)
        if any(not 0 <= s < top for s in stages):
            raise UserError(f"This tournament has stages 1 to {top}.")
        self.db.run("INSERT INTO limits(tournament_id,stages,dataset,n) VALUES(?,?,?,?)",
                    tid, ",".join(str(s) for s in sorted(set(stages))), dataset or "", n)

    def remove_limit(self, uid: int, tid: int, lid: int) -> None:
        self.require_host_of(uid, tid)
        if not self.db.one("SELECT 1 FROM limits WHERE id=? AND tournament_id=?", lid, tid):
            raise UserError("That limit doesn't exist (anymore).")
        self.db.run("DELETE FROM limits WHERE id=?", lid)

    def _uses(self, tid: int, team_id: int, player: str, year: int, dataset: str,
              stages: list[int] | None = None, only_done: bool = False) -> int:
        sql = ("SELECT COUNT(*) n FROM picks p JOIN matches m ON m.id=p.match_id WHERE m.tournament_id=? AND p.team_id=? "
               "AND p.player=? AND p.year=? AND p.dataset=?")
        args: list = [tid, team_id, player, year, dataset]
        if only_done:
            sql += " AND m.status='done'"
        if stages:
            sql += f" AND m.stage IN ({','.join('?' * len(stages))})"
            args += stages
        return self.db.one(sql, *args)["n"]

    def rule_block(self, m, t, team_id: int, year: int, dataset: str, player: str, what: str) -> str | None:
        """Stage/category limits and the one-category rule. None if the pick is fine."""
        for r in self.limits_of(t["id"]):
            stages = [int(x) for x in r["stages"].split(",") if x != ""]
            if r["dataset"] and r["dataset"] != dataset:
                continue
            if stages and m["stage"] not in stages:
                continue
            if self._uses(t["id"], team_id, player, year, dataset, stages) >= r["n"]:
                return f"{what} was already used {r['n']}x ({self.describe_limit(t, r).split(': ')[1]})"
        if t["categories"] == "single":
            other = self.db.one(
                "SELECT p.dataset FROM picks p JOIN matches mm ON mm.id=p.match_id WHERE mm.tournament_id=? AND "
                "p.team_id=? AND p.player=? AND p.year=? AND p.dataset!=? LIMIT 1",
                t["id"], team_id, player, year, dataset)
            if other and not self.db.one(
                    "SELECT 1 FROM shapeshifts WHERE tournament_id=? AND team_id=? AND player=? AND year=? "
                    "AND status='approved'", t["id"], team_id, player, year):
                role = self.stats.registry[other["dataset"]].get("players", other["dataset"]).lower().rstrip("s")
                return (f"{player} {year} was already used as a {role}, and here one player-year stays in one category "
                        f"(a team owner can ask the host with /shape_shift)")
        return None

    def usage_left(self, t, team_id: int, player: str, year: int, dataset: str) -> int | None:
        """Uses left today according to finished matches (None = no limit applies)."""
        cur = self.current_stage(t)
        left = None
        if t["max_year_tourn"]:
            left = t["max_year_tourn"] - self._uses(t["id"], team_id, player, year, dataset, None, True)
        for r in self.limits_of(t["id"]):
            stages = [int(x) for x in r["stages"].split(",") if x != ""]
            if (r["dataset"] and r["dataset"] != dataset) or (stages and cur not in stages):
                continue
            v = r["n"] - self._uses(t["id"], team_id, player, year, dataset, stages, True)
            left = v if left is None else min(left, v)
        return left

    # ------------------------------------------------------------ shapeshift (a player-year in several categories)
    def parse_shapeshift(self, tid: int, args: list[str]):
        """['Team','Alpha','kohli','2016'] -> (team row, squad player name, year)."""
        if len(args) < 3:
            raise UserError("Usage: /shape_shift <tournament id> <team name> <player name> <year>")
        team = None
        for k in range(len(args) - 2, 0, -1):             # the longest team name that matches wins
            want = " ".join(args[:k]).casefold()
            team = next((tm for tm in self.teams_of(tid) if tm["name"].casefold() == want), None)
            if team:
                rest = args[k:]
                break
        if not team:
            raise UserError("I couldn't find that team name in the tournament. Teams: "
                            + ", ".join(tm["name"] for tm in self.teams_of(tid)))
        if not rest[-1].isdigit():
            raise UserError("Put the year last, e.g. /shape_shift 1 Alpha kohli 2016")
        year, q = int(rest[-1]), " ".join(rest[:-1]).casefold()
        hits = [e["player"] for e in self.squad_of(team["id"]) if q and q in e["player"].casefold()]
        if len(hits) != 1:
            raise UserError(f"{'No' if not hits else 'Several'} squad players match '{q}'"
                            + (": " + ", ".join(hits) if hits else ". Check the name in /squad_details."))
        return team, hits[0], year

    def request_shapeshift(self, uid: int, tid: int, args: list[str]) -> tuple[int, str, str]:
        t = self.tournament(tid)
        if self.is_single(tid):
            raise UserError("Friendly matches have no squads.")
        if t["categories"] != "single":
            raise UserError("This tournament lets a player-year be used in any category, so there is nothing to ask for.")
        team, player, year = self.parse_shapeshift(tid, args)
        if not (self.is_team_owner(team["id"], uid) or self.is_host_of(uid, tid)):
            raise UserError("Only an owner of that team can ask for this.")
        if self.db.one("SELECT 1 FROM shapeshifts WHERE tournament_id=? AND team_id=? AND player=? AND year=? "
                       "AND status IN ('pending','approved')", tid, team["id"], player, year):
            raise UserError("That request is already pending or approved.")
        rid = self.db.run("INSERT INTO shapeshifts(tournament_id,team_id,player,year,requester_id) VALUES(?,?,?,?,?)",
                          tid, team["id"], player, year, uid)
        return rid, team["name"], f"{player} {year}"

    def resolve_shapeshift(self, uid: int, rid: int, approve: bool):
        r = self.db.one("SELECT * FROM shapeshifts WHERE id=?", rid)
        if not r:
            raise UserError("That request doesn't exist (anymore).")
        self.require_host_of(uid, r["tournament_id"])
        if r["status"] != "pending":
            raise UserError(f"That request was already {r['status']}.")
        self.db.run("UPDATE shapeshifts SET status=? WHERE id=?", "approved" if approve else "denied", rid)
        return self.db.one("SELECT * FROM shapeshifts WHERE id=?", rid)

    # ------------------------------------------------------------ tournament statistics (just for fun)
    def tournament_stats(self, tid: int, name_filter: str = "") -> list[dict]:
        """Rounds won / lost / tied by every player-season that was used at least once (finished matches only)."""
        t = self.tournament(tid)
        fmt = self.load_format(t)
        stage_round = [ri for ri, _ in fmt.stages()]
        agg: dict[tuple, dict] = {}
        rows = self.db.all(
            "SELECT p.team_id, p.stage, p.dataset, p.player, p.year, m.id mid, m.team_a FROM picks p "
            "JOIN matches m ON m.id=p.match_id WHERE m.tournament_id=? AND m.status='done'", tid)
        for r in rows:
            if r["stage"] >= len(stage_round):
                continue
            rr = self.db.one("SELECT * FROM round_results WHERE match_id=? AND round_idx=?", r["mid"], stage_round[r["stage"]])
            if not rr:
                continue
            mine, theirs = (rr["a_pts"], rr["b_pts"]) if r["team_id"] == r["team_a"] else (rr["b_pts"], rr["a_pts"])
            key = (r["team_id"], r["player"], r["year"], r["dataset"])
            a = agg.setdefault(key, dict(team=self.team(r["team_id"])["name"], player=r["player"], year=r["year"],
                                         dataset=r["dataset"], w=0, l=0, t=0))
            a["w" if mine > theirs else "l" if mine < theirs else "t"] += 1
        out = [a for a in agg.values() if name_filter.casefold() in a["player"].casefold()]
        return sorted(out, key=lambda a: (-a["w"], a["l"], a["player"], a["year"]))
