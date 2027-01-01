"""News-only SQL on FilterStorage's existing connection, lock and transactions."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone

from bot.services.formatting import clip_utf16, utf16_length
from bot.sources.news import NEWS_SOURCES, valid_post_id, validate_source


def initialize(connection):
    for statement in (
        """CREATE TABLE IF NOT EXISTS news_sources (
            source TEXT PRIMARY KEY, initialized INTEGER NOT NULL DEFAULT 0,
            next_attempt INTEGER NOT NULL DEFAULT 0, last_attempt INTEGER,
            last_success INTEGER, max_post_id INTEGER NOT NULL DEFAULT 0,
            visible_at INTEGER, undated INTEGER NOT NULL DEFAULT 0, error TEXT)""",
        """CREATE TABLE IF NOT EXISTS news_posts (
            source TEXT NOT NULL, post_id INTEGER NOT NULL,
            published_at INTEGER, first_seen INTEGER NOT NULL, text TEXT NOT NULL,
            category TEXT, baseline INTEGER NOT NULL,
            delivered INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(source, post_id))""",
        """CREATE TABLE IF NOT EXISTS news_delivery (
            id INTEGER PRIMARY KEY CHECK(id=1), pending TEXT,
            last_attempt INTEGER, last_success INTEGER, error TEXT,
            skipped_age INTEGER NOT NULL DEFAULT 0, skipped_cap INTEGER NOT NULL DEFAULT 0)""",
    ):
        connection.execute(statement)
    connection.executemany("INSERT OR IGNORE INTO news_sources(source) VALUES (?)", ((s,) for s in NEWS_SOURCES))
    connection.execute("INSERT OR IGNORE INTO news_delivery(id) VALUES(1)")


def _timestamp(value, *, nullable=False):
    if value is None and nullable:
        return
    if type(value) is not int:
        raise ValueError("invalid news timestamp")
    try:
        datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OSError, OverflowError) as error:
        raise ValueError("invalid news timestamp") from error


class NewsStore:
    def __init__(self, owner):
        self._owner = owner

    @contextmanager
    def _db(self):
        with self._owner._lock:
            connection = self._owner._ensure_open()
            with connection:
                yield connection

    def states(self) -> tuple[dict, ...]:
        with self._db() as db:
            rows = {r["source"]: dict(r) for r in db.execute("SELECT * FROM news_sources")}
            return tuple(rows[s] for s in NEWS_SOURCES)

    def claim_source(self, *, now: int) -> str | None:
        _timestamp(now)
        with self._db() as db:
            due = [r for r in self.states() if r["next_attempt"] <= now]
            if not due:
                return None
            source = min(due, key=lambda r: (r["next_attempt"], NEWS_SOURCES.index(r["source"])))["source"]
            db.execute("UPDATE news_sources SET last_attempt=?,next_attempt=? WHERE source=?", (now, now+900, source))
            return source

    def fail_source(self, source, error, *, now, retry_after=None):
        validate_source(source)
        with self._db() as db:
            delay = max(900, retry_after or 0)
            db.execute("UPDATE news_sources SET error=?,next_attempt=MAX(next_attempt,?) WHERE source=?",
                       (clip_utf16(str(error), 120), now+delay, source))

    def save_page(self, source, posts, categories, *, now):
        validate_source(source)
        _timestamp(now)
        posts, categories = tuple(posts), tuple(categories)
        if not posts or len(posts) != len(categories):
            raise ValueError("unrecognized news page")
        for post in posts:
            if post.source != source or not valid_post_id(post.post_id) or not isinstance(post.text, str):
                raise ValueError("invalid news identity")
            _timestamp(post.published_at, nullable=True)
        with self._db() as db:
            state = db.execute("SELECT * FROM news_sources WHERE source=?", (source,)).fetchone()
            for post, category in zip(posts, categories):
                # High-water survives pruning: an absent old row is not new.
                if post.post_id <= state["max_post_id"]:
                    continue
                db.execute("""INSERT OR IGNORE INTO news_posts
                    (source,post_id,published_at,first_seen,text,category,baseline)
                    VALUES (?,?,?,?,?,?,?)""", (source, post.post_id, post.published_at, now,
                    clip_utf16(post.text, 2000), category, not state["initialized"]))
            db.execute("""UPDATE news_sources SET initialized=1,last_success=?,max_post_id=?,
                visible_at=?,undated=?,error=NULL WHERE source=?""", (
                now, max(state["max_post_id"], *(p.post_id for p in posts)),
                max((p.published_at for p in posts if p.published_at is not None), default=None),
                sum(p.published_at is None for p in posts), source,
            ))
            self._prune(db, source)

    def _prune(self, db, source):
        pending = self._pending(db)
        protected = {i for s, i in pending["items"] if s == source} if pending else set()
        rows = db.execute("SELECT * FROM news_posts WHERE source=? ORDER BY post_id DESC", (source,)).fetchall()
        for row in rows[200:]:
            if row["post_id"] in protected:
                continue
            if row["category"] and not (row["baseline"] or row["delivered"] or row["skipped"]):
                db.execute("UPDATE news_delivery SET skipped_cap=skipped_cap+1 WHERE id=1")
            db.execute("DELETE FROM news_posts WHERE source=? AND post_id=?", (source, row["post_id"]))

    def recent(self, *, now, limit=5) -> tuple[dict, ...]:
        with self._db() as db:
            return tuple(dict(r) for r in db.execute("""SELECT * FROM news_posts
                WHERE category IS NOT NULL AND published_at<=?
                ORDER BY published_at DESC,source ASC,post_id DESC LIMIT ?""", (now, min(5, max(0, limit)))))

    def candidates(self, *, now) -> tuple[dict, ...]:
        with self._db() as db:
            return tuple(dict(r) for r in db.execute("""SELECT * FROM news_posts
                WHERE category IS NOT NULL AND baseline=0 AND delivered=0 AND skipped=0
                AND published_at BETWEEN ? AND ?
                ORDER BY published_at ASC,source ASC,post_id ASC LIMIT 5""", (now-86400, now)))

    @staticmethod
    def _pending(db):
        payload = db.execute("SELECT pending FROM news_delivery WHERE id=1").fetchone()[0]
        return json.loads(payload) if payload else None

    def pending(self) -> dict | None:
        with self._db() as db:
            return self._pending(db)

    def save_pending(self, snapshot: dict) -> dict:
        items = snapshot["items"]
        if (not 1 <= len(items) <= 5 or len({tuple(i) for i in items}) != len(items)
                or len(snapshot["buttons"]) != len(items) or utf16_length(snapshot["text"]) > 4096):
            raise ValueError("invalid news snapshot")
        _timestamp(snapshot["created_at"])
        with self._db() as db:
            existing = self._pending(db)
            if existing:
                return existing
            dates = []
            for (source, post_id), button in zip(items, snapshot["buttons"]):
                validate_source(source)
                if not valid_post_id(post_id) or button["url"] != f"https://t.me/{source}/{post_id}":
                    raise ValueError("invalid news snapshot link")
                row = db.execute("SELECT * FROM news_posts WHERE source=? AND post_id=?", (source, post_id)).fetchone()
                if (row is None or not row["category"] or row["baseline"] or row["delivered"] or row["skipped"]
                        or row["published_at"] is None
                        or not snapshot["created_at"]-86400 <= row["published_at"] <= snapshot["created_at"]):
                    raise ValueError("ineligible news snapshot member")
                dates.append(row["published_at"])
            if snapshot["oldest_at"] != min(dates):
                raise ValueError("incorrect news snapshot age")
            db.execute("UPDATE news_delivery SET pending=? WHERE id=1", (json.dumps(snapshot, ensure_ascii=False),))
            return self._pending(db)

    def claim_delivery(self, snapshot, *, now) -> bool:
        with self._db() as db:
            state = db.execute("SELECT * FROM news_delivery WHERE id=1").fetchone()
            if (self._pending(db) != snapshot or now < snapshot["created_at"]
                    or not 0 <= now-snapshot["oldest_at"] <= 86400
                    or (state["last_attempt"] is not None and now-state["last_attempt"] < 3600)):
                return False
            db.execute("UPDATE news_delivery SET last_attempt=? WHERE id=1", (now,))
            return True

    def finish_delivery(self, snapshot, *, now, success: bool, error=None):
        with self._db() as db:
            if self._pending(db) != snapshot:
                return
            if success is True:
                db.executemany("UPDATE news_posts SET delivered=1 WHERE source=? AND post_id=?", snapshot["items"])
                db.execute("UPDATE news_delivery SET pending=NULL,last_success=?,error=NULL WHERE id=1", (now,))
                for source in NEWS_SOURCES:
                    self._prune(db, source)
            else:
                db.execute("UPDATE news_delivery SET error=? WHERE id=1", (clip_utf16(error or "send returned False", 120),))

    def expire(self, *, now):
        with self._db() as db:
            changed = db.execute("""UPDATE news_posts SET skipped=1 WHERE category IS NOT NULL
                AND baseline=0 AND delivered=0 AND skipped=0 AND published_at<?""", (now-86400,)).rowcount
            db.execute("UPDATE news_delivery SET skipped_age=skipped_age+? WHERE id=1", (changed,))
            pending = self._pending(db)
            if pending and now-pending["oldest_at"] > 86400:
                db.execute("UPDATE news_delivery SET pending=NULL WHERE id=1")
                for source in NEWS_SOURCES:
                    self._prune(db, source)

    def delivery_state(self) -> dict:
        with self._db() as db:
            row = dict(db.execute("SELECT * FROM news_delivery WHERE id=1").fetchone())
            row.pop("pending")
            return row
