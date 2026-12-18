# Stat Tournament Telegram Bot

Cricket "stat battle" tournaments. Team owners DM the bot their picks (player + year); the bot
compares stats and posts the results, round by round, in every group linked to the tournament.

Roles: **Owner** (you) -> **Hosts** (assigned per tournament; a tournament can have several) -> **Team owners**.

## Run it on your PC
1. `pip install -r requirements.txt`
2. Copy `.env.example` to `.env` and fill in `BOT_TOKEN` (from @BotFather) and `OWNER_ID` (from @userinfobot)
3. `python run_bot.py`  (leave the window open; Ctrl+C stops it)

## Databases
Raw Statsguru files go in `stat_database_folder/` as `stat_<format>_<category>.csv` (or `.xlsx` for the merged
all-rounder / keeper files). Then run `python tools/prepare_data.py` (needs `pip install openpyxl`): it cleans every
file into `stat_database_folder/clean/`. Each dataset is registered in `datasets.json` (label, group, category and the
stats players can be compared on). Scrape new ones with `tools/statsguru_console_scraper.js` (browser console).

Players are identified by their Cricinfo id: the same player has the same name in every file ("V Kohli"), and when two
different players share a name the country is kept ("Imran Khan (PAK)", and "#id" if even that clashes).

Datasets now: IPL (batting, bowling), and for Test / ODI / T20I: batting, bowling, all-rounders, keeping & fielding,
plus ODI and T20 World Cup batting and bowling. The format builder asks for the competition first, then the category.

When a player picks a season, the screen lists every season of that player with the stats of that comparison only.

## Formats: rounds and comparisons
A format is a list of **rounds**, played in order. A round has one or more **comparisons** (e.g. batters AND
bowlers), each with its own data, number of picks per team and stats. Every stat won = 1 point, and a round's
result is the combined points of its comparisons.

**The match ends as soon as a round is not tied** (more points in that round wins). If a round is tied, the next
round is played, and so on for as many rounds as the format has. If the last round is tied too, the match is tied.
**Revealing tied rounds** (chosen by the format maker, only asked for formats with 2+ rounds): when a round is
tied and the match goes on, its players are either shown right away, or kept hidden and shown together with
everything else when the match ends (the public message then only says the round ended level). In a format file
this is `"reveal": "each_round"` (default) or `"reveal": "at_end"`.
Only round 1 is picked up front; later rounds are picked when they are needed. You name every round yourself.
Built-ins: `formats/ipl_classic.json`, `formats/ipl_combined.json`. Build your own with `/new_format` (hosts) or
during `/match` (anyone).

**Builder controls**: undo last comparison, discard the round, undo last round, delete any round,
back on the stats screen, cancel everything. `/my_formats` lists your saved formats so you can delete them
(not while a tournament or live match uses them). The owner sees every format there, built-ins included.

**Year limits** count each team's use of one *player + season + data type*. With a limit of 1, Kohli 2026 as a
batter can be used once per match (every round, including rounds played after a tie). Another batter's 2026, or
Kohli 2026 as a bowler, are separate and stay open. Blocked seasons stay visible as 🚫 (tap for the reason).

## Single friendly match (anyone)
1. In a group that has the bot: `/match`
2. The bot DMs you: pick a format (built-in or one you built) or build your own with buttons
3. Choose an open challenge or invite an @username (they must have pressed /start in the bot's DM)
4. The bot posts the challenge in the group; the opponent taps Accept
5. Both players get a DM: type a player's name, tap the match, tap a season. No squads needed.
6. The bot posts the match in the group, round by round. `/cancel` stops a setup you're in the middle of.

## Tournaments and hosts
1. Everyone opens the bot in DM and presses /start (the bot can only DM people who did this)
2. Owner: `/new_tournament Champions Trophy 4.0` (choose a format) -> note the tournament id
3. Owner: `/add_host 1 @username` for each host of that tournament (hosts can add co-hosts the same way;
   `/remove_host 1 @username`, `/hosts 1`). Hosts only manage the tournaments they're assigned to.
4. Host: `/add_team 1 @owner Team Name` for each team
5. Host: add the bot to the group(s), then run `/link_group 1` inside each group
6. Team owners: `/squad` in DM -> add players (type a name, tap the player) -> Submit.
   A squad holds PLAYERS: every season of a squad player can be picked later.
7. Host: `/fixture 1` (buttons) then `/start_match <match id>`
8. Both owners get DM buttons for each comparison: tap a squad player, then tap a season (year limits apply
   to the season). When both finish, the bot posts the match in the groups. A tied round goes to the next
   round (picks via DM again), and so on until a round is decided. `/table 1` shows standings.

Settings (`/settings 1`): `maxyear_match`, `maxyear_tourn` (how many times a team may use one year;
0 = no limit), `squad_size`, `win_pts`, `tie_pts`.

## Deploy on Render (free, no card)
The bot is a normal Python program that polls Telegram, so a free Render *web service* can run it if three things hold:
1. it answers a web request (`/health`, built in, uses Render's `PORT`);
2. something pings it every ~5 minutes so Render never puts it to sleep (a free cron site such as cron-job.org);
3. its database is saved off-disk, because Render wipes the disk on every restart. The bot does this itself: if
   `BACKUP_GITHUB_TOKEN` and `BACKUP_REPO` are set it restores `bot.db` from a **private** GitHub repo at start-up,
   uploads it whenever it changes (checked every minute) and once more when Render stops it.

Render settings: Python 3 web service, build `pip install -r requirements.txt`, start `python run_bot.py`, instance
type Free, environment variables `BOT_TOKEN`, `OWNER_ID`, `BACKUP_GITHUB_TOKEN`, `BACKUP_REPO`, `PYTHON_VERSION=3.12.3`.
Only ONE free web service per Render account can stay awake all month (750 free hours; a month has 720-744).
Never run the bot on your laptop and on Render at the same time (Telegram allows one poller per bot).

## Project layout
- `statbot/service.py` all rules (tested offline) - `statbot/bot.py` Telegram handlers
- `statbot/engine.py` stat comparison - `statbot/render.py` chat text - `statbot/stats.py` player search
- `formats/*.json` match formats (legs, picks per team, criteria, default settings) - no code needed
- `datasets.json` + `stat_database_folder/` data; `tools/` scrapers and cleaner
- `python -m pytest tests` runs all tests

## Known limits
- If year limits leave a team with nobody eligible for a round, the bot warns the host
  (raise a limit with /settings, then /resend_picks).
- Two players sharing one Statsguru name in the same year (e.g. Harmeet Singh 2013) are merged.

## Announcements (`/broadcast`, owner only)

In a **private chat** with the bot: `/broadcast your message` (several lines are fine). The bot shows a preview with
the number of groups and members, and sends only after you press **Send to everyone**.

- Groups get the message and the bot **pins it** (silently). Pinning needs the bot to be a group **admin with the "Pin messages" right**; otherwise the message is still posted and the summary tells you how many groups couldn't be pinned.
- Members get it by DM if they have started the bot. Anyone who blocked the bot is skipped and remembered as unreachable.
- Telegram cannot list the groups a bot is in. A group becomes known when someone uses a command there, when the bot is added to or removed from it, or when it is linked to a tournament or match. A group where nobody has used the bot since this version was deployed won't get the message until someone sends any command there.

## Formats: permanent vs temporary

- Formats built by the **owner** are permanent and shown to everybody in `/available_formats` (built-ins included).
- Formats built by anyone else are **temporary**: usable by their maker (and visible to the owner), deleted automatically after 7 days unless a tournament or match is using them. They never appear in `/available_formats`.
- `/my_formats` still lists what you can delete.

## Removing things and squad details

Owner commands (hosts can use the team/fixture ones only before a match has started):

- `/delete_tournament <id>` deletes a tournament with its teams, squads, matches, hosts and linked groups (asks to confirm).
- `/remove_team <team id>` removes a team and its matches (team ids are in `/teams <id>`). Also `/change_owner <team id> @user` to give a team to someone else, `/delete_match <match id>` to delete a fixture, `/unlink_group`, `/remove_host` as before.
- **Built-in formats** (like IPL Classic) can always be removed with `/my_formats`: they are only hidden, tournaments already using them keep working. `/restore_formats` brings them back. A **custom** format used by a tournament can't be deleted until that tournament is deleted (the error names the tournament).

Anyone in a group linked to a tournament can use `/squad_details <tournament id> <squad name>` to see the squad's players, team owner and the years it has used. Years used up to the tournament limit are struck out. Only finished matches count, so picks are never revealed early. The owner, hosts and team owners can also use it in DM.

## Co-owners and permanent formats

- A team can have several owners. `/add_team <id> @owner @coowner Team Name` or later `/add_owner <team id> @user` and `/remove_owner <team id> @user` (a team always keeps at least one owner). Every owner can edit and submit the squad and make picks. Each owner gets the pick buttons; the first to answer fills a slot and the other is told to use the newest buttons. `/change_owner` hands the team to one person only.
- The bot owner can turn any temporary format into a permanent one from `/my_formats` (the ⭐ button). The maker is told, and it then shows in `/available_formats` for everyone.

## Tournament structures (stages)

`/tournament_format <id>` (host or owner) chooses how a tournament runs; `/available_tournament_formats` lists them for everyone.
Built in: Single or Double Round Robin + IPL Playoffs / Classic KO / Super 3 KO, and the QKT format (Group Stage with 4 groups,
top 2 of each → "Super 8" round robin → playoffs). **Free fixtures** (the old behaviour: the host creates every match with
`/fixture`) is the default. Hosts can also **build their own** from stage types (single/double round robin, group stage,
IPL playoffs, Classic KO, Super 3 KO) and say how many teams qualify after each stage. The owner can make a custom one
permanent from `/my_tournament_formats`; others' are kept 7 days unless a tournament uses them.

- `/start_tournament <id>` creates stage 1 and its fixtures (random order; groups are drawn at random and must be equal).
  Matches are started with `/start_match`. When every match of a stage is done the table is posted, the qualifiers are
  announced and the next stage's fixtures are created automatically. Playoff matches appear as soon as their teams are known.
  A tied playoff match is replayed. The winner of the last stage (or the Final) is the champion.
- The host can edit fixtures (`/fixture`, `/delete_match`), `/promote <id> <team id>` a team to the next stage,
  `/disqualify` (and `/reinstate`) a team (its unplayed fixtures are dropped; in playoffs the opponent gets a walkover),
  and `/advance <id>` to end a round-robin stage early.
- Each stage has its own points table (`/table <id> [stage]`): Played, Won, Lost, Tied, Points, **Deficit** and **NRR**.
  Deficit: a match decided in round r of R rounds gives the winner +(R-r+1) and the loser the same as a minus
  (tied matches give 0). NRR: the points margin of the deciding round. Win/tie points and the ranking order are
  set with `/settings <id> win_pts|tie_pts|priority`, e.g. `/settings 1 priority pts,deficit,nrr`.

## Limits, categories and statistics

- `/limits <id>` adds limits for chosen stages (tick several to share one combined limit) and chosen categories
  (batters, bowlers, all-rounders, keepers... each can have its own number). A limit always means: the same player-year
  in the same category, used by one team. The older `maxyear_match` / `maxyear_tourn` settings still work and are combined with these.
- `/settings <id> categories single` makes a player-year belong to one category only; a team owner asks the host to
  allow an exception with `/shape_shift <id> <team name> <player> <year>` (the host gets Allow/Refuse buttons).
- `/tournament_stats <id> [player]` shows rounds won, lost and tied by every player-year used in the tournament (for fun).
- `/squad_details` now also reflects stage and category limits.

## Help

`/help` shows four buttons (Everyone, Owners, Hosts, Owner); each shows only its own commands.

## Table pictures

`/table <id> [stage]` now sends the points table as a picture (green rows are the qualifying places, red = disqualified).
`/table <id> text` gives the plain-text version. This needs `Pillow`, which is in `requirements.txt`
(Render installs it automatically on deploy; locally run `pip install -r requirements.txt` once).

## Parallel matches, stopping a match, correcting a result

- A host can `/start_match` several matches at the same time. Year limits count picks from matches still in progress, so if the same team is in two live matches, what it uses in one counts in the other.
- `/stop_match <match id>` calls off a match in progress (asks to confirm): picks are cleared, owners are told, the match goes back to *scheduled* and can be started again.
- `/set_result <match id> <winning team id | tie>` corrects the winner of a finished tournament match; the points table updates. It is locked once something was built from the result: an earlier stage when the next one has started, a playoff match when later playoff matches exist, or when the tournament is over (the owner can `/delete_match` and replay).

## Note on strike rates in all-rounder databases

- **Test all-rounders:** Statsguru has no batting strike rate for Tests, so the `SR` column there is the *bowling* strike rate (balls per wicket). It is now labelled "Bowling strike rate" and lower is better. Formats saved earlier with the wrong direction are corrected automatically when the bot starts.
- **ODI and T20I all-rounders:** both are selectable: "Batting strike rate" (higher is better) and "Bowling strike rate" (lower is better).

## Your logo on the table picture

Put a PNG at `assets/logo.png` (transparent background works best) and it appears in the top-left corner of every `/table` picture. Without the file nothing is drawn there. Commit it with the rest (`git add -A`).

## v22
- Every pick now asks "Send X year? Once sent it can't be changed" with Yes / Choose another season buttons (tournament and friendly matches).
- Pick prompts, season screens and confirm screens are headed `Match <id> · <tournament> · <stage label>` (or `Friendly match`). The `/squad` team dropdown shows `Team - Tournament (#id)`.
- `/stat_check <player name>` (everyone): pick the player if several match, pick a format, get season-by-season stats with career totals.

## v23
- `/ongoing_tournaments` (everyone): unfinished tournaments with their hosts (the owner is not listed).
- `/set_match_format <id>` (host or owner): switch the match format of a tournament until its first match starts.
- v25: multi-word commands now use underscores (/add_host, /new_tournament ...). Old spellings still work.
