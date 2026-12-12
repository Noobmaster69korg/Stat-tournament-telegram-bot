"""Drives the real Telegram handlers with fake updates (no network)."""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["MSG_DELAY"] = "0"

from statbot import bot
from statbot.db import DB
from statbot.service import Service
from statbot.stats import StatDB

OWNER, HOST, ALICE, BOB, GROUP = 1, 2, 11, 12, -1001


def user(uid, un):
    return NS(id=uid, username=un, full_name=un.title(), first_name=un.title())


class Harness:
    def __init__(self):
        self.svc = Service(DB(":memory:"), StatDB(), OWNER)
        self.app = bot.build_app("123456:TEST", self.svc)
        self.sent = []                                   # (chat_id, text)
        self.user_data = {}

        async def send_message(chat_id, text, **kw):
            self.sent.append((chat_id, text))
        self.bot = NS(send_message=send_message, set_my_commands=AsyncMock())

    def ctx(self, uid, args=()):
        ud = self.user_data.setdefault(uid, {})
        return NS(application=self.app, bot=self.bot, args=list(args), user_data=ud)

    def msg(self, uid, un, text="", chat_type="private", chat_id=None):
        m = NS(text=text, reply_to_message=None, reply_text=AsyncMock())
        chat = NS(type=chat_type, id=chat_id or uid, title="Test Group")
        return NS(effective_user=user(uid, un), effective_chat=chat, effective_message=m, message=m,
                  callback_query=None), m

    def click(self, uid, un, data):
        m = NS(reply_text=AsyncMock())
        q = NS(data=data, from_user=user(uid, un), message=m, answer=AsyncMock(), edit_message_text=AsyncMock())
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

    async def add_player(self, uid, un, team_id, ds_idx, search, name, year):
        await self.press(bot.cb_squad, uid, un, f"sq:add:{team_id}:{ds_idx}")
        await self.type_text(uid, un, search)
        cands = self.user_data[uid]["search"]["cands"]
        await self.press(bot.cb_squad, uid, un, f"sq:pl:{cands.index(name)}")
        await self.press(bot.cb_squad, uid, un, f"sq:yr:{year}")


def test_whole_tournament_through_handlers():
    async def run():
        h = Harness()
        for uid, un in ((OWNER, "own"), (HOST, "host"), (ALICE, "alice"), (BOB, "bob")):
            await h.cmd(bot.start, uid, un)
        assert "now a host" in await h.cmd(bot.addhost, OWNER, "own", "@host")
        assert "Only the owner" in await h.cmd(bot.addhost, ALICE, "alice", "@bob")
        assert "created" in await h.cmd(bot.newtournament, HOST, "host", "Test", "Cup")
        assert "added" in await h.cmd(bot.addteam, HOST, "host", "1", "@alice", "Alpha")
        assert "added" in await h.cmd(bot.addteam, HOST, "host", "1", "@bob", "Beta")
        assert "will now receive" in await h.cmd(bot.linkgroup, HOST, "host", "1", chat_type="supergroup", chat_id=GROUP)
        assert "not the host" in await h.cmd(bot.linkgroup, ALICE, "alice", "1", chat_type="supergroup", chat_id=GROUP)

        # squads: ids 1 (alice) and 2 (bob); dataset idx 0 = batters, 1 = bowlers
        for uid, un, team, bats, bowls in (
            (ALICE, "alice", 1, [("kohli", "V Kohli", 2016), ("gill", "Shubman Gill", 2023), ("rashid", "Rashid Khan", 2022)],
             [("bravo", "DJ Bravo", 2013), ("harshal patel", "HV Patel", 2021)]),
            (BOB, "bob", 2, [("buttler", "JC Buttler", 2022), ("warner", "DA Warner", 2016), ("rohit sharma", "RG Sharma", 2013)],
             [("yuzvendra chahal", "YS Chahal", 2023), ("jasprit bumrah", "JJ Bumrah", 2020)]),
        ):
            for s_, n, y in bats:
                await h.add_player(uid, un, team, 0, s_, n, y)
            for s_, n, y in bowls:
                await h.add_player(uid, un, team, 1, s_, n, y)
            q, m = await h.press(bot.cb_squad, uid, un, f"sq:submit:{team}")
            assert "submitted" in q.edit_message_text.call_args[0][0]

        # fixture + start
        await h.press(bot.cb_fixture_a, HOST, "host", "fa:1:1")
        q, _ = await h.press(bot.cb_fixture_b, HOST, "host", "fb:1:1:2")
        assert "Match 1" in q.edit_message_text.call_args[0][0]
        assert "started" in await h.cmd(bot.startmatch, HOST, "host", "1")

        # both owners press buttons until the bot has what it needs
        svc = h.svc
        for _ in range(20):
            progressed = False
            for uid, un, team in ((ALICE, "alice", 1), (BOB, "bob", 2)):
                if svc.match(1)["status"] in ("picking", "tiebreak_picking") and svc.next_need(1, team):
                    sid = svc.eligible(1, team)[0]["id"]
                    await h.press(bot.cb_pick, uid, un, f"pk:1:{team}:{sid}")
                    progressed = True
            if not progressed:
                break
        assert svc.match(1)["status"] == "done"
        group_text = "\n".join(t for c, t in h.sent if c == GROUP)
        assert "Players sent by Alpha" in group_text and "BATTING LEG" in group_text and "BOWLING LEG" in group_text
        assert "Alpha" in await h.cmd(bot.table, ALICE, "alice", "1")
        # someone else's buttons are refused
        q, m = await h.press(bot.cb_pick, BOB, "bob", "pk:1:1:1")
        assert "another team owner" in m.reply_text.call_args[0][0]
    asyncio.run(run())


def test_stuck_year_limit_warns_host():
    """If year limits leave a team with nobody to pick, the host is warned and the owner told."""
    async def run():
        h = Harness()
        svc = h.svc
        for uid, un in ((OWNER, "own"), (HOST, "host"), (ALICE, "alice"), (BOB, "bob")):
            svc.upsert_user(uid, un, un)
        svc.add_host(HOST)
        tid = svc.create_tournament("T", HOST, "ipl_classic.json")
        ta, tb = svc.add_team(tid, "A", ALICE), svc.add_team(tid, "B", BOB)
        for team in (ta, tb):                      # every entry is from 2016 -> second pick is impossible
            for n in ("V Kohli", "DA Warner"):
                svc.add_to_squad(team, "ipl_batters", n, 2016)
        for team in (ta, tb):
            for n in ("SL Malinga", "A Mishra"):
                try:
                    svc.add_to_squad(team, "ipl_bowlers", n, 2016)
                except Exception:
                    pass
            svc.set_locked(team, True)
        mid = svc.create_match(tid, ta, tb)
        svc.db.run("UPDATE matches SET status='picking' WHERE id=?", mid)
        await bot.send_pick_prompt(h.ctx(HOST), mid, ta)
        await h.press(bot.cb_pick, ALICE, "alice", f"pk:{mid}:{ta}:{svc.eligible(mid, ta)[0]['id']}")
        texts = [t for c, t in h.sent if c == HOST]
        assert any("no eligible players" in t for t in texts)
    asyncio.run(run())
