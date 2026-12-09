"""Persist Webull order IDs, current states, and fills for local submissions."""

import sqlite3
from decimal import Decimal
from pathlib import Path

from .fill_application import (
    BuyFill,
    FillConflict,
    FillNotification,
    validate_new_buy_fill,
)
from .order_intent import OrderIntentKey, OrderIntentStore, SubmissionRecord
from .order_state import OrderState, OrderStatus, validate_order_state_transition


class ClientOrderIdConflict(ValueError):
    """The submission key or client order ID already has a different mapping."""


class TradeStateStore(OrderIntentStore):
    """Extend the order-intent database with Webull order IDs, states, and fills."""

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
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS order_states (
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    signal_id TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN ('accepted', 'partially_filled', 'filled')),
                    filled_quantity TEXT NOT NULL,
                    PRIMARY KEY (environment, account_id, signal_id),
                    FOREIGN KEY (environment, account_id, signal_id)
                        REFERENCES webull_client_order_ids (environment, account_id, signal_id)
                )
            """)
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS buy_fills (
                    execution_id TEXT NOT NULL PRIMARY KEY,
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    signal_id TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    price TEXT NOT NULL,
                    FOREIGN KEY (environment, account_id, signal_id)
                        REFERENCES webull_client_order_ids (environment, account_id, signal_id)
                )
            """)
            self._db.execute("""
                CREATE INDEX IF NOT EXISTS buy_fills_order
                ON buy_fills (environment, account_id, signal_id)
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

    def get_order_state(self, key: OrderIntentKey) -> OrderState | None:
        """Read the current event-derived state, or None if no event was applied."""
        row = self._db.execute(
            """
            SELECT status, filled_quantity FROM order_states
            WHERE environment = ? AND account_id = ? AND signal_id = ?
            """,
            key,
        ).fetchone()
        if row is None:
            return None
        status, filled_quantity = row
        return OrderState(OrderStatus(status), int(filled_quantity))

    def apply_order_event(
        self,
        *,
        environment: str,
        account_id: str,
        client_order_id: str,
        status: OrderStatus,
        filled_quantity: int,
    ) -> OrderState:
        """Apply a cumulative event for an explicitly mapped Webull order.

        Raise KeyError for a missing mapping or submission. An exact repeat
        returns the current state without updating it.
        """
        proposed = OrderState(status, filled_quantity)
        with self._write_transaction():
            submission = self._mapped_submission(
                environment, account_id, client_order_id
            )
            key = submission.request.key
            current = self.get_order_state(key)
            validate_order_state_transition(
                current, proposed, order_quantity=submission.request.candidate.quantity
            )
            if proposed != current:
                self._db.execute(
                    """
                    INSERT INTO order_states
                        (environment, account_id, signal_id, status, filled_quantity)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (environment, account_id, signal_id) DO UPDATE SET
                        status = excluded.status, filled_quantity = excluded.filled_quantity
                    """,
                    # Match the order quantity's lossless SQLite representation.
                    (*key, status, str(filled_quantity)),
                )
        return proposed

    def apply_fill(self, notification: FillNotification) -> None:
        """Record an individual buy fill for an explicitly mapped submission.

        Synthetic execution IDs are unique within the database. An exact
        replay succeeds without writing. Raise KeyError for an unknown order
        or FillConflict if an execution ID is reused with different terms.
        """
        fill = notification.fill
        with self._write_transaction():
            submission = self._mapped_submission(
                notification.environment,
                notification.account_id,
                notification.client_order_id,
            )
            key = submission.request.key
            existing = self._db.execute(
                """
                SELECT environment, account_id, signal_id, quantity, price
                FROM buy_fills WHERE execution_id = ?
                """,
                (fill.execution_id,),
            ).fetchone()
            if existing is not None:
                environment, account_id, signal_id, quantity, price = existing
                if (
                    key != OrderIntentKey(environment, account_id, signal_id)
                    or fill.quantity != int(quantity)
                    or fill.price != Decimal(price)
                ):
                    raise FillConflict(
                        "execution ID already identifies a different fill"
                    )
                return

            validate_new_buy_fill(
                fill,
                submission=submission,
                recorded_quantity=sum(saved.quantity for saved in self.get_fills(key)),
            )
            self._db.execute(
                """
                INSERT INTO buy_fills (execution_id, environment, account_id, signal_id, quantity, price)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (fill.execution_id, *key, str(fill.quantity), str(fill.price)),
            )

    def get_fills(self, key: OrderIntentKey) -> tuple[BuyFill, ...]:
        """Read committed individual fills for one order, ordered by execution ID."""
        rows = self._db.execute(
            """
            SELECT execution_id, quantity, price FROM buy_fills
            WHERE environment = ? AND account_id = ? AND signal_id = ?
            ORDER BY execution_id
            """,
            key,
        )
        return tuple(
            BuyFill(execution_id, int(quantity), Decimal(price))
            for execution_id, quantity, price in rows
        )

    def get_position_quantity(
        self, *, environment: str, account_id: str, symbol: str
    ) -> int:
        """Rebuild internal holdings from saved buys using the submitted symbols."""
        rows = self._db.execute(
            """
            SELECT fill.quantity
            FROM buy_fills AS fill JOIN order_intents AS intent
                USING (environment, account_id, signal_id)
            WHERE fill.environment = ? AND fill.account_id = ? AND intent.symbol = ?
            """,
            (environment, account_id, symbol),
        )
        # Quantities are stored as text to preserve integers beyond SQLite's range.
        return sum(int(quantity) for (quantity,) in rows)

    def _mapped_submission(
        self, environment: str, account_id: str, client_order_id: str
    ) -> SubmissionRecord:
        row = self._db.execute(
            """
            SELECT signal_id FROM webull_client_order_ids
            WHERE environment = ? AND account_id = ? AND client_order_id = ?
            """,
            (environment, account_id, client_order_id),
        ).fetchone()
        if row is None:
            raise KeyError("Webull client order ID is not mapped in this scope")
        submission = self.get_submission(
            OrderIntentKey(environment, account_id, row[0])
        )
        if submission is None:
            raise KeyError("submission record is missing")
        return submission
