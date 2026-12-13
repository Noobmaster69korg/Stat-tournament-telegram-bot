"""Helpers for running on a free host such as Render.

1. A tiny web page (/health) so the host sees an open port and an outside pinger can keep the bot awake.
2. A backup of the SQLite database in a PRIVATE GitHub repository, because free hosts wipe the disk on every
   restart. The bot restores the file when it starts and uploads it again whenever it changes.

Everything here is optional: with no PORT / BACKUP_* variables set (e.g. on your laptop) it does nothing.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

log = logging.getLogger("hosting")


# ---------------------------------------------------------------- health page
def start_health_server(port: int) -> HTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"stat bot is running"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_HEAD = do_GET

        def log_message(self, *args):          # keep the logs quiet
            pass

    server = HTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="health").start()
    log.info("health page listening on port %s", port)
    return server


# ---------------------------------------------------------------- GitHub backup
def _http(method: str, url: str, headers: dict, body: bytes | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class GitHubBackup:
    """Keeps one file (the database) in a private GitHub repo."""

    def __init__(self, token: str, repo: str, db_path: str, remote_path: str = "bot.db", http=_http):
        self.token, self.repo, self.db_path, self.remote_path = token, repo, Path(db_path), remote_path
        self.http = http
        self._sha: str | None = None            # version of the file on GitHub, needed to overwrite it
        self._last_hash: str | None = None      # what we last uploaded / restored
        self._stop = threading.Event()
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, db_path: str) -> "GitHubBackup | None":
        token, repo = os.getenv("BACKUP_GITHUB_TOKEN"), os.getenv("BACKUP_REPO")
        if not token or not repo:
            return None
        return cls(token, repo, db_path, os.getenv("BACKUP_PATH", "bot.db"))

    # -- plumbing
    @property
    def _url(self) -> str:
        return f"https://api.github.com/repos/{self.repo}/contents/{self.remote_path}"

    def _headers(self, accept: str = "application/vnd.github+json") -> dict:
        return {"Authorization": f"Bearer {self.token}", "Accept": accept, "User-Agent": "stat-bot-backup",
                "X-GitHub-Api-Version": "2022-11-28"}

    def _remote_sha(self) -> str | None:
        status, body = self.http("GET", self._url, self._headers())
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError(f"GitHub said {status} while checking the backup: {body[:200]!r}")
        return json.loads(body)["sha"]

    # -- restore (called once, before the database is opened)
    def restore(self) -> bool:
        """Download the saved database if there is no local one. Returns True if a file was restored."""
        if self.db_path.exists() and self.db_path.stat().st_size > 0:
            log.info("local database found, not restoring")
            return False
        sha = self._remote_sha()
        if sha is None:
            log.info("no backup on GitHub yet: starting with an empty database")
            return False
        status, data = self.http("GET", self._url, self._headers("application/vnd.github.raw+json"))
        if status != 200:
            raise RuntimeError(f"GitHub said {status} while downloading the backup")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path.write_bytes(data)
        self._sha, self._last_hash = sha, hashlib.sha256(data).hexdigest()
        log.info("database restored from GitHub (%d bytes)", len(data))
        return True

    # -- backup
    def _snapshot(self) -> bytes:
        """A consistent copy of the live database, taken with SQLite's own backup feature."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d) / "snap.db"
            src, dst = sqlite3.connect(str(self.db_path), timeout=10), sqlite3.connect(str(tmp))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            return tmp.read_bytes()

    def backup_if_changed(self) -> bool:
        """Upload the database if it changed since the last upload. Returns True if something was uploaded."""
        with self._lock:
            if not self.db_path.exists():
                return False
            data = self._snapshot()
            digest = hashlib.sha256(data).hexdigest()
            if digest == self._last_hash:
                return False
            for attempt in (1, 2):
                body = {"message": "database backup", "content": base64.b64encode(data).decode()}
                if self._sha:
                    body["sha"] = self._sha
                status, resp = self.http("PUT", self._url, self._headers(), json.dumps(body).encode())
                if status in (200, 201):
                    self._sha = json.loads(resp)["content"]["sha"]
                    self._last_hash = digest
                    log.info("database backed up (%d bytes)", len(data))
                    return True
                if status in (409, 422) and attempt == 1:       # our remembered version is stale: look it up again
                    self._sha = self._remote_sha()
                    continue
                raise RuntimeError(f"GitHub said {status} while saving the backup: {resp[:200]!r}")
            return False

    def _loop(self, every: float) -> None:
        while not self._stop.wait(every):
            try:
                self.backup_if_changed()
            except Exception as e:                      # never let a backup problem stop the bot
                log.warning("backup failed, will retry: %s", e)

    def start(self, every: float = 60.0) -> None:
        threading.Thread(target=self._loop, args=(every,), daemon=True, name="backup").start()
        log.info("backing up to GitHub repo %s every %ss when the database changes", self.repo, every)

    def stop_and_save(self) -> None:
        """Last upload when the bot is shutting down (the host sends a stop signal before restarting it)."""
        self._stop.set()
        try:
            self.backup_if_changed()
        except Exception as e:
            log.warning("final backup failed: %s", e)
