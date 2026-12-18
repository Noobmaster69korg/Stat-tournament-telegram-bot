"""Telegram front-end. All rules live in service.py; this file only talks to Telegram.

Run:  python run_bot.py
"""
from __future__ import annotations

import asyncio
import functools
import html
import io
import json
import logging
import os

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from .db import DB
from .service import Service, UserError
from .stages import chunk
from .tableimg import render_tables
from .stats import StatDB

log = logging.getLogger("statbot")

HELP_MENU = "🏏 Stat Tournament Bot - what do you want help with?"
HELP_EVERYONE = (
    "👥 Everyone\n\n"
    "/match - in a group: start a friendly match against someone\n"
    "/available_formats - every match format you can use\n"
    "/ongoing_tournaments - tournaments in progress and their hosts\n"
    "/stat_check <player name> - a player's season-by-season stats in any format\n"
    "/available_tournament_formats - the ways a tournament can be structured\n"
    "/table <id> [stage] - points table (P W L T, points, deficit, NRR)\n"
    "/matches <id> - fixtures and results\n"
    "/squad_details <id> <squad name> - in a tournament's group: a squad's players, used years and owners\n"
    "/tournament_stats <id> [player] - rounds won and lost by each player-year (just for fun)\n"
    "/cancel - stop whatever setup I'm asking you about"
)
HELP_TEAMOWNER = (
    "📋 Owners (team owners, in my DM)\n\n"
    "/squad - build and submit your squad\n"
    "/shape_shift <id> <team name> <player> <year> - ask the host to let one player-year be used in more than one "
    "category (only in tournaments where a player-year stays in one category)\n"
    "When your match starts, I DM you buttons to choose players. A team can have several owners; any of them can pick."
)
HELP_HOST = (
    "🎙 Hosts (of the tournaments you're assigned to)\n\n"
    "/tournaments - your tournaments\n"
    "/tournament_format <id> - choose or build how the tournament is structured (stages)\n"
    "/my_tournament_formats - delete your own structures\n"
    "/start_tournament <id> - create the first stage and its fixtures\n"
    "/advance <id> - end the current round-robin stage now and move on\n"
    "/promote <id> <team id> - make sure a team goes to the next stage\n"
    "/disqualify <id> <team id> (and /reinstate) - remove a team from the tournament\n"
    "/add_team <id> @owner [@coowner ...] Team Name\n"
    "/teams <id> - teams, squads, team ids\n"
    "/link_group <id> - run inside a group to post results there\n"
    "/unlink_group <id> - stop posting results in this group\n"
    "/fixture <id> - add a match by hand (also for editing generated fixtures) and /delete_match <match id>\n"
    "/start_match <match id> - ask both owners for picks (you can run several matches at once)\n"
    "/stop_match <match id> - call off a match in progress; it goes back to scheduled\n"
    "/set_result <match id> <winning team id | tie> - correct the result of a finished match\n"
    "/unlock <team id> - let a team edit its squad again\n"
    "/remove_team <team id>, /change_owner <team id> @user, /add_owner and /remove_owner - fix teams "
    "(before a match has started)\n"
    "/set_match_format <id> - change the match format (rounds, categories) until the first match starts\n"
    "/settings <id> - year limits, squad size, points, ranking priority, categories\n"
    "/limits <id> - limits per stage and per category\n"
    "/add_host <id> @user - add a co-host (also /remove_host, /hosts)\n"
    "/new_format - build a match format with buttons\n"
    "/my_formats - see or delete your formats"
)
HELP_OWNER = (
    "👑 Owner\n\n"
    "/new_tournament <name> - create a tournament, then assign hosts with /add_host <id> @user\n"
    "/delete_tournament <id> - delete a tournament with everything in it\n"
    "/remove_team, /change_owner, /add_owner, /remove_owner, /delete_match - the owner may do these at any time\n"
    "/my_formats - delete any format (built-ins too) or make a temporary one permanent with ⭐\n"
    "/my_tournament_formats - same for tournament structures\n"
    "/restore_formats - bring back built-in formats you removed\n"
    "/broadcast <text> - send an announcement to every group and member (pinned in groups)\n"
    "You can do everything a host can, in every tournament."
)
def _spaced(text: str) -> str:
    """One blank line between commands so the help is easier to read."""
    return "\n\n".join(ln for ln in text.split("\n") if ln.strip())


HELP_EVERYONE, HELP_TEAMOWNER, HELP_HOST, HELP_OWNER = (_spaced(x) for x in (
    HELP_EVERYONE, HELP_TEAMOWNER, HELP_HOST, HELP_OWNER))
HELP_SECTIONS = {"ev": HELP_EVERYONE, "to": HELP_TEAMOWNER, "ho": HELP_HOST, "ow": HELP_OWNER}
GROUP_TYPES = (ChatType.GROUP, ChatType.SUPERGROUP)


# ---------------------------------------------------------------- helpers
def S(ctx: ContextTypes.DEFAULT_TYPE) -> Service:
    return ctx.application.bot_data["svc"]


def handler(fn):
    """Register the user, and turn UserError into a friendly reply."""
    @functools.wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        u = update.effective_user
        if u:
            S(ctx).upsert_user(u.id, u.username, u.full_name)
        chat = update.effective_chat
        if chat is not None and chat.type in GROUP_TYPES:
            S(ctx).note_chat(chat.id, getattr(chat, "title", ""))          # so announcements can reach this group
        elif chat is not None and chat.type == ChatType.PRIVATE and u:
            S(ctx).mark_dm(u.id, True)                                       # they can be messaged privately
        q = update.callback_query
        if q:
            await q.answer()
        try:
            await fn(update, ctx)
        except UserError as e:
            if q:
                await q.message.reply_text(str(e))
            else:
                await update.effective_message.reply_text(str(e))
    return wrapper


def arg_int(ctx, i: int, usage: str) -> int:
    try:
        return int(ctx.args[i])
    except (IndexError, ValueError):
        raise UserError(f"Usage: {usage}")


async def dm(ctx, uid: int, text: str, **kw) -> bool:
    try:
        await ctx.bot.send_message(uid, text, **kw)
        return True
    except TelegramError as e:
        log.warning("could not DM %s: %s", uid, e)
        return False


async def dm_owners(ctx, team_id: int, text: str, **kw) -> bool:
    """DM every owner of a team; True if at least one got it."""
    ok = False
    for uid in S(ctx).owners_of(team_id):
        ok = await dm(ctx, uid, text, **kw) or ok
    return ok


async def broadcast(ctx, tid: int, messages: list[str]) -> None:
    """Send messages one by one (with a pause, for drama) to every group linked to the tournament."""
    s = S(ctx)
    delay = float(os.getenv("MSG_DELAY", "3"))
    chats = s.group_ids(tid)
    if not chats:   # no group linked: fall back to the host and the team owners
        t = s.tournament(tid)
        chats = s.notify_ids(tid) + [u for tm in s.teams_of(tid) for u in s.owners_of(tm["id"])]
    for i, text in enumerate(messages):
        for cid in dict.fromkeys(chats):
            try:
                await ctx.bot.send_message(cid, text)
            except TelegramError as e:
                log.warning("broadcast to %s failed: %s", cid, e)
        if i < len(messages) - 1:
            await asyncio.sleep(delay)


# ---------------------------------------------------------------- basics
@handler
async def start(update, ctx):
    s, u = S(ctx), update.effective_user
    role = "owner" if s.is_owner(u.id) else "host" if s.is_host(u.id) else "player"
    teams = s.teams_owned_by(u.id)
    extra = ""
    if teams:
        extra = "\n\nYou own: " + ", ".join(t["name"] for t in teams) + ". Use /squad to build your squad."
    await update.message.reply_text(
        f"Hi {u.first_name}! You're registered with me (role: {role}). "
        f"Your Telegram ID is {u.id}.{extra}\n\nSend /help for commands.")


def _help_kb() -> Kb:
    return Kb([[Btn("👥 Everyone", callback_data="hp:ev"), Btn("📋 Owners", callback_data="hp:to")],
               [Btn("🎙 Hosts", callback_data="hp:ho"), Btn("👑 Owner", callback_data="hp:ow")]])


@handler
async def cb_help(update, ctx):
    q = update.callback_query
    key = q.data.split(":")[1]
    if key == "menu":
        await q.edit_message_text(HELP_MENU, reply_markup=_help_kb())
        return
    await q.edit_message_text(HELP_SECTIONS[key], reply_markup=Kb([[Btn("⬅️ Back", callback_data="hp:menu")]]))


@handler
async def help_cmd(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    await update.message.reply_text(HELP_MENU, reply_markup=_help_kb())


# ---------------------------------------------------------------- hosts of a tournament
async def _target_user(update, ctx, arg_index: int):
    s = S(ctx)
    r = update.message.reply_to_message
    if r and r.from_user:
        s.upsert_user(r.from_user.id, r.from_user.username, r.from_user.full_name)
        return r.from_user.id
    if len(ctx.args) > arg_index:
        return s.find_user(ctx.args[arg_index])["id"]
    raise UserError("Give me @username (they must have pressed /start in my DM) or reply to their message.")


@handler
async def addhost(update, ctx):
    s = S(ctx)
    tid = arg_int(ctx, 0, "/add_host <tournament id> @username")
    s.require_host_of(update.effective_user.id, tid)
    uid = await _target_user(update, ctx, 1)
    s.add_tournament_host(tid, uid)
    await update.message.reply_text(f"✅ {s.user_label(uid)} is now a host of '{s.tournament(tid)['name']}'.")
    await dm(ctx, uid, f"You're now a host of the tournament '{s.tournament(tid)['name']}' (id {tid}). Send /help to see "
                       f"what you can do.")


@handler
async def removehost(update, ctx):
    s = S(ctx)
    tid = arg_int(ctx, 0, "/remove_host <tournament id> @username")
    s.require_host_of(update.effective_user.id, tid)
    uid = await _target_user(update, ctx, 1)
    s.remove_tournament_host(tid, uid)
    await update.message.reply_text(f"{s.user_label(uid)} is no longer a host of '{s.tournament(tid)['name']}'.")


@handler
async def hosts(update, ctx):
    s = S(ctx)
    tid = arg_int(ctx, 0, "/hosts <tournament id>")
    s.require_host_of(update.effective_user.id, tid)
    hs = s.host_ids(tid)
    await update.message.reply_text(f"Hosts of '{s.tournament(tid)['name']}':\n" +
                                    ("\n".join(s.user_label(h) for h in hs) if hs else "(none yet - the owner can add some)"))


# ---------------------------------------------------------------- host: tournaments
@handler
async def newtournament(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    if not s.is_owner(uid):
        raise UserError("Only the owner creates tournaments. The owner then assigns hosts to each one.")
    name = " ".join(ctx.args).strip()
    if not name:
        raise UserError("Usage: /new_tournament Champions Trophy 4.0")
    fmts = s.list_formats(uid)
    if len(fmts) == 1:
        await _make_tournament(update.message, s, name, uid, fmts[0][0])
        return
    ctx.user_data["nt_name"] = name
    await update.message.reply_text("Choose a format (⭐ = one you built with /new_format):", reply_markup=Kb(
        [[Btn(label, callback_data=f"nt:{i}")] for i, (_ref, label) in enumerate(fmts)]))


async def _make_tournament(msg, s: Service, name, uid, fmt_ref):
    tid = s.create_tournament(name, uid, fmt_ref)
    t = s.tournament(tid)
    fmt = s.format_by_ref(fmt_ref)
    await msg.reply_text(
        f"✅ Tournament '{name}' created. ID: {tid}\n"
        f"Format: {fmt.name}\n{s.describe_format(fmt)}\n"
        f"Year limit per match: {t['max_year_match'] or 'none'}, per tournament: {t['max_year_tourn'] or 'none'} | "
        f"squad size: {t['squad_size']}\n\n"
        f"Next:\n0. /tournament_format {tid}  (optional: round robins, groups and playoffs with automatic fixtures; "
        f"otherwise you create every match with /fixture)\n"
        f"1. /add_host {tid} @host  (one or more hosts run it day to day)\n"
        f"2. /add_team {tid} @owner Team Name  (for each team)\n"
        f"3. Add me to your group(s) and run /link_group {tid} inside each one\n"
        f"4. Team owners submit squads with /squad\n5. /start_tournament {tid} (or /fixture {tid}) then /start_match <match id>")


@handler
async def cb_newtournament(update, ctx):
    q, s = update.callback_query, S(ctx)
    name = ctx.user_data.pop("nt_name", None)
    if not name:
        raise UserError("That menu expired. Send /new_tournament again.")
    fmts = s.list_formats(q.from_user.id)
    await _make_tournament(q.message, s, name, q.from_user.id, fmts[int(q.data.split(":")[1])][0])


@handler
async def tournaments(update, ctx):
    s = S(ctx)
    ts = s.tournaments_for_host(update.effective_user.id)
    if not ts:
        raise UserError("You aren't a host of any tournament yet.")
    await update.message.reply_text("\n".join(
        f"#{t['id']} {t['name']} ({t['format_file'][:-5]}) - {len(s.teams_of(t['id']))} teams, "
        f"{len(s.group_ids(t['id']))} group(s) linked" for t in ts))


@handler
async def setmatchformat(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tid = arg_int(ctx, 0, "/set_match_format <tournament id>")
    t = s.require_host_of(uid, tid)
    if s.is_single(tid):
        raise UserError("A friendly match keeps the format it was created with.")
    if s.db.one("SELECT 1 FROM matches WHERE tournament_id=? AND status!='scheduled'", tid):
        raise UserError("A match has already started or finished, so the match format can't change any more.")
    fmts = s.list_formats(uid)
    await update.message.reply_text(
        f"{t['name']} currently uses: {s.load_format(t).name}\nChoose the new match format "
        f"(allowed only until the first match starts):",
        reply_markup=Kb([[Btn(label, callback_data=f"mf:{tid}:{i}")] for i, (_ref, label) in enumerate(fmts)]))


@handler
async def cb_setmatchformat(update, ctx):
    q, s = update.callback_query, S(ctx)
    _, tid, i = q.data.split(":")
    fmts = s.list_formats(q.from_user.id)
    if int(i) >= len(fmts):
        raise UserError("That menu is out of date. Send /set_match_format again.")
    name = s.set_match_format(q.from_user.id, int(tid), fmts[int(i)][0])
    await q.edit_message_text(f"✅ Match format of #{tid} is now: {name}\n{s.describe_format(s.format_by_ref(fmts[int(i)][0]))}")


@handler
async def ongoing_tournaments(update, ctx):
    s = S(ctx)
    rows = s.ongoing_tournaments()
    if not rows:
        raise UserError("There are no ongoing tournaments right now.")
    lines = ["🏆 Ongoing tournaments\n"]
    for t, hosts in rows:
        lines.append(f"#{t['id']} {t['name']}\n   Hosts: " + (", ".join(hosts) if hosts else "none yet"))
    await update.message.reply_text(lines[0] + "\n".join(x + "\n" for x in lines[1:]))


@handler
async def settings(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tid = arg_int(ctx, 0, "/settings <tournament id> [setting value]")
    t = s.require_host_of(uid, tid)
    if len(ctx.args) >= 3:
        s.set_setting(tid, ctx.args[1].lower(), " ".join(ctx.args[2:]))
        t = s.tournament(tid)
    await update.message.reply_text(
        f"Settings for #{tid} {t['name']}:\n"
        f"maxyear_match = {t['max_year_match']}  (max times one year can be used by a team in one match)\n"
        f"maxyear_tourn = {t['max_year_tourn']}  (same, across the whole tournament)\n"
        f"squad_size = {t['squad_size']}\nwin_pts = {t['win_pts']}\ntie_pts = {t['tie_pts']}  (a loss is 0)\n"
        f"priority = {t['priority']}  (how the table is ranked: pts, deficit, nrr in your order)\n"
        f"categories = {t['categories']}  (free = a player-year can be used in any category; "
        f"single = one category only, see /shape_shift)\n\n"
        f"Change with e.g. /settings {tid} maxyear_match 2   (0 = no limit)\n"
        f"Limits per stage or category: /limits {tid}")


@handler
async def addteam(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    usage = "/add_team <tournament id> @owner [@coowner ...] Team Name"
    tid = arg_int(ctx, 0, usage)
    s.require_host_of(uid, tid)
    if len(ctx.args) < 3:
        raise UserError("Usage: " + usage)
    n = 2
    while n < len(ctx.args) - 1 and ctx.args[n].startswith("@"):          # more owners: more @names before the name
        n += 1
    owners = [s.find_user(a)["id"] for a in ctx.args[1:n]]
    if len(set(owners)) != len(owners):
        raise UserError("The same person is listed twice.")
    name = " ".join(ctx.args[n:])
    team_id = s.add_team(tid, name, owners[0])
    for o in owners[1:]:
        s.add_team_owner(uid, team_id, o)
    await update.message.reply_text(f"✅ Team '{name}' (team id {team_id}) added, "
                                    f"owner{'s' if len(owners) > 1 else ''}: {s.owners_label(team_id)}.")
    for o in owners:
        await dm(ctx, o, f"You're an owner of '{name}' in tournament '{s.tournament(tid)['name']}'. "
                         f"Use /squad to build your squad.")


@handler
async def teams(update, ctx):
    s = S(ctx)
    tid = arg_int(ctx, 0, "/teams <tournament id>")
    s.tournament(tid)
    ts = s.teams_of(tid)
    if not ts:
        raise UserError("No teams yet.")
    await update.message.reply_text("\n".join(
        f"[{t['id']}] {t['name']} - {s.owners_label(t['id'])} - squad {len(s.squad_of(t['id']))} "
        f"{'🔒submitted' if t['locked'] else '✏️editing'}" for t in ts))


@handler
async def linkgroup(update, ctx):
    s, uid, chat = S(ctx), update.effective_user.id, update.effective_chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        raise UserError("Run this command inside the group you want results sent to.")
    tid = arg_int(ctx, 0, "/link_group <tournament id>")
    s.require_host_of(uid, tid)
    s.link_group(tid, chat.id, chat.title or "")
    await update.message.reply_text(f"✅ This group will now receive results for '{s.tournament(tid)['name']}'.")


@handler
async def unlinkgroup(update, ctx):
    s, uid, chat = S(ctx), update.effective_user.id, update.effective_chat
    tid = arg_int(ctx, 0, "/unlink_group <tournament id>")
    s.require_host_of(uid, tid)
    s.unlink_group(tid, chat.id)
    await update.message.reply_text("Done. This group won't get that tournament's results anymore.")


@handler
async def unlock(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    team = s.team(arg_int(ctx, 0, "/unlock <team id>"))
    s.require_host_of(uid, team["tournament_id"])
    s.set_locked(team["id"], False)
    await update.message.reply_text(f"🔓 {team['name']} can edit its squad again.")
    await dm_owners(ctx, team["id"], "The host unlocked your squad. Use /squad to edit, then submit it again.")


# ---------------------------------------------------------------- host: fixtures & matches
@handler
async def fixture(update, ctx):
    s = S(ctx)
    tid = arg_int(ctx, 0, "/fixture <tournament id>")
    s.require_host_of(update.effective_user.id, tid)
    ts = s.teams_of(tid)
    if len(ts) < 2:
        raise UserError("Add at least two teams first.")
    await update.message.reply_text("Team A?", reply_markup=Kb(
        [[Btn(t["name"], callback_data=f"fa:{tid}:{t['id']}")] for t in ts]))


@handler
async def cb_fixture_a(update, ctx):
    q, s = update.callback_query, S(ctx)
    _, tid, a = q.data.split(":")
    s.require_host_of(q.from_user.id, int(tid))
    rows = [[Btn(t["name"], callback_data=f"fb:{tid}:{a}:{t['id']}")] for t in s.teams_of(int(tid)) if t["id"] != int(a)]
    await q.edit_message_text(f"Team A: {s.team(int(a))['name']}\nTeam B?", reply_markup=Kb(rows))


@handler
async def cb_fixture_b(update, ctx):
    q, s = update.callback_query, S(ctx)
    _, tid, a, b = q.data.split(":")
    s.require_host_of(q.from_user.id, int(tid))
    mid = s.create_match(int(tid), int(a), int(b))
    await q.edit_message_text(f"✅ Match {mid}: {s.team(int(a))['name']} vs {s.team(int(b))['name']}\n"
                              f"Start it with /start_match {mid}")


@handler
async def matches(update, ctx):
    s = S(ctx)
    tid = arg_int(ctx, 0, "/matches <tournament id>")
    s.tournament(tid)
    ms = s.matches_of(tid)
    if not ms:
        raise UserError("No matches yet.")
    out = []
    for m in ms:
        tag = f"[{s.stage_title(s.tournament(tid), m['stage'])}{' · ' + m['label'] if m['label'] else ''}] " \
            if s.tspec(s.tournament(tid)) else ""
        line = f"Match {m['id']}: {tag}{s.team(m['team_a'])['name']} vs {s.team(m['team_b'])['name']} - {m['status']}"
        if m["result"]:
            line += f"\n   {m['result']}"
        out.append(line)
    await update.message.reply_text("\n".join(out))


@handler
async def table(update, ctx):
    usage = "/table <tournament id> [stage number] [text]"
    tid = arg_int(ctx, 0, usage)
    stage, as_text = None, False
    for a in ctx.args[1:]:
        if a.isdigit():
            stage = int(a) - 1
        elif a.lower() == "text":
            as_text = True
        else:
            raise UserError("Usage: " + usage)
    s, msg = S(ctx), update.effective_message
    if not as_text:
        try:
            d = s.table_data(tid, stage)
            png = render_tables(d)
        except UserError:
            raise
        except Exception:                                  # never leave people without a table
            log.exception("table image failed")
            png = None
        if png:
            await msg.reply_photo(photo=io.BytesIO(png), caption=f"📊 {d['title']}")
            return
    await msg.reply_text(s.format_table(tid, stage))


@handler
async def startmatch(update, ctx):
    s = S(ctx)
    mid = arg_int(ctx, 0, "/start_match <match id>")
    m = s.match(mid)
    s.require_host_of(update.effective_user.id, m["tournament_id"])
    s.start_match(mid)
    a, b = s.team(m["team_a"]), s.team(m["team_b"])
    failed = []
    for team in (a, b):
        if not await send_pick_prompt(ctx, mid, team["id"]):
            failed.append(s.owners_label(team["id"]))
    msg = f"▶️ Match {mid} started. Both owners have been sent their pick buttons."
    if failed:
        msg = (f"▶️ Match {mid} started, but I couldn't DM {', '.join(failed)}. "
               f"They need to open my DM and press /start, then you can send /resend_picks {mid}.")
    await update.message.reply_text(msg)
    await broadcast(ctx, m["tournament_id"], [
        f"🏏 {s.tournament(m['tournament_id'])['name']} - Match {mid}: {a['name']} vs {b['name']}\n"
        f"Owners, check your DMs and send your players!"])


@handler
async def stopmatch(update, ctx):
    s = S(ctx)
    mid = arg_int(ctx, 0, "/stop_match <match id>")
    m = s._managed_match(update.effective_user.id, mid)
    if m["status"] not in ("picking", "tiebreak_picking"):
        raise UserError(f"Only a match in progress can be stopped (match {mid} is '{m['status']}').")
    a, b = s.team(m["team_a"]), s.team(m["team_b"])
    await update.message.reply_text(
        f"Stop match {mid} ({a['name']} vs {b['name']})? All picks made so far are thrown away and it goes back to "
        f"'scheduled'. You can start it again with /start_match.", reply_markup=_confirm_kb(f"sm:{mid}"))


@handler
async def setresult(update, ctx):
    s = S(ctx)
    usage = "/set_result <match id> <winning team id | tie>"
    mid = arg_int(ctx, 0, usage)
    if len(ctx.args) < 2:
        raise UserError("Usage: " + usage)
    word = ctx.args[1].lower()
    winner = None if word in ("tie", "tied", "draw") else arg_int(ctx, 1, usage)
    msgs = s.set_result(update.effective_user.id, mid, winner)
    await update.message.reply_text("✅ Result corrected.")
    await broadcast(ctx, s.match(mid)["tournament_id"], msgs)


@handler
async def resendpicks(update, ctx):
    s = S(ctx)
    mid = arg_int(ctx, 0, "/resend_picks <match id>")
    m = s.match(mid)
    s.require_host_of(update.effective_user.id, m["tournament_id"])
    for t in (m["team_a"], m["team_b"]):
        if s.next_need(mid, t):
            await send_pick_prompt(ctx, mid, t)
    await update.message.reply_text("Re-sent.")


# ---------------------------------------------------------------- picks (DM buttons)
def _match_tag(s: Service, mid: int) -> str:
    """'Match 12 · Test Cup · Qualifier 1' (or 'Match 12 · Friendly match'), so people with several matches can tell them apart."""
    m = s.match(mid)
    t = s.tournament(m["tournament_id"])
    if s.is_single(t["id"]):
        return f"Match {mid} · Friendly match"
    return f"Match {mid} · {t['name']}" + (f" · {m['label']}" if m["label"] else "")


def _vs(s: Service, mid: int, team_id: int) -> str:
    m = s.match(mid)
    mine = s.team(team_id)["name"]
    other = s.team(m["team_b"] if team_id == m["team_a"] else m["team_a"])["name"]
    return f"{mine} vs {other}"


def _prompt_content(s: Service, mid: int, team_id: int):
    """-> (text, keyboard, ok). Step 1 of a pick: choose a squad player."""
    team, m = s.team(team_id), s.match(mid)
    need = s.next_need(mid, team_id)
    if not need:
        return f"✅ All your picks for match {mid} are in. Waiting for the other team...", None, True
    si, slot, leg = need
    opp = s.team(m["team_b"] if team_id == m["team_a"] else m["team_a"])
    elig = s.eligible(mid, team_id)
    head = (f"📩 {_match_tag(s, mid)}\n{team['name']} vs {opp['name']}\n"
            f"Round: {s.stage_round_name(mid, si)}\n"
            f"Pick {slot + 1} of {leg.picks_per_team} · {leg.name}\n\n"
            f"👇 Choose a player from your squad:")
    if not elig:
        return head + "\n\n⚠️ No eligible players are left because of the year limits. I've told the host.", None, False
    kb = Kb([[Btn(e["player"], callback_data=f"pk:{mid}:{team_id}:{e['id']}")] for e in elig])
    return head, kb, True


async def send_pick_prompt(ctx, mid: int, team_id: int) -> bool:
    s = S(ctx)
    team, m = s.team(team_id), s.match(mid)
    text, kb, ok = _prompt_content(s, mid, team_id)
    if not ok:
        t = s.tournament(m["tournament_id"])
        need = s.next_need(mid, team_id)
        for h in s.notify_ids(t["id"]):
            await dm(ctx, h, f"⚠️ {team['name']} has no eligible players left for '{need[2].name}' in match {mid} "
                             f"(year limits). You may need to raise a limit with /settings {t['id']}, "
                             f"then /resend_picks {mid}.")
    return await dm_owners(ctx, team_id, text, reply_markup=kb)


def _check_pick_owner(s: Service, uid: int, team_id: int):
    team = s.team(team_id)
    if not s.is_team_owner(team_id, uid):
        raise UserError("These buttons belong to another team owner.")
    return team


def _year_rows(opts, ok_cb, blocked_cb) -> list[list]:
    """All seasons in a grid. Blocked ones show 🚫 and explain themselves when tapped."""
    rows, row = [], []
    for y, why in opts:
        row.append(Btn(str(y), callback_data=ok_cb(y)) if why is None else Btn(f"🚫{y}", callback_data=blocked_cb(y)))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


@handler
async def cb_year_blocked(update, ctx):
    """Tapped a 🚫 season: say why it can't be used."""
    s = S(ctx)
    _, mid, team_id, year = update.callback_query.data.split(":")
    _check_pick_owner(s, update.callback_query.from_user.id, int(team_id))
    why = s.year_block_reason(int(mid), int(team_id), int(year), ctx.user_data.get("yn_player", ""))
    raise UserError(f"🚫 {why or 'That season cannot be used right now.'}")


@handler
async def cb_pick_player(update, ctx):
    """Step 2 of a pick: the player is chosen, now choose the year."""
    q, s = update.callback_query, S(ctx)
    _, mid, team_id, sid = q.data.split(":")
    mid, team_id, sid = int(mid), int(team_id), int(sid)
    _check_pick_owner(s, q.from_user.id, team_id)
    entry = s.db.one("SELECT * FROM squad WHERE id=? AND team_id=?", sid, team_id)
    need = s.next_need(mid, team_id)
    if not entry or not need:
        raise UserError("That menu is out of date.")
    opts = s.year_options(mid, team_id, need[2].dataset, entry["player"])
    if not any(why is None for _, why in opts):
        raise UserError(f"No season of {entry['player']} can be used right now (year limits).")
    ctx.user_data["yn_player"] = entry["player"]
    ctx.user_data.setdefault("pick_at", {})[(mid, team_id)] = (need[0], need[1])    # the pick this person is answering
    rows = _year_rows(opts, lambda y: f"py:{mid}:{team_id}:{sid}:{y}", lambda y: f"yn:{mid}:{team_id}:{y}")
    rows.append([Btn("⬅️ Back", callback_data=f"pb:{mid}:{team_id}")])
    await q.edit_message_text(f"{_match_tag(s, mid)}: {_vs(s, mid, team_id)}\n"
                              f"{entry['player']} - which season?\n\n{s.year_stats_text(mid, team_id, entry['player'], opts)}\n\n"
                              f"(🚫 = can't be used, tap it to see why)", reply_markup=Kb(rows))


@handler
async def cb_pick_back(update, ctx):
    q, s = update.callback_query, S(ctx)
    _, mid, team_id = q.data.split(":")
    _check_pick_owner(s, q.from_user.id, int(team_id))
    text, kb, _ok = _prompt_content(s, int(mid), int(team_id))
    await q.edit_message_text(text, reply_markup=kb)


async def send_prompt(ctx, mid: int, team_id: int) -> bool:
    """Ask a team for its next pick: squad buttons in tournaments, free typing in single matches."""
    s = S(ctx)
    if s.is_single(s.match(mid)["tournament_id"]):
        return await send_free_prompt(ctx, mid, team_id)
    return await send_pick_prompt(ctx, mid, team_id)


async def _post_outcome(ctx, mid: int, outcome) -> None:
    """Send the results to the groups, then ask for whatever comes next (picks, a decision, or nothing)."""
    s = S(ctx)
    m = s.match(mid)
    await broadcast(ctx, m["tournament_id"], outcome.messages)
    if outcome.needs_tiebreak:
        for t in (m["team_a"], m["team_b"]):
            await send_prompt(ctx, mid, t)
    elif outcome.finished and s.is_single(m["tournament_id"]):
        s.db.run("UPDATE challenges SET status='done' WHERE tournament_id=?", m["tournament_id"])
    if outcome.finished and not s.is_single(m["tournament_id"]):
        more = s.progress_tournament(m["tournament_id"])          # next stage, playoff matches, champion
        if more:
            await broadcast(ctx, m["tournament_id"], more)


async def _after_pick(ctx, q, mid: int, team_id: int, confirm: str) -> None:
    s = S(ctx)
    # decide right away (no await in between) so two near-simultaneous picks can't resolve twice
    outcome = s.resolve(mid) if s.all_picked(mid) else None
    await q.edit_message_text(confirm)
    if outcome is None:
        await send_prompt(ctx, mid, team_id)
        return
    await _post_outcome(ctx, mid, outcome)


def _confirm_text(s: Service, mid: int, team_id: int, player: str, year: int) -> str:
    need = s.next_need(mid, team_id)
    leg = need[2] if need else None
    stats = s.year_stats_text(mid, team_id, player, [(year, None)]) if need else ""
    return (f"{_match_tag(s, mid)}: {_vs(s, mid, team_id)}\n"
            + (f"Pick {need[1] + 1} of {leg.picks_per_team} · {leg.name}\n\n" if need else "\n")
            + f"Send {player} {year}?\n{stats}\n\n⚠️ Once sent, it can't be changed.")


@handler
async def cb_pick_year(update, ctx):
    """A season was tapped: ask 'are you sure?' before anything is locked in."""
    q, s = update.callback_query, S(ctx)
    _, mid, team_id, sid, year = q.data.split(":")
    mid, team_id, sid, year = int(mid), int(team_id), int(sid), int(year)
    _check_pick_owner(s, q.from_user.id, team_id)
    entry = s.db.one("SELECT * FROM squad WHERE id=? AND team_id=?", sid, team_id)
    need = s.next_need(mid, team_id)
    if s.match(mid)["status"] not in ("picking", "tiebreak_picking"):
        raise UserError("That match isn't taking picks right now (it was stopped, or it has finished).")
    if not entry or not need:
        raise UserError("That menu is out of date.")
    why = dict(s.year_options(mid, team_id, need[2].dataset, entry["player"])).get(year, "not available")
    if why:
        raise UserError(f"🚫 {why}")
    await q.edit_message_text(_confirm_text(s, mid, team_id, entry["player"], year), reply_markup=Kb([
        [Btn(f"✅ Yes, send {entry['player']} {year}", callback_data=f"pc:{mid}:{team_id}:{sid}:{year}")],
        [Btn("⬅️ Choose another season", callback_data=f"pk:{mid}:{team_id}:{sid}")]]))


@handler
async def cb_pick_confirm(update, ctx):
    q, s = update.callback_query, S(ctx)
    _, mid, team_id, sid, year = q.data.split(":")
    mid, team_id, sid, year = int(mid), int(team_id), int(sid), int(year)
    _check_pick_owner(s, q.from_user.id, team_id)
    entry = s.db.one("SELECT * FROM squad WHERE id=?", sid)
    need = s.next_need(mid, team_id)
    if s.match(mid)["status"] not in ("picking", "tiebreak_picking"):
        raise UserError("That match isn't taking picks right now (it was stopped, or it has finished).")
    at = ctx.user_data.get("pick_at", {}).get((mid, team_id))
    if not need or (at and at != (need[0], need[1])):
        raise UserError("A co-owner already made that pick. Use the newest buttons I sent you.")
    s.record_pick(mid, team_id, sid, year)
    await _after_pick(ctx, q, mid, team_id, f"✅ Locked in: {entry['player']} {year}")


# ---------------------------------------------------------------- squads (DM)
def _squad_text(s: Service, team) -> str:
    t = s.tournament(team["tournament_id"])
    sq = s.squad_of(team["id"])
    lines = [f"{team['name']} - {t['name']}",
             f"Squad {len(sq)}/{t['squad_size']} players ({'🔒 submitted' if team['locked'] else '✏️ editing'})",
             "Every season of a squad player can be picked in matches.", ""]
    lines += [f"  {e['player']} ({s.player_roles(t['id'], e['player'])})" for e in sq] or ["  (empty)"]
    return "\n".join(lines)


def _menu_kb(s: Service, team):
    if team["locked"]:
        return None
    return Kb([[Btn("➕ Add player", callback_data=f"sq:add:{team['id']}")],
               [Btn("🗑 Remove players", callback_data=f"sq:view:{team['id']}")],
               [Btn("✅ Submit squad", callback_data=f"sq:submit:{team['id']}")]])


async def _show_menu(msg_or_q, s: Service, team, edit: bool, prefix: str = ""):
    text, kb = prefix + _squad_text(s, team), _menu_kb(s, team)
    if edit:
        await msg_or_q.edit_message_text(text, reply_markup=kb)
    else:
        await msg_or_q.reply_text(text, reply_markup=kb)


@handler
async def squad(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    if update.effective_chat.type != ChatType.PRIVATE:
        raise UserError("Please use /squad in a private chat with me.")
    ts = s.teams_owned_by(uid)
    if not ts:
        raise UserError("You don't own a team yet. A host needs to add you with /add_team.")
    if len(ts) == 1:
        await _show_menu(update.message, s, ts[0], edit=False)
        return
    await update.message.reply_text("Which team?", reply_markup=Kb(
        [[Btn(f"{t['name']} - {s.tournament(t['tournament_id'])['name']} (#{t['tournament_id']})",
              callback_data=f"sq:menu:{t['id']}")] for t in ts]))


def _own_team(s: Service, uid: int, team_id: int):
    team = s.team(team_id)
    if not s.is_team_owner(team_id, uid):
        raise UserError("That's not your team.")
    return team


def _remove_kb(s: Service, team) -> Kb:
    rows = [[Btn(f"❌ {e['player']}", callback_data=f"sq:rm:{team['id']}:{e['id']}")] for e in s.squad_of(team["id"])]
    rows.append([Btn("⬅️ Back", callback_data=f"sq:menu:{team['id']}")])
    return Kb(rows)


@handler
async def cb_squad(update, ctx):
    q, s = update.callback_query, S(ctx)
    parts = q.data.split(":")
    action, ud = parts[1], ctx.user_data

    if action == "menu":
        await _show_menu(q, s, _own_team(s, q.from_user.id, int(parts[2])), edit=True)

    elif action == "add":
        team = _own_team(s, q.from_user.id, int(parts[2]))
        ud["await"] = {"kind": "squad", "team": team["id"]}
        await q.edit_message_text("Type the name of a player to add (e.g. kohli, jasprit bumrah, rashid khan):")

    elif action == "pl":                                   # chose a player from the search results
        info = ud.get("search")
        if not info:
            raise UserError("That menu expired. Use /squad again.")
        team = _own_team(s, q.from_user.id, info["team"])
        player = info["cands"][int(parts[2])]
        try:
            s.add_to_squad(team["id"], player)
            note = f"✅ Added {player}\n\n"
        except UserError as e:
            note = f"❌ {e}\n\n"
        await _show_menu(q, s, s.team(team["id"]), edit=True, prefix=note)

    elif action == "view":
        team = _own_team(s, q.from_user.id, int(parts[2]))
        await q.edit_message_text("Tap a player to remove:", reply_markup=_remove_kb(s, team))

    elif action == "rm":
        team = _own_team(s, q.from_user.id, int(parts[2]))
        s.remove_from_squad(team["id"], int(parts[3]))
        await q.edit_message_text("Removed. Tap another to remove:", reply_markup=_remove_kb(s, team))

    elif action == "submit":
        team = _own_team(s, q.from_user.id, int(parts[2]))
        s.submit_squad(team["id"])
        t = s.tournament(team["tournament_id"])
        await _show_menu(q, s, s.team(team["id"]), edit=True, prefix="🔒 Squad submitted!\n\n")
        for h in s.notify_ids(t["id"]):
            await dm(ctx, h, f"📋 {team['name']} submitted its squad ({len(s.squad_of(team['id']))} players).")


@handler
async def on_text(update, ctx):
    """Free text in DM answers whatever question the bot last asked (see ctx.user_data['await'])."""
    aw = ctx.user_data.get("await")
    if not aw:
        return
    kind, text = aw.get("kind"), update.message.text.strip()
    s = S(ctx)
    if kind == "squad":
        team = s.team(aw["team"])
        cands = s.stats.search_any(s.format_datasets(team["tournament_id"]), text)
        if not cands:
            await update.message.reply_text("No match. Try another spelling (surname alone works).")
            return
        ctx.user_data.pop("await")
        ctx.user_data["search"] = {"team": aw["team"], "cands": cands}
        await update.message.reply_text("Which one?", reply_markup=Kb(
            [[Btn(f"{c} ({s.player_roles(team['tournament_id'], c)})", callback_data=f"sq:pl:{i}")]
             for i, c in enumerate(cands)]))
    elif kind == "tb_name":
        await tb_got_name(update, ctx, text)
    elif kind == "fw_name":
        await fw_got_name(update, ctx, text)
    elif kind == "fw_leg":
        await fw_got_leg_name(update, ctx, text)
    elif kind == "sm_invite":
        await sm_got_invite(update, ctx, text)
    elif kind == "sm_pick":
        cands = s.free_candidates(aw["mid"], aw["team"], text)
        if not cands:
            await update.message.reply_text("No match. Try another spelling (surname alone works).")
            return
        ctx.user_data["sm_cands"] = {"mid": aw["mid"], "team": aw["team"], "cands": cands}
        await update.message.reply_text("Which one?", reply_markup=Kb(
            [[Btn(c, callback_data=f"sp:{i}")] for i, c in enumerate(cands)]))


@handler
async def cancel(update, ctx):
    for k in ("await", "fb", "sm", "search", "sm_cands", "sm_pending", "nt_name", "tb", "lm", "ck"):
        ctx.user_data.pop(k, None)
    await update.message.reply_text("Cancelled whatever I was asking you. (Matches already started are not affected.)")


# ---------------------------------------------------------------- format builder (hosts and single matches)
async def _say(update, text: str, kb=None) -> None:
    """Edit the button message if we were called from a button, otherwise send a new message."""
    q = update.callback_query
    if q:
        await q.edit_message_text(text, reply_markup=kb)
    else:
        await update.effective_message.reply_text(text, reply_markup=kb)


async def fw_start(update, ctx, purpose: str) -> None:
    ctx.user_data["fb"] = {"purpose": purpose, "name": None, "rounds": [], "cur_round": None, "cur": None}
    ctx.user_data["await"] = {"kind": "fw_name"}
    await _say(update, "🛠 Let's build a format.\n\nWhat should it be called? (e.g. Classic T20, Batting Duel)\n"
                       "Send /cancel to stop.")


@handler
async def newformat(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    if not s.is_host(uid):
        raise UserError("Only owners and hosts can use /new_format. (Anyone can build a format during /match.)")
    if update.effective_chat.type != ChatType.PRIVATE:
        raise UserError("Please use /new_format in a private chat with me.")
    await fw_start(update, ctx, "host")


def _fb(ctx) -> dict:
    fb = ctx.user_data.get("fb")
    if not fb:
        raise UserError("That setup expired. Start again with /new_format or /match.")
    return fb


async def fw_got_name(update, ctx, text: str) -> None:
    _fb(ctx)["name"] = text[:40]
    await fw_ask_round_name(update, ctx)


async def fw_ask_round_name(update, ctx) -> None:
    fb = _fb(ctx)
    ctx.user_data["await"] = {"kind": "fw_leg"}
    n = len(fb["rounds"]) + 1
    extra = "" if n == 1 else "\n(It is only played if the previous round ends level.)"
    await _say(update, f"Round {n}: what do you want to call this round? Type any name, e.g. Main round, Super Over, "
                       f"Decider.{extra}")


async def fw_got_leg_name(update, ctx, text: str) -> None:
    fb = _fb(ctx)
    ctx.user_data.pop("await", None)
    fb["cur_round"] = {"name": text[:40], "components": []}
    template = fb.pop("template", None)
    if template:                                  # "repeat the last round": same comparisons, new name
        fb["cur_round"]["components"] = template
        text_, kb = _round_menu(fb)
        await _say(update, text_, kb)
        return
    await fw_new_component(update, ctx)


async def fw_new_component(update, ctx) -> None:
    _fb(ctx)["cur"] = {"sel": []}
    await fw_pick_dataset(update, ctx)


async def fw_pick_dataset(update, ctx) -> None:
    s, fb = S(ctx), _fb(ctx)
    dss = s.stats.datasets()
    rnd = fb["cur_round"]
    if len(dss) == 1:                                   # nothing to choose
        fb["cur"]["dataset"] = dss[0]
        await fw_pick_count(update, ctx)
        return
    groups = s.dataset_groups()
    head = f"{rnd['name']} - comparison {len(rnd['components']) + 1}: which players are compared?\n"
    if len(groups) > 1 and fb["cur"].get("group") is None:           # step 1: the competition / format
        rows = [[Btn(g, callback_data=f"fw:grp:{i}")] for i, (g, _) in enumerate(groups)]
        rows.append([Btn("✖ Discard this comparison", callback_data="fw:cdiscard")])
        await _say(update, head + "First pick the competition or format.", Kb(rows))
        return
    keys = groups[fb["cur"]["group"]][1] if len(groups) > 1 else dss      # step 2: batting / bowling / ...
    rows = [[Btn(s.dataset_label(d), callback_data=f"fw:ds:{dss.index(d)}")] for d in keys]
    if len(groups) > 1:
        rows.append([Btn("⬅️ Back", callback_data="fw:grpback")])
    rows.append([Btn("✖ Discard this comparison", callback_data="fw:cdiscard")])
    await _say(update, head + "Pick the data they come from.", Kb(rows))


async def fw_pick_count(update, ctx) -> None:
    fb = _fb(ctx)
    await _say(update, f"{fb['cur_round']['name']}: how many players does each team send for this comparison?", Kb(
        [[Btn(str(n), callback_data=f"fw:pp:{n}") for n in (1, 2, 3, 4)],
         [Btn("✖ Discard this comparison", callback_data="fw:cdiscard")]]))


def _stats_kb(s: Service, cur) -> Kb:
    opts = s.stat_options(cur["dataset"])
    btns = [Btn(("✅ " if k in cur["sel"] else "☐ ") + meta["label"], callback_data=f"fw:tog:{i}")
            for i, (k, meta) in enumerate(opts)]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([Btn("Done ▶️", callback_data="fw:cdone")])
    rows.append([Btn("⬅️ Back", callback_data="fw:sback"), Btn("✖ Discard", callback_data="fw:cdiscard")])
    return Kb(rows)


async def fw_pick_stats(update, ctx) -> None:
    s, fb = S(ctx), _fb(ctx)
    await _say(update, f"{fb['cur_round']['name']}: tap the stats to compare (each stat won = 1 point). "
                       f"Lower-is-better stats such as bowling average are handled automatically.",
               _stats_kb(s, fb["cur"]))


def _fw_component_spec(s: Service, cur, taken: list[str]) -> dict:
    opts = dict(s.stat_options(cur["dataset"]))
    crit = [{"stat": k, "label": opts[k]["label"], "better": opts[k]["better"], "decimals": opts[k].get("decimals", 0)}
            for k in opts if k in cur["sel"]]               # keep the menu's order
    reg = s.stats.registry[cur["dataset"]]
    base = reg.get("players") or reg.get("short", cur["dataset"])
    name = base if base not in taken else f"{base} {len(taken) + 1}"
    return {"name": name, "dataset": cur["dataset"], "picks_per_team": cur["picks"], "criteria": crit}


def _round_line(r: dict) -> str:
    comps = " + ".join(f"{c['name']} ({c['picks_per_team']} each: {', '.join(k['label'] for k in c['criteria'])})"
                       for c in r["components"]) or "(no comparisons yet)"
    return f"- {r['name']}: {comps}"


def _round_menu(fb) -> tuple[str, Kb]:
    r = fb["cur_round"]
    text = "Round so far:\n" + _round_line(r)
    rows = []
    if len(r["components"]) < 4:
        rows.append([Btn("➕ Compare another group of players in this round (e.g. bowlers)", callback_data="fw:addcomp")])
    if r["components"]:
        rows.append([Btn("↩️ Undo last comparison", callback_data="fw:undocomp")])
        rows.append([Btn("✔ This round is complete", callback_data="fw:rounddone")])
    rows.append([Btn("🗑 Discard this whole round", callback_data="fw:discardround")])
    return text, Kb(rows)


def _fw_menu(fb) -> tuple[str, Kb]:
    lines = [f"Format '{fb['name']}':"] + [f"{i + 1}. {_round_line(r)[2:]}" for i, r in enumerate(fb["rounds"])]
    rows = [[Btn("➕ Add another round (played only if the round before it is tied)", callback_data="fw:addround")],
            [Btn("🔁 Add a copy of the last round (you choose its name)", callback_data="fw:repeat")]]
    if fb["rounds"]:
        rows.append([Btn("↩️ Undo last round", callback_data="fw:undoround"),
                     Btn("🗑 Delete a round", callback_data="fw:delround")])
    rows.append([Btn("✅ Finish", callback_data="fw:finish"), Btn("✖ Cancel everything", callback_data="fw:cancel")])
    return "\n".join(lines), Kb(rows)


async def _show_fw_menu(update, ctx) -> None:
    fb = _fb(ctx)
    if not fb["rounds"]:
        await fw_ask_round_name(update, ctx)
        return
    text, kb = _fw_menu(fb)
    await _say(update, text, kb)


@handler
async def myformats(update, ctx):
    s = S(ctx)
    fs = s.my_formats(update.effective_user.id)
    if not fs:
        raise UserError("You haven't built any formats yet. Hosts can use /new_format; anyone can build one during /match.")
    rows = []
    for ref, label in fs:
        rows.append([Btn(f"🗑 {label}", callback_data=f"fd:{ref}")])
        if s.is_owner(update.effective_user.id) and ref.startswith("db:") and "(temporary" in label:
            rows.append([Btn("⭐ Make this one permanent", callback_data=f"fp:{ref}")])
    owner = s.is_owner(update.effective_user.id)
    await update.message.reply_text(
        "Your saved formats (tap 🗑 to delete one, or ⭐ to make a temporary one permanent):" if owner
        else "Your saved formats (tap one to delete it):", reply_markup=Kb(rows))


@handler
async def cb_format_permanent(update, ctx):
    q, s = update.callback_query, S(ctx)
    ref = q.data.split(":", 1)[1]
    r = s.db.one("SELECT owner_id FROM formats WHERE id=?", int(ref[3:])) if ref.startswith("db:") else None
    name = s.make_format_permanent(q.from_user.id, ref)
    await q.edit_message_text(f"⭐ '{name}' is now permanent and shows in /available_formats.")
    if r and r["owner_id"] != q.from_user.id:
        await dm(ctx, r["owner_id"], f"⭐ The owner made your format '{name}' permanent. Everyone can now see it.")


@handler
async def cb_format_delete(update, ctx):
    q, s = update.callback_query, S(ctx)
    name = s.delete_format(q.from_user.id, q.data.split(":", 1)[1])
    await q.edit_message_text(f"🗑 Deleted '{name}'.")


@handler
async def cb_fw(update, ctx):
    q, s = update.callback_query, S(ctx)
    fb = _fb(ctx)
    parts = q.data.split(":")
    action, cur = parts[1], fb.get("cur")

    if action == "grp":
        cur["group"] = int(parts[2])
        await fw_pick_dataset(update, ctx)
    elif action == "grpback":
        cur["group"] = None
        await fw_pick_dataset(update, ctx)
    elif action == "ds":
        cur["dataset"] = s.stats.datasets()[int(parts[2])]
        await fw_pick_count(update, ctx)
    elif action == "pp":
        cur["picks"] = int(parts[2])
        await fw_pick_stats(update, ctx)
    elif action == "tog":
        key = s.stat_options(cur["dataset"])[int(parts[2])][0]
        cur["sel"] = [k for k in cur["sel"] if k != key] if key in cur["sel"] else cur["sel"] + [key]
        await q.edit_message_reply_markup(reply_markup=_stats_kb(s, cur))
    elif action == "cdone":
        if not cur["sel"]:
            raise UserError("Pick at least one stat to compare.")
        rnd = fb["cur_round"]
        rnd["components"].append(_fw_component_spec(s, cur, [c["name"] for c in rnd["components"]]))
        fb["cur"] = None
        text, kb = _round_menu(fb)
        await q.edit_message_text(text, reply_markup=kb)
    elif action == "addcomp":
        await fw_new_component(update, ctx)
    elif action == "rounddone":
        if not fb["cur_round"]["components"]:
            raise UserError("Add at least one comparison first.")
        fb["rounds"].append(fb["cur_round"])
        fb["cur_round"] = None
        text, kb = _fw_menu(fb)
        await q.edit_message_text(text, reply_markup=kb)
    elif action == "addround":
        await fw_ask_round_name(update, ctx)
    elif action == "repeat":
        fb["template"] = json.loads(json.dumps(fb["rounds"][-1]["components"]))
        await fw_ask_round_name(update, ctx)
    # ---- undo / delete ----
    elif action == "sback":                       # stats screen -> number of players
        cur["sel"] = []
        await fw_pick_count(update, ctx)
    elif action == "cdiscard":                    # throw away the comparison being built
        fb["cur"] = None
        if fb["cur_round"]["components"]:
            text, kb = _round_menu(fb)
            await q.edit_message_text(text, reply_markup=kb)
        else:
            fb["cur_round"] = None
            await _show_fw_menu(update, ctx)
    elif action == "undocomp":
        if fb["cur_round"]["components"]:
            fb["cur_round"]["components"].pop()
        text, kb = _round_menu(fb)
        await q.edit_message_text(text, reply_markup=kb)
    elif action == "discardround":
        fb["cur_round"], fb["cur"] = None, None
        await _show_fw_menu(update, ctx)
    elif action == "undoround":
        if fb["rounds"]:
            fb["rounds"].pop()
        await _show_fw_menu(update, ctx)
    elif action == "delround":
        rows = [[Btn(f"🗑 {i + 1}. {r['name']}", callback_data=f"fw:del:{i}")] for i, r in enumerate(fb["rounds"])]
        rows.append([Btn("⬅️ Back", callback_data="fw:menu")])
        await q.edit_message_text("Which round do you want to delete?", reply_markup=Kb(rows))
    elif action == "del":
        i = int(parts[2])
        del fb["rounds"][i]
        await _show_fw_menu(update, ctx)
    elif action == "menu":
        await _show_fw_menu(update, ctx)
    elif action == "cancel":
        for k in ("fb", "await", "sm"):
            ctx.user_data.pop(k, None)
        await q.edit_message_text("Cancelled. Nothing was saved.")
    elif action == "finish":
        await q.edit_message_text(
            "Last question: how many times may a team use the same season (year) within one match?\n"
            "(It counts each player-season on its own, e.g. Kohli 2026 as a batter, and applies to every round.)",
            reply_markup=Kb([[Btn("1", callback_data="fw:yl:1"), Btn("2", callback_data="fw:yl:2"),
                              Btn("3", callback_data="fw:yl:3"), Btn("No limit", callback_data="fw:yl:0")]]))
    elif action == "yl":
        fb["ylim"] = int(parts[2])
        if len(fb["rounds"]) > 1:
            await q.edit_message_text(
                "One more: if a round ends level and the match goes on, when should that round's players be revealed?",
                reply_markup=Kb([[Btn("Right after that round", callback_data="fw:rv:each_round")],
                                 [Btn("At the end of the match", callback_data="fw:rv:at_end")]]))
        else:
            await _save_format_from_builder(update, ctx, "each_round")
    elif action == "rv":
        await _save_format_from_builder(update, ctx, parts[2])


def _keep_note(s: Service, uid: int) -> str:
    if s.is_owner(uid):
        return "\n\n⭐ Saved permanently. Everyone can see it with /available_formats."
    return ("\n\nℹ️ Only the owner's formats are kept permanently. This one stays for 7 days unless a "
            "tournament or match uses it.")


async def _save_format_from_builder(update, ctx, reveal: str) -> None:
    q, s, fb = update.callback_query, S(ctx), _fb(ctx)
    spec = {"name": fb["name"], "reveal": reveal,
            "defaults": {"max_year_match": fb["ylim"], "max_year_tourn": 0, "squad_size": 15},
            "rounds": fb["rounds"]}
    ref = s.save_format(q.from_user.id, spec)
    purpose = fb["purpose"]
    ctx.user_data.pop("fb", None)
    if purpose == "single":
        ctx.user_data.setdefault("sm", {})["ref"] = ref
        await q.edit_message_text(f"✅ Format '{spec['name']}' saved." + _keep_note(s, q.from_user.id))
        await sm_ask_invite(update, ctx)
    else:
        await q.edit_message_text(
            f"✅ Format '{spec['name']}' saved:\n{s.describe_format(s.format_by_ref(ref))}\n\n"
            f"The owner can now use it with /new_tournament. "
            f"Tournament settings like squad size and the year limits can be changed with /settings."
            + _keep_note(s, q.from_user.id))


@handler
async def availableformats(update, ctx):
    items = S(ctx).available_formats()
    if not items:
        raise UserError("There are no formats yet.")
    head = ("📚 Available formats\n(Use one with /match in a group. For a tournament, ask the owner.)\n\n")
    chunks, cur = [], head
    for name, desc in items:
        block = f"📋 {name}\n{desc}\n\n"
        if len(cur) + len(block) > 3800:
            chunks.append(cur)
            cur = ""
        cur += block
    chunks.append(cur)
    for c in chunks:
        await update.effective_message.reply_text(c.rstrip())


# ---------------------------------------------------------------- broadcast (owner only)
BROADCAST_DELAY = 0.05          # seconds between sends: stays well under Telegram's flood limits


def _wait_seconds(e: RetryAfter) -> float:
    ra = e.retry_after
    return (ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 1


async def _send_retry(fn, *args, **kw):
    for attempt in range(3):
        try:
            return await fn(*args, **kw)
        except RetryAfter as e:                      # Telegram says "slow down": wait and try again
            if attempt == 2:
                raise
            await asyncio.sleep(_wait_seconds(e))


async def run_broadcast(bot, svc: Service, text: str) -> dict:
    """Send the announcement to every known group (and pin it) and every member who can be messaged."""
    body = f"📣 Announcement\n\n{text}"
    groups, users = svc.broadcast_targets()
    res = {"groups": len(groups), "groups_ok": 0, "pinned": 0, "not_pinned": 0,
           "users": len(users), "users_ok": 0, "unreachable": 0}
    for chat_id in groups:
        try:
            m = await _send_retry(bot.send_message, chat_id, body)
            res["groups_ok"] += 1
        except (Forbidden, BadRequest):               # removed from the group, or it no longer exists
            svc.note_chat(chat_id, "", active=False)
            continue
        except TelegramError:
            continue
        try:
            await _send_retry(bot.pin_chat_message, chat_id, m.message_id, disable_notification=True)
            res["pinned"] += 1
        except TelegramError:                         # the bot is not an admin with the "pin messages" right
            res["not_pinned"] += 1
        await asyncio.sleep(BROADCAST_DELAY)
    for uid in users:
        try:
            await _send_retry(bot.send_message, uid, body)
            res["users_ok"] += 1
        except Forbidden:                             # blocked the bot: don't try again next time
            svc.mark_dm(uid, False)
            res["unreachable"] += 1
        except TelegramError:
            res["unreachable"] += 1
        await asyncio.sleep(BROADCAST_DELAY)
    return res


def broadcast_summary(r: dict) -> str:
    lines = ["✅ Announcement sent.",
             f"Groups: reached {r['groups_ok']} of {r['groups']}, pinned in {r['pinned']}."]
    if r["not_pinned"]:
        lines.append(f"Couldn't pin in {r['not_pinned']} group(s): make me an admin with the 'Pin messages' right there.")
    lines.append(f"Members: reached {r['users_ok']} of {r['users']}."
                 + (f" {r['unreachable']} could not be reached (they blocked me)." if r["unreachable"] else ""))
    return "\n".join(lines)


@handler
async def announce_cmd(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    if not s.is_owner(uid):
        raise UserError("Only the owner can send announcements.")
    if update.effective_chat.type != ChatType.PRIVATE:
        raise UserError("Use /broadcast in a private chat with me, so it can't land in a group by mistake.")
    parts = (update.effective_message.text or "").split(None, 1)
    text = parts[1].strip() if len(parts) > 1 else ""
    if not text:
        raise UserError("Usage: /broadcast <your message> (it can be several lines).")
    if len(text) > 3500:
        raise UserError("That message is too long (limit about 3500 characters).")
    groups, users = s.broadcast_targets()
    ctx.user_data["bc_text"] = text
    await update.effective_message.reply_text(
        f"📣 Preview:\n\n{text}\n\n— — —\nThis goes to {len(groups)} group(s) (pinned where I'm allowed) and "
        f"{len(users)} member(s). Send it?",
        reply_markup=Kb([[Btn("✅ Send to everyone", callback_data="bc:go"), Btn("✖ Cancel", callback_data="bc:no")]]))


@handler
async def cb_broadcast(update, ctx):
    q, s = update.callback_query, S(ctx)
    if not s.is_owner(q.from_user.id):
        raise UserError("Only the owner can send announcements.")
    text = ctx.user_data.pop("bc_text", None)
    if q.data == "bc:no" or not text:
        await q.edit_message_text("Cancelled." if q.data == "bc:no" else "That preview expired. Run /broadcast again.")
        return
    await q.edit_message_text("📤 Sending... I'll tell you when it's done.")

    async def job():
        try:
            summary = broadcast_summary(await run_broadcast(ctx.bot, s, text))
        except Exception as e:                        # never fail silently
            log.exception("broadcast failed")
            summary = f"⚠️ The announcement stopped with an error: {e}"
        await ctx.bot.send_message(q.from_user.id, summary)

    task = asyncio.create_task(job())                 # in the background, so the bot stays responsive
    tasks = ctx.application.bot_data.setdefault("tasks", set())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def on_my_chat_member(update, ctx):
    """The bot was added to / removed from a group, or a person blocked / unblocked it."""
    ch, s = update.my_chat_member, S(ctx)
    chat, status = ch.chat, ch.new_chat_member.status
    if chat.type in GROUP_TYPES:
        s.note_chat(chat.id, chat.title, active=status in ("member", "administrator"))
    elif chat.type == ChatType.PRIVATE:
        s.mark_dm(chat.id, status not in ("kicked", "left"))


# ---------------------------------------------------------------- squad details (linked-group members)
def strike(text: str) -> str:
    """Draw a line through the text (works in plain Telegram messages)."""
    return "".join(ch + "\u0336" if not ch.isspace() else ch for ch in text)


def squad_details_text(s: Service, t, tm) -> str:
    tid = t["id"]
    squad = s.squad_of(tm["id"])
    lines = [f"📋 {tm['name']} - {t['name']} (#{tid})",
             f"👤 Team owner{'s' if len(s.owners_of(tm['id'])) > 1 else ''}: {s.owners_label(tm['id'])}", "",
             f"🧢 Players ({len(squad)})" + ("" if tm["locked"] else " - still being built")]
    lines += [f"• {r['player']} ({s.player_roles(tid, r['player']) or '-'})" for r in squad] or ["(no players yet)"]
    lines += ["", "📅 Years used so far (finished matches only)"]
    usage = s.squad_usage(tid, tm["id"])
    if not usage:
        lines.append("None yet.")
    for u in usage:
        role = s.dataset_short(u["dataset"])
        n, left = u["n"], u["left"]
        used = "once" if n == 1 else f"{n} times"
        label = f"{u['player']} {u['year']} ({role})"
        if left is not None and left <= 0:
            lines.append(f"• {strike(label)} - used {used}, exhausted")
        else:
            lines.append(f"• {label} - used {used}" + (f", {left} use(s) left" if left is not None else ""))
    lines.append("")
    lines.append("Struck-out years can't be picked any more (limits count finished matches here; the bot also counts "
                 "matches in progress).")
    return "\n".join(lines)


async def _reply_chunks(msg, text: str) -> None:
    while text:
        cut = text if len(text) <= 3900 else text[:text.rfind("\n", 0, 3900)]
        await msg.reply_text(cut)
        text = text[len(cut):].lstrip("\n")


@handler
async def squaddetails(update, ctx):
    s, chat, uid = S(ctx), update.effective_chat, update.effective_user.id
    usage = "/squad_details <tournament id> <squad name>"
    tid = arg_int(ctx, 0, usage)
    if len(ctx.args) < 2:
        raise UserError("Usage: " + usage)
    t = s.tournament(tid)
    if s.is_single(tid):
        raise UserError("Friendly matches have no squads.")
    if not s.can_see_squad(uid, chat.id, chat.type in GROUP_TYPES, tid):
        raise UserError("Squads can be viewed from a group linked to that tournament "
                        "(the host links one with /link_group).")
    tm = s.find_team_by_name(tid, " ".join(ctx.args[1:]))
    await _reply_chunks(update.effective_message, squad_details_text(s, t, tm))


# ---------------------------------------------------------------- removing things (owner; hosts for early mistakes)
def _confirm_kb(data: str) -> Kb:
    return Kb([[Btn("🗑 Yes, delete", callback_data=f"dx:{data}"), Btn("✖ Keep it", callback_data="dx:no")]])


@handler
async def deletetournament(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    if not s.is_owner(uid):
        raise UserError("Only the owner can delete a tournament.")
    tid = arg_int(ctx, 0, "/delete_tournament <tournament id>")
    t = s.tournament(tid)
    if s.is_single(tid):
        raise UserError("That is a friendly match, not a tournament.")
    await update.message.reply_text(
        f"Delete tournament #{tid} '{t['name']}'?\nThis permanently removes its {len(s.teams_of(tid))} team(s), "
        f"squads, {len(s.matches_of(tid))} match(es), results, hosts and linked groups. This can't be undone.",
        reply_markup=_confirm_kb(f"t:{tid}"))


@handler
async def removeteam(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tm = s.team(arg_int(ctx, 0, "/remove_team <team id>   (ids are in /teams <tournament id>)"))
    if not s.is_owner(uid):
        s.require_host_of(uid, tm["tournament_id"])
    n = len(s._team_matches(tm["id"]))
    await update.message.reply_text(
        f"Remove team '{tm['name']}' (owner: {s.owners_label(tm['id'])}) from "
        f"'{s.tournament(tm['tournament_id'])['name']}'?\nIts squad of {len(s.squad_of(tm['id']))} player(s)"
        + (f" and its {n} match(es) with results" if n else "") + " will be deleted.",
        reply_markup=_confirm_kb(f"tm:{tm['id']}"))


@handler
async def deletematch(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    m = s.match(arg_int(ctx, 0, "/delete_match <match id>"))
    if not s.is_owner(uid):
        s.require_host_of(uid, m["tournament_id"])
    a, b = s.team(m["team_a"]), s.team(m["team_b"])
    await update.message.reply_text(
        f"Delete match {m['id']} ({a['name']} vs {b['name']}, status: {m['status']})? Its picks and result go too.",
        reply_markup=_confirm_kb(f"m:{m['id']}"))


@handler
async def changeowner(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tm = s.team(arg_int(ctx, 0, "/change_owner <team id> @newowner"))
    new = await _target_user(update, ctx, 1)
    before = s.owners_of(tm["id"])
    s.set_team_owner(uid, tm["id"], new)
    await update.message.reply_text(f"✅ '{tm['name']}' now belongs only to {s.user_label(new)}. "
                                    f"The squad stays as it is.")
    await dm(ctx, new, f"You are now the owner of '{tm['name']}'. Use /squad to see or edit its squad.")
    for o in before:
        if o != new:
            await dm(ctx, o, f"You are no longer an owner of '{tm['name']}'.")


@handler
async def addowner(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tm = s.team(arg_int(ctx, 0, "/add_owner <team id> @user"))
    new = await _target_user(update, ctx, 1)
    s.add_team_owner(uid, tm["id"], new)
    await update.message.reply_text(f"✅ {s.user_label(new)} is now a co-owner of '{tm['name']}'. "
                                    f"Owners: {s.owners_label(tm['id'])}.")
    await dm(ctx, new, f"You are now a co-owner of '{tm['name']}'. Use /squad to see or edit its squad.")


@handler
async def removeowner(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tm = s.team(arg_int(ctx, 0, "/remove_owner <team id> @user"))
    who = await _target_user(update, ctx, 1)
    s.remove_team_owner(uid, tm["id"], who)
    await update.message.reply_text(f"✅ {s.user_label(who)} no longer owns '{tm['name']}'. "
                                    f"Owners: {s.owners_label(tm['id'])}.")
    await dm(ctx, who, f"You are no longer an owner of '{tm['name']}'.")


@handler
async def restoreformats(update, ctx):
    n = S(ctx).restore_builtin_formats(update.effective_user.id)
    await update.message.reply_text(f"✅ Brought back {n} built-in format(s)." if n else "No built-in format was removed.")


@handler
async def cb_confirm_delete(update, ctx):
    q, s, uid = update.callback_query, S(ctx), update.callback_query.from_user.id
    kind, _, rid = q.data[3:].partition(":")
    if kind == "no":
        await q.edit_message_text("Okay, nothing was deleted.")
        return
    rid = int(rid)
    if kind == "t":
        name = s.delete_tournament(uid, rid)
        await q.edit_message_text(f"🗑 Tournament '{name}' deleted.")
    elif kind == "tm":
        tm = s.team(rid)
        owners = s.owners_of(rid)
        name, n = s.remove_team(uid, rid)
        await q.edit_message_text(f"🗑 Team '{name}' removed" + (f" with {n} match(es)." if n else "."))
        for o in owners:
            await dm(ctx, o, f"Your team '{name}' was removed from the tournament.")
    elif kind == "sm":
        m = s.match(rid)
        s.stop_match(uid, rid)
        await q.edit_message_text(f"⏹ Match {rid} stopped and reset. Start it again with /start_match {rid}.")
        for team_id in (m["team_a"], m["team_b"]):
            await dm_owners(ctx, team_id, f"⏹ The host stopped match {rid}. Your picks for it were cleared; "
                                          f"you'll get new buttons when it is started again.")
        await broadcast(ctx, m["tournament_id"], [f"⏹ Match {rid} was stopped by the host and will be played again."])
    elif kind == "m":
        s.delete_match(uid, rid)
        await q.edit_message_text(f"🗑 Match {rid} deleted.")


# ---------------------------------------------------------------- tournament structure (stages)
@handler
async def available_tournament_formats(update, ctx):
    s = S(ctx)
    items = s.public_tformats()
    head = ("🗂 Tournament formats (hosts choose one with /tournament_format <id>)\n\n"
            "• Free fixtures - the host creates every match by hand\n\n")
    blocks = [f"🏆 {spec['name']}\n{s.describe_tformat(spec)}\n" for _ref, spec in items]
    for text in chunk_text(head, blocks):
        await update.effective_message.reply_text(text.rstrip())


def chunk_text(head: str, blocks: list[str], limit: int = 3800) -> list[str]:
    out, cur = [], head
    for b in blocks:
        if len(cur) + len(b) + 1 > limit:
            out.append(cur)
            cur = ""
        cur += b + "\n"
    out.append(cur)
    return out


@handler
async def tournamentformat(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tid = arg_int(ctx, 0, "/tournament_format <tournament id>")
    t = s.require_host_of(uid, tid)
    spec = s.tspec(t)
    cur = (f"Current structure: {spec['name']}\n{s.describe_tformat(spec)}" if spec
           else "Current structure: free fixtures (you create every match with /fixture).")
    opts = s.available_tformats(uid)
    ctx.user_data["tf_opts"] = [r for r, _ in opts]
    rows = [[Btn("Free fixtures (manual)", callback_data=f"tf:set:{tid}:-1")]]
    rows += [[Btn(name, callback_data=f"tf:set:{tid}:{i}")] for i, (_r, name) in enumerate(opts)]
    rows.append([Btn("🛠 Build my own", callback_data=f"tf:build:{tid}")])
    await update.message.reply_text(cur + "\n\nChoose a structure:", reply_markup=Kb(rows))


def _tb_state(ctx) -> dict:
    st = ctx.user_data.get("tb")
    if not st:
        raise UserError("That menu expired. Send /tournament_format <id> again.")
    return st


def _tb_stage_text(s: Service, stages: list[dict]) -> str:
    if not stages:
        return "No stages yet."
    return s.describe_tformat({"name": "x", "stages": stages})


async def _tb_type_screen(update, ctx, dm_target: int | None = None):
    st = _tb_state(ctx)
    st["cur"] = {}
    rows = [[Btn("Single round robin", callback_data="tb:type:rr1"), Btn("Double round robin", callback_data="tb:type:rr2")],
            [Btn("Group stage", callback_data="tb:type:groups")],
            [Btn("IPL playoffs (4 teams)", callback_data="tb:type:ipl")],
            [Btn("Classic KO (4 teams)", callback_data="tb:type:classic"),
             Btn("Super 3 KO (3 teams)", callback_data="tb:type:super3")]]
    if st["stages"]:
        rows.append([Btn("↩️ Undo last stage", callback_data="tb:undo")])
    rows.append([Btn("✖ Cancel", callback_data="tb:cancel")])
    text = (f"🛠 Building a tournament structure\n\n{_tb_stage_text(S(ctx), st['stages'])}\n\n"
            f"Stage {len(st['stages']) + 1}: what kind of stage is it?")
    if dm_target:                                       # started in a group: continue privately
        if not await dm(ctx, dm_target, text, reply_markup=Kb(rows)):
            raise UserError("Open a chat with me and press /start first, then try again. "
                            "(The builder asks you to type a name, which only works in a private chat.)")
        return
    await _say(update, text, Kb(rows))


async def _tb_finish_stage(update, ctx, stage: dict, last: bool):
    st = _tb_state(ctx)
    st["stages"].append(stage)
    if last:
        try:
            S(ctx).validate_tformat({"name": "x", "stages": st["stages"]})
        except UserError as e:
            st["stages"].pop()
            await _say(update, f"⚠️ {e}\n\nLet's choose that stage again.")
            await _tb_type_screen(update, ctx)
            return
        ctx.user_data["await"] = {"kind": "tb_name"}
        await _say(update, f"{_tb_stage_text(S(ctx), st['stages'])}\n\nType a name for this tournament format:")
        return
    await _tb_type_screen(update, ctx)


@handler
async def cb_tb(update, ctx):
    q, s = update.callback_query, S(ctx)
    parts = q.data.split(":")
    action = parts[1]
    st = _tb_state(ctx)
    cur = st["cur"]
    if action == "type":
        kind = parts[2]
        cur["type"] = kind
        if kind in ("ipl", "classic", "super3"):
            await _tb_finish_stage(update, ctx, {"type": kind}, last=True)
        elif kind == "groups":
            await _say(update, "How many groups?", Kb([[Btn(str(n), callback_data=f"tb:g:{n}") for n in (2, 3, 4)],
                                                      [Btn(str(n), callback_data=f"tb:g:{n}") for n in (5, 6, 8)]]))
        else:
            rows = [[Btn(str(n), callback_data=f"tb:q:{n}") for n in (2, 3, 4)],
                    [Btn(str(n), callback_data=f"tb:q:{n}") for n in (5, 6, 8)],
                    [Btn("None: this is the last stage, the table topper wins", callback_data="tb:q:0")]]
            await _say(update, "How many teams qualify for the next stage?", Kb(rows))
    elif action == "g":
        cur["groups"] = int(parts[2])
        await _say(update, "Inside each group, do teams play each other once or twice?", Kb(
            [[Btn("Once (single round robin)", callback_data="tb:in:rr1"),
              Btn("Twice (double round robin)", callback_data="tb:in:rr2")]]))
    elif action == "in":
        cur["inner"] = parts[2]
        await _say(update, "How many teams from EACH group go on?", Kb([[Btn(str(n), callback_data=f"tb:q:{n}")
                                                                          for n in (1, 2, 3, 4)]]))
    elif action == "q":
        n = int(parts[2])
        stage = dict(cur)
        stage["qualify"] = n
        await _tb_finish_stage(update, ctx, stage, last=(n == 0))
    elif action == "undo":
        if st["stages"]:
            st["stages"].pop()
        await _tb_type_screen(update, ctx)
    elif action == "cancel":
        ctx.user_data.pop("tb", None)
        ctx.user_data.pop("await", None)
        await q.edit_message_text("Cancelled.")


async def tb_got_name(update, ctx, text: str):
    s, uid = S(ctx), update.effective_user.id
    st = _tb_state(ctx)
    spec = {"name": text.strip(), "stages": st["stages"]}
    ref = s.save_tformat(uid, spec)
    ctx.user_data.pop("await", None)
    ctx.user_data.pop("tb", None)
    note = ("⭐ Saved permanently; everyone sees it in /available_tournament_formats." if s.is_owner(uid) else
            "It is yours for 7 days unless a tournament uses it (only the owner's formats are permanent).")
    msg = f"✅ '{spec['name']}' saved. {note}"
    if st.get("tid"):
        s.set_tformat(uid, st["tid"], ref)
        msg += f"\nIt is now the structure of tournament #{st['tid']}. Start it with /start_tournament {st['tid']}."
    await update.message.reply_text(msg)


@handler
async def cb_tf(update, ctx):
    q, s, uid = update.callback_query, S(ctx), update.callback_query.from_user.id
    parts = q.data.split(":")
    action, tid = parts[1], int(parts[2])
    s.require_host_of(uid, tid)
    if action == "build":
        ctx.user_data["tb"] = {"tid": tid, "stages": [], "cur": {}}
        if update.effective_chat.type != ChatType.PRIVATE:        # typing the name only works in a private chat
            await _tb_type_screen(update, ctx, dm_target=uid)
            await q.edit_message_text("📩 I've sent you the builder in a private message. Continue there.")
            return
        await _tb_type_screen(update, ctx)
        return
    i = int(parts[3])
    opts = ctx.user_data.get("tf_opts") or []
    ref = "" if i < 0 else opts[i] if i < len(opts) else None
    if ref is None:
        raise UserError("That menu expired. Send /tournament_format again.")
    name = s.set_tformat(uid, tid, ref)
    spec = s.tformat_by_ref(ref)
    text = f"✅ Tournament #{tid} now uses: {name}"
    if spec:
        text += f"\n{s.describe_tformat(spec)}\n\nWhen all squads are in, run /start_tournament {tid}."
    else:
        text += f"\nCreate matches with /fixture {tid}."
    await q.edit_message_text(text)


@handler
async def mytournamentformats(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    items = s.my_tformats(uid)
    if not items:
        raise UserError("You haven't built any tournament structures. Use /tournament_format <id> and 🛠 Build my own.")
    rows = []
    for ref, label, perm in items:
        rows.append([Btn(f"🗑 {label}", callback_data=f"tfd:{ref}")])
        if s.is_owner(uid) and not perm:
            rows.append([Btn("⭐ Make this one permanent", callback_data=f"tfp:{ref}")])
    await update.message.reply_text("Your tournament structures:", reply_markup=Kb(rows))


@handler
async def cb_tformat_manage(update, ctx):
    q, s, uid = update.callback_query, S(ctx), update.callback_query.from_user.id
    kind, ref = q.data.split(":", 1)
    if kind == "tfd":
        await q.edit_message_text(f"🗑 Deleted '{s.delete_tformat(uid, ref)}'.")
    else:
        await q.edit_message_text(f"⭐ '{s.make_tformat_permanent(uid, ref)}' is now permanent.")


@handler
async def starttournament(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tid = arg_int(ctx, 0, "/start_tournament <tournament id>")
    msgs = s.start_tournament(uid, tid)
    await update.message.reply_text("▶️ Tournament started. Fixtures were generated (create more with /fixture, "
                                    "remove with /delete_match). Start each match with /start_match <match id>.")
    await broadcast(ctx, tid, msgs)


@handler
async def advance(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tid = arg_int(ctx, 0, "/advance <tournament id>")
    msgs = s.advance_stage(uid, tid)
    await update.message.reply_text("✅ Stage ended.")
    await broadcast(ctx, tid, msgs)


@handler
async def promote(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tid = arg_int(ctx, 0, "/promote <tournament id> <team id>")
    await update.message.reply_text("✅ " + s.promote_team(uid, tid, arg_int(ctx, 1, "/promote <tournament id> <team id>")))


@handler
async def disqualify(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tid = arg_int(ctx, 0, "/disqualify <tournament id> <team id>")
    msgs = s.disqualify_team(uid, tid, arg_int(ctx, 1, "/disqualify <tournament id> <team id>"))
    await update.message.reply_text("Done.")
    await broadcast(ctx, tid, msgs)


@handler
async def reinstate(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tid = arg_int(ctx, 0, "/reinstate <tournament id> <team id>")
    msgs = s.disqualify_team(uid, tid, arg_int(ctx, 1, "/reinstate <tournament id> <team id>"), undo=True)
    await update.message.reply_text(msgs[0])


# ---------------------------------------------------------------- limits per stage and category
async def _limits_screen(update, ctx, tid: int, note: str = ""):
    s = S(ctx)
    t = s.tournament(tid)
    rules = s.limits_of(tid)
    lines = [f"Limits for #{tid} {t['name']}", "",
             f"Whole tournament (all categories): {t['max_year_tourn'] or 'no limit'}  - /settings {tid} maxyear_tourn <n>",
             f"Inside one match: {t['max_year_match'] or 'no limit'}  - /settings {tid} maxyear_match <n>"]
    lines += [f"• {s.describe_limit(t, r)}" for r in rules] or ["No extra limits yet."]
    rows = [[Btn(f"🗑 {s.describe_limit(t, r)[:48]}", callback_data=f"lm:del:{tid}:{r['id']}")] for r in rules]
    rows.append([Btn("➕ Add a limit", callback_data=f"lm:new:{tid}")])
    await _say(update, (note + "\n\n" if note else "") + "\n".join(lines), Kb(rows))


@handler
async def limits(update, ctx):
    tid = arg_int(ctx, 0, "/limits <tournament id>")
    S(ctx).require_host_of(update.effective_user.id, tid)
    await _limits_screen(update, ctx, tid)


@handler
async def cb_limits(update, ctx):
    q, s, uid = update.callback_query, S(ctx), update.callback_query.from_user.id
    parts = q.data.split(":")
    action, tid = parts[1], int(parts[2])
    t = s.require_host_of(uid, tid)
    if action == "del":
        s.remove_limit(uid, tid, int(parts[3]))
        await _limits_screen(update, ctx, tid, "🗑 Limit removed.")
        return
    if action == "new":
        ctx.user_data["lm"] = {"tid": tid, "stages": [], "dataset": ""}
        if s.stage_count(t) == 1:
            action = "stdone"
        else:
            await _lm_stage_screen(update, ctx)
            return
    lm = ctx.user_data.get("lm")
    if not lm or lm["tid"] != tid:
        raise UserError("That menu expired. Send /limits again.")
    if action == "st":
        i = int(parts[3])
        lm["stages"] = [x for x in lm["stages"] if x != i] if i in lm["stages"] else lm["stages"] + [i]
        await _lm_stage_screen(update, ctx)
    elif action == "stall":
        lm["stages"] = []
        action = "stdone"
    if action == "stdone":
        cats = s.format_datasets(tid)
        lm["cats"] = cats
        rows = [[Btn("Every category (each is counted separately)", callback_data=f"lm:cat:{tid}:-1")]]
        rows += [[Btn(s.dataset_label(d), callback_data=f"lm:cat:{tid}:{i}")] for i, d in enumerate(cats)]
        await _say(update, "Which category does it apply to? (Batters, bowlers, all-rounders, keepers... are separate "
                           "categories, so each can have its own limit.)", Kb(rows))
    elif action == "cat":
        i = int(parts[3])
        lm["dataset"] = "" if i < 0 else lm["cats"][i]
        await _say(update, "How many times can the same player-year be used (by one team) in that scope?",
                   Kb([[Btn(str(n), callback_data=f"lm:n:{tid}:{n}") for n in (1, 2, 3, 4, 5)]]))
    elif action == "n":
        s.add_limit(uid, tid, lm["stages"], lm["dataset"], int(parts[3]))
        ctx.user_data.pop("lm", None)
        await _limits_screen(update, ctx, tid, "✅ Limit added.")


async def _lm_stage_screen(update, ctx):
    s, lm = S(ctx), ctx.user_data["lm"]
    t = s.tournament(lm["tid"])
    rows = [[Btn(("✅ " if i in lm["stages"] else "▫️ ") + f"Stage {i + 1}: {s.stage_title(t, i)}",
                 callback_data=f"lm:st:{lm['tid']}:{i}")] for i in range(s.stage_count(t))]
    rows.append([Btn("All stages", callback_data=f"lm:stall:{lm['tid']}"),
                 Btn("Done ➡️", callback_data=f"lm:stdone:{lm['tid']}")])
    await _say(update, "Which stages does the limit cover? Tick several to share one combined limit "
                       "(e.g. stages 1 and 2 together).", Kb(rows))


# ---------------------------------------------------------------- shapeshift
@handler
async def shapeshift(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tid = arg_int(ctx, 0, "/shape_shift <tournament id> <team name> <player name> <year>")
    rid, team_name, what = s.request_shapeshift(uid, tid, ctx.args[1:])
    await update.effective_message.reply_text(f"📨 Request sent to the host: let {what} be used in more than one "
                                              f"category for {team_name}.")
    for h in s.notify_ids(tid):
        await dm(ctx, h, f"🔀 {s.user_label(uid)} ({team_name}, tournament #{tid}) asks to use {what} in more than one "
                         f"category.", reply_markup=Kb([[Btn("✅ Allow", callback_data=f"ss:ok:{rid}"),
                                                         Btn("✖ Refuse", callback_data=f"ss:no:{rid}")]]))


@handler
async def cb_shapeshift(update, ctx):
    q, s, uid = update.callback_query, S(ctx), update.callback_query.from_user.id
    _, verb, rid = q.data.split(":")
    r = s.resolve_shapeshift(uid, int(rid), verb == "ok")
    word = "allowed ✅" if verb == "ok" else "refused ✖"
    await q.edit_message_text(f"{r['player']} {r['year']} ({s.team(r['team_id'])['name']}): {word}")
    await dm(ctx, r["requester_id"], f"The host {word} your request for {r['player']} {r['year']}.")


# ---------------------------------------------------------------- tournament statistics
@handler
async def tournamentstats(update, ctx):
    s = S(ctx)
    tid = arg_int(ctx, 0, "/tournament_stats <tournament id> [player name]")
    t = s.tournament(tid)
    if s.is_single(tid):
        raise UserError("Friendly matches have no tournament statistics.")
    rows = s.tournament_stats(tid, " ".join(ctx.args[1:]))
    if not rows:
        raise UserError("No player-year has finished a round yet." if len(ctx.args) < 2 else "Nothing for that name.")
    lines = [f"{i}. {r['player']} {r['year']} ({s.dataset_short(r['dataset'])}, {r['team']}) - "
             f"won {r['w']}, lost {r['l']}, tied {r['t']}" for i, r in enumerate(rows[:40], 1)]
    head = f"📈 {t['name']} - rounds won and lost per player-year (just for fun)\n" \
           + (f"Top 40 of {len(rows)}. Add a name to search.\n" if len(rows) > 40 else "")
    for text in chunk(head, lines):
        await update.effective_message.reply_text(text)


# ---------------------------------------------------------------- /stat_check
STAT_SHORT = {"HS_num": "HS", "MD_num": "MD", "Bowl_Ave": "BAve", "Bowl_SR": "BSR", "Ct_Wk": "CtWk", "Ct_Fi": "CtFi",
              "DisPerInns": "D/Inn", "0": "Duck", "50+": "50+", "Mdns": "Mdn"}


def _fmt_stat(col: str, spec: dict, rec: dict) -> str:
    v = rec.get("HS") if col == "HS_num" and rec.get("HS") is not None else rec.get(col)
    if v is None or (isinstance(v, float) and v != v):
        return "-"
    if isinstance(v, str):
        return v
    dec = spec.get("decimals")
    return f"{v:.{dec}f}" if dec else f"{v:.0f}"


def stat_table_pages(s: Service, dataset: str, player: str, per_page: int = 38) -> list[str]:
    """Season-by-season stats of a player as monospaced HTML blocks (one per page), with career totals of the counts."""
    spec = s.stats.registry[dataset]["stats"]
    cols = list(spec)
    recs = s.stats.season_rows(dataset, player)
    header = ["Year"] + [STAT_SHORT.get(c, c) for c in cols]
    rows = [[str(y)] + [_fmt_stat(c, spec[c], recs[y]) for c in cols] for y in sorted(recs)]
    total = ["Total"]
    for c in cols:
        vals = [recs[y].get("HS_num" if c == "HS_num" else c) for y in recs]
        vals = [v for v in vals if v is not None and not (isinstance(v, float) and v != v)]
        if c == "MD_num" or c == "HS_num":
            total.append(_fmt_stat(c, spec[c], {"HS": None, c: max(vals)}) if vals else "-")
            if c == "HS_num" and vals:
                best = max(recs.values(), key=lambda r: (r.get("HS_num") or -1))
                total[-1] = str(best.get("HS") or f"{max(vals):.0f}")
        elif spec[c].get("decimals"):
            total.append("-")                                   # averages and rates can't be added up
        else:
            total.append(f"{sum(vals):.0f}" if vals else "-")
    widths = [max(len(r[i]) for r in [header, total] + rows) for i in range(len(header))]
    fmt = lambda r: " ".join(x.rjust(w) if i else x.ljust(w) for i, (x, w) in enumerate(zip(r, widths)))   # noqa: E731
    pages = []
    for i in range(0, len(rows), per_page):
        body = [fmt(header)] + [fmt(r) for r in rows[i:i + per_page]]
        if i + per_page >= len(rows):
            body += [fmt(total)]
        pages.append("<pre>" + html.escape("\n".join(body)) + "</pre>")
    return pages


def _ck_state(ctx) -> dict:
    st = ctx.user_data.get("ck")
    if not st:
        raise UserError("That menu expired. Send /stat_check <player name> again.")
    return st


async def _ck_formats(update, ctx, edit: bool):
    s, st = S(ctx), _ck_state(ctx)
    ds = s.stats.datasets_with(st["player"])
    st["ds"] = ds
    rows, row = [], []
    for i, d in enumerate(ds):
        row.append(Btn(s.dataset_label(d).replace(" (per year)", "").replace(" (per season)", ""), callback_data=f"ck:d:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    text = f"📈 {st['player']}\\nWhich format do you want to see?"
    if edit:
        await update.callback_query.edit_message_text(text, reply_markup=Kb(rows))
    else:
        await update.effective_message.reply_text(text, reply_markup=Kb(rows))


@handler
async def statscheck(update, ctx):
    s = S(ctx)
    if not ctx.args:
        raise UserError("Usage: /stat_check <player name>   e.g. /stat_check kohli")
    query = " ".join(ctx.args)
    cands = s.stats.search_any(list(s.stats.frames), query)
    if not cands:
        raise UserError("No player found. Try another spelling (the surname alone works).")
    ctx.user_data["ck"] = {"cands": cands, "player": cands[0] if len(cands) == 1 else None}
    if len(cands) == 1:
        await _ck_formats(update, ctx, edit=False)
        return
    await update.effective_message.reply_text("Which player?", reply_markup=Kb(
        [[Btn(c, callback_data=f"ck:p:{i}")] for i, c in enumerate(cands)]))


@handler
async def cb_statscheck(update, ctx):
    q, s = update.callback_query, S(ctx)
    st = _ck_state(ctx)
    parts = q.data.split(":")
    if parts[1] == "p":
        st["player"] = st["cands"][int(parts[2])]
        await _ck_formats(update, ctx, edit=True)
    elif parts[1] == "m":
        await _ck_formats(update, ctx, edit=True)
    elif parts[1] == "d":
        dataset = st["ds"][int(parts[2])]
        pages = stat_table_pages(s, dataset, st["player"])
        head = f"📈 {st['player']} - {s.dataset_label(dataset)}\\n(lower is better for: " + \
               (", ".join(STAT_SHORT.get(c, c) for c, v in s.stats.registry[dataset]["stats"].items() if v["better"] == "low")
                or "none") + ")\\n"
        back = Kb([[Btn("⬅️ Other formats", callback_data="ck:m")]])
        await q.edit_message_text(head + pages[0], parse_mode="HTML", reply_markup=back if len(pages) == 1 else None)
        for i, extra in enumerate(pages[1:], 2):
            await q.message.reply_text(extra, parse_mode="HTML", reply_markup=back if i == len(pages) else None)


# ---------------------------------------------------------------- single matches
async def _open_dm_hint(ctx) -> str:
    uname = getattr(ctx.bot, "username", None)
    return f"https://t.me/{uname}?start=match" if uname else "my profile"


@handler
async def match_cmd(update, ctx):
    s, u, chat = S(ctx), update.effective_user, update.effective_chat
    if chat.type not in GROUP_TYPES:
        raise UserError("Use /match inside the group where you want to play, so I know where to post the result.")
    ctx.user_data["sm"] = {"chat_id": chat.id, "title": chat.title or ""}
    fmts = s.list_formats(u.id)
    rows = [[Btn(label, callback_data=f"sm:fmt:{i}")] for i, (_ref, label) in enumerate(fmts)]
    rows.append([Btn("🛠 Build my own format", callback_data="sm:new")])
    ok = await dm(ctx, u.id, "⚔️ Let's set up your match. Which format?", reply_markup=Kb(rows))
    if ok:
        await update.message.reply_text(f"{u.first_name}, check your DM with me to set up the match 📩")
    else:
        await update.message.reply_text(
            f"{u.first_name}, I can't DM you yet. Open {await _open_dm_hint(ctx)}, press Start, then send /match again.")


async def sm_ask_invite(update, ctx) -> None:
    await _say(update, "Who do you want to play?", Kb([
        [Btn("🌍 Open challenge (anyone in the group can accept)", callback_data="sm:open")],
        [Btn("👤 Invite a specific person", callback_data="sm:inv")]]))


async def sm_got_invite(update, ctx, text: str) -> None:
    s = S(ctx)
    try:
        invited = s.find_user(text)
    except UserError as e:
        await update.message.reply_text(f"{e}\nSend another @username, or /cancel.")
        return
    ctx.user_data.pop("await", None)
    await sm_post_challenge(update, ctx, invited["id"])


async def sm_post_challenge(update, ctx, invited_id: int | None) -> None:
    s, uid = S(ctx), update.effective_user.id
    sm = ctx.user_data.get("sm")
    if not sm or "ref" not in sm:
        raise UserError("That setup expired. Send /match in the group again.")
    tid = s.create_challenge(uid, sm["chat_id"], sm["title"], sm["ref"], invited_id)
    fmt = s.format_by_ref(sm["ref"])
    t = s.tournament(tid)
    who = s.user_label(invited_id) if invited_id else "anyone in this group"
    text = (f"⚔️ {s.user_label(uid)} challenges {who} to a stat battle!\n\n"
            f"Format: {fmt.name}\n{s.describe_format(fmt)}\n"
            f"A season (year) can be used {t['max_year_match'] or 'any number of'} time(s) per team.\n\n"
            f"{'Tap Accept to play!' if not invited_id else s.user_label(invited_id) + ', tap Accept to play!'}")
    kb = Kb([[Btn("✅ Accept", callback_data=f"sj:{tid}"), Btn("❌ Cancel", callback_data=f"sc:{tid}")]])
    try:
        await ctx.bot.send_message(sm["chat_id"], text, reply_markup=kb)
    except TelegramError:
        raise UserError("I couldn't post in that group. Make sure I'm still in it, then send /match there again.")
    ctx.user_data.pop("sm", None)
    await _say(update, "✅ Challenge posted in the group. I'll DM you when someone accepts.")


@handler
async def cb_sm(update, ctx):
    q, s = update.callback_query, S(ctx)
    sm = ctx.user_data.get("sm")
    parts = q.data.split(":")
    if not sm:
        raise UserError("That setup expired. Send /match in the group again.")
    if parts[1] == "fmt":
        sm["ref"] = s.list_formats(q.from_user.id)[int(parts[2])][0]
        await sm_ask_invite(update, ctx)
    elif parts[1] == "new":
        await fw_start(update, ctx, "single")
    elif parts[1] == "open":
        await sm_post_challenge(update, ctx, None)
    elif parts[1] == "inv":
        ctx.user_data["await"] = {"kind": "sm_invite"}
        await q.edit_message_text("Send the @username of your opponent (they must have pressed Start in my DM before).")


@handler
async def cb_accept(update, ctx):
    q, s = update.callback_query, S(ctx)
    tid = int(q.data.split(":")[1])
    c = s.challenge(tid)
    uid = q.from_user.id
    if c["status"] != "open":
        raise UserError("This challenge is no longer open.")
    if uid == c["creator_id"]:
        raise UserError("You can't accept your own challenge. Wait for an opponent!")
    if c["invited_id"] and c["invited_id"] != uid:
        raise UserError(f"This challenge is for {s.user_label(c['invited_id'])}.")
    if not await dm(ctx, uid, "✅ You've joined the match! I'll send your pick prompts here in a moment."):
        raise UserError(f"I can't DM you yet. Open {await _open_dm_hint(ctx)}, press Start, then tap Accept again.")
    mid = s.accept_challenge(tid, uid)
    m = s.match(mid)
    a, b = s.team(m["team_a"]), s.team(m["team_b"])
    await q.edit_message_text(f"🏏 {a['name']} vs {b['name']} - match on!\nBoth players: check your DMs and send your picks.")
    for team in (a, b):
        await send_free_prompt(ctx, mid, team["id"])


@handler
async def cb_cancel_challenge(update, ctx):
    q, s = update.callback_query, S(ctx)
    s.cancel_challenge(int(q.data.split(":")[1]), q.from_user.id)
    await q.edit_message_text("❌ This challenge was cancelled.")


async def _free_prompt(s: Service, mid: int, team_id: int):
    m, team = s.match(mid), s.team(team_id)
    need = s.next_need(mid, team_id)
    if not need:
        return None
    si, slot, leg = need
    opp = s.team(m["team_b"] if team_id == m["team_a"] else m["team_a"])
    t = s.tournament(m["tournament_id"])
    note = ""
    if t["max_year_match"] and m["status"] == "picking":
        note = f"\nℹ️ A season can be used at most {t['max_year_match']}x per team (batting and bowling count separately)."
    return (f"📩 {_match_tag(s, mid)}\n{team['name']} vs {opp['name']}\n"
            f"Round: {s.stage_round_name(mid, si)}\n"
            f"Pick {slot + 1} of {leg.picks_per_team} · {leg.name}\n\n"
            f"✍️ Type the name of a player ({s.dataset_label(leg.dataset)}), e.g. 'kohli' or 'jasprit bumrah'.{note}")


async def send_free_prompt(ctx, mid: int, team_id: int) -> bool:
    s = S(ctx)
    team = s.team(team_id)
    text = await _free_prompt(s, mid, team_id)
    ud = ctx.application.user_data[team["owner_id"]]
    if text is None:
        ud.pop("await", None)
        return await dm(ctx, team["owner_id"], f"✅ All your picks for match {mid} are in. Waiting for your opponent...")
    ud["await"] = {"kind": "sm_pick", "mid": mid, "team": team_id}
    return await dm(ctx, team["owner_id"], text)


@handler
async def cb_free_player(update, ctx):
    q, s = update.callback_query, S(ctx)
    info = ctx.user_data.get("sm_cands")
    if not info:
        raise UserError("That menu expired. Type the player's name again.")
    _check_pick_owner(s, q.from_user.id, info["team"])
    player = info["cands"][int(q.data.split(":")[1])]
    opts = s.free_year_options(info["mid"], info["team"], player)
    if not any(why is None for _, why in opts):
        raise UserError(f"No season of {player} can be used right now (year limits). Pick someone else.")
    ctx.user_data["sm_pending"] = {"mid": info["mid"], "team": info["team"], "player": player}
    ctx.user_data["yn_player"] = player
    rows = _year_rows(opts, lambda y: f"sy:{y}", lambda y: f"yn:{info['mid']}:{info['team']}:{y}")
    rows.append([Btn("⬅️ Back", callback_data="sb")])
    await q.edit_message_text(f"{_match_tag(s, info['mid'])}: {_vs(s, info['mid'], info['team'])}\n"
                              f"{player}: which season?\n\n{s.year_stats_text(info['mid'], info['team'], player, opts)}\n\n"
                              f"(🚫 = can't be used, tap it to see why)", reply_markup=Kb(rows))


@handler
async def cb_free_back(update, ctx):
    q, s = update.callback_query, S(ctx)
    info = ctx.user_data.get("sm_cands") or ctx.user_data.get("sm_pending")
    if not info:
        raise UserError("That menu expired.")
    text = await _free_prompt(s, info["mid"], info["team"])
    await q.edit_message_text(text or "All picks are in.")


@handler
async def cb_free_year(update, ctx):
    """A season was tapped in a friendly match: ask 'are you sure?'."""
    q, s = update.callback_query, S(ctx)
    p = ctx.user_data.get("sm_pending")
    if not p:
        raise UserError("That menu expired. Type the player's name again.")
    _check_pick_owner(s, q.from_user.id, p["team"])
    year = int(q.data.split(":")[1])
    why = dict(s.free_year_options(p["mid"], p["team"], p["player"])).get(year, "not available")
    if why:
        raise UserError(f"🚫 {why}")
    p["year"] = year
    cands = (ctx.user_data.get("sm_cands") or {}).get("cands", [])
    back = f"sp:{cands.index(p['player'])}" if p["player"] in cands else "sb"
    await q.edit_message_text(_confirm_text(s, p["mid"], p["team"], p["player"], year), reply_markup=Kb([
        [Btn(f"✅ Yes, send {p['player']} {year}", callback_data="sx")],
        [Btn("⬅️ Choose another season", callback_data=back)]]))


@handler
async def cb_free_confirm(update, ctx):
    q, s = update.callback_query, S(ctx)
    p = ctx.user_data.pop("sm_pending", None)
    if not p or "year" not in p:
        raise UserError("That menu expired. Type the player's name again.")
    _check_pick_owner(s, q.from_user.id, p["team"])
    try:
        s.record_pick_free(p["mid"], p["team"], p["player"], p["year"])
    except UserError:
        ctx.user_data["sm_pending"] = p
        raise
    await _after_pick(ctx, q, p["mid"], p["team"], f"✅ Locked in: {p['player']} {p['year']}")


async def on_error(update, ctx):
    log.error("Unhandled error", exc_info=ctx.error)


# ---------------------------------------------------------------- wiring
def build_app(token: str, svc: Service) -> Application:
    app = Application.builder().token(token).build()
    app.bot_data["svc"] = svc
    cmds = {
        "start": start, "help": help_cmd, "addhost": addhost, "removehost": removehost, "hosts": hosts,
        "newtournament": newtournament, "tournaments": tournaments, "ongoing_tournaments": ongoing_tournaments, "setmatchformat": setmatchformat, "settings": settings,
        "addteam": addteam, "teams": teams, "linkgroup": linkgroup, "unlinkgroup": unlinkgroup,
        "unlock": unlock, "fixture": fixture, "matches": matches, "table": table,
        "startmatch": startmatch, "resendpicks": resendpicks, "squad": squad,
        "newformat": newformat, "myformats": myformats, "match": match_cmd, "cancel": cancel,
        "availableformats": availableformats, "broadcast": announce_cmd, "squaddetails": squaddetails,
        "deletetournament": deletetournament, "removeteam": removeteam, "deletematch": deletematch,
        "changeowner": changeowner, "statscheck": statscheck, "stopmatch": stopmatch, "setresult": setresult,
        "available_tournament_formats": available_tournament_formats, "tournamentformat": tournamentformat,
        "mytournamentformats": mytournamentformats, "starttournament": starttournament, "advance": advance,
        "promote": promote, "disqualify": disqualify, "reinstate": reinstate, "limits": limits,
        "shapeshift": shapeshift, "tournamentstats": tournamentstats, "addowner": addowner, "removeowner": removeowner, "restoreformats": restoreformats,
    }
    renamed = {'addhost': 'add_host', 'removehost': 'remove_host', 'newtournament': 'new_tournament', 'linkgroup': 'link_group', 'unlinkgroup': 'unlink_group', 'startmatch': 'start_match', 'resendpicks': 'resend_picks', 'newformat': 'new_format', 'myformats': 'my_formats', 'availableformats': 'available_formats', 'squaddetails': 'squad_details', 'deletetournament': 'delete_tournament', 'removeteam': 'remove_team', 'deletematch': 'delete_match', 'changeowner': 'change_owner', 'statscheck': 'stat_check', 'stopmatch': 'stop_match', 'setresult': 'set_result', 'tournamentformat': 'tournament_format', 'mytournamentformats': 'my_tournament_formats', 'starttournament': 'start_tournament', 'tournamentstats': 'tournament_stats', 'addowner': 'add_owner', 'removeowner': 'remove_owner', 'restoreformats': 'restore_formats', 'shapeshift': 'shape_shift', 'setmatchformat': 'set_match_format', 'addteam': 'add_team'}
    for name, fn in cmds.items():
        app.add_handler(CommandHandler(renamed.get(name, name), fn))
        if name in renamed:                                    # the old spelling keeps working
            app.add_handler(CommandHandler(name, fn))
    for pattern, fn in (("^nt:", cb_newtournament), ("^fa:", cb_fixture_a), ("^fb:", cb_fixture_b),
                        ("^pk:", cb_pick_player), ("^py:", cb_pick_year), ("^pc:", cb_pick_confirm), ("^sx$", cb_free_confirm), ("^pb:", cb_pick_back),
                        ("^sq:", cb_squad), ("^fw:", cb_fw), ("^sm:", cb_sm), ("^sj:", cb_accept),
                        ("^fd:", cb_format_delete), ("^fp:", cb_format_permanent), ("^sc:", cb_cancel_challenge), ("^sp:", cb_free_player), ("^sy:", cb_free_year),
                        ("^sb$", cb_free_back), ("^yn:", cb_year_blocked), ("^bc:", cb_broadcast), ("^hp:", cb_help), ("^ck:", cb_statscheck), ("^mf:", cb_setmatchformat), ("^tf:", cb_tf), ("^tb:", cb_tb),
                        ("^tf[dp]:", cb_tformat_manage), ("^lm:", cb_limits), ("^ss:", cb_shapeshift), ("^dx:", cb_confirm_delete)):
        app.add_handler(CallbackQueryHandler(fn, pattern=pattern))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text))
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_error_handler(on_error)

    async def post_init(a: Application):
        await a.bot.set_my_commands([
            BotCommand("start", "register with the bot"), BotCommand("help", "show commands"),
            BotCommand("squad", "build your squad (DM)"), BotCommand("match", "single match (use in a group)"), BotCommand("table", "standings: /table <id>"),
            BotCommand("matches", "fixtures: /matches <id>"),
            BotCommand("available_formats", "see the match formats"),
            BotCommand("squad_details", "a squad: /squad_details <id> <squad name>")])
    app.post_init = post_init
    return app


def main() -> None:
    load_dotenv()
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    token, owner = os.getenv("BOT_TOKEN"), os.getenv("OWNER_ID")
    if not token or not owner or "paste" in token:
        raise SystemExit("Set BOT_TOKEN and OWNER_ID in the .env file (see .env.example).")
    db_path = os.getenv("DB_PATH", "data/bot.db")
    from .hosting import GitHubBackup, start_health_server          # only used on free hosts like Render
    backup = GitHubBackup.from_env(db_path)
    if backup:
        backup.restore()                                             # bring the saved database back after a restart
    if os.getenv("PORT"):
        start_health_server(int(os.environ["PORT"]))                 # hosts need an open port; a pinger keeps us awake
    svc = Service(DB(db_path), StatDB(), int(owner))
    log.info("datasets loaded: %s", svc.stats.datasets())
    if backup:
        backup.start()
    try:
        build_app(token, svc).run_polling()                          # returns after Ctrl+C / the host's stop signal
    finally:
        if backup:
            backup.stop_and_save()


if __name__ == "__main__":
    main()
