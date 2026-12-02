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
    OrderIntentConflict,
    OrderIntentKey,
    OrderIntentState,
    OrderIntentStore,
)

CANDIDATE = OrderCandidate(
    "test-signal", "AAPL", "BUY", 3, OrderType.LIMIT, Decimal("102.75")
)
KEY = OrderIntentKey("uat", "test-account", CANDIDATE.signal_id)
SAVED = OrderIntent(KEY, CANDIDATE, OrderIntentState.SAVED)
SENDING = replace(SAVED, state=OrderIntentState.SENDING)


def deny_commit(action: int, operation: str | None, *_: str | None) -> int:
    if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class OrderIntentStoreTests(TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "intents.sqlite3"

    def test_save_and_reload_retains_candidate_and_state(self) -> None:
        with closing(OrderIntentStore(self.path)) as store:
            self.assertEqual(
                store.save(CANDIDATE, environment="uat", account_id="test-account"),
                SAVED,
            )

        with closing(OrderIntentStore(self.path)) as reopened:
            self.assertEqual(reopened.get(KEY), SAVED)

    def test_same_order_returns_existing_record(self) -> None:
        same_price = replace(CANDIDATE, limit_price=Decimal("102.7500"))
        with closing(OrderIntentStore(self.path)) as first:
            self.assertEqual(
                first.save(CANDIDATE, environment="uat", account_id="test-account"),
                SAVED,
            )
        with closing(OrderIntentStore(self.path)) as second:
            repeated = second.save(
                same_price, environment="uat", account_id="test-account"
            )
            self.assertEqual(repeated, SAVED)
            self.assertEqual(second.get(KEY), SAVED)
            self.assertEqual(str(repeated.candidate.limit_price), "102.75")

    def test_conflicting_terms_do_not_overwrite_saved_record(self) -> None:
        conflicts = (
            replace(CANDIDATE, quantity=4),
            replace(CANDIDATE, order_type=OrderType.MARKET, limit_price=None),
            replace(CANDIDATE, limit_price=Decimal("102.750000000000000001")),
            replace(CANDIDATE, symbol="MSFT"),
        )
        with closing(OrderIntentStore(self.path)) as writer:
            writer.save(CANDIDATE, environment="uat", account_id="test-account")
            with closing(OrderIntentStore(self.path)) as reader:
                for candidate in conflicts:
                    with self.subTest(candidate=candidate):
                        with self.assertRaises(OrderIntentConflict):
                            writer.save(
                                candidate, environment="uat", account_id="test-account"
                            )
                        self.assertEqual(reader.get(KEY), SAVED)

    def test_account_environment_and_signal_have_independent_states(self) -> None:
        with closing(OrderIntentStore(self.path)) as store:
            store.save(CANDIDATE, environment="uat", account_id="test-account")
            other = replace(CANDIDATE, order_type=OrderType.MARKET, limit_price=None)
            for candidate, key in (
                (other, KEY._replace(environment="production")),
                (other, KEY._replace(account_id="test-account-2")),
                (
                    replace(other, signal_id="other-signal"),
                    KEY._replace(signal_id="other-signal"),
                ),
            ):
                with self.subTest(key=key):
                    saved = OrderIntent(key, candidate, OrderIntentState.SAVED)
                    sending = replace(saved, state=OrderIntentState.SENDING)
                    self.assertEqual(
                        store.save(
                            candidate,
                            environment=key.environment,
                            account_id=key.account_id,
                        ),
                        saved,
                    )
                    self.assertEqual(store.begin_submission(key), sending)
                    self.assertEqual(store.get(key), sending)
                    self.assertEqual(store.get(KEY), SAVED)

    def test_concurrent_connections_grant_exactly_one_start(self) -> None:
        barrier = Barrier(2)

        def begin(_: int) -> OrderIntent | None:
            with closing(OrderIntentStore(self.path)) as connection:
                barrier.wait(timeout=5)
                return connection.begin_submission(KEY)

        with closing(OrderIntentStore(self.path)) as store:
            store.save(CANDIDATE, environment="uat", account_id="test-account")
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(begin, range(2)))
            self.assertCountEqual(results, [SENDING, None])
            self.assertEqual(store.get(KEY), SENDING)

    def test_reopen_sending_intent_does_not_grant_another_start(self) -> None:
        with closing(OrderIntentStore(self.path)) as store:
            store.save(CANDIDATE, environment="uat", account_id="test-account")
            self.assertEqual(store.begin_submission(KEY), SENDING)

        with closing(OrderIntentStore(self.path)) as reopened:
            self.assertEqual(reopened.get(KEY), SENDING)
            self.assertEqual(
                reopened.save(CANDIDATE, environment="uat", account_id="test-account"),
                SENDING,
            )
            with self.assertRaises(OrderIntentConflict):
                reopened.save(
                    replace(CANDIDATE, quantity=4),
                    environment="uat",
                    account_id="test-account",
                )
            self.assertIsNone(reopened.begin_submission(KEY))
            self.assertEqual(reopened.get(KEY), SENDING)

    def test_failed_save_commit_leaves_no_intent_or_start_permission(self) -> None:
        with closing(OrderIntentStore(self.path)) as writer:
            writer._db.set_authorizer(deny_commit)
            with self.assertRaises(sqlite3.DatabaseError) as error:
                writer.save(CANDIDATE, environment="uat", account_id="test-account")
            self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)

            with closing(OrderIntentStore(self.path)) as reader:
                self.assertIsNone(reader.get(KEY))
                self.assertIsNone(reader.begin_submission(KEY))
                self.assertIsNone(reader.get(KEY))

    def test_failed_start_commit_leaves_saved_state_and_grants_nothing(self) -> None:
        with closing(OrderIntentStore(self.path)) as writer:
            writer.save(CANDIDATE, environment="uat", account_id="test-account")
            writer._db.set_authorizer(deny_commit)
            with self.assertRaises(sqlite3.DatabaseError) as error:
                writer.begin_submission(KEY)
            self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)

            with closing(OrderIntentStore(self.path)) as reader:
                self.assertEqual(reader.get(KEY), SAVED)
                self.assertEqual(reader.begin_submission(KEY), SENDING)
                self.assertEqual(reader.get(KEY), SENDING)
