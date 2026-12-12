"""Telegram front-end. All rules live in service.py; this file only talks to Telegram.

Run:  python run_bot.py
"""
from __future__ import annotations

import asyncio
import functools
import logging
import os

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from .db import DB
from .service import Service, UserError
from .stats import StatDB

log = logging.getLogger("statbot")

HELP_ALL = (
    "🏏 Stat Tournament Bot\n\n"
    "Team owners (in DM with me):\n"
    "/squad - build and submit your squad (player + year)\n"
    "When your match starts I'll DM you to choose players using buttons.\n\n"
    "Anyone:\n"
    "/table <tournament id> - standings\n"
    "/matches <tournament id> - fixtures and results\n"
)
HELP_HOST = (
    "\nHosts:\n"
    "/newtournament <name> - create a tournament\n"
    "/tournaments - list yours\n"
    "/settings <id> [setting value] - view/change settings "
    "(maxyear_match, maxyear_tourn, squad_size, win_pts, tie_pts; 0 = no limit)\n"
    "/addteam <id> @owner Team Name\n"
    "/teams <id> - teams, squads and team ids\n"
    "/linkgroup <id> - run INSIDE a group to send that tournament's results there\n"
    "/unlinkgroup <id> - stop sending results to this group\n"
    "/unlock <team id> - let a team edit its squad again\n"
    "/fixture <id> - create a match (buttons)\n"
    "/startmatch <match id> - ask both owners for their picks\n"
)
HELP_OWNER = "\nOwner:\n/addhost @user (or reply to them)\n/removehost @user\n/hosts\n"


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


async def broadcast(ctx, tid: int, messages: list[str]) -> None:
    """Send messages one by one (with a pause, for drama) to every group linked to the tournament."""
    s = S(ctx)
    delay = float(os.getenv("MSG_DELAY", "3"))
    chats = s.group_ids(tid)
    if not chats:   # no group linked: fall back to the host and the team owners
        t = s.tournament(tid)
        chats = [t["host_id"]] + [tm["owner_id"] for tm in s.teams_of(tid)]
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


@handler
async def help_cmd(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    text = HELP_ALL + (HELP_HOST if s.is_host(uid) else "") + (HELP_OWNER if s.is_owner(uid) else "")
    await update.message.reply_text(text)


# ---------------------------------------------------------------- owner: hosts
async def _target_user(update, ctx):
    s = S(ctx)
    r = update.message.reply_to_message
    if r and r.from_user:
        s.upsert_user(r.from_user.id, r.from_user.username, r.from_user.full_name)
        return r.from_user.id
    if ctx.args:
        return s.find_user(ctx.args[0])["id"]
    raise UserError("Give me @username (they must have pressed /start in my DM) or reply to their message.")


@handler
async def addhost(update, ctx):
    s = S(ctx)
    if not s.is_owner(update.effective_user.id):
        raise UserError("Only the owner can do that.")
    uid = await _target_user(update, ctx)
    s.add_host(uid)
    await update.message.reply_text(f"✅ {s.user_label(uid)} is now a host.")


@handler
async def removehost(update, ctx):
    s = S(ctx)
    if not s.is_owner(update.effective_user.id):
        raise UserError("Only the owner can do that.")
    uid = await _target_user(update, ctx)
    s.remove_host(uid)
    await update.message.reply_text(f"{s.user_label(uid)} is no longer a host.")


@handler
async def hosts(update, ctx):
    s = S(ctx)
    if not s.is_owner(update.effective_user.id):
        raise UserError("Only the owner can do that.")
    hs = s.list_hosts()
    await update.message.reply_text("Hosts:\n" + ("\n".join(s.user_label(h) for h in hs) if hs else "(none yet)"))


# ---------------------------------------------------------------- host: tournaments
@handler
async def newtournament(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    if not s.is_host(uid):
        raise UserError("Only hosts can create tournaments. Ask the owner to make you a host.")
    name = " ".join(ctx.args).strip()
    if not name:
        raise UserError("Usage: /newtournament Champions Trophy 4.0")
    files = s.format_files()
    if not files:
        raise UserError("No match formats found in the formats/ folder.")
    if len(files) == 1:
        await _make_tournament(update.message, s, name, uid, files[0])
        return
    ctx.user_data["nt_name"] = name
    await update.message.reply_text("Choose a format:", reply_markup=Kb(
        [[Btn(f[:-5], callback_data=f"nt:{i}")] for i, f in enumerate(files)]))


async def _make_tournament(msg, s: Service, name, uid, fmt_file):
    tid = s.create_tournament(name, uid, fmt_file)
    t = s.tournament(tid)
    await msg.reply_text(
        f"✅ Tournament '{name}' created. ID: {tid}\n"
        f"Format: {fmt_file[:-5]} | year limit per match: {t['max_year_match'] or 'none'}, "
        f"per tournament: {t['max_year_tourn'] or 'none'} | squad size: {t['squad_size']}\n\n"
        f"Next:\n1. /addteam {tid} @owner Team Name  (for each team)\n"
        f"2. Add me to your group(s) and run /linkgroup {tid} inside each one\n"
        f"3. Team owners submit squads with /squad\n4. /fixture {tid} then /startmatch <match id>")


@handler
async def cb_newtournament(update, ctx):
    q, s = update.callback_query, S(ctx)
    name = ctx.user_data.pop("nt_name", None)
    if not name:
        raise UserError("That menu expired. Send /newtournament again.")
    files = s.format_files()
    await _make_tournament(q.message, s, name, q.from_user.id, files[int(q.data.split(":")[1])])


@handler
async def tournaments(update, ctx):
    s = S(ctx)
    ts = s.tournaments_for_host(update.effective_user.id)
    if not ts:
        raise UserError("You have no tournaments yet. Use /newtournament <name>.")
    await update.message.reply_text("\n".join(
        f"#{t['id']} {t['name']} ({t['format_file'][:-5]}) - {len(s.teams_of(t['id']))} teams, "
        f"{len(s.group_ids(t['id']))} group(s) linked" for t in ts))


@handler
async def settings(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    tid = arg_int(ctx, 0, "/settings <tournament id> [setting value]")
    t = s.require_host_of(uid, tid)
    if len(ctx.args) >= 3:
        s.set_setting(tid, ctx.args[1].lower(), ctx.args[2])
        t = s.tournament(tid)
    await update.message.reply_text(
        f"Settings for #{tid} {t['name']}:\n"
        f"maxyear_match = {t['max_year_match']}  (max times one year can be used by a team in one match)\n"
        f"maxyear_tourn = {t['max_year_tourn']}  (same, across the whole tournament)\n"
        f"squad_size = {t['squad_size']}\nwin_pts = {t['win_pts']}\ntie_pts = {t['tie_pts']}\n\n"
        f"Change with e.g. /settings {tid} maxyear_match 2   (0 = no limit)")


@handler
async def addteam(update, ctx):
    s, uid = S(ctx), update.effective_user.id
    usage = "/addteam <tournament id> @owner Team Name"
    tid = arg_int(ctx, 0, usage)
    s.require_host_of(uid, tid)
    if len(ctx.args) < 3:
        raise UserError("Usage: " + usage)
    owner = s.find_user(ctx.args[1])
    name = " ".join(ctx.args[2:])
    team_id = s.add_team(tid, name, owner["id"])
    await update.message.reply_text(f"✅ Team '{name}' (team id {team_id}) added, owner {s.user_label(owner['id'])}.")
    await dm(ctx, owner["id"], f"You're the owner of '{name}' in tournament '{s.tournament(tid)['name']}'. "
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
        f"[{t['id']}] {t['name']} - {s.user_label(t['owner_id'])} - squad {len(s.squad_of(t['id']))} "
        f"{'🔒submitted' if t['locked'] else '✏️editing'}" for t in ts))


@handler
async def linkgroup(update, ctx):
    s, uid, chat = S(ctx), update.effective_user.id, update.effective_chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        raise UserError("Run this command inside the group you want results sent to.")
    tid = arg_int(ctx, 0, "/linkgroup <tournament id>")
    s.require_host_of(uid, tid)
    s.link_group(tid, chat.id, chat.title or "")
    await update.message.reply_text(f"✅ This group will now receive results for '{s.tournament(tid)['name']}'.")


@handler
async def unlinkgroup(update, ctx):
    s, uid, chat = S(ctx), update.effective_user.id, update.effective_chat
    tid = arg_int(ctx, 0, "/unlinkgroup <tournament id>")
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
    await dm(ctx, team["owner_id"], "The host unlocked your squad. Use /squad to edit, then submit it again.")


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
                              f"Start it with /startmatch {mid}")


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
        line = f"Match {m['id']}: {s.team(m['team_a'])['name']} vs {s.team(m['team_b'])['name']} - {m['status']}"
        if m["result"]:
            line += f"\n   {m['result']}"
        out.append(line)
    await update.message.reply_text("\n".join(out))


@handler
async def table(update, ctx):
    await update.message.reply_text(S(ctx).format_table(arg_int(ctx, 0, "/table <tournament id>")))


@handler
async def startmatch(update, ctx):
    s = S(ctx)
    mid = arg_int(ctx, 0, "/startmatch <match id>")
    m = s.match(mid)
    s.require_host_of(update.effective_user.id, m["tournament_id"])
    s.start_match(mid)
    a, b = s.team(m["team_a"]), s.team(m["team_b"])
    failed = []
    for team in (a, b):
        if not await send_pick_prompt(ctx, mid, team["id"]):
            failed.append(s.user_label(team["owner_id"]))
    msg = f"▶️ Match {mid} started. Both owners have been sent their pick buttons."
    if failed:
        msg = (f"▶️ Match {mid} started, but I couldn't DM {', '.join(failed)}. "
               f"They need to open my DM and press /start, then you can send /resendpicks {mid}.")
    await update.message.reply_text(msg)
    await broadcast(ctx, m["tournament_id"], [
        f"🏏 {s.tournament(m['tournament_id'])['name']} - Match {mid}: {a['name']} vs {b['name']}\n"
        f"Owners, check your DMs and send your players!"])


@handler
async def resendpicks(update, ctx):
    s = S(ctx)
    mid = arg_int(ctx, 0, "/resendpicks <match id>")
    m = s.match(mid)
    s.require_host_of(update.effective_user.id, m["tournament_id"])
    for t in (m["team_a"], m["team_b"]):
        if s.next_need(mid, t):
            await send_pick_prompt(ctx, mid, t)
    await update.message.reply_text("Re-sent.")


# ---------------------------------------------------------------- picks (DM buttons)
async def send_pick_prompt(ctx, mid: int, team_id: int) -> bool:
    s = S(ctx)
    team, m = s.team(team_id), s.match(mid)
    need = s.next_need(mid, team_id)
    if not need:
        return await dm(ctx, team["owner_id"], f"✅ All your picks for match {mid} are in. Waiting for the other team...")
    si, slot, leg = need
    opp = s.team(m["team_b"] if team_id == m["team_a"] else m["team_a"])
    elig = s.eligible(mid, team_id)
    head = (f"Match {mid}: {team['name']} vs {opp['name']}\n{leg.name} - pick {slot + 1} of {leg.picks_per_team}\n"
            f"Choose from your {s.dataset_label(leg.dataset)} squad:")
    if not elig:
        t = s.tournament(m["tournament_id"])
        await dm(ctx, t["host_id"], f"⚠️ {team['name']} has no eligible players left for the {leg.name} in match {mid} "
                                    f"(year limits). You may need to raise a limit with /settings {t['id']}, "
                                    f"then /resendpicks {mid}.")
        return await dm(ctx, team["owner_id"], head + "\n\n⚠️ No eligible players are left because of the year limits. "
                                               "I've told the host.")
    kb = Kb([[Btn(f"{e['player']} {e['year']}", callback_data=f"pk:{mid}:{team_id}:{e['id']}")] for e in elig])
    return await dm(ctx, team["owner_id"], head, reply_markup=kb)


@handler
async def cb_pick(update, ctx):
    q, s = update.callback_query, S(ctx)
    _, mid, team_id, sid = q.data.split(":")
    mid, team_id, sid = int(mid), int(team_id), int(sid)
    team = s.team(team_id)
    if team["owner_id"] != q.from_user.id:
        raise UserError("These buttons belong to another team owner.")
    entry = s.db.one("SELECT * FROM squad WHERE id=?", sid)
    s.record_pick(mid, team_id, sid)
    # decide right away (no await in between) so two near-simultaneous picks can't resolve twice
    outcome = s.resolve(mid) if s.all_picked(mid) else None
    await q.edit_message_text(f"✅ Locked in: {entry['player']} {entry['year']}")
    if outcome is None:
        await send_pick_prompt(ctx, mid, team_id)
        return
    m = s.match(mid)
    await broadcast(ctx, m["tournament_id"], outcome.messages)
    if outcome.needs_tiebreak:
        for t in (m["team_a"], m["team_b"]):
            await send_pick_prompt(ctx, mid, t)


# ---------------------------------------------------------------- squads (DM)
def _squad_text(s: Service, team) -> str:
    t = s.tournament(team["tournament_id"])
    sq = s.squad_of(team["id"])
    lines = [f"{team['name']} - {t['name']}", f"Squad {len(sq)}/{t['squad_size']} "
             f"({'🔒 submitted' if team['locked'] else '✏️ editing'})"]
    cur = None
    for e in sq:
        if e["dataset"] != cur:
            cur = e["dataset"]
            lines.append(f"\n{s.dataset_label(cur)}:")
        lines.append(f"  {e['player']} {e['year']}")
    return "\n".join(lines)


def _datasets_for(s: Service, team) -> list[str]:
    fmt = s.load_format(s.tournament(team["tournament_id"]))
    return sorted({leg.dataset for leg in fmt.legs + ([fmt.tiebreak] if fmt.tiebreak else [])})


def _menu_kb(s: Service, team) -> Kb:
    rows = []
    if not team["locked"]:
        for i, ds in enumerate(_datasets_for(s, team)):
            rows.append([Btn(f"➕ Add: {s.dataset_label(ds)}", callback_data=f"sq:add:{team['id']}:{i}")])
        rows.append([Btn("🗑 Remove players", callback_data=f"sq:view:{team['id']}")])
        rows.append([Btn("✅ Submit squad", callback_data=f"sq:submit:{team['id']}")])
    return Kb(rows) if rows else None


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
        raise UserError("You don't own a team yet. A host needs to add you with /addteam.")
    if len(ts) == 1:
        await _show_menu(update.message, s, ts[0], edit=False)
        return
    await update.message.reply_text("Which team?", reply_markup=Kb(
        [[Btn(f"{t['name']} (#{t['tournament_id']})", callback_data=f"sq:menu:{t['id']}")] for t in ts]))


def _own_team(s: Service, uid: int, team_id: int):
    team = s.team(team_id)
    if team["owner_id"] != uid:
        raise UserError("That's not your team.")
    return team


@handler
async def cb_squad(update, ctx):
    q, s = update.callback_query, S(ctx)
    parts = q.data.split(":")
    action = parts[1]
    ud = ctx.user_data

    if action == "menu":
        team = _own_team(s, q.from_user.id, int(parts[2]))
        await _show_menu(q, s, team, edit=True)

    elif action == "add":
        team = _own_team(s, q.from_user.id, int(parts[2]))
        ds = _datasets_for(s, team)[int(parts[3])]
        ud["await"] = {"team": team["id"], "ds": ds}
        await q.edit_message_text(f"Type the name of a player for '{s.dataset_label(ds)}' "
                                  f"(e.g. kohli, bumrah, rashid khan):")

    elif action == "pl":                                   # chose a player from search results
        info = ud.get("search")
        if not info:
            raise UserError("That menu expired. Use /squad again.")
        player = info["cands"][int(parts[2])]
        years = s.stats.years_for(info["ds"], player)
        ud["pending"] = {**info, "player": player}
        rows, row = [], []
        for y in years:
            row.append(Btn(str(y), callback_data=f"sq:yr:{y}"))
            if len(row) == 4:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        await q.edit_message_text(f"{player}: which year?", reply_markup=Kb(rows))

    elif action == "yr":
        p = ud.pop("pending", None)
        if not p:
            raise UserError("That menu expired. Use /squad again.")
        team = _own_team(s, q.from_user.id, p["team"])
        try:
            s.add_to_squad(team["id"], p["ds"], p["player"], int(parts[2]))
            note = f"✅ Added {p['player']} {parts[2]}\n\n"
        except UserError as e:
            note = f"❌ {e}\n\n"
        await _show_menu(q, s, s.team(team["id"]), edit=True, prefix=note)

    elif action == "view":
        team = _own_team(s, q.from_user.id, int(parts[2]))
        rows = [[Btn(f"❌ {e['player']} {e['year']}", callback_data=f"sq:rm:{team['id']}:{e['id']}")]
                for e in s.squad_of(team["id"])]
        rows.append([Btn("⬅️ Back", callback_data=f"sq:menu:{team['id']}")])
        await q.edit_message_text("Tap a player to remove:", reply_markup=Kb(rows))

    elif action == "rm":
        team = _own_team(s, q.from_user.id, int(parts[2]))
        s.remove_from_squad(team["id"], int(parts[3]))
        rows = [[Btn(f"❌ {e['player']} {e['year']}", callback_data=f"sq:rm:{team['id']}:{e['id']}")]
                for e in s.squad_of(team["id"])]
        rows.append([Btn("⬅️ Back", callback_data=f"sq:menu:{team['id']}")])
        await q.edit_message_text("Removed. Tap another to remove:", reply_markup=Kb(rows))

    elif action == "submit":
        team = _own_team(s, q.from_user.id, int(parts[2]))
        s.submit_squad(team["id"])
        t = s.tournament(team["tournament_id"])
        await _show_menu(q, s, s.team(team["id"]), edit=True, prefix="🔒 Squad submitted!\n\n")
        await dm(ctx, t["host_id"], f"📋 {team['name']} submitted its squad ({len(s.squad_of(team['id']))} entries).")


@handler
async def on_text(update, ctx):
    """Free text in DM is only used while adding a player to a squad."""
    s = S(ctx)
    aw = ctx.user_data.get("await")
    if not aw:
        return
    cands = s.stats.search_players(aw["ds"], update.message.text.strip())
    if not cands:
        await update.message.reply_text("No match. Try another spelling (surname alone works).")
        return
    ctx.user_data.pop("await")
    ctx.user_data["search"] = {"team": aw["team"], "ds": aw["ds"], "cands": cands}
    await update.message.reply_text("Which one?", reply_markup=Kb(
        [[Btn(c, callback_data=f"sq:pl:{i}")] for i, c in enumerate(cands)]))


async def on_error(update, ctx):
    log.error("Unhandled error", exc_info=ctx.error)


# ---------------------------------------------------------------- wiring
def build_app(token: str, svc: Service) -> Application:
    app = Application.builder().token(token).build()
    app.bot_data["svc"] = svc
    cmds = {
        "start": start, "help": help_cmd, "addhost": addhost, "removehost": removehost, "hosts": hosts,
        "newtournament": newtournament, "tournaments": tournaments, "settings": settings,
        "addteam": addteam, "teams": teams, "linkgroup": linkgroup, "unlinkgroup": unlinkgroup,
        "unlock": unlock, "fixture": fixture, "matches": matches, "table": table,
        "startmatch": startmatch, "resendpicks": resendpicks, "squad": squad,
    }
    for name, fn in cmds.items():
        app.add_handler(CommandHandler(name, fn))
    for pattern, fn in (("^nt:", cb_newtournament), ("^fa:", cb_fixture_a), ("^fb:", cb_fixture_b),
                        ("^pk:", cb_pick), ("^sq:", cb_squad)):
        app.add_handler(CallbackQueryHandler(fn, pattern=pattern))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text))
    app.add_error_handler(on_error)

    async def post_init(a: Application):
        await a.bot.set_my_commands([
            BotCommand("start", "register with the bot"), BotCommand("help", "show commands"),
            BotCommand("squad", "build your squad (DM)"), BotCommand("table", "standings: /table <id>"),
            BotCommand("matches", "fixtures: /matches <id>")])
    app.post_init = post_init
    return app


def main() -> None:
    load_dotenv()
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    token, owner = os.getenv("BOT_TOKEN"), os.getenv("OWNER_ID")
    if not token or not owner or "paste" in token:
        raise SystemExit("Set BOT_TOKEN and OWNER_ID in the .env file (see .env.example).")
    svc = Service(DB(os.getenv("DB_PATH", "data/bot.db")), StatDB(), int(owner))
    log.info("datasets loaded: %s", svc.stats.datasets())
    build_app(token, svc).run_polling()


if __name__ == "__main__":
    main()
