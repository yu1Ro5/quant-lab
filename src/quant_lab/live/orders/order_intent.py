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


class SubmissionOutcome(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SubmissionRequest:
    key: OrderIntentKey
    candidate: OrderCandidate
    request_id: str


@dataclass(frozen=True)
class SubmissionRecord:
    request: SubmissionRequest
    outcome: SubmissionOutcome | None


class OrderIntentConflict(ValueError):
    """The key already identifies an intent with different order terms."""


class EmergencyStopActive(RuntimeError):
    """The database-wide emergency stop denies new submissions."""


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
            self._db.execute("PRAGMA foreign_keys=ON")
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
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS order_submissions (
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    signal_id TEXT NOT NULL,
                    request_id TEXT NOT NULL UNIQUE,
                    outcome TEXT CHECK (outcome IN ('accepted', 'rejected', 'unknown')),
                    PRIMARY KEY (environment, account_id, signal_id),
                    FOREIGN KEY (environment, account_id, signal_id)
                        REFERENCES order_intents (environment, account_id, signal_id)
                )
            """)
            # Migrate once. Reopening must not recreate lost stop state.
            if self._db.execute("PRAGMA user_version").fetchone() == (0,):
                with self._write_transaction():
                    if self._db.execute("PRAGMA user_version").fetchone() == (0,):
                        self._db.execute("""
                            CREATE TABLE emergency_stop (
                                id INTEGER PRIMARY KEY CHECK (id = 1),
                                active INTEGER NOT NULL CHECK (active IN (0, 1))
                            )
                        """)
                        self._db.execute("INSERT INTO emergency_stop VALUES (1, 0)")
                        self._db.execute("PRAGMA user_version = 1")
        except sqlite3.Error:
            self.close()
            raise

    def close(self) -> None:
        self._db.close()

    def emergency_stop_active(self) -> bool:
        """Read the persisted stop state, raising on missing or invalid state."""
        row = self._db.execute(
            "SELECT active FROM emergency_stop WHERE id = 1"
        ).fetchone()
        if row is None or type(row[0]) is not int or row[0] not in (0, 1):
            raise sqlite3.DatabaseError("invalid or missing emergency stop state")
        return row == (1,)

    def activate_emergency_stop(self) -> None:
        """Commit the stop for every environment and account using this database."""
        with self._write_transaction():
            if self.emergency_stop_active():
                return
            self._db.execute("UPDATE emergency_stop SET active = 1 WHERE id = 1")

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

    def begin_submission(
        self, key: OrderIntentKey, *, request_id: str | None = None
    ) -> OrderIntent | None:
        """Grant the single start only after SENDING commits successfully.

        Use the returned candidate for submission. None (missing or already
        SENDING) and exceptions both deny permission. A lost grant stays
        consumed, including across restarts. When supplied, the request ID
        is recorded in the same transaction as the grant.
        An active emergency stop raises EmergencyStopActive before any update.
        """
        if request_id is not None and (
            not request_id or request_id != request_id.strip()
        ):
            raise ValueError("request ID must be non-empty and unpadded")
        with self._write_transaction():
            if self.emergency_stop_active():
                raise EmergencyStopActive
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
            if request_id is not None:
                self._db.execute(
                    """
                    INSERT INTO order_submissions
                        (environment, account_id, signal_id, request_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    (*key, request_id),
                )
        return intent

    def record_submission_outcome(
        self, request: SubmissionRequest, outcome: SubmissionOutcome
    ) -> None:
        """Record the immediate response once for the committed request."""
        with self._write_transaction():
            updated = self._db.execute(
                """
                UPDATE order_submissions SET outcome = ?
                WHERE environment = ? AND account_id = ? AND signal_id = ?
                    AND request_id = ? AND outcome IS NULL
                """,
                (outcome, *request.key, request.request_id),
            )
            if updated.rowcount != 1:
                raise RuntimeError(
                    "submission request missing or outcome already recorded"
                )

    def get_submission(self, key: OrderIntentKey) -> SubmissionRecord | None:
        """Read the committed request and its immediate outcome, if recorded."""
        row = self._db.execute(
            """
            SELECT request_id, outcome FROM order_submissions
            WHERE environment = ? AND account_id = ? AND signal_id = ?
            """,
            key,
        ).fetchone()
        if row is None:
            return None
        request_id, outcome = row
        intent = self.get(key)
        if intent is None:
            raise RuntimeError("submission record is missing its order intent")
        return SubmissionRecord(
            SubmissionRequest(key, intent.candidate, request_id),
            None if outcome is None else SubmissionOutcome(outcome),
        )

    def unresolved_submission_keys(self) -> tuple[OrderIntentKey, ...]:
        """Find requests for reconciliation, including starts without an outcome."""
        rows = self._db.execute(
            """
            SELECT environment, account_id, signal_id FROM order_submissions
            WHERE outcome IS NULL OR outcome = ?
            ORDER BY environment, account_id, signal_id
            """,
            (SubmissionOutcome.UNKNOWN,),
        )
        return tuple(OrderIntentKey(*row) for row in rows)

    def potentially_reserved_keys(
        self, *, environment: str, account_id: str
    ) -> tuple[OrderIntentKey, ...]:
        """Find committed starts without a recorded explicit rejection."""
        rows = self._db.execute(
            """
            SELECT intent.environment, intent.account_id, intent.signal_id
            FROM order_intents AS intent
            LEFT JOIN order_submissions AS submission
                USING (environment, account_id, signal_id)
            WHERE intent.environment = ? AND intent.account_id = ?
                AND intent.state = ? AND submission.outcome IS NOT ?
            """,
            (
                environment,
                account_id,
                OrderIntentState.SENDING,
                SubmissionOutcome.REJECTED,
            ),
        )
        return tuple(OrderIntentKey(*row) for row in rows)
