import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.order_intent import (
    OrderIntentKey,
    OrderIntentStore,
    SubmissionOutcome,
    SubmissionRecord,
    SubmissionRequest,
)
from quant_lab.live.orders.order_state import (
    InvalidOrderStateTransition,
    OrderState,
    OrderStatus,
)
from quant_lab.live.orders.trade_state_store import TradeStateStore

SCOPE = {"environment": "uat", "account_id": "test-account"}
KEY = OrderIntentKey("uat", "test-account", "signal-1")
OTHER_KEY = KEY._replace(signal_id="signal-2")
IDENTITY = {**SCOPE, "client_order_id": "client-1"}
ACCEPTED = OrderState(OrderStatus.ACCEPTED, 0)
PARTIAL = OrderState(OrderStatus.PARTIALLY_FILLED, 3)
FILLED = OrderState(OrderStatus.FILLED, 10)


def record_submission(store: OrderIntentStore, key: OrderIntentKey) -> SubmissionRecord:
    candidate = OrderCandidate(key.signal_id, "AAPL", "BUY", 10, OrderType.MARKET)
    request = SubmissionRequest(key, candidate, f"mock-{key.signal_id}")
    store.save(candidate, environment=key.environment, account_id=key.account_id)
    store.begin_submission(key, request_id=request.request_id)
    store.record_submission_outcome(request, SubmissionOutcome.ACCEPTED)
    return SubmissionRecord(request, SubmissionOutcome.ACCEPTED)


class OrderStatePersistenceTests(TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())) / "orders.sqlite3"

    def test_resumes_partial_fill_from_a_preexisting_c3_database(self) -> None:
        with closing(OrderIntentStore(self.path)) as original:
            submission = record_submission(original, KEY)
            other_submission = record_submission(original, OTHER_KEY)

        # Set up the original C3 schema, with a mapping and no state table.
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("""
                CREATE TABLE webull_client_order_ids (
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
            db.execute(
                "INSERT INTO webull_client_order_ids VALUES (?, ?, ?, ?)",
                (*KEY, IDENTITY["client_order_id"]),
            )

        with closing(TradeStateStore(self.path)) as store:
            self.assertEqual(store.get_submission(KEY), submission)
            self.assertEqual(store.client_order_ids(**SCOPE), {KEY: "client-1"})
            self.assertIsNone(store.get_order_state(KEY))
            self.assertIsNone(store.get_order_state(OTHER_KEY))
            for state in (ACCEPTED, PARTIAL):
                self.assertEqual(self._apply(store, state), state)
                self.assertEqual(store.get_order_state(KEY), state)

        with closing(TradeStateStore(self.path)) as store:
            self.assertEqual(store.get_order_state(KEY), PARTIAL)
            self.assertEqual(self._apply(store, PARTIAL), PARTIAL)
            self.assertEqual(store.get_order_state(KEY), PARTIAL)
            self.assertEqual(self._apply(store, FILLED), FILLED)
            self.assertEqual(store.get_order_state(KEY), FILLED)

        with closing(TradeStateStore(self.path)) as store:
            self.assertEqual(store.get_order_state(KEY), FILLED)
            self.assertEqual(self._apply(store, FILLED), FILLED)
            self.assertEqual(store.get_order_state(KEY), FILLED)
            self.assertEqual(store.get_submission(KEY), submission)
            self.assertEqual(store.get_submission(OTHER_KEY), other_submission)
            self.assertEqual(store.client_order_ids(**SCOPE), {KEY: "client-1"})
            self.assertIsNone(store.get_order_state(OTHER_KEY))

        with closing(OrderIntentStore(self.path)) as original:
            self.assertEqual(original.get_submission(KEY), submission)

    def test_rejects_unmapped_ids_and_other_scopes(self) -> None:
        with closing(TradeStateStore(self.path)) as store:
            submission = record_submission(store, KEY)
            record_submission(store, OTHER_KEY)
            store.record_client_order_id(KEY, client_order_id="client-1")
            self._apply(store, ACCEPTED)

            for event in (
                {**IDENTITY, "environment": "production"},
                {**IDENTITY, "account_id": "other-account"},
                {**IDENTITY, "client_order_id": "Client-1"},
                {**IDENTITY, "client_order_id": "unknown-client"},
                {**IDENTITY, "client_order_id": submission.request.request_id},
                {**IDENTITY, "client_order_id": "group-1"},
            ):
                with (
                    self.subTest(event=event),
                    self.assertRaisesRegex(KeyError, "not mapped in this scope"),
                ):
                    store.apply_order_event(
                        **event, status=PARTIAL.status, filled_quantity=3
                    )

            self.assertEqual(store.get_order_state(KEY), ACCEPTED)
            self.assertIsNone(store.get_order_state(OTHER_KEY))
            self.assertEqual(store.get_submission(KEY), submission)
            self.assertEqual(store.client_order_ids(**SCOPE), {KEY: "client-1"})

    def test_rejects_mapping_without_submission(self) -> None:
        with closing(TradeStateStore(self.path)) as store:
            record_submission(store, KEY)
            store.record_client_order_id(KEY, client_order_id="client-1")
            self._apply(store, ACCEPTED)

        # Simulate an inconsistent database written with foreign keys disabled.
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("DELETE FROM order_submissions")

        with closing(TradeStateStore(self.path)) as store:
            with self.assertRaisesRegex(KeyError, "submission record is missing"):
                self._apply(store, PARTIAL)
            self.assertEqual(store.get_order_state(KEY), ACCEPTED)
            self.assertEqual(store.client_order_ids(**SCOPE), {KEY: "client-1"})
            self.assertIsNone(store.get_submission(KEY))

    def test_rejected_transitions_keep_the_last_committed_state(self) -> None:
        with closing(TradeStateStore(self.path)) as store:
            record_submission(store, KEY)
            store.record_client_order_id(KEY, client_order_id="client-1")
            self._apply(store, ACCEPTED)
            self._apply(store, PARTIAL)

            for rejected in (
                OrderState(OrderStatus.PARTIALLY_FILLED, 2),
                OrderState(OrderStatus.FILLED, 11),
            ):
                with self.subTest(rejected=rejected):
                    with self.assertRaises(InvalidOrderStateTransition):
                        self._apply(store, rejected)
                    self.assertEqual(store.get_order_state(KEY), PARTIAL)

            self._apply(store, FILLED)
            with self.assertRaises(InvalidOrderStateTransition):
                self._apply(store, PARTIAL)
            self.assertEqual(store.get_order_state(KEY), FILLED)

        with closing(TradeStateStore(self.path)) as store:
            self.assertEqual(store.get_order_state(KEY), FILLED)

    def _apply(self, store: TradeStateStore, state: OrderState) -> OrderState:
        return store.apply_order_event(
            **IDENTITY, status=state.status, filled_quantity=state.filled_quantity
        )
