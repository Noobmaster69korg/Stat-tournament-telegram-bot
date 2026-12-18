"""Drives the real Telegram handlers with fake updates (no network)."""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram.error import BadRequest, Forbidden

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["MSG_DELAY"] = "0"

from statbot import bot
from statbot.db import DB
from statbot.service import Service
from statbot.stats import StatDB

OWNER, HOST, HOST2, ALICE, BOB, GROUP = 1, 2, 3, 11, 12, -1001


def user(uid, un):
    return NS(id=uid, username=un, full_name=un.title(), first_name=un.title())


class Harness:
    def __init__(self):
        self.svc = Service(DB(":memory:"), StatDB(), OWNER)
        self.app = bot.build_app("123456:TEST", self.svc)
        self.sent = []                                   # (chat_id, text)
        self.user_data = self.app.user_data            # same dict the real handlers use

        self.pinned = []                                 # (chat_id, message_id)
        self.fail_send = {}                              # chat_id -> exception to raise
        self.fail_pin = set()                            # chat ids where pinning is refused

        async def send_message(chat_id, text, **kw):
            if chat_id in self.fail_send:
                raise self.fail_send[chat_id]
            self.sent.append((chat_id, text))
            return NS(message_id=len(self.sent))

        async def pin_chat_message(chat_id, message_id, **kw):
            if chat_id in self.fail_pin:
                raise BadRequest("not enough rights")
            self.pinned.append((chat_id, message_id))
        self.bot = NS(send_message=send_message, pin_chat_message=pin_chat_message,
                      set_my_commands=AsyncMock(), username="TestStatBot")

    def ctx(self, uid, args=()):
        ud = self.user_data[uid]
        return NS(application=self.app, bot=self.bot, args=list(args), user_data=ud)

    def msg(self, uid, un, text="", chat_type="private", chat_id=None):
        m = NS(text=text, reply_to_message=None, reply_text=AsyncMock(), reply_photo=AsyncMock())
        chat = NS(type=chat_type, id=chat_id or uid, title="Test Group")
        return NS(effective_user=user(uid, un), effective_chat=chat, effective_message=m, message=m,
                  callback_query=None), m

    def click(self, uid, un, data):
        m = NS(reply_text=AsyncMock())
        q = NS(data=data, from_user=user(uid, un), message=m, answer=AsyncMock(), edit_message_text=AsyncMock(),
                 edit_message_reply_markup=AsyncMock())
        return NS(effective_user=q.from_user, effective_chat=NS(type="private", id=uid), effective_message=m,
                  message=m, callback_query=q), q, m

    async def cmd(self, fn, uid, un, *args, chat_type="private", chat_id=None):
        upd, m = self.msg(uid, un, chat_type=chat_type, chat_id=chat_id)
        await fn(upd, self.ctx(uid, args))
        return m.reply_text.call_args[0][0] if m.reply_text.call_args else None

    async def press(self, fn, uid, un, data):
        upd, q, m = self.click(uid, un, data)
        await fn(upd, self.ctx(uid))
        return q, m

    async def type_text(self, uid, un, text):
        upd, m = self.msg(uid, un, text)
        await bot.on_text(upd, self.ctx(uid))
        return m.reply_text.call_args[0][0] if m.reply_text.call_args else None

    async def add_player(self, uid, un, team_id, search, name):
        await self.press(bot.cb_squad, uid, un, f"sq:add:{team_id}")
        await self.type_text(uid, un, search)
        cands = self.user_data[uid]["search"]["cands"]
        await self.press(bot.cb_squad, uid, un, f"sq:pl:{cands.index(name)}")

    async def pick(self, uid, un, mid, team, svc):
        """Two taps like a real user: the player button, then a year button."""
        need = svc.next_need(mid, team)
        e = svc.eligible(mid, team)[0]
        await self.press(bot.cb_pick_player, uid, un, f"pk:{mid}:{team}:{e['id']}")
        year = svc.allowed_years(mid, team, need[2].dataset, e["player"])[0]
        await self.press(bot.cb_pick_year, uid, un, f"py:{mid}:{team}:{e['id']}:{year}")     # "are you sure?"
        await self.press(bot.cb_pick_confirm, uid, un, f"pc:{mid}:{team}:{e['id']}:{year}")  # yes


def test_whole_tournament_through_handlers():
    async def run():
        h = Harness()
        for uid, un in ((OWNER, "own"), (HOST, "host"), (HOST2, "host2"), (ALICE, "alice"), (BOB, "bob")):
            await h.cmd(bot.start, uid, un)
        assert "Only the owner creates" in await h.cmd(bot.newtournament, HOST, "host", "Nope")
        await h.cmd(bot.newtournament, OWNER, "own", "Test", "Cup")                 # asks for a format
        q, m = await h.press(bot.cb_newtournament, OWNER, "own", "nt:0")           # IPL Classic
        assert "created" in m.reply_text.call_args[0][0]

        # hosts are assigned per tournament; a host can add a co-host
        assert "not a host" in await h.cmd(bot.addhost, ALICE, "alice", "1", "@bob")
        assert "now a host" in await h.cmd(bot.addhost, OWNER, "own", "1", "@host")
        assert "now a host" in await h.cmd(bot.addhost, HOST, "host", "1", "@host2")
        assert "host2" in await h.cmd(bot.hosts, HOST, "host", "1")
        assert "no longer" in await h.cmd(bot.removehost, HOST, "host", "1", "@host2")
        await h.cmd(bot.addhost, HOST, "host", "1", "@host2")
        assert "added" in await h.cmd(bot.addteam, HOST, "host", "1", "@alice", "Alpha")
        assert "added" in await h.cmd(bot.addteam, HOST2, "host2", "1", "@bob", "Beta")   # a co-host works too
        assert "will now receive" in await h.cmd(bot.linkgroup, HOST, "host", "1", chat_type="supergroup", chat_id=GROUP)
        assert "not a host" in await h.cmd(bot.linkgroup, ALICE, "alice", "1", chat_type="supergroup", chat_id=GROUP)

        for uid, un, team, players in (
            (ALICE, "alice", 1, [("kohli", "V Kohli"), ("shubman gill", "Shubman Gill"), ("rashid khan", "Rashid Khan"),
                                 ("dwayne bravo", "DJ Bravo"), ("harshal patel", "HV Patel")]),
            (BOB, "bob", 2, [("buttler", "JC Buttler"), ("david warner", "DA Warner"), ("rohit sharma", "RG Sharma"),
                             ("yuzvendra chahal", "YS Chahal"), ("jasprit bumrah", "JJ Bumrah")]),
        ):
            for s_, n in players:
                await h.add_player(uid, un, team, s_, n)
            q, m = await h.press(bot.cb_squad, uid, un, f"sq:submit:{team}")
            assert "submitted" in q.edit_message_text.call_args[0][0]
        assert any(c in (HOST, HOST2) and "submitted its squad" in t for c, t in h.sent)   # every host is told

        await h.press(bot.cb_fixture_a, HOST2, "host2", "fa:1:1")
        q, _ = await h.press(bot.cb_fixture_b, HOST2, "host2", "fb:1:1:2")
        assert "Match 1" in q.edit_message_text.call_args[0][0]
        assert "started" in await h.cmd(bot.startmatch, HOST, "host", "1")

        svc = h.svc
        for _ in range(30):
            progressed = False
            for uid, un, team in ((ALICE, "alice", 1), (BOB, "bob", 2)):
                if svc.match(1)["status"] in ("picking", "tiebreak_picking") and svc.next_need(1, team):
                    await h.pick(uid, un, 1, team, svc)
                    progressed = True
            if not progressed:
                break
        assert svc.match(1)["status"] == "done"
        group_text = "\n".join(t for c, t in h.sent if c == GROUP)
        assert "Players sent by Alpha" in group_text and "BATTING ROUND" in group_text
        assert "Alpha" in await h.cmd(bot.table, ALICE, "alice", "1", "text")
        q, m = await h.press(bot.cb_pick_player, BOB, "bob", "pk:1:1:1")
        assert "another team owner" in m.reply_text.call_args[0][0]
    asyncio.run(run())


def test_stuck_year_limit_warns_all_hosts():
    """If year limits leave a team with nobody to pick, every host is warned and the owner is told."""
    async def run():
        h = Harness()
        svc = h.svc
        for uid, un in ((OWNER, "own"), (HOST, "host"), (HOST2, "host2"), (ALICE, "alice"), (BOB, "bob")):
            svc.upsert_user(uid, un, un)
        tid = svc.create_tournament("T", OWNER, "ipl_classic.json")
        svc.add_tournament_host(tid, HOST)
        svc.add_tournament_host(tid, HOST2)
        ta, tb = svc.add_team(tid, "A", ALICE), svc.add_team(tid, "B", BOB)
        for team in (ta, tb):
            for n in ("SE Marsh", "AB Dinda"):
                svc.add_to_squad(team, n)
            svc.set_locked(team, True)
        svc.set_setting(tid, "maxyear_tourn", "1")
        m0 = svc.create_match(tid, ta, tb)
        i = 0
        for pl in ("SE Marsh", "AB Dinda"):                 # every season of both players already used
            for ds in ("ipl_batters", "ipl_bowlers"):
                for y in svc.stats.years_for(ds, pl):
                    svc.db.run("INSERT OR IGNORE INTO picks VALUES(?,?,?,?,?,?,?)", m0, ta, 99, i, ds, pl, y)
                    i += 1
        mid = svc.create_match(tid, ta, tb)
        svc.db.run("UPDATE matches SET status='picking' WHERE id=?", mid)
        assert svc.eligible(mid, ta) == []
        await bot.send_pick_prompt(h.ctx(HOST), mid, ta)
        for host in (HOST, HOST2):
            assert any(c == host and "no eligible players" in t for c, t in h.sent)
    asyncio.run(run())


async def _single_match_round(h, svc, mid, names):
    """Both players answer prompts by typing a name, tapping the player, tapping a season."""
    for _ in range(30):
        if svc.match(mid)["status"] not in ("picking", "tiebreak_picking"):
            return
        moved = False
        for uid, un, team in ((ALICE, "alice", None), (BOB, "bob", None)):
            m = svc.match(mid)
            team = next(t for t in (m["team_a"], m["team_b"]) if svc.team(t)["owner_id"] == uid)
            need = svc.next_need(mid, team)
            if not need:
                continue
            name = names[un][need[2].dataset].pop(0)
            await h.type_text(uid, un, name)
            await h.press(bot.cb_free_player, uid, un, "sp:0")
            player = h.user_data[uid]["sm_pending"]["player"]
            year = svc.free_allowed_years(mid, team, player)[0]
            await h.press(bot.cb_free_year, uid, un, f"sy:{year}")
            await h.press(bot.cb_free_confirm, uid, un, "sx")
            moved = True
        if not moved:
            return


def test_format_builder_rounds_then_tournament_then_single_match():
    async def run():
        h = Harness()
        svc = h.svc
        for uid, un in ((OWNER, "own"), (HOST, "host"), (ALICE, "alice"), (BOB, "bob")):
            await h.cmd(bot.start, uid, un)
        assert "Only owners and hosts" in await h.cmd(bot.newformat, ALICE, "alice")
        t0 = svc.create_tournament("First", OWNER, "ipl_classic.json")
        svc.add_tournament_host(t0, HOST)

        # ---- a host builds: Round 1 = batters + bowlers combined, then two tie-break rounds ----
        await h.cmd(bot.newformat, HOST, "host")
        await h.type_text(HOST, "host", "Duel")                        # format name
        await h.type_text(HOST, "host", "Main round")                  # round name
        await h.press(bot.cb_fw, HOST, "host", "fw:ds:0")              # batters
        await h.press(bot.cb_fw, HOST, "host", "fw:pp:1")
        await h.press(bot.cb_fw, HOST, "host", "fw:tog:0")             # Runs
        await h.press(bot.cb_fw, HOST, "host", "fw:tog:2")             # Strike rate
        await h.press(bot.cb_fw, HOST, "host", "fw:cdone")
        await h.press(bot.cb_fw, HOST, "host", "fw:addcomp")           # second comparison in the SAME round
        await h.press(bot.cb_fw, HOST, "host", "fw:ds:1")              # bowlers
        await h.press(bot.cb_fw, HOST, "host", "fw:pp:2")
        await h.press(bot.cb_fw, HOST, "host", "fw:tog:0")             # Wickets
        await h.press(bot.cb_fw, HOST, "host", "fw:cdone")
        await h.press(bot.cb_fw, HOST, "host", "fw:rounddone")
        await h.press(bot.cb_fw, HOST, "host", "fw:addround")          # round 2 (only if round 1 is tied): 1 batter
        await h.type_text(HOST, "host", "Decider")                     # the host names it
        await h.press(bot.cb_fw, HOST, "host", "fw:ds:0")
        await h.press(bot.cb_fw, HOST, "host", "fw:pp:1")
        await h.press(bot.cb_fw, HOST, "host", "fw:tog:3")             # High score
        await h.press(bot.cb_fw, HOST, "host", "fw:cdone")
        await h.press(bot.cb_fw, HOST, "host", "fw:rounddone")
        await h.press(bot.cb_fw, HOST, "host", "fw:repeat")            # same again as round 3
        await h.type_text(HOST, "host", "Final decider")
        await h.press(bot.cb_fw, HOST, "host", "fw:rounddone")
        await h.press(bot.cb_fw, HOST, "host", "fw:finish")
        q, _ = await h.press(bot.cb_fw, HOST, "host", "fw:yl:2")
        assert "revealed" in q.edit_message_text.call_args[0][0]          # 3 rounds -> asks when to reveal tied rounds
        q, _ = await h.press(bot.cb_fw, HOST, "host", "fw:rv:at_end")
        assert "saved" in q.edit_message_text.call_args[0][0] and "only at the end of the match" in q.edit_message_text.call_args[0][0]
        ref = next(r for r, label in svc.list_formats(HOST) if "Duel" in label)
        fmt = svc.format_by_ref(ref)
        assert [(r.name, len(r.components)) for r in fmt.rounds] == [
            ("Main round", 2), ("Decider", 1), ("Final decider", 1)]
        assert [c.stat for c in fmt.rounds[0].components[0].criteria] == ["Runs", "SR"]
        assert fmt.rounds[0].components[1].picks_per_team == 2 and fmt.defaults["max_year_match"] == 2
        assert fmt.reveal == "at_end"
        assert [f for f in svc.list_formats(ALICE) if f[0].startswith("db:")] == []        # private to the builder
        assert any(r == ref and "by @host" in label for r, label in svc.list_formats(OWNER))   # owner can use it

        # ---- the owner makes a tournament with it ----
        await h.cmd(bot.newtournament, OWNER, "own", "Duel", "Cup")
        idx = [r for r, _ in svc.list_formats(OWNER)].index(ref)
        q, m = await h.press(bot.cb_newtournament, OWNER, "own", f"nt:{idx}")
        assert "Main round" in m.reply_text.call_args[0][0] and "only if the previous round is tied" in m.reply_text.call_args[0][0]
        assert svc.tournament(2)["format_file"] == ref

        # ---- single match with the combined-round built-in format ----
        await h.cmd(bot.match_cmd, ALICE, "alice", chat_type="supergroup", chat_id=GROUP)
        assert "Use /match inside the group" in await h.cmd(bot.match_cmd, ALICE, "alice")
        fmts = [r for r, _ in svc.list_formats(ALICE)]
        await h.press(bot.cb_sm, ALICE, "alice", f"sm:fmt:{fmts.index('ipl_combined.json')}")
        await h.press(bot.cb_sm, ALICE, "alice", "sm:open")
        posts = [t for c, t in h.sent if c == GROUP and "challenges" in t]
        assert posts and "IPL Combined Rounds" in posts[0] and "only if the previous round is tied" in posts[0]
        tid = svc.db.one("SELECT tournament_id FROM challenges")["tournament_id"]
        assert [t["id"] for t in svc.tournaments_for_host(OWNER)] == [t0, 2]     # single matches aren't tournaments

        _, m = await h.press(bot.cb_accept, ALICE, "alice", f"sj:{tid}")
        assert "can't accept your own" in m.reply_text.call_args[0][0]
        await h.press(bot.cb_accept, BOB, "bob", f"sj:{tid}")
        mid = svc.matches_of(tid)[0]["id"]
        names = {"alice": {"ipl_batters": ["kohli", "gill", "dhoni", "rahul", "kohli", "gill"],
                           "ipl_bowlers": ["bumrah", "chahal", "bumrah", "chahal"]},
                 "bob": {"ipl_batters": ["buttler", "warner", "rohit sharma", "pant", "buttler", "warner"],
                         "ipl_bowlers": ["bravo", "harshal patel", "bravo", "harshal patel"]}}
        await _single_match_round(h, svc, mid, names)
        assert svc.match(mid)["status"] == "done"
        group_text = "\n".join(t for c, t in h.sent if c == GROUP)
        assert "Players sent by Alice" in group_text and "MAIN ROUND" in group_text
        assert "🔹 Batters" in group_text and "🔹 Bowlers" in group_text
        assert svc.challenge(tid)["status"] == "done"
    asyncio.run(run())


def test_invited_only_and_cancel():
    async def run():
        h = Harness()
        svc = h.svc
        for uid, un in ((OWNER, "own"), (ALICE, "alice"), (BOB, "bob"), (13, "carol")):
            await h.cmd(bot.start, uid, un)
        await h.cmd(bot.match_cmd, ALICE, "alice", chat_type="supergroup", chat_id=GROUP)
        await h.press(bot.cb_sm, ALICE, "alice", "sm:fmt:0")
        await h.press(bot.cb_sm, ALICE, "alice", "sm:inv")
        reply = await h.type_text(ALICE, "alice", "@nobodyhere")
        assert "don't know" in reply
        await h.type_text(ALICE, "alice", "@bob")
        tid = svc.db.one("SELECT tournament_id FROM challenges")["tournament_id"]
        _, m = await h.press(bot.cb_accept, 13, "carol", f"sj:{tid}")
        assert "is for @bob" in m.reply_text.call_args[0][0]
        await h.press(bot.cb_cancel_challenge, ALICE, "alice", f"sc:{tid}")
        _, m = await h.press(bot.cb_accept, BOB, "bob", f"sj:{tid}")
        assert "no longer open" in m.reply_text.call_args[0][0]
    asyncio.run(run())


# ---------------------------------------------------------------- new in v7
def _buttons(q):
    """Flat list of (text, callback_data) from the last keyboard the bot put on a message."""
    kb = q.edit_message_text.call_args.kwargs["reply_markup"]
    return [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]


def test_builder_undo_discard_delete_cancel():
    async def run():
        h = Harness()
        svc = h.svc
        for uid, un in ((OWNER, "own"), (HOST, "host")):
            await h.cmd(bot.start, uid, un)
        t = svc.create_tournament("T", OWNER, "ipl_classic.json")
        svc.add_tournament_host(t, HOST)
        P = lambda data: h.press(bot.cb_fw, HOST, "host", data)

        await h.cmd(bot.newformat, HOST, "host")
        await h.type_text(HOST, "host", "Messy")
        await h.type_text(HOST, "host", "Round A")
        # comparison 1: go back from the stats screen, then discard it altogether
        await P("fw:ds:0"); await P("fw:pp:2"); await P("fw:tog:0")
        q, _ = await P("fw:sback")                                   # back to 'how many players'
        assert "how many players" in q.edit_message_text.call_args[0][0]
        await P("fw:pp:1"); await P("fw:cdiscard")                   # nothing left -> asks for the round name again? no: round discarded
        assert h.user_data[HOST]["fb"]["cur_round"] is None and h.user_data[HOST]["fb"]["rounds"] == []
        # build Round A properly: batters + bowlers, then undo the bowlers
        await h.type_text(HOST, "host", "Round A")
        await P("fw:ds:0"); await P("fw:pp:1"); await P("fw:tog:0"); await P("fw:cdone")
        await P("fw:addcomp"); await P("fw:ds:1"); await P("fw:pp:1"); await P("fw:tog:0"); await P("fw:cdone")
        fb = h.user_data[HOST]["fb"]
        assert len(fb["cur_round"]["components"]) == 2
        q, _ = await P("fw:undocomp")                                # undo the bowlers
        assert len(fb["cur_round"]["components"]) == 1 and "Batters" in q.edit_message_text.call_args[0][0]
        await P("fw:rounddone")
        # add a second normal round and a tie-break round, then delete / undo
        await P("fw:addround")
        await h.type_text(HOST, "host", "Round B")
        await P("fw:ds:0"); await P("fw:pp:1"); await P("fw:tog:1"); await P("fw:cdone"); await P("fw:rounddone")
        await P("fw:addround"); await h.type_text(HOST, "host", "Decider")
        await P("fw:ds:0"); await P("fw:pp:1"); await P("fw:tog:0"); await P("fw:cdone"); await P("fw:rounddone")
        assert [r["name"] for r in fb["rounds"]] == ["Round A", "Round B", "Decider"]
        await P("fw:undoround")                                      # removes the tie-break round
        assert [r["name"] for r in fb["rounds"]] == ["Round A", "Round B"]
        q, _ = await P("fw:delround")
        assert ("🗑 1. Round A", "fw:del:0") in _buttons(q)
        await P("fw:del:0")                                          # delete the first round
        assert [r["name"] for r in fb["rounds"]] == ["Round B"]
        q, _ = await P("fw:cancel")
        assert "fb" not in h.user_data[HOST] and "Cancelled" in q.edit_message_text.call_args[0][0]
        assert [f for f in svc.list_formats(HOST) if f[0].startswith("db:")] == []       # nothing was saved
    asyncio.run(run())


def test_blocked_seasons_are_shown_with_a_reason_and_roles_are_separate():
    async def run():
        h = Harness()
        svc = h.svc
        for uid, un in ((ALICE, "alice"), (BOB, "bob")):
            await h.cmd(bot.start, uid, un)
        spec = {"name": "Mix", "defaults": {"max_year_match": 1}, "rounds": [{"name": "R", "components": [
            {"name": "Batters", "dataset": "ipl_batters", "picks_per_team": 2,
             "criteria": [{"stat": "Runs", "label": "Runs", "better": "high", "decimals": 0}]},
            {"name": "Bowlers", "dataset": "ipl_bowlers", "picks_per_team": 1,
             "criteria": [{"stat": "Wkts", "label": "Wickets", "better": "high", "decimals": 0}]}]}]}
        tid = svc.create_challenge(ALICE, GROUP, "G", svc.save_format(ALICE, spec), None)
        mid = svc.accept_challenge(tid, BOB)
        a = svc.match(mid)["team_a"]
        await bot.send_free_prompt(h.ctx(ALICE), mid, a)

        async def choose(name):
            await h.type_text(ALICE, "alice", name)
            idx = h.user_data[ALICE]["sm_cands"]["cands"].index(name)
            q, _ = await h.press(bot.cb_free_player, ALICE, "alice", f"sp:{idx}")
            return [t for t, _ in _buttons(q)]

        await choose("V Kohli")
        await h.press(bot.cb_free_year, ALICE, "alice", "sy:2026")
        await h.press(bot.cb_free_confirm, ALICE, "alice", "sx")           # batter 1: Kohli 2026
        labels = await choose("SP Narine")                                    # batter 2: another player, same year is fine
        assert "2026" in labels and not any(l.startswith("🚫") for l in labels)
        await h.press(bot.cb_free_year, ALICE, "alice", "sy:2024")
        await h.press(bot.cb_free_confirm, ALICE, "alice", "sx")
        # the bowling comparison: Narine 2024 as a BOWLER is a different thing from his batting 2024, so it is open
        labels = await choose("SP Narine")
        assert "2024" in labels and not any(l.startswith("🚫") for l in labels)
        await h.press(bot.cb_free_year, ALICE, "alice", "sy:2024")
        await h.press(bot.cb_free_confirm, ALICE, "alice", "sx")
        assert svc.next_need(mid, a) is None

        # a second match: picking the SAME batter-season twice is the one thing that is blocked
        tid2 = svc.create_challenge(ALICE, GROUP, "G", svc.save_format(ALICE, spec), None)
        mid2 = svc.accept_challenge(tid2, BOB)
        a2 = svc.match(mid2)["team_a"]
        await bot.send_free_prompt(h.ctx(ALICE), mid2, a2)
        await choose("V Kohli")
        await h.press(bot.cb_free_year, ALICE, "alice", "sy:2026")
        await h.press(bot.cb_free_confirm, ALICE, "alice", "sx")
        labels = await choose("V Kohli")                                      # Kohli again as the 2nd batter
        assert "🚫2026" in labels and "2025" in labels
        _, m = await h.press(bot.cb_year_blocked, ALICE, "alice", f"yn:{mid2}:{a2}:2026")
        assert "V Kohli 2026 as a batter was already used 1x in this match" in m.reply_text.call_args[0][0]
    asyncio.run(run())


def test_myformats_delete_flow():
    async def run():
        h = Harness()
        svc = h.svc
        await h.cmd(bot.start, ALICE, "alice")
        ref = svc.save_format(ALICE, {"name": "Mine", "defaults": {"max_year_match": 1}, "rounds": [
            {"name": "R", "when": "always", "components": [{"name": "Batters", "dataset": "ipl_batters",
             "picks_per_team": 1, "criteria": [{"stat": "Runs", "label": "Runs", "better": "high", "decimals": 0}]}]}]})
        assert await h.cmd(bot.myformats, ALICE, "alice") == "Your saved formats (tap one to delete it):"
        q, _ = await h.press(bot.cb_format_delete, ALICE, "alice", f"fd:{ref}")
        assert "Deleted 'Mine'" in q.edit_message_text.call_args[0][0]
        assert "haven't built any" in await h.cmd(bot.myformats, ALICE, "alice")
    asyncio.run(run())


def test_owner_deletes_a_builtin_format_via_buttons():
    async def run():
        h = Harness()
        await h.cmd(bot.start, OWNER, "own")
        await h.cmd(bot.myformats, OWNER, "own")
        q, _ = await h.press(bot.cb_format_delete, OWNER, "own", "fd:ipl_classic.json")
        assert "Deleted" in q.edit_message_text.call_args[0][0]
        assert "ipl_classic.json" not in [r for r, _ in h.svc.list_formats(OWNER)]
    asyncio.run(run())


def test_dataset_picker_is_two_steps_and_year_screen_shows_stats():
    async def run():
        h = Harness()
        svc = h.svc
        for uid, un in ((OWNER, "own"), (HOST, "host")):
            await h.cmd(bot.start, uid, un)
        P = lambda data: h.press(bot.cb_fw, HOST, "host", data)
        t = svc.create_tournament("T", OWNER, "ipl_classic.json")
        svc.add_tournament_host(t, HOST)
        await h.cmd(bot.newformat, HOST, "host")
        await h.type_text(HOST, "host", "Tests")
        await h.type_text(HOST, "host", "Main")
        # step 1: competitions
        await P("fw:grpback")                                              # harmless when already on step 1
        groups = [g for g, _ in svc.dataset_groups()]
        q, _ = await P(f"fw:grp:{groups.index('Test')}")
        labels = [t for t, _ in _buttons(q)]
        assert "Test Batting (per year)" in labels and "Test All-rounders (per year)" in labels
        assert not any(l.startswith("ODI") or l.startswith("IPL") for l in labels)    # only the Test datasets
        assert "⬅️ Back" in labels
        q, _ = await P("fw:grpback")
        assert [t for t, _ in _buttons(q)][:3] == ["IPL", "Test", "ODI"]
        await P(f"fw:grp:{groups.index('Test')}")
        ds = svc.stats.datasets().index("test_batting")
        await P(f"fw:ds:{ds}"); await P("fw:pp:1")
        q, _ = await P("fw:tog:0")                                         # Runs
        await P("fw:tog:1")                                                # Average
        await P("fw:cdone"); await P("fw:rounddone")
        q, _ = await P("fw:finish")
        q, _ = await P("fw:yl:1")                                          # one round -> saved
        assert "saved" in q.edit_message_text.call_args[0][0]

        # play it as a /match: the season screen shows Runs | Average for each year
        ref = [r for r, n in svc.list_formats(HOST) if "Tests" in n][0]
        for uid, un in ((ALICE, "alice"), (BOB, "bob")):
            await h.cmd(bot.start, uid, un)
        tid = svc.create_challenge(ALICE, GROUP, "G", ref, None)
        mid = svc.accept_challenge(tid, BOB)
        a = svc.match(mid)["team_a"]
        await bot.send_free_prompt(h.ctx(ALICE), mid, a)
        await h.type_text(ALICE, "alice", "V Kohli")
        idx = h.user_data[ALICE]["sm_cands"]["cands"].index("V Kohli")
        q, _ = await h.press(bot.cb_free_player, ALICE, "alice", f"sp:{idx}")
        text = q.edit_message_text.call_args[0][0]
        assert "Season: Runs | Average" in text and "2023: 671 | 55.91" in text
        assert "Strike" not in text and "Hundreds" not in text
    asyncio.run(run())


def test_broadcast_owner_only_preview_cancel_and_send():
    async def run():
        h = Harness()
        for uid, un in ((OWNER, "own"), (ALICE, "alice"), (BOB, "bob")):
            await h.cmd(bot.start, uid, un)
        await h.cmd(bot.start, ALICE, "alice", chat_type="supergroup", chat_id=-100501)   # group becomes known
        await h.cmd(bot.start, BOB, "bob", chat_type="supergroup", chat_id=-100502)
        h.fail_pin.add(-100502)                                    # bot isn't admin there

        assert "Only the owner" in await h.cmd(bot.announce_cmd, ALICE, "alice", "hi")
        assert "private chat" in await h.cmd(bot.announce_cmd, OWNER, "own", "hi", chat_type="supergroup", chat_id=-100501)

        # no text -> usage
        upd, m = h.msg(OWNER, "own", "/broadcast")
        await bot.announce_cmd(upd, h.ctx(OWNER))
        assert "Usage" in m.reply_text.call_args[0][0]

        # preview, then cancel: nothing is sent
        upd, m = h.msg(OWNER, "own", "/broadcast Big news\nsecond line")
        await bot.announce_cmd(upd, h.ctx(OWNER))
        assert "Big news\nsecond line" in m.reply_text.call_args[0][0]
        before = len(h.sent)
        q, _ = await h.press(bot.cb_broadcast, OWNER, "own", "bc:no")
        assert "Cancelled" in q.edit_message_text.call_args[0][0] and len(h.sent) == before

        # a non-owner can't press the button either
        upd, m = h.msg(OWNER, "own", "/broadcast Big news")
        await bot.announce_cmd(upd, h.ctx(OWNER))
        await h.press(bot.cb_broadcast, ALICE, "alice", "bc:go")
        assert not any("Announcement" in t for _, t in h.sent)

        # send for real; Bob has blocked the bot
        h.fail_send[BOB] = Forbidden("blocked")
        await h.press(bot.cb_broadcast, OWNER, "own", "bc:go")
        for t in list(h.app.bot_data.get("tasks", ())):
            await t
        texts = {c: t for c, t in h.sent if "Announcement" in t}
        assert -100501 in texts and -100502 in texts and ALICE in texts and BOB not in texts
        assert "Big news" in texts[-100501]
        assert [c for c, _ in h.pinned] == [-100501]               # pinned only where allowed
        summary = [t for c, t in h.sent if c == OWNER and "Announcement sent" in t][0]
        assert "pinned in 1" in summary and "Pin messages" in summary and "1 could not be reached" in summary
        assert h.svc.db.one("SELECT dm_ok FROM users WHERE id=?", BOB)["dm_ok"] == 0
    asyncio.run(run())


def test_available_formats_is_public_and_only_lists_permanent_ones():
    async def run():
        h = Harness()
        for uid, un in ((OWNER, "own"), (ALICE, "alice")):
            await h.cmd(bot.start, uid, un)
        spec = {"name": "Owner Cup", "rounds": [{"name": "R1", "components": [
            {"name": "Bat", "dataset": "ipl_batters", "picks_per_team": 1, "criteria": [{"stat": "Runs", "label": "Runs", "better": "high"}]}]}]}
        h.svc.save_format(OWNER, spec)
        h.svc.save_format(ALICE, {**spec, "name": "Alice Cup"})
        out = await h.cmd(bot.availableformats, ALICE, "alice")
        assert "Owner Cup" in out and "IPL" in out
        assert "Alice Cup" not in out
    asyncio.run(run())


def test_squaddetails_and_delete_commands_through_handlers():
    async def run():
        h = Harness()
        for uid, un in ((OWNER, "own"), (HOST, "host"), (ALICE, "alice"), (BOB, "bob")):
            await h.cmd(bot.start, uid, un)
        await h.cmd(bot.newtournament, OWNER, "own", "Test", "Cup")
        await h.press(bot.cb_newtournament, OWNER, "own", "nt:0")
        await h.cmd(bot.addhost, OWNER, "own", "1", "@host")
        await h.cmd(bot.addteam, HOST, "host", "1", "@alice", "Team", "Alpha")
        await h.cmd(bot.addteam, HOST, "host", "1", "@bob", "Beta")
        await h.cmd(bot.linkgroup, HOST, "host", "1", chat_type="supergroup", chat_id=GROUP)
        await h.add_player(ALICE, "alice", 1, "kohli", "V Kohli")

        # strikethrough helper and the squad text
        assert bot.strike("ab") == "a̶b̶"
        out = await h.cmd(bot.squaddetails, BOB, "bob", "1", "team", "alpha", chat_type="supergroup", chat_id=GROUP)
        assert "V Kohli" in out and "Team owner" in out and "Years used" in out and "alice" in out.lower()
        assert "linked" in await h.cmd(bot.squaddetails, BOB, "bob", "1", "Team", "Alpha",
                                       chat_type="supergroup", chat_id=-999)      # a group that isn't linked
        assert "linked" in await h.cmd(bot.squaddetails, 99, "stranger", "1", "Beta")  # a stranger in DM
        assert "Teams:" in await h.cmd(bot.squaddetails, ALICE, "alice", "1", "Zeta")

        # exhausted years are struck out
        h.svc.set_setting(1, "maxyear_tourn", "1")
        mid = h.svc.create_match(1, 1, 2)
        h.svc.db.run("UPDATE matches SET status='done' WHERE id=?", mid)
        h.svc.db.run("INSERT INTO picks(match_id,team_id,stage,slot,dataset,player,year) VALUES(?,?,?,?,?,?,?)",
                     mid, 1, 0, 0, "ipl_batters", "V Kohli", 2016)
        out = await h.cmd(bot.squaddetails, ALICE, "alice", "1", "Team", "Alpha")
        assert "exhausted" in out and bot.strike("V Kohli 2016 (") in out

        # deletions: owner only, confirmation first
        assert "Only the owner" in await h.cmd(bot.deletetournament, HOST, "host", "1")
        assert "permanently" in await h.cmd(bot.deletetournament, OWNER, "own", "1")
        q, _ = await h.press(bot.cb_confirm_delete, OWNER, "own", "dx:no")
        assert "nothing was deleted" in q.edit_message_text.call_args[0][0] and h.svc.tournament(1)
        assert "Remove team" in await h.cmd(bot.removeteam, HOST, "host", "2")
        q, _ = await h.press(bot.cb_confirm_delete, OWNER, "own", "dx:tm:2")
        assert "removed" in q.edit_message_text.call_args[0][0]
        assert any(c == BOB and "was removed" in t for c, t in h.sent)
        assert "now belongs only to" in await h.cmd(bot.changeowner, HOST, "host", "1", "@bob")
        q, _ = await h.press(bot.cb_confirm_delete, OWNER, "own", "dx:t:1")
        assert "deleted" in q.edit_message_text.call_args[0][0]
        try:
            h.svc.tournament(1)
            assert False, "tournament should be gone"
        except Exception as e:
            assert "No tournament" in str(e)
    asyncio.run(run())


def test_coowner_commands_and_make_permanent_button():
    async def run():
        h = Harness()
        for uid, un in ((OWNER, "own"), (HOST, "host"), (ALICE, "alice"), (BOB, "bob")):
            await h.cmd(bot.start, uid, un)
        await h.cmd(bot.newtournament, OWNER, "own", "Cup")
        await h.press(bot.cb_newtournament, OWNER, "own", "nt:0")
        await h.cmd(bot.addhost, OWNER, "own", "1", "@host")
        out = await h.cmd(bot.addteam, HOST, "host", "1", "@alice", "@bob", "Team", "Alpha")
        assert "owners: " in out and "alice" in out and "bob" in out
        assert [t["name"] for t in h.svc.teams_owned_by(BOB)] == ["Team Alpha"]
        assert any(c == BOB and "co-owner" in t or c == BOB and "owner of" in t for c, t in h.sent)
        # both co-owners may use the squad buttons; a stranger may not
        await h.add_player(BOB, "bob", 1, "kohli", "V Kohli")
        assert "no longer owns" in await h.cmd(bot.removeowner, HOST, "host", "1", "@bob")
        assert "at least one owner" in await h.cmd(bot.removeowner, HOST, "host", "1", "@alice")
        assert "co-owner" in await h.cmd(bot.addowner, HOST, "host", "1", "@bob")

        # make permanent
        ref = h.svc.save_format(ALICE, {"name": "Alice Cup", "rounds": [{"name": "R", "components": [
            {"name": "Bat", "dataset": "ipl_batters", "picks_per_team": 1,
             "criteria": [{"stat": "Runs", "label": "Runs", "better": "high", "decimals": 0}]}]}]})
        upd, m = h.msg(OWNER, "own")
        await bot.myformats(upd, h.ctx(OWNER))
        data = [b.callback_data for row in m.reply_text.call_args[1]["reply_markup"].inline_keyboard for b in row]
        assert f"fp:{ref}" in data
        q, _ = await h.press(bot.cb_format_permanent, OWNER, "own", f"fp:{ref}")
        assert "now permanent" in q.edit_message_text.call_args[0][0]
        assert any(c == ALICE and "permanent" in t for c, t in h.sent)
        out = await h.cmd(bot.availableformats, BOB, "bob")
        assert "Alice Cup" in out
    asyncio.run(run())


def _keyboard_data(m):
    kb = m.reply_text.call_args[1]["reply_markup"]
    return [b.callback_data for row in kb.inline_keyboard for b in row]


def test_help_has_four_buttons_and_each_shows_only_its_commands():
    async def run():
        h = Harness()
        await h.cmd(bot.start, ALICE, "alice")
        upd, m = h.msg(ALICE, "alice")
        await bot.help_cmd(upd, h.ctx(ALICE))
        assert m.reply_text.call_args[0][0] == bot.HELP_MENU
        assert _keyboard_data(m) == ["hp:ev", "hp:to", "hp:ho", "hp:ow"]
        for key, must, must_not in (("ev", "/available_formats", "/broadcast"), ("to", "/squad", "/match "),
                                    ("ho", "/tournament_format", "/broadcast"), ("ow", "/broadcast", "/squad -")):
            q, _ = await h.press(bot.cb_help, ALICE, "alice", f"hp:{key}")
            text = q.edit_message_text.call_args[0][0]
            assert must in text and must_not not in text and len(text) < 4000
        q, _ = await h.press(bot.cb_help, ALICE, "alice", "hp:menu")
        assert q.edit_message_text.call_args[0][0] == bot.HELP_MENU
    asyncio.run(run())


def test_tournament_structure_commands_through_handlers():
    async def run():
        h = Harness()
        for uid, un in ((OWNER, "own"), (HOST, "host"), (ALICE, "alice"), (BOB, "bob")):
            await h.cmd(bot.start, uid, un)
        out = await h.cmd(bot.available_tournament_formats, ALICE, "alice")
        assert "Single Round Robin + IPL Playoffs" in out or "Free fixtures" in out
        await h.cmd(bot.newtournament, OWNER, "own", "Cup")
        await h.press(bot.cb_newtournament, OWNER, "own", "nt:0")
        await h.cmd(bot.addhost, OWNER, "own", "1", "@host")
        assert "not a host" in await h.cmd(bot.tournamentformat, ALICE, "alice", "1")

        # build my own: single round robin (top 4) + IPL playoffs
        upd, m = h.msg(HOST, "host")
        await bot.tournamentformat(upd, h.ctx(HOST, ["1"]))
        assert "tf:build:1" in _keyboard_data(m)
        await h.press(bot.cb_tf, HOST, "host", "tf:build:1")
        await h.press(bot.cb_tb, HOST, "host", "tb:type:rr1")
        await h.press(bot.cb_tb, HOST, "host", "tb:q:4")
        q, _ = await h.press(bot.cb_tb, HOST, "host", "tb:type:ipl")
        assert "Type a name" in q.edit_message_text.call_args[0][0]
        await h.type_text(HOST, "host", "Mini League")
        t = h.svc.tournament(1)
        assert h.svc.tspec(t)["name"] == "Mini League" and h.svc.tspec(t)["stages"][1]["type"] == "ipl"
        assert t["tformat"].startswith("db:")

        # a bad build is explained and can be redone
        await h.press(bot.cb_tf, HOST, "host", "tf:build:1")
        await h.press(bot.cb_tb, HOST, "host", "tb:type:rr1")
        await h.press(bot.cb_tb, HOST, "host", "tb:q:3")
        q, _ = await h.press(bot.cb_tb, HOST, "host", "tb:type:ipl")
        assert "needs exactly 4" in q.edit_message_text.call_args_list[-2][0][0]
        await h.press(bot.cb_tb, HOST, "host", "tb:cancel")

        # pick a built-in, add teams, link a group, start
        upd, m = h.msg(HOST, "host")
        await bot.tournamentformat(upd, h.ctx(HOST, ["1"]))
        names = [b.text for row in m.reply_text.call_args[1]["reply_markup"].inline_keyboard for b in row]
        i = names.index("Single Round Robin + IPL Playoffs") - 1
        q, _ = await h.press(bot.cb_tf, HOST, "host", f"tf:set:1:{i}")
        assert "now uses" in q.edit_message_text.call_args[0][0]
        await h.cmd(bot.linkgroup, HOST, "host", "1", chat_type="supergroup", chat_id=GROUP)
        for n in range(5):
            await h.cmd(bot.addteam, HOST, "host", "1", "@alice", f"Team{n}")
        await h.cmd(bot.starttournament, HOST, "host", "1")
        assert any(c == GROUP and "Stage 1" in t and "begins" in t for c, t in h.sent)
        assert len(h.svc.matches_of(1)) == 10
        assert "[Single Round Robin]" in await h.cmd(bot.matches, ALICE, "alice", "1")
        out = await h.cmd(bot.table, ALICE, "alice", "1", "text")
        assert "Def" in out and "NRR" in out and "Single Round Robin" in out
        assert "Stage 1" in await h.cmd(bot.table, ALICE, "alice", "1", "1", "text")
        assert "stages 1 to 2" in await h.cmd(bot.table, ALICE, "alice", "1", "5", "text")

        # host tools
        assert "will go through" in await h.cmd(bot.promote, HOST, "host", "1", "5")
        await h.cmd(bot.disqualify, HOST, "host", "1", "1")
        assert any(c == GROUP and "disqualified" in t for c, t in h.sent)
        assert "back in" in await h.cmd(bot.reinstate, HOST, "host", "1", "1")
        assert "not a host" in await h.cmd(bot.promote, ALICE, "alice", "1", "5")
    asyncio.run(run())


def test_limits_wizard_shapeshift_and_stats_commands():
    async def run():
        h = Harness()
        for uid, un in ((OWNER, "own"), (HOST, "host"), (ALICE, "alice")):
            await h.cmd(bot.start, uid, un)
        await h.cmd(bot.newtournament, OWNER, "own", "Cup")
        await h.press(bot.cb_newtournament, OWNER, "own", "nt:0")
        await h.cmd(bot.addhost, OWNER, "own", "1", "@host")
        await h.cmd(bot.addteam, HOST, "host", "1", "@alice", "Alpha")
        # free mode has one stage, so the wizard skips the stage question
        await h.press(bot.cb_limits, HOST, "host", "lm:new:1")
        q, _ = await h.press(bot.cb_limits, HOST, "host", "lm:cat:1:0")
        assert "How many times" in q.edit_message_text.call_args[0][0]
        q, _ = await h.press(bot.cb_limits, HOST, "host", "lm:n:1:2")
        assert "Limit added" in q.edit_message_text.call_args[0][0]
        assert len(h.svc.limits_of(1)) == 1
        q, _ = await h.press(bot.cb_limits, HOST, "host", f"lm:del:1:{h.svc.limits_of(1)[0]['id']}")
        assert "removed" in q.edit_message_text.call_args[0][0] and not h.svc.limits_of(1)
        assert "priority = pts,deficit,nrr" in await h.cmd(bot.settings, HOST, "host", "1")
        assert "priority = nrr,pts,deficit" in await h.cmd(bot.settings, HOST, "host", "1", "priority", "nrr,", "pts,", "deficit")

        # shapeshift
        await h.cmd(bot.settings, HOST, "host", "1", "categories", "single")
        await h.add_player(ALICE, "alice", 1, "kohli", "V Kohli")
        assert "Request sent" in await h.cmd(bot.shapeshift, ALICE, "alice", "1", "Alpha", "kohli", "2016")
        host_msgs = [t for c, t in h.sent if c == HOST and "more than one category" in t]
        assert host_msgs
        rid = h.svc.db.one("SELECT id FROM shapeshifts")["id"]
        q, _ = await h.press(bot.cb_shapeshift, HOST, "host", f"ss:ok:{rid}")
        assert "allowed" in q.edit_message_text.call_args[0][0]
        assert any(c == ALICE and "allowed" in t for c, t in h.sent)

        # stats
        assert "No player-year" in await h.cmd(bot.tournamentstats, ALICE, "alice", "1")
    asyncio.run(run())


def test_tournament_format_builder_started_in_a_group_continues_in_dm():
    async def run():
        h = Harness()
        for uid, un in ((OWNER, "own"), (HOST, "host")):
            await h.cmd(bot.start, uid, un)
        await h.cmd(bot.newtournament, OWNER, "own", "Cup")
        await h.press(bot.cb_newtournament, OWNER, "own", "nt:0")
        await h.cmd(bot.addhost, OWNER, "own", "1", "@host")
        upd, q, m = h.click(HOST, "host", "tf:build:1")
        upd.effective_chat = NS(type="supergroup", id=GROUP)
        sent_before = len(h.sent)
        await bot.cb_tf(upd, h.ctx(HOST))
        assert "private message" in q.edit_message_text.call_args[0][0]
        assert h.sent[-1][0] == HOST and "what kind of stage" in h.sent[-1][1] and len(h.sent) == sent_before + 1
        assert h.user_data[HOST]["tb"]["tid"] == 1
    asyncio.run(run())


def test_table_command_sends_a_png_picture():
    async def run():
        h = Harness()
        for uid, un in ((OWNER, "own"), (HOST, "host"), (ALICE, "alice")):
            await h.cmd(bot.start, uid, un)
        await h.cmd(bot.newtournament, OWNER, "own", "Cup")
        await h.press(bot.cb_newtournament, OWNER, "own", "nt:0")
        await h.cmd(bot.addhost, OWNER, "own", "1", "@host")
        for n in range(3):
            await h.cmd(bot.addteam, HOST, "host", "1", "@alice", f"Team{n}")
        upd, m = h.msg(ALICE, "alice")
        await bot.table(upd, h.ctx(ALICE, ["1"]))
        kw = m.reply_photo.call_args[1]
        assert kw["photo"].read(8) == b"\x89PNG\r\n\x1a\n" and "Cup" in kw["caption"]
        assert not m.reply_text.called
        await bot.table(upd, h.ctx(ALICE, ["1", "text"]))
        assert "Team0" in m.reply_text.call_args[0][0]
    asyncio.run(run())


def test_stopmatch_setresult_and_parallel_matches_for_one_team():
    async def run():
        h = Harness()
        svc = h.svc
        for uid, un in ((OWNER, "own"), (HOST, "host"), (ALICE, "alice"), (BOB, "bob")):
            await h.cmd(bot.start, uid, un)
        tid = svc.create_tournament("T", OWNER, "ipl_classic.json")
        svc.add_tournament_host(tid, HOST)
        svc.set_setting(tid, "maxyear_match", "0")
        ta, tb, tc = svc.add_team(tid, "Alpha", ALICE), svc.add_team(tid, "Beta", BOB), svc.add_team(tid, "Gamma", BOB)
        for team in (ta, tb, tc):
            for n in ("V Kohli", "Shubman Gill", "Rashid Khan", "DJ Bravo", "HV Patel"):
                svc.add_to_squad(team, n)
            svc.set_locked(team, True)
        m1, m2 = svc.create_match(tid, ta, tb), svc.create_match(tid, ta, tc)    # Alpha plays two matches at once
        await h.cmd(bot.startmatch, HOST, "host", str(m1))
        await h.cmd(bot.startmatch, HOST, "host", str(m2))
        assert svc.match(m1)["status"] == svc.match(m2)["status"] == "picking"

        sid = svc.squad_of(ta)[0]["id"]
        yr = lambda mid: next(y for y, why in svc.year_options(mid, ta, "ipl_batters", "V Kohli") if why is None)  # noqa: E731
        await h.press(bot.cb_pick_player, ALICE, "alice", f"pk:{m1}:{ta}:{sid}")      # start a pick in match 1,
        await h.press(bot.cb_pick_player, ALICE, "alice", f"pk:{m2}:{ta}:{sid}")      # then one in match 2,
        q, _ = await h.press(bot.cb_pick_year, ALICE, "alice", f"py:{m1}:{ta}:{sid}:{yr(m1)}")   # "are you sure?"
        assert "Send " in q.edit_message_text.call_args[0][0] and "Match %d" % m1 in q.edit_message_text.call_args[0][0]
        q, _ = await h.press(bot.cb_pick_confirm, ALICE, "alice", f"pc:{m1}:{ta}:{sid}:{yr(m1)}")   # and finish match 1
        assert "Locked in" in q.edit_message_text.call_args[0][0]                      # no false "co-owner" error

        # stop match 1: its picks go, stale buttons say so
        assert "Stop match" in await h.cmd(bot.stopmatch, HOST, "host", str(m1))
        assert "not a host" in await h.cmd(bot.stopmatch, BOB, "bob", str(m1))
        q, _ = await h.press(bot.cb_confirm_delete, HOST, "host", f"dx:sm:{m1}")
        assert "stopped and reset" in q.edit_message_text.call_args[0][0]
        assert svc.match(m1)["status"] == "scheduled" and svc.match(m2)["status"] == "picking"
        assert any(c == ALICE and "stopped match" in t for c, t in h.sent)
        _, m = await h.press(bot.cb_pick_year, ALICE, "alice", f"py:{m1}:{ta}:{sid}:{yr(m2)}")
        assert "isn't taking picks" in m.reply_text.call_args[0][0]
        assert "isn't finished" in await h.cmd(bot.setresult, HOST, "host", str(m2), str(ta))

        # correct a finished match
        svc.db.run("UPDATE matches SET status='done', winner_id=?, a_pts=3, b_pts=1, n_rounds=3, dec_round=1 WHERE id=?", ta, m2)
        assert "corrected" in await h.cmd(bot.setresult, HOST, "host", str(m2), str(tc))
        assert svc.match(m2)["winner_id"] == tc
        await h.cmd(bot.setresult, HOST, "host", str(m2), "tie")
        assert svc.match(m2)["winner_id"] is None
    asyncio.run(run())


def test_table_picture_handles_groups_long_names_dq_and_a_broken_logo(tmp_path, monkeypatch):
    from statbot import tableimg
    bad = tmp_path / "logo.png"
    bad.write_bytes(b"not a picture")
    monkeypatch.setattr(tableimg, "LOGO", bad)                                # a broken logo must not break the table

    def row(n, dq=0):
        return dict(team=n, dq=dq, p=3, w=2, l=1, t=0, pts=4, deficit=2, nrr=-3)
    data = dict(tournament="A Very Long Tournament Name For A Cup", stage="Stage 1: Group Stage",
                subtitle="Ranked by Points > Deficit > NRR", champion="Alpha",
                groups=[("Group A", [row("Alpha"), row("Team with an extremely long name that must shrink to fit", 1)], 1),
                        ("Group B", [row("Beta")], 1)])
    png = tableimg.render_tables(data)
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 5000


def test_statscheck_menu_and_table():
    async def run():
        h = Harness()
        r = await h.cmd(bot.statscheck, ALICE, "alice", "kohli")
        assert "Which" in r
        q, _ = await h.press(bot.cb_statscheck, ALICE, "alice", "ck:p:0")
        assert "format" in q.edit_message_text.call_args[0][0]
        ds = h.user_data[ALICE]["ck"]["ds"]
        assert ds
        q, _ = await h.press(bot.cb_statscheck, ALICE, "alice", "ck:d:0")
        out = q.edit_message_text.call_args[0][0]
        assert "<pre>" in out and "Total" in out and "Year" in out

    asyncio.run(run())


def test_ongoing_tournaments_lists_hosts_without_owner():
    async def run():
        h = Harness()
        svc = h.svc
        for uid, un in ((OWNER, "own"), (HOST, "host")):
            svc.upsert_user(uid, un, un)
        tid = svc.create_tournament("Cup", OWNER, "ipl_classic.json")
        svc.add_tournament_host(tid, HOST)
        svc.add_tournament_host(tid, OWNER)
        out = await h.cmd(bot.ongoing_tournaments, BOB, "bob")
        assert "Cup" in out and "@host" in out and "@own" not in out
    asyncio.run(run())


def test_match_format_can_change_only_before_a_match_starts():
    async def run():
        h = Harness()
        svc = h.svc
        for uid, un in ((OWNER, "own"), (HOST, "host")):
            svc.upsert_user(uid, un, un)
        tid = svc.create_tournament("Cup", OWNER, "ipl_classic.json")
        svc.add_tournament_host(tid, HOST)
        assert "currently uses" in await h.cmd(bot.setmatchformat, HOST, "host", str(tid))
        assert "not a host" in await h.cmd(bot.setmatchformat, BOB, "bob", str(tid))
        q, _ = await h.press(bot.cb_setmatchformat, HOST, "host", f"mf:{tid}:0")
        assert "is now" in q.edit_message_text.call_args[0][0]
        ta = svc.add_team(tid, ALICE, "Alpha") if hasattr(svc, "add_team") else None
        svc.db.run("INSERT INTO matches(tournament_id,team_a,team_b,status) VALUES(?,?,?,'picking')", tid, 1, 2)
        assert "can't change" in await h.cmd(bot.setmatchformat, HOST, "host", str(tid))
    asyncio.run(run())
