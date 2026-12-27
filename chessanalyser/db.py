"""Local SQLite storage: cached chess.com months, engine evaluations, batch queue."""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

from .chesscom import merge_month

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS months (
    username TEXT NOT NULL,
    ym TEXT NOT NULL,            -- 'YYYY/MM'
    data TEXT NOT NULL,          -- JSON list of chess.com game objects
    fetched_at REAL NOT NULL,
    PRIMARY KEY (username, ym)
);
CREATE TABLE IF NOT EXISTS evals (
    epd TEXT PRIMARY KEY,        -- position key (no move counters)
    depth INTEGER NOT NULL,
    lines TEXT NOT NULL          -- JSON list of {move, cp, mate, pv}, scores from White's view
);
CREATE TABLE IF NOT EXISTS partial_lines (  -- live searches left before their target depth (display only)
    epd TEXT PRIMARY KEY,
    depth INTEGER NOT NULL,
    lines TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS queue (
    account TEXT NOT NULL,       -- lower-case chess.com username: each account has its own queue
    url TEXT NOT NULL,
    pos REAL NOT NULL,           -- order: lowest first
    game TEXT NOT NULL,          -- chess.com game object (JSON)
    added_at REAL NOT NULL,
    PRIMARY KEY (account, url)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS analysed (
    url TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    done_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS move_quality (  -- per analysed game, for the stats page; can always be recomputed
    url TEXT PRIMARY KEY,
    key TEXT NOT NULL,           -- settings and analysis it was computed with (stats.quality_key)
    data TEXT NOT NULL           -- JSON, see stats.quality_data
);
"""


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA journal_mode=WAL")  # robust against crashes / power loss
        self._migrate_queue()
        self.conn.executescript(SCHEMA)
        log.info("Database %s opened (%.1f MB)", path, path.stat().st_size / 1e6 if path.exists() else 0)

    def _migrate_queue(self) -> None:
        """The queue used to be one for all accounts: give its rows account '' (see queue_adopt)."""
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(queue)")]
        if cols and "account" not in cols:
            log.info("Database: giving the old shared batch queue an account column")
            with self.conn:
                self.conn.execute("ALTER TABLE queue RENAME TO queue_old")
                self.conn.executescript(SCHEMA)
                self.conn.execute("INSERT INTO queue SELECT '', url, pos, game, added_at FROM queue_old")
                self.conn.execute("DROP TABLE queue_old")

    # --- chess.com months -------------------------------------------------
    def get_month(self, username: str, ym: str) -> tuple[list[dict], float] | None:
        row = self.conn.execute(
            "SELECT data, fetched_at FROM months WHERE username=? AND ym=?",
            (username.lower(), ym),
        ).fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    def put_month(self, username: str, ym: str, games: list[dict]) -> list[dict]:
        """Returns the games as stored (see merge_month)."""
        stored = self.get_month(username, ym)
        if stored:
            games = merge_month(games, stored[0])
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO months VALUES (?,?,?,?)",
                (username.lower(), ym, json.dumps(games), time.time()),
            )
        return games

    def cached_months(self, username: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT ym FROM months WHERE username=? ORDER BY ym", (username.lower(),)
        ).fetchall()
        return [r[0] for r in rows]

    # --- engine evaluations ----------------------------------------------
    def get_eval(self, epd: str) -> tuple[int, list[dict]] | None:
        row = self.conn.execute("SELECT depth, lines FROM evals WHERE epd=?", (epd,)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def get_evals(self, epds: list[str]) -> dict[str, tuple[int, list[dict]]]:
        return self._get_lines("evals", epds)

    def get_partials(self, epds: list[str]) -> dict[str, tuple[int, list[dict]]]:
        return self._get_lines("partial_lines", epds)

    def put_partial(self, epd: str, depth: int, lines: list[dict]) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO partial_lines VALUES (?,?,?)", (epd, depth, json.dumps(lines)))

    def delete_partial(self, epd: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM partial_lines WHERE epd=?", (epd,))

    def _get_lines(self, table: str, epds: list[str]) -> dict[str, tuple[int, list[dict]]]:
        out: dict[str, tuple[int, list[dict]]] = {}
        for i in range(0, len(epds), 500):
            chunk = epds[i : i + 500]
            q = "SELECT epd, depth, lines FROM %s WHERE epd IN (%s)" % (table, ",".join("?" * len(chunk)))
            for epd, depth, lines in self.conn.execute(q, chunk):
                out[epd] = (depth, json.loads(lines))
        return out

    def put_eval(self, epd: str, depth: int, lines: list[dict]) -> bool:
        """Store an evaluation unless the cached one is better. Returns True if stored.

        Deeper wins; at equal depth, more engine lines win (extra arrows computed live).
        """
        if not lines:
            return False
        old = self.get_eval(epd)
        if old and (old[0] > depth or (old[0] == depth and len(old[1]) >= len(lines))):
            return False
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO evals VALUES (?,?,?)", (epd, depth, json.dumps(lines))
            )
        return True

    def add_alt_line(self, epd: str, line: dict) -> bool:
        """Append the 2nd-best line (from a search excluding the best move) to a 1-line entry."""
        old = self.get_eval(epd)
        if not old or len(old[1]) != 1 or old[1][0]["move"] == line["move"]:
            return False
        with self.conn:
            self.conn.execute("UPDATE evals SET lines=? WHERE epd=?", (json.dumps(old[1] + [line]), epd))
        return True

    # --- analysed games ------------------------------------------------------
    def set_analysed(self, url: str, description: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO analysed VALUES (?,?,?)", (url, description, time.time())
            )

    def analysed_urls(self) -> dict[str, str]:
        return dict(self.conn.execute("SELECT url, description FROM analysed"))

    def analysed_times(self) -> dict[str, float]:
        return dict(self.conn.execute("SELECT url, done_at FROM analysed"))

    # --- move quality (stats page) ----------------------------------------------
    def get_quality(self) -> dict[str, tuple[str, dict]]:
        return {url: (key, json.loads(data))
                for url, key, data in self.conn.execute("SELECT url, key, data FROM move_quality")}

    def put_quality(self, url: str, key: str, data: dict) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO move_quality VALUES (?,?,?)", (url, key, json.dumps(data)))

    # --- batch queue (one per account) ---------------------------------------------
    def queue_list(self, account: str) -> list[dict]:
        rows = self.conn.execute("SELECT game FROM queue WHERE account=? ORDER BY pos",
                                 (account.lower(),)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def queue_count(self, account: str) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM queue WHERE account=?", (account.lower(),)).fetchone()[0]

    def queue_add(self, account: str, games: list[dict], front: bool = False) -> None:
        """Add games (already queued ones are moved). Front: in the given order, before everything."""
        acc = account.lower()
        with self.conn:
            lo, hi = self.conn.execute("SELECT MIN(pos), MAX(pos) FROM queue WHERE account=?",
                                       (acc,)).fetchone()
            lo, hi = lo or 0.0, hi or 0.0
            for i, g in enumerate(games):
                pos = lo - len(games) + i if front else hi + 1 + i
                self.conn.execute("INSERT OR REPLACE INTO queue VALUES (?,?,?,?,?)",
                                  (acc, g["url"], pos, json.dumps(g), time.time()))

    def queue_remove(self, account: str, urls: list[str]) -> None:
        with self.conn:
            self.conn.executemany("DELETE FROM queue WHERE account=? AND url=?",
                                  [(account.lower(), u) for u in urls])

    def queue_clear(self, account: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM queue WHERE account=?", (account.lower(),))

    def queue_adopt(self, account: str) -> None:
        """Hand the queue from before multiple accounts (account '') to the main account."""
        with self.conn:
            self.conn.execute("UPDATE OR IGNORE queue SET account=? WHERE account=''", (account.lower(),))
            self.conn.execute("DELETE FROM queue WHERE account=''")

    # --- small key/value state ----------------------------------------------------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))


class ReadOnlyDatabase(Database):
    """A second connection for a background thread (a connection can't be shared between threads)."""

    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)

    def close(self) -> None:
        self.conn.close()
