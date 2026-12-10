"""Persist the emergency stop in the order store's SQLite database."""

import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager


class EmergencyStopActive(RuntimeError):
    """The database-wide emergency stop denies new submissions."""


def initialize(
    db: sqlite3.Connection,
    write_transaction: Callable[[], AbstractContextManager[None]],
) -> None:
    """Migrate once under the store's write lock."""
    if db.execute("PRAGMA user_version").fetchone() != (0,):
        return
    with write_transaction():
        if db.execute("PRAGMA user_version").fetchone() != (0,):
            return
        db.execute("""
            CREATE TABLE emergency_stop (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                active INTEGER NOT NULL CHECK (active IN (0, 1))
            )
        """)
        db.execute("INSERT INTO emergency_stop VALUES (1, 0)")
        db.execute("PRAGMA user_version = 1")


def is_active(db: sqlite3.Connection) -> bool:
    """Read the stop state, raising on missing or invalid state."""
    row = db.execute("SELECT active FROM emergency_stop WHERE id = 1").fetchone()
    if row is None or type(row[0]) is not int or row[0] not in (0, 1):
        raise sqlite3.DatabaseError("invalid or missing emergency stop state")
    return row == (1,)


def activate(db: sqlite3.Connection) -> None:
    """Set the stop for this database within the caller's write transaction."""
    if not is_active(db):
        db.execute("UPDATE emergency_stop SET active = 1 WHERE id = 1")
