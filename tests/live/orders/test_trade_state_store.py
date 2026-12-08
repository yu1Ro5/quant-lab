import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase

from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.order_intent import (
    OrderIntent,
    OrderIntentKey,
    OrderIntentState,
    OrderIntentStore,
    SubmissionOutcome,
    SubmissionRecord,
    SubmissionRequest,
)
from quant_lab.live.orders.trade_state_store import (
    ClientOrderIdConflict,
    TradeStateStore,
)
from tests.live.orders.test_order_intent import deny_commit

SCOPE = {"environment": "uat", "account_id": "test-account"}
KEY = OrderIntentKey("uat", "test-account", "signal-1")
OTHER_KEY = KEY._replace(signal_id="signal-2")
CANDIDATE = OrderCandidate(
    KEY.signal_id, "AAPL", "BUY", 10, OrderType.LIMIT, Decimal("100.2500")
)
REQUEST = SubmissionRequest(KEY, CANDIDATE, "mock-1")


def start_submission(
    store: OrderIntentStore, key: OrderIntentKey, request_id: str
) -> None:
    store.save(
        replace(CANDIDATE, signal_id=key.signal_id),
        environment=key.environment,
        account_id=key.account_id,
    )
    store.begin_submission(key, request_id=request_id)


class TradeStateStoreTests(TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.directory / "orders.sqlite3"

    def test_repeated_mapping_succeeds_and_conflicts_preserve_it(self) -> None:
        with closing(TradeStateStore(self.path)) as store:
            start_submission(store, KEY, "mock-1")
            start_submission(store, OTHER_KEY, "mock-2")
            store.record_client_order_id(KEY, client_order_id="client-1")

        with closing(TradeStateStore(self.path)) as store:
            store.record_client_order_id(KEY, client_order_id="client-1")
            with self.assertRaises(ClientOrderIdConflict):
                store.record_client_order_id(KEY, client_order_id="client-2")
            with self.assertRaises(ClientOrderIdConflict):
                store.record_client_order_id(OTHER_KEY, client_order_id="client-1")
            self.assertEqual(store.client_order_ids(**SCOPE), {KEY: "client-1"})
            store.record_client_order_id(OTHER_KEY, client_order_id="Client-1")
            self.assertEqual(
                store.client_order_ids(**SCOPE),
                {KEY: "client-1", OTHER_KEY: "Client-1"},
            )

    def test_failed_mapping_commit_rolls_back_and_allows_retry(self) -> None:
        with closing(TradeStateStore(self.path)) as store:
            start_submission(store, KEY, REQUEST.request_id)
            store._db.set_authorizer(deny_commit)
            with self.assertRaises(sqlite3.DatabaseError) as error:
                store.record_client_order_id(KEY, client_order_id="client-1")
            self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)
            self.assertEqual(store.client_order_ids(**SCOPE), {})

        with closing(TradeStateStore(self.path)) as reopened:
            self.assertEqual(reopened.client_order_ids(**SCOPE), {})
            self.assertEqual(reopened.get_submission(KEY), SubmissionRecord(REQUEST, None))
            reopened.record_client_order_id(KEY, client_order_id="client-1")

        with closing(TradeStateStore(self.path)) as reopened:
            self.assertEqual(reopened.client_order_ids(**SCOPE), {KEY: "client-1"})

    def test_requires_a_submission_record_and_an_unpadded_id(self) -> None:
        with closing(TradeStateStore(self.path)) as store:
            start_submission(store, OTHER_KEY, "mock-2")
            for invalid_id in ("", " \t\n", " client-1", "client-1\t"):
                with self.subTest(invalid_id=invalid_id), self.assertRaises(ValueError):
                    store.record_client_order_id(OTHER_KEY, client_order_id=invalid_id)

            with self.assertRaises(KeyError):
                store.record_client_order_id(KEY, client_order_id="client-1")
            store.save(CANDIDATE, **SCOPE)
            with self.assertRaises(KeyError):
                store.record_client_order_id(KEY, client_order_id="client-1")
            self.assertIsNotNone(store.begin_submission(KEY))
            with self.assertRaises(KeyError):
                store.record_client_order_id(KEY, client_order_id="client-1")
            self.assertEqual(store.client_order_ids(**SCOPE), {})

    def test_mappings_and_uniqueness_are_scoped_to_environment_and_account(
        self,
    ) -> None:
        keys = (
            KEY,
            KEY._replace(environment="production"),
            KEY._replace(account_id="test-account-2"),
        )
        with closing(TradeStateStore(self.path)) as store:
            for index, key in enumerate(keys):
                start_submission(store, key, f"mock-{index}")
                store.record_client_order_id(key, client_order_id="client-1")
            for key in keys:
                self.assertEqual(
                    store.client_order_ids(
                        environment=key.environment, account_id=key.account_id
                    ),
                    {key: "client-1"},
                )
            self.assertEqual(
                store.client_order_ids(
                    environment="production", account_id="test-account-2"
                ),
                {},
            )

    def test_original_store_reads_and_writes_submission_after_mapping(self) -> None:
        with closing(OrderIntentStore(self.path)) as original:
            start_submission(original, KEY, REQUEST.request_id)

        with closing(TradeStateStore(self.path)) as store:
            self.assertEqual(store.client_order_ids(**SCOPE), {})
            self.assertEqual(store.get_submission(KEY), SubmissionRecord(REQUEST, None))
            store.record_client_order_id(KEY, client_order_id="client-1")

        with closing(OrderIntentStore(self.path)) as original:
            self.assertEqual(
                original.get(KEY), OrderIntent(KEY, CANDIDATE, OrderIntentState.SENDING)
            )
            self.assertEqual(
                original.get_submission(KEY), SubmissionRecord(REQUEST, None)
            )
            self.assertEqual(original.unresolved_submission_keys(), (KEY,))
            self.assertEqual(original.potentially_reserved_keys(**SCOPE), (KEY,))
            original.record_submission_outcome(REQUEST, SubmissionOutcome.REJECTED)
            self.assertEqual(original.unresolved_submission_keys(), ())
            self.assertEqual(original.potentially_reserved_keys(**SCOPE), ())

        with closing(TradeStateStore(self.path)) as store:
            self.assertEqual(
                store.get_submission(KEY),
                SubmissionRecord(REQUEST, SubmissionOutcome.REJECTED),
            )
            self.assertEqual(store.client_order_ids(**SCOPE), {KEY: "client-1"})

    def test_concurrent_connections_preserve_both_unique_constraints(self) -> None:
        first = (KEY, "client-1")
        cases = (
            ("same-key", (KEY, "client-2"), 1),
            ("same-id", (OTHER_KEY, "client-1"), 1),
            ("same-mapping", first, 2),
        )
        for case, second, expected_successes in cases:
            with self.subTest(case=case):
                self._check_concurrent_registrations(
                    case, (first, second), expected_successes
                )

    def _check_concurrent_registrations(
        self,
        case: str,
        pairs: tuple[tuple[OrderIntentKey, str], ...],
        expected_successes: int,
    ) -> None:
        path = self.directory / f"{case}.sqlite3"
        barrier = Barrier(2)

        def register(pair: tuple[OrderIntentKey, str]) -> bool:
            key, client_id = pair
            with closing(TradeStateStore(path)) as store:
                barrier.wait(timeout=5)
                try:
                    store.record_client_order_id(key, client_order_id=client_id)
                except ClientOrderIdConflict:
                    return False
                return True

        with closing(TradeStateStore(path)) as store:
            start_submission(store, KEY, "mock-1")
            start_submission(store, OTHER_KEY, "mock-2")
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(register, pairs))
        self.assertEqual(sum(results), expected_successes)
        successful = dict(
            pair for pair, saved in zip(pairs, results, strict=True) if saved
        )
        with closing(TradeStateStore(path)) as store:
            self.assertEqual(store.client_order_ids(**SCOPE), successful)
