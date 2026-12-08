"""Persist explicit Webull client order IDs for local submission records."""

import sqlite3
from pathlib import Path

from .order_intent import OrderIntentKey, OrderIntentStore


class ClientOrderIdConflict(ValueError):
    """The submission key or client order ID already has a different mapping."""


class TradeStateStore(OrderIntentStore):
    """Extend the existing order-intent database with Webull order ID mappings."""

    def __init__(self, path: Path):
        super().__init__(path)
        try:
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS webull_client_order_ids (
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    signal_id TEXT NOT NULL,
                    client_order_id TEXT NOT NULL CHECK (client_order_id <> ''),
                    PRIMARY KEY (environment, account_id, signal_id),
                    UNIQUE (environment, account_id, client_order_id),
                    FOREIGN KEY (environment, account_id, signal_id)
                        REFERENCES order_submissions (environment, account_id, signal_id)
                )
            """)
        except sqlite3.Error:
            self.close()
            raise

    def record_client_order_id(
        self, key: OrderIntentKey, *, client_order_id: str
    ) -> None:
        """Record an order-level ID supplied by the caller for a committed submission.

        Repeating a mapping succeeds. Raise KeyError for a missing submission
        or ClientOrderIdConflict if either side already maps to another value.
        """
        if not client_order_id or client_order_id != client_order_id.strip():
            raise ValueError("client order ID must be non-empty and unpadded")

        with self._write_transaction():
            submission = self._db.execute(
                """
                SELECT 1 FROM order_submissions
                WHERE environment = ? AND account_id = ? AND signal_id = ?
                """,
                key,
            ).fetchone()
            if submission is None:
                raise KeyError("submission record is missing")

            inserted = self._db.execute(
                """
                INSERT INTO webull_client_order_ids
                    (environment, account_id, signal_id, client_order_id)
                VALUES (?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (*key, client_order_id),
            )
            if inserted.rowcount == 1:
                return

            existing = self._db.execute(
                """
                SELECT client_order_id FROM webull_client_order_ids
                WHERE environment = ? AND account_id = ? AND signal_id = ?
                """,
                key,
            ).fetchone()
            if existing != (client_order_id,):
                raise ClientOrderIdConflict("different Webull client order ID mapping")

    def client_order_ids(
        self, *, environment: str, account_id: str
    ) -> dict[OrderIntentKey, str]:
        """Read the requested scope's explicit mappings for open-order reconciliation."""
        rows = self._db.execute(
            """
            SELECT environment, account_id, signal_id, client_order_id
            FROM webull_client_order_ids
            WHERE environment = ? AND account_id = ?
            """,
            (environment, account_id),
        )
        return {
            OrderIntentKey(stored_environment, stored_account, signal_id): client_id
            for stored_environment, stored_account, signal_id, client_id in rows
        }
