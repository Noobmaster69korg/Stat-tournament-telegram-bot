# Stat Tournament Telegram Bot

Cricket "stat battle" tournaments. Team owners DM the bot their picks (player + year); the bot
compares stats and posts the results, round by round, in every group linked to the tournament.

Roles: **Owner** (you) -> **Hosts** (one per tournament) -> **Team owners**.

## Run it on your PC
1. `pip install -r requirements.txt`
2. Copy `.env.example` to `.env` and fill in `BOT_TOKEN` (from @BotFather) and `OWNER_ID` (from @userinfobot)
3. `python run_bot.py`  (leave the window open; Ctrl+C stops it)

## How a tournament runs
1. Everyone opens the bot in DM and presses /start (the bot can only DM people who did this)
2. Owner: `/addhost @username`
3. Host: `/newtournament Champions Trophy 4.0` -> note the tournament id
4. Host: `/addteam 1 @owner Team Name` for each team
5. Host: add the bot to the group(s), then run `/linkgroup 1` inside each group
6. Team owners: `/squad` in DM -> add players (type a name, tap the player, tap the year) -> Submit
7. Host: `/fixture 1` (buttons) then `/startmatch <match id>`
8. Both owners get DM buttons for each leg. When both finish, the bot posts the match in the groups.
   A tied match goes to the Super Over (picks via DM again). `/table 1` shows standings.

Settings (`/settings 1`): `maxyear_match`, `maxyear_tourn` (how many times a team may use one year;
0 = no limit), `squad_size`, `win_pts`, `tie_pts`. The Super Over ignores year limits.

## Project layout
- `statbot/service.py` all rules (tested offline) - `statbot/bot.py` Telegram handlers
- `statbot/engine.py` stat comparison - `statbot/render.py` chat text - `statbot/stats.py` player search
- `formats/*.json` match formats (legs, picks per team, criteria, default settings) - no code needed
- `datasets.json` + `stat_database_folder/` data; `tools/` scrapers and cleaner
- `python -m pytest tests` runs all tests

## Known limits
- If year limits leave a team with nobody eligible for a round, the bot warns the host
  (raise a limit with /settings, then /resendpicks).
- Two players sharing one Statsguru name in the same year (e.g. Harmeet Singh 2013) are merged.
