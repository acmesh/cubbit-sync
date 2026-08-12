"""Persistent sync state: the baseline of what both sides looked like last time.

The baseline is what turns a pair of directory listings into a *three-way*
comparison. Without it the engine cannot tell "deleted here" from "created
there", which is exactly the ambiguity that produces duplicate files.
"""

from __future__ import annotations

import fcntl
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Iterable, NamedTuple

SCHEMA_VERSION = 1


class BaselineEntry(NamedTuple):
    """What a path looked like on both sides at the end of the last sync."""

    path: str
    local_size: int
    local_mtime: float
    remote_size: int
    remote_mtime: float
    hash: str | None
    synced_at: float


class HistoryRow(NamedTuple):
    ts: float
    action: str
    path: str
    detail: str
    ok: bool


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS baseline (
    path         TEXT PRIMARY KEY,
    local_size   INTEGER NOT NULL,
    local_mtime  REAL    NOT NULL,
    remote_size  INTEGER NOT NULL,
    remote_mtime REAL    NOT NULL,
    hash         TEXT,
    synced_at    REAL    NOT NULL
);

CREATE INDEX IF NOT EXISTS baseline_hash_idx ON baseline(hash);

CREATE TABLE IF NOT EXISTS history (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     REAL NOT NULL,
    action TEXT NOT NULL,
    path   TEXT NOT NULL,
    detail TEXT,
    ok     INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS history_ts_idx ON history(ts);
"""


class State:
    """SQLite-backed baseline store.

    The GUI thread reads history while the sync thread writes the baseline, so
    the connection is shared across threads and every method takes a lock.
    """

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(_SCHEMA)
        self.db.commit()
        self._migrate()

    def _migrate(self) -> None:
        current = self.get_meta("schema_version")
        if current is None:
            self.set_meta("schema_version", str(SCHEMA_VERSION))
        # Future schema changes branch here on int(current).

    def close(self) -> None:
        with self._lock:
            try:
                self.db.commit()
                self.db.close()
            except Exception:
                pass

    # ── meta ──────────────────────────────────────────────────────────────

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self.db.execute(
                "SELECT value FROM meta WHERE key=?", (key,)
            ).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO meta(key, value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self.db.commit()

    # ── baseline ──────────────────────────────────────────────────────────

    def load_baseline(self) -> dict[str, BaselineEntry]:
        with self._lock:
            rows = self.db.execute(
                "SELECT path, local_size, local_mtime, remote_size, remote_mtime, "
                "hash, synced_at FROM baseline"
            ).fetchall()
        return {r[0]: BaselineEntry(*r) for r in rows}

    def baseline_count(self) -> int:
        with self._lock:
            return self.db.execute("SELECT COUNT(*) FROM baseline").fetchone()[0]

    def upsert_many(self, entries: Iterable[BaselineEntry]) -> None:
        with self._lock:
            self.db.executemany(
                "INSERT INTO baseline(path, local_size, local_mtime, remote_size, "
                "remote_mtime, hash, synced_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET "
                "  local_size=excluded.local_size, "
                "  local_mtime=excluded.local_mtime, "
                "  remote_size=excluded.remote_size, "
                "  remote_mtime=excluded.remote_mtime, "
                "  hash=excluded.hash, "
                "  synced_at=excluded.synced_at",
                [tuple(e) for e in entries],
            )
            self.db.commit()

    def delete_many(self, paths: Iterable[str]) -> None:
        with self._lock:
            self.db.executemany(
                "DELETE FROM baseline WHERE path=?", [(p,) for p in paths]
            )
            self.db.commit()

    def clear_baseline(self) -> None:
        with self._lock:
            self.db.execute("DELETE FROM baseline")
            self.db.commit()

    # ── history ───────────────────────────────────────────────────────────

    def add_history(self, rows: Iterable[tuple[str, str, str, bool]]) -> None:
        """Rows are (action, path, detail, ok)."""
        now = time.time()
        with self._lock:
            self.db.executemany(
                "INSERT INTO history(ts, action, path, detail, ok) VALUES(?,?,?,?,?)",
                [(now, a, p, d, 1 if ok else 0) for a, p, d, ok in rows],
            )
            self.db.commit()

    def recent_history(self, limit: int = 500) -> list[HistoryRow]:
        with self._lock:
            rows = self.db.execute(
                "SELECT ts, action, path, detail, ok FROM history "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            HistoryRow(ts, action, path, detail or "", bool(ok))
            for ts, action, path, detail, ok in reversed(rows)
        ]

    def prune_history(self, keep: int = 5000) -> None:
        with self._lock:
            self.db.execute(
                "DELETE FROM history WHERE id NOT IN "
                "(SELECT id FROM history ORDER BY id DESC LIMIT ?)",
                (keep,),
            )
            self.db.commit()

    def clear_history(self) -> None:
        with self._lock:
            self.db.execute("DELETE FROM history")
            self.db.commit()


class SyncLock:
    """Advisory lock so two CubbitSync processes never sync the same tree at once."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError("another CubbitSync process holds the sync lock")
        return self

    def __exit__(self, *exc):
        self.release()
        return False
