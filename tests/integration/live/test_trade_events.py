from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call

from quant_lab.live.orders.fill_application import BuyFill, FillNotification
from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.order_intent import OrderIntentKey
from quant_lab.live.orders.order_state import (
    InvalidOrderStateTransition,
    OrderState,
    OrderStatus,
)
from quant_lab.live.orders.trade_events import (
    OrderStateNotification,
    TradeEvent,
    TradeEventSource,
    TradeEventSubscriber,
)
from quant_lab.live.orders.trade_state_store import TradeStateStore

KEY = OrderIntentKey("uat", "account-1", "signal-1")
SCOPE = {"environment": KEY.environment, "account_id": KEY.account_id}
CLIENT_ID = "client-1"
ACCEPTED = OrderStateNotification(
    KEY.environment, KEY.account_id, CLIENT_ID, OrderState(OrderStatus.ACCEPTED, 0)
)
PARTIAL = replace(ACCEPTED, state=OrderState(OrderStatus.PARTIALLY_FILLED, 3))
FILLED = replace(ACCEPTED, state=OrderState(OrderStatus.FILLED, 10))
F1 = FillNotification(
    KEY.environment, KEY.account_id, CLIENT_ID, BuyFill("F1", 3, Decimal("100"))
)
F2 = replace(F1, fill=BuyFill("F2", 7, Decimal("101")))


def _record_order(store: TradeStateStore, key: OrderIntentKey) -> None:
    candidate = OrderCandidate(key.signal_id, "AAPL", "BUY", 10, OrderType.MARKET)
    store.save(candidate, environment=key.environment, account_id=key.account_id)
    store.begin_submission(key, request_id=f"mock-{'-'.join(key)}")
    store.record_client_order_id(key, client_order_id=CLIENT_ID)


class TradeEventTests(TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())) / "orders.sqlite3"

    def test_reconnect_replays_fill_without_double_counting_and_persists_next_fill(
        self,
    ) -> None:
        source = Mock(spec=TradeEventSource)
        source.subscribe.side_effect = [
            iter((ACCEPTED, F1, PARTIAL)),
            iter((F1, FILLED, F2)),
        ]

        with closing(TradeStateStore(self.path)) as store:
            _record_order(store, KEY)
            subscriber = TradeEventSubscriber(source, store, **SCOPE)
            subscriber.process_next()
            source.subscribe.assert_called_once_with(**SCOPE)
            self.assertEqual(store.get_order_state(KEY), ACCEPTED.state)
            self._assert_position(store, (), 0)
            self.assertFalse(subscriber.reconciliation_required)

            subscriber.process_next()
            self._assert_position(store, (F1.fill,), 3)
            self.assertEqual(store.get_order_state(KEY), ACCEPTED.state)

            subscriber.process_next()
            self.assertEqual(store.get_order_state(KEY), PARTIAL.state)
            self._assert_position(store, (F1.fill,), 3)

            subscriber.process_next()
            self.assertEqual(
                source.subscribe.call_args_list, [call(**SCOPE), call(**SCOPE)]
            )
            self.assertTrue(subscriber.reconciliation_required)

            subscriber.process_next()
            self._assert_position(store, (F1.fill,), 3)
            self.assertEqual(store.get_order_state(KEY), PARTIAL.state)

            subscriber.process_next()
            self.assertEqual(store.get_order_state(KEY), FILLED.state)
            self._assert_position(store, (F1.fill,), 3)

            subscriber.process_next()
            self._assert_position(store, (F1.fill, F2.fill), 10)
            self.assertTrue(subscriber.reconciliation_required)

        with closing(TradeStateStore(self.path)) as reopened:
            self._assert_position(reopened, (F1.fill, F2.fill), 10)
            self.assertEqual(reopened.get_order_state(KEY), FILLED.state)

    def test_reconnect_rejects_stale_order_state_and_accepts_next_fill(self) -> None:
        def disconnected_stream() -> Iterator[TradeEvent]:
            yield from (ACCEPTED, F1, FILLED)
            raise ConnectionError("mock stream dropped")

        source = Mock(spec=TradeEventSource)
        source.subscribe.side_effect = [disconnected_stream(), iter((PARTIAL, F2))]

        with closing(TradeStateStore(self.path)) as store:
            _record_order(store, KEY)
            subscriber = TradeEventSubscriber(source, store, **SCOPE)
            subscriber.process_next()  # ACCEPTED
            self.assertEqual(store.get_order_state(KEY), ACCEPTED.state)
            subscriber.process_next()  # F1
            subscriber.process_next()  # FILLED
            self.assertEqual(store.get_order_state(KEY), FILLED.state)
            self._assert_position(store, (F1.fill,), 3)
            self.assertFalse(subscriber.reconciliation_required)

            subscriber.process_next()  # Disconnect and resubscribe.
            self.assertEqual(
                source.subscribe.call_args_list, [call(**SCOPE), call(**SCOPE)]
            )
            self.assertTrue(subscriber.reconciliation_required)

            with self.assertRaises(InvalidOrderStateTransition):
                subscriber.process_next()  # Stale PARTIAL
            self.assertEqual(store.get_order_state(KEY), FILLED.state)
            self._assert_position(store, (F1.fill,), 3)
            self.assertTrue(subscriber.reconciliation_required)

            subscriber.process_next()  # F2
            self.assertEqual(store.get_order_state(KEY), FILLED.state)
            self._assert_position(store, (F1.fill, F2.fill), 10)
            self.assertTrue(subscriber.reconciliation_required)

        with closing(TradeStateStore(self.path)) as reopened:
            self.assertEqual(reopened.get_order_state(KEY), FILLED.state)
            self._assert_position(reopened, (F1.fill, F2.fill), 10)

    def test_failed_resubscription_keeps_reconciliation_required_and_can_retry(
        self,
    ) -> None:
        def disconnected_stream() -> Iterator[TradeEvent]:
            yield ACCEPTED
            raise ConnectionError("mock stream dropped")

        source = Mock(spec=TradeEventSource)
        source.subscribe.side_effect = [
            disconnected_stream(),
            ConnectionError("mock resubscription failed"),
            iter((F1,)),
        ]

        with closing(TradeStateStore(self.path)) as store:
            _record_order(store, KEY)
            subscriber = TradeEventSubscriber(source, store, **SCOPE)
            subscriber.process_next()
            self.assertFalse(subscriber.reconciliation_required)

            with self.assertRaisesRegex(ConnectionError, "mock resubscription failed"):
                subscriber.process_next()
            self.assertEqual(
                source.subscribe.call_args_list, [call(**SCOPE), call(**SCOPE)]
            )
            self.assertTrue(subscriber.reconciliation_required)
            self.assertEqual(store.get_order_state(KEY), ACCEPTED.state)
            self._assert_position(store, (), 0)

            subscriber.process_next()
            self.assertEqual(source.subscribe.call_args_list, [call(**SCOPE)] * 3)
            self.assertTrue(subscriber.reconciliation_required)
            self._assert_position(store, (F1.fill,), 3)

    def test_rejects_notifications_outside_the_subscription_scope(self) -> None:
        other_environment = KEY._replace(environment="production")
        other_account = KEY._replace(account_id="account-2")
        source = Mock(spec=TradeEventSource)
        source.subscribe.return_value = iter(
            (
                replace(ACCEPTED, environment=other_environment.environment),
                replace(F1, account_id=other_account.account_id),
                ACCEPTED,
            )
        )

        with closing(TradeStateStore(self.path)) as store:
            for key in (KEY, other_environment, other_account):
                _record_order(store, key)
            subscriber = TradeEventSubscriber(source, store, **SCOPE)
            for kind in ("order state", "fill"):
                with (
                    self.subTest(kind=kind),
                    self.assertRaisesRegex(ValueError, "scope"),
                ):
                    subscriber.process_next()
            self.assertIsNone(store.get_order_state(other_environment))
            self.assertEqual(store.get_fills(other_account), ())
            self.assertIsNone(store.get_order_state(KEY))
            self._assert_position(store, (), 0)

            subscriber.process_next()
            self.assertEqual(store.get_order_state(KEY), ACCEPTED.state)
            source.subscribe.assert_called_once_with(**SCOPE)

    def _assert_position(
        self, store: TradeStateStore, fills: tuple[BuyFill, ...], quantity: int
    ) -> None:
        self.assertEqual(store.get_fills(KEY), fills)
        self.assertEqual(store.get_position_quantity(**SCOPE, symbol="AAPL"), quantity)
