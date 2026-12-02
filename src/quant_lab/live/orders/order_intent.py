"""Persist risk-approved order candidates before any submission can start."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

from .order_candidate import OrderCandidate, OrderType


class OrderIntentKey(NamedTuple):
    """Case-sensitive identity scoped to a broker environment and account."""

    environment: str
    account_id: str
    signal_id: str


class OrderIntentState(StrEnum):
    SAVED = "saved"
    SENDING = "sending"


@dataclass(frozen=True)
class OrderIntent:
    key: OrderIntentKey
    candidate: OrderCandidate
    state: OrderIntentState


class OrderIntentConflict(ValueError):
    """The key already identifies an intent with different order terms."""


class OrderIntentStore:
    """SQLite store with one connection per thread or process.

    All workers in a scope, including after restart, must use the same
    persistent database and the same canonical environment and account IDs.
    Callers are responsible for P2 approval for that account and candidate.
    """

    def __init__(self, path: Path):
        self._db = sqlite3.connect(path.resolve(), autocommit=True)
        try:
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS order_intents (
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    signal_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL CHECK (direction = 'BUY'),
                    quantity TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    limit_price TEXT,
                    state TEXT NOT NULL CHECK (state IN ('saved', 'sending')),
                    PRIMARY KEY (environment, account_id, signal_id)
                )
            """)
        except sqlite3.Error:
            self.close()
            raise

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _write_transaction(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def save(
        self, candidate: OrderCandidate, *, environment: str, account_id: str
    ) -> OrderIntent:
        """Return the committed record; raise OrderIntentConflict on a mismatch.

        An identical candidate returns the existing state, including SENDING.
        Compare symbol, direction, quantity, type and the numeric limit price.
        Storage errors propagate. Saving alone grants no permission.
        """
        key = OrderIntentKey(environment, account_id, candidate.signal_id)
        if any(not value or value != value.strip() for value in key):
            raise ValueError("intent IDs must be non-empty and unpadded")
        price = candidate.limit_price
        with self._write_transaction():
            self._db.execute(
                """
                INSERT INTO order_intents
                    (environment, account_id, signal_id, symbol, direction,
                     quantity, order_type, limit_price, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (environment, account_id, signal_id) DO NOTHING
                """,
                (
                    *key,
                    candidate.symbol,
                    candidate.direction,
                    # Avoid SQLite's fixed-width integers and floating-point prices.
                    str(candidate.quantity),
                    candidate.order_type,
                    None if price is None else str(price),
                    OrderIntentState.SAVED,
                ),
            )
            intent = self.get(key)
            if intent is None:
                raise RuntimeError("order intent missing after insert")
            if intent.candidate != candidate:
                raise OrderIntentConflict(
                    "different order terms for the same intent key"
                )
        return intent

    def get(self, key: OrderIntentKey) -> OrderIntent | None:
        """Read the current state and order terms for recovery or inspection."""
        row = self._db.execute(
            """
            SELECT symbol, direction, quantity, order_type, limit_price, state
            FROM order_intents
            WHERE environment = ? AND account_id = ? AND signal_id = ?
            """,
            key,
        ).fetchone()
        if row is None:
            return None
        symbol, direction, quantity, order_type, price, state = row
        if direction != "BUY":
            raise ValueError("invalid stored order direction")
        candidate = OrderCandidate(
            signal_id=key.signal_id,
            symbol=symbol,
            direction="BUY",
            quantity=int(quantity),
            order_type=OrderType(order_type),
            limit_price=None if price is None else Decimal(price),
        )
        return OrderIntent(key, candidate, OrderIntentState(state))

    def begin_submission(self, key: OrderIntentKey) -> OrderIntent | None:
        """Grant the single start only after SENDING commits successfully.

        Use the returned candidate for submission. None (missing or already
        SENDING) and exceptions both deny permission. A lost grant stays
        consumed, including across restarts.
        """
        with self._write_transaction():
            updated = self._db.execute(
                """
                UPDATE order_intents SET state = ?
                WHERE environment = ? AND account_id = ? AND signal_id = ?
                    AND state = ?
                """,
                (OrderIntentState.SENDING, *key, OrderIntentState.SAVED),
            )
            if updated.rowcount != 1:
                return None
            intent = self.get(key)
            if intent is None or intent.state is not OrderIntentState.SENDING:
                raise RuntimeError("order intent missing or not sending after update")
        return intent
