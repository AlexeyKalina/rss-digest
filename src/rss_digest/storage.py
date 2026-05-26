from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS feeds (
  url TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  first_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
  item_id TEXT PRIMARY KEY,
  feed_url TEXT NOT NULL REFERENCES feeds(url),
  link TEXT,
  title TEXT,
  published_at TEXT,
  first_seen_at TEXT NOT NULL,
  kept INTEGER,
  summary TEXT,
  topic TEXT,
  sent_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_items_feed_url ON items(feed_url);
CREATE INDEX IF NOT EXISTS idx_items_sent_at ON items(sent_at);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT,
  stats_json TEXT
);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Storage:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None

    def connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(self.db_path)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def init_schema(self) -> None:
        conn = self.connect()
        conn.executescript(SCHEMA)
        conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def is_known_feed(self, url: str) -> bool:
        cur = self.connect().execute("SELECT 1 FROM feeds WHERE url = ?", (url,))
        return cur.fetchone() is not None

    def register_feed(self, url: str, name: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO feeds (url, name, first_seen_at) VALUES (?, ?, ?)",
                (url, name, utcnow_iso()),
            )

    def known_item_ids(self, feed_url: str, item_ids: Iterable[str]) -> set[str]:
        ids = list(item_ids)
        if not ids:
            return set()
        placeholders = ",".join("?" * len(ids))
        cur = self.connect().execute(
            f"SELECT item_id FROM items WHERE feed_url = ? AND item_id IN ({placeholders})",
            (feed_url, *ids),
        )
        return {row["item_id"] for row in cur.fetchall()}

    def insert_items(self, rows: list[dict]) -> None:
        if not rows:
            return
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO items
                  (item_id, feed_url, link, title, published_at, first_seen_at)
                VALUES
                  (:item_id, :feed_url, :link, :title, :published_at, :first_seen_at)
                """,
                rows,
            )

    def mark_seen_without_sending(self, item_ids: list[str]) -> None:
        """First-run bootstrap: record decision as 'not kept' and stamp sent_at
        so future runs won't reconsider these."""
        if not item_ids:
            return
        now = utcnow_iso()
        with self.transaction() as conn:
            conn.executemany(
                "UPDATE items SET kept = 0, sent_at = ? WHERE item_id = ?",
                [(now, iid) for iid in item_ids],
            )

    def update_decisions(self, decisions: list[dict]) -> None:
        """decisions: list of {item_id, kept, summary, topic}"""
        if not decisions:
            return
        with self.transaction() as conn:
            conn.executemany(
                """
                UPDATE items
                   SET kept = :kept,
                       summary = :summary,
                       topic = :topic
                 WHERE item_id = :item_id
                """,
                decisions,
            )

    def mark_sent(self, item_ids: list[str]) -> None:
        if not item_ids:
            return
        now = utcnow_iso()
        with self.transaction() as conn:
            conn.executemany(
                "UPDATE items SET sent_at = ? WHERE item_id = ?",
                [(now, iid) for iid in item_ids],
            )

    def pending_items_for_feed(self, feed_url: str) -> list[sqlite3.Row]:
        """Items inserted but not yet sent — handles SMTP-failure replays."""
        cur = self.connect().execute(
            """
            SELECT item_id, link, title, published_at, kept, summary, topic
              FROM items
             WHERE feed_url = ? AND sent_at IS NULL
            """,
            (feed_url,),
        )
        return cur.fetchall()

    def start_run(self) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO runs (started_at) VALUES (?)",
                (utcnow_iso(),),
            )
            return cur.lastrowid

    def finish_run(self, run_id: int, status: str, stats: dict) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE runs
                   SET finished_at = ?, status = ?, stats_json = ?
                 WHERE id = ?
                """,
                (utcnow_iso(), status, json.dumps(stats), run_id),
            )
