"""Tiny SQLite wrapper + schema. Everything the bot remembers lives in one file."""
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT, name TEXT, dm_ok INTEGER);
CREATE TABLE IF NOT EXISTS chats(chat_id INTEGER PRIMARY KEY, title TEXT, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS hosts(user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS tournaments(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, host_id INTEGER NOT NULL,
  format_file TEXT NOT NULL, max_year_match INTEGER NOT NULL, max_year_tourn INTEGER NOT NULL,
  squad_size INTEGER NOT NULL, win_pts INTEGER NOT NULL DEFAULT 2, tie_pts INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS tournament_hosts(
  tournament_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY(tournament_id, user_id));
CREATE TABLE IF NOT EXISTS groups(
  tournament_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, title TEXT,
  PRIMARY KEY(tournament_id, chat_id));
CREATE TABLE IF NOT EXISTS teams(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_id INTEGER NOT NULL, name TEXT NOT NULL,
  owner_id INTEGER NOT NULL, locked INTEGER NOT NULL DEFAULT 0, UNIQUE(tournament_id, name));
CREATE TABLE IF NOT EXISTS stage_teams(
  tournament_id INTEGER NOT NULL, stage INTEGER NOT NULL, team_id INTEGER NOT NULL,
  grp INTEGER NOT NULL DEFAULT 0, seed INTEGER NOT NULL DEFAULT 0, forced INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(tournament_id, stage, team_id));
CREATE TABLE IF NOT EXISTS tformats(
  id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, name TEXT NOT NULL, spec TEXT NOT NULL,
  permanent INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS limits(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_id INTEGER NOT NULL, stages TEXT NOT NULL DEFAULT '',
  dataset TEXT NOT NULL DEFAULT '', n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS shapeshifts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_id INTEGER NOT NULL, team_id INTEGER NOT NULL,
  player TEXT NOT NULL, year INTEGER NOT NULL, requester_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS round_results(
  match_id INTEGER NOT NULL, round_idx INTEGER NOT NULL, a_pts INTEGER NOT NULL, b_pts INTEGER NOT NULL,
  PRIMARY KEY(match_id, round_idx));
CREATE TABLE IF NOT EXISTS team_owners(
  team_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY(team_id, user_id));
CREATE TABLE IF NOT EXISTS squad(
  id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL, player TEXT NOT NULL,
  UNIQUE(team_id, player));
CREATE TABLE IF NOT EXISTS matches(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_id INTEGER NOT NULL,
  team_a INTEGER NOT NULL, team_b INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'scheduled',
  a_pts INTEGER, b_pts INTEGER, winner_id INTEGER, result TEXT);
CREATE TABLE IF NOT EXISTS formats(
  id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, name TEXT NOT NULL, spec TEXT NOT NULL,
  permanent INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS challenges(
  tournament_id INTEGER PRIMARY KEY, creator_id INTEGER NOT NULL, invited_id INTEGER, chat_id INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'open');
CREATE TABLE IF NOT EXISTS hidden_formats(ref TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS held_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, match_id INTEGER NOT NULL, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS picks(
  match_id INTEGER NOT NULL, team_id INTEGER NOT NULL, stage INTEGER NOT NULL, slot INTEGER NOT NULL,
  dataset TEXT NOT NULL, player TEXT NOT NULL, year INTEGER NOT NULL,
  PRIMARY KEY(match_id, team_id, stage, slot));
"""


class DB:
    def __init__(self, path: str | Path = "data/bot.db"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(str(path))
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Bring databases made by older versions up to date (safe to run every start)."""
        cols = [r["name"] for r in self.c.execute("PRAGMA table_info(matches)")]
        if "cur_round" not in cols:
            self.c.execute("ALTER TABLE matches ADD COLUMN cur_round INTEGER NOT NULL DEFAULT 0")
        for table, col, ddl in (("users", "dm_ok", "INTEGER"),
                                ("formats", "permanent", "INTEGER NOT NULL DEFAULT 0"),
                                ("formats", "created_at", "INTEGER NOT NULL DEFAULT 0"),
                                ("tournaments", "tformat", "TEXT NOT NULL DEFAULT ''"),
                                ("tournaments", "tstage", "INTEGER NOT NULL DEFAULT -1"),
                                ("tournaments", "priority", "TEXT NOT NULL DEFAULT 'pts,deficit,nrr'"),
                                ("tournaments", "categories", "TEXT NOT NULL DEFAULT 'free'"),
                                ("tournaments", "champion", "INTEGER"),
                                ("teams", "dq", "INTEGER NOT NULL DEFAULT 0"),
                                ("matches", "stage", "INTEGER NOT NULL DEFAULT 0"),
                                ("matches", "label", "TEXT NOT NULL DEFAULT ''"),
                                ("matches", "grp", "INTEGER NOT NULL DEFAULT 0"),
                                ("matches", "n_rounds", "INTEGER NOT NULL DEFAULT 0"),
                                ("matches", "dec_round", "INTEGER NOT NULL DEFAULT 0")):
            if col not in [r["name"] for r in self.c.execute(f"PRAGMA table_info({table})")]:
                self.c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        # older versions had one host per tournament in tournaments.host_id: keep them as hosts
        self.c.execute("INSERT OR IGNORE INTO tournament_hosts(tournament_id, user_id) "
                       "SELECT id, host_id FROM tournaments WHERE id NOT IN (SELECT tournament_id FROM challenges)")
        self.c.commit()

    def all(self, sql: str, *args):
        return self.c.execute(sql, args).fetchall()

    def one(self, sql: str, *args):
        return self.c.execute(sql, args).fetchone()

    def run(self, sql: str, *args) -> int:
        cur = self.c.execute(sql, args)
        self.c.commit()
        return cur.lastrowid
