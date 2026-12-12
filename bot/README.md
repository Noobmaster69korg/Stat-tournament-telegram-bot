# Stat Tournament Telegram Bot

Cricket "stat battle" tournaments in Telegram groups. Team owners DM the bot their picks
(player + year), the bot compares stats and posts results in the tournament group.

## Roles
Owner (you) -> Tournament host (one per tournament) -> Team owners (one per team)

## Layout
- `stat_database_folder/` raw Statsguru CSVs; `clean/` = output of `tools/clean_data.py`
- `datasets.json` registry of datasets the bot can use
- `formats/*.json` match formats (legs, picks per team, criteria) - edit these, no code needed
- `statbot/` engine (stats lookup, comparison, chat text)
- `demo.py` plays a leg in the terminal; `python -m pytest tests`

## Adding data
1. Put raw CSV in `stat_database_folder/` (needs `Player` and `Year` columns)
2. `python tools/clean_data.py stat_database_folder/<file>.csv`
3. Add it to `datasets.json`

Bowler CSV columns expected by `formats/ipl_classic.json`: `Player, Wkts, Ave, Econ, SR, Year`
(plus anything else Statsguru gives: Mat, Inns, Overs, Mdns, Runs, BBI, 4, 5).

## Roadmap
- [x] 1. Data cleaning + stats lookup + match engine + chat text
- [ ] 2. Bowler CSV added
- [ ] 3. Telegram layer: /newtournament, /addteam, host-approved lobby, DM pick flow
- [ ] 4. SQLite persistence (tournaments, teams, fixtures, picks)
- [ ] 5. Fixtures/points table, Super Over tiebreak flow, custom formats via chat
- [ ] 6. Hosting
