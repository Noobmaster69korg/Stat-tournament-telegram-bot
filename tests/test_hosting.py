import base64
import json
import sqlite3
import urllib.request

from statbot.hosting import GitHubBackup, start_health_server


class FakeGitHub:
    """Pretends to be the GitHub contents API for one file."""

    def __init__(self):
        self.content, self.sha, self.n = None, None, 0
        self.calls = []

    def __call__(self, method, url, headers, body=None):
        self.calls.append(method)
        if method == "GET":
            if self.content is None:
                return 404, b"{}"
            if "raw" in headers["Accept"]:
                return 200, self.content
            return 200, json.dumps({"sha": self.sha}).encode()
        data = json.loads(body)
        if self.content is not None and data.get("sha") != self.sha:
            return 409, b"{}"                                    # like GitHub: wrong/missing version
        self.n += 1
        self.content, self.sha = base64.b64decode(data["content"]), f"sha{self.n}"
        return (200 if data.get("sha") else 201), json.dumps({"content": {"sha": self.sha}}).encode()


def make_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS t(x)")
    for r in rows:
        con.execute("INSERT INTO t VALUES(?)", (r,))
    con.commit()
    con.close()


def values(path):
    con = sqlite3.connect(path)
    try:
        return [r[0] for r in con.execute("SELECT x FROM t ORDER BY rowid")]
    finally:
        con.close()


def test_backup_restore_roundtrip(tmp_path):
    gh = FakeGitHub()
    db = tmp_path / "bot.db"
    make_db(db, ["a", "b"])
    b = GitHubBackup("tok", "me/backup", str(db), http=gh)
    assert b.backup_if_changed() is True                       # first upload
    assert b.backup_if_changed() is False                      # nothing changed -> no upload
    make_db(db, ["c"])
    assert b.backup_if_changed() is True                       # changed -> uploaded again (with the stored version)
    db.unlink()                                                # the host wiped the disk
    fresh = GitHubBackup("tok", "me/backup", str(db), http=gh)
    assert fresh.restore() is True
    assert values(db) == ["a", "b", "c"]
    assert fresh.restore() is False                            # local file exists now: never overwrite it


def test_restore_with_no_backup_yet_starts_empty(tmp_path):
    db = tmp_path / "x" / "bot.db"
    assert GitHubBackup("t", "me/r", str(db), http=FakeGitHub()).restore() is False
    assert not db.exists()


def test_stale_version_is_recovered(tmp_path):
    gh = FakeGitHub()
    db = tmp_path / "bot.db"
    make_db(db, ["a"])
    b = GitHubBackup("t", "me/r", str(db), http=gh)
    b.backup_if_changed()
    b._sha = "old-version"                                      # e.g. two instances overlapped during a redeploy
    make_db(db, ["b"])
    assert b.backup_if_changed() is True


def test_from_env_is_off_without_settings(monkeypatch):
    monkeypatch.delenv("BACKUP_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("BACKUP_REPO", raising=False)
    assert GitHubBackup.from_env("x.db") is None
    monkeypatch.setenv("BACKUP_GITHUB_TOKEN", "t")
    monkeypatch.setenv("BACKUP_REPO", "me/r")
    assert GitHubBackup.from_env("x.db").repo == "me/r"


def test_health_page_answers():
    server = start_health_server(0)
    try:
        port = server.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as r:
            assert r.status == 200 and b"running" in r.read()
    finally:
        server.shutdown()
