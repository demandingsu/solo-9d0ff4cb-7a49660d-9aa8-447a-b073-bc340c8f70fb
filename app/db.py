"""SQLite storage helpers for the handoff-disk verification service.

Every request uses its own short-lived connection.  All mutating operations
run inside ``BEGIN IMMEDIATE`` so that SQLite serialises them: this is what
makes "a permit issuance racing a disk return is decided by the order in
which each operation commits" well defined.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS rounds (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_number TEXT    NOT NULL,
    round_no    INTEGER NOT NULL,
    created_at  TEXT    NOT NULL,
    UNIQUE (card_number, round_no)
);

CREATE TABLE IF NOT EXISTS source_files (
    round_id INTEGER NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    rel_path TEXT    NOT NULL,
    sha256   TEXT    NOT NULL,
    PRIMARY KEY (round_id, rel_path)
);

CREATE TABLE IF NOT EXISTS disk_states (
    round_id          INTEGER NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    disk_id           TEXT    NOT NULL,
    generation        INTEGER NOT NULL DEFAULT 0,
    returned_at       TEXT,
    last_return_note  TEXT,
    PRIMARY KEY (round_id, disk_id)
);

CREATE TABLE IF NOT EXISTS tickets (
    id            TEXT    PRIMARY KEY,
    round_id      INTEGER NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    disk_id       TEXT    NOT NULL,
    generation    INTEGER NOT NULL,
    state         TEXT    NOT NULL
                  CHECK (state IN ('open', 'verified_complete',
                                   'verified_incomplete', 'revoked')),
    created_at    TEXT    NOT NULL,
    submitted_at  TEXT,
    revoked_at    TEXT,
    revoke_reason TEXT,
    missing_count INTEGER,
    mismatch_count INTEGER,
    extra_count   INTEGER,
    UNIQUE (round_id, disk_id, generation)
);

CREATE TABLE IF NOT EXISTS manifest_files (
    ticket_id TEXT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    rel_path  TEXT NOT NULL,
    sha256    TEXT NOT NULL,
    PRIMARY KEY (ticket_id, rel_path)
);

CREATE TABLE IF NOT EXISTS permits (
    id            TEXT PRIMARY KEY,
    round_id      INTEGER NOT NULL UNIQUE REFERENCES rounds(id) ON DELETE CASCADE,
    disk_a        TEXT NOT NULL,
    disk_b        TEXT NOT NULL,
    ticket_a      TEXT NOT NULL,
    ticket_b      TEXT NOT NULL,
    issued_at     TEXT NOT NULL,
    snapshot_json TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: str):
        self.path = path

    def initialise(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=15,
            isolation_level=None,  # explicit transaction control
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """Consistent snapshot read.

        ``BEGIN`` (deferred) opens a read transaction; under WAL this gives a
        stable snapshot across all queries in the inspection without blocking
        writers.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """Serialised write transaction.

        ``BEGIN IMMEDIATE`` takes SQLite's single writer reservation up front.
        A permit issuance and a disk return therefore cannot interleave their
        checks and writes: the one that acquires the reservation first is the
        one whose effect commits first.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass  # transaction was never opened (e.g. acquisition timed out)
            raise
        finally:
            conn.close()
