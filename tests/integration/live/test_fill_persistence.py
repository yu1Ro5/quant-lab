import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase

from quant_lab.live.orders.fill_application import (
    BuyFill,
    FillConflict,
    FillNotification,
    InvalidFill,
)
from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.order_intent import (
    OrderIntentKey,
    SubmissionOutcome,
    SubmissionRequest,
)
from quant_lab.live.orders.order_state import OrderState, OrderStatus
from quant_lab.live.orders.trade_state_store import TradeStateStore
from tests.live.orders.test_order_intent import deny_commit

SCOPE = {"environment": "uat", "account_id": "account-1"}
KEY = OrderIntentKey("uat", "account-1", "signal-1")
F1 = FillNotification(
    KEY.environment, KEY.account_id, "client-1", BuyFill("F1", 3, Decimal("100"))
)
F2 = replace(F1, fill=BuyFill("F2", 7, Decimal("101")))


class FillPersistenceTests(TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())) / "orders.sqlite3"

    def test_reopens_existing_a2_database_and_replays_individual_fills(self) -> None:
        with closing(TradeStateStore(self.path)) as store:
            self._record_order(store, KEY, F1.client_order_id)
            identity = {**SCOPE, "client_order_id": F1.client_order_id}
            store.apply_order_event(
                **identity, status=OrderStatus.ACCEPTED, filled_quantity=0
            )
            store.apply_order_event(
                **identity, status=OrderStatus.FILLED, filled_quantity=10
            )
        # Recreate the pre-A3 schema with its existing C3 and A2 records.
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("DROP TABLE buy_fills")

        with closing(TradeStateStore(self.path)) as store:
            self._assert_aapl(store, (), 0)
            store.apply_fill(F1)
            self._assert_aapl(store, (F1.fill,), 3)
            self.assertEqual(
                store.get_order_state(KEY), OrderState(OrderStatus.FILLED, 10)
            )

        with closing(TradeStateStore(self.path)) as store:
            self._assert_aapl(store, (F1.fill,), 3)
            store.apply_fill(F1)
            store.apply_fill(
                replace(F1, fill=replace(F1.fill, price=Decimal("100.00")))
            )
            self._assert_aapl(store, (F1.fill,), 3)
            store.apply_fill(F2)
            self._assert_aapl(store, (F1.fill, F2.fill), 10)

        with closing(TradeStateStore(self.path)) as store:
            self._assert_aapl(store, (F1.fill, F2.fill), 10)
            self.assertEqual(
                store.get_order_state(KEY), OrderState(OrderStatus.FILLED, 10)
            )
            self.assertEqual(store.client_order_ids(**SCOPE), {KEY: "client-1"})

    def test_conflicts_and_unmapped_notifications_preserve_committed_fills(
        self,
    ) -> None:
        other_order = KEY._replace(signal_id="signal-2")
        other_scope = KEY._replace(account_id="account-2")
        with closing(TradeStateStore(self.path)) as store:
            self._record_order(store, KEY, F1.client_order_id)
            self._record_order(store, other_order, "client-2")
            self._record_order(store, other_scope, F1.client_order_id)
            store.apply_fill(F1)

            for conflict in (
                replace(F1, fill=replace(F1.fill, quantity=4)),
                replace(F1, fill=replace(F1.fill, price=Decimal("101"))),
                replace(F1, client_order_id="client-2"),
                replace(F1, account_id=other_scope.account_id),
            ):
                with self.subTest(conflict=conflict), self.assertRaises(FillConflict):
                    store.apply_fill(conflict)

            for unmapped in (
                replace(F2, environment="production"),
                replace(F2, account_id="unregistered-account"),
                replace(F2, client_order_id="unregistered-client"),
                replace(F2, client_order_id="mock-uat-account-1-signal-1"),
            ):
                with self.subTest(unmapped=unmapped), self.assertRaises(KeyError):
                    store.apply_fill(unmapped)

            with self.assertRaises(InvalidFill):
                store.apply_fill(replace(F2, fill=replace(F2.fill, quantity=8)))
            self._assert_aapl(store, (F1.fill,), 3)
            self.assertEqual(store.get_fills(other_order), ())
            self.assertEqual(store.get_fills(other_scope), ())
            store.apply_fill(F2)
            self._assert_aapl(store, (F1.fill, F2.fill), 10)

    def test_failed_commit_preserves_prior_fill_and_allows_retry_after_reopen(
        self,
    ) -> None:
        with closing(TradeStateStore(self.path)) as store:
            self._record_order(store, KEY, F1.client_order_id)
            store.apply_fill(F1)
            store._db.set_authorizer(deny_commit)
            with self.assertRaises(sqlite3.DatabaseError) as error:
                store.apply_fill(F2)
            self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)
            self._assert_aapl(store, (F1.fill,), 3)

        with closing(TradeStateStore(self.path)) as store:
            self._assert_aapl(store, (F1.fill,), 3)
            store.apply_fill(F2)
            store.apply_fill(F2)
            self._assert_aapl(store, (F1.fill, F2.fill), 10)

    def test_position_sums_only_the_requested_scope_and_symbol(self) -> None:
        large = 2**63
        price = Decimal("100.00000000000000000001")
        orders_and_fills = (
            (KEY, "AAPL", replace(F1, fill=BuyFill("F1", large, price))),
            (
                KEY._replace(signal_id="signal-2"),
                "AAPL",
                replace(F2, client_order_id="client-2"),
            ),
            (
                KEY._replace(signal_id="signal-3"),
                "MSFT",
                replace(
                    F1,
                    client_order_id="client-3",
                    fill=replace(F1.fill, execution_id="F3"),
                ),
            ),
            (
                KEY._replace(account_id="account-2"),
                "AAPL",
                replace(
                    F1, account_id="account-2", fill=replace(F1.fill, execution_id="F4")
                ),
            ),
        )
        with closing(TradeStateStore(self.path)) as store:
            for key, symbol, notification in orders_and_fills:
                self._record_order(
                    store,
                    key,
                    notification.client_order_id,
                    symbol=symbol,
                    quantity=notification.fill.quantity,
                )
                store.apply_fill(notification)
            self._assert_aapl(store, (BuyFill("F1", large, price),), large + 7)
            self.assertEqual(store.get_position_quantity(**SCOPE, symbol="MSFT"), 3)
            self.assertEqual(
                store.get_position_quantity(
                    environment="uat", account_id="account-2", symbol="AAPL"
                ),
                3,
            )
            self.assertEqual(
                store.get_position_quantity(
                    environment="production", account_id=KEY.account_id, symbol="AAPL"
                ),
                0,
            )

    def test_concurrent_replay_of_same_fill_is_idempotent(self) -> None:
        with closing(TradeStateStore(self.path)) as store:
            self._record_order(store, KEY, F1.client_order_id)

        barrier = Barrier(2)

        def apply() -> None:
            with closing(TradeStateStore(self.path)) as store:
                barrier.wait(timeout=5)
                store.apply_fill(F1)

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(apply)
            second = executor.submit(apply)
            first.result()
            second.result()

        with closing(TradeStateStore(self.path)) as store:
            self._assert_aapl(store, (F1.fill,), 3)

    def test_concurrent_fills_cannot_together_exceed_the_order_quantity(self) -> None:
        with closing(TradeStateStore(self.path)) as store:
            self._record_order(store, KEY, F1.client_order_id)

        barrier = Barrier(2)

        def apply(notification: FillNotification) -> bool:
            with closing(TradeStateStore(self.path)) as store:
                barrier.wait(timeout=5)
                try:
                    store.apply_fill(notification)
                except InvalidFill:
                    return False
                return True

        competing = replace(F2, fill=replace(F2.fill, execution_id="F3"))
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(apply, (F2, competing)))
        self.assertEqual(sum(outcomes), 1)
        (winner,) = (
            notice.fill
            for notice, applied in zip((F2, competing), outcomes, strict=True)
            if applied
        )
        with closing(TradeStateStore(self.path)) as store:
            self._assert_aapl(store, (winner,), 7)

    def test_rejected_submission_cannot_add_a_fill(self) -> None:
        with closing(TradeStateStore(self.path)) as store:
            self._record_order(store, KEY, F1.client_order_id)
            submission = store.get_submission(KEY)
            assert submission is not None
            store.record_submission_outcome(
                submission.request, SubmissionOutcome.REJECTED
            )
            with self.assertRaises(InvalidFill):
                store.apply_fill(F1)
            self._assert_aapl(store, (), 0)

    def _assert_aapl(
        self, store: TradeStateStore, fills: tuple[BuyFill, ...], quantity: int
    ) -> None:
        self.assertEqual(store.get_fills(KEY), fills)
        self.assertEqual(store.get_position_quantity(**SCOPE, symbol="AAPL"), quantity)

    @staticmethod
    def _record_order(
        store: TradeStateStore,
        key: OrderIntentKey,
        client_order_id: str,
        *,
        symbol: str = "AAPL",
        quantity: int = 10,
    ) -> None:
        candidate = OrderCandidate(
            key.signal_id, symbol, "BUY", quantity, OrderType.MARKET
        )
        request = SubmissionRequest(key, candidate, f"mock-{'-'.join(key)}")
        store.save(candidate, environment=key.environment, account_id=key.account_id)
        store.begin_submission(key, request_id=request.request_id)
        store.record_client_order_id(key, client_order_id=client_order_id)
