"""Tiny SQLite wrapper + schema. Everything the bot remembers lives in one file."""
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT, name TEXT);
CREATE TABLE IF NOT EXISTS hosts(user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS tournaments(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, host_id INTEGER NOT NULL,
  format_file TEXT NOT NULL, max_year_match INTEGER NOT NULL, max_year_tourn INTEGER NOT NULL,
  squad_size INTEGER NOT NULL, win_pts INTEGER NOT NULL DEFAULT 2, tie_pts INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS groups(
  tournament_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, title TEXT,
  PRIMARY KEY(tournament_id, chat_id));
CREATE TABLE IF NOT EXISTS teams(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_id INTEGER NOT NULL, name TEXT NOT NULL,
  owner_id INTEGER NOT NULL, locked INTEGER NOT NULL DEFAULT 0, UNIQUE(tournament_id, name));
CREATE TABLE IF NOT EXISTS squad(
  id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL, dataset TEXT NOT NULL,
  player TEXT NOT NULL, year INTEGER NOT NULL, UNIQUE(team_id, dataset, player, year));
CREATE TABLE IF NOT EXISTS matches(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_id INTEGER NOT NULL,
  team_a INTEGER NOT NULL, team_b INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'scheduled',
  a_pts INTEGER, b_pts INTEGER, winner_id INTEGER, result TEXT);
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

    def all(self, sql: str, *args):
        return self.c.execute(sql, args).fetchall()

    def one(self, sql: str, *args):
        return self.c.execute(sql, args).fetchone()

    def run(self, sql: str, *args) -> int:
        cur = self.c.execute(sql, args)
        self.c.commit()
        return cur.lastrowid
