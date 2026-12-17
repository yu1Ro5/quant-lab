from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from quant_lab.integrations.webull.account_reader import (
    AccountBalance,
    AccountRead,
    FlatPosition,
    OpenOrder,
    OpenOrderGroup,
    WebullEnvironment,
)
from quant_lab.live.operations.stopped_trading_actions import (
    CancelOpenOrder,
    CloseHolding,
    StoppedActionUnavailable,
    prepare_cancellation,
    prepare_close,
)
from quant_lab.live.orders.order_intent import OrderIntentStore

ENV = WebullEnvironment.UAT
ACCOUNT = "mock-account"
ORDER = OpenOrder(
    "order-1",
    "client-1",
    "AAPL",
    "BUY",
    "PARTIAL_FILLED",
    Decimal(3),
    Decimal(1),
    Decimal(25),
    entrust_type=None,
)
POSITION = FlatPosition(
    "position-1",
    Decimal(2),
    "instrument-1",
    "AAPL",
    "USD",
    "EQUITY",
    Decimal(1),
    "GENERAL",
)
SNAPSHOT = AccountRead(
    ENV,
    ACCOUNT,
    AccountBalance("USD", Decimal(100), "USD", Decimal(100), Decimal(100)),
    (POSITION,),
    (OpenOrderGroup("client-1", None, "NORMAL", (ORDER,)),),
)
CANCEL = CancelOpenOrder(environment=ENV, account_id=ACCOUNT, order_id=ORDER.order_id)
CLOSE = CloseHolding(
    environment=ENV, account_id=ACCOUNT, position_id=POSITION.position_id, quantity=1
)


class StoppedTradingActionTests(TestCase):
    def setUp(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / "orders.sqlite"
        self.store = self.enterContext(closing(OrderIntentStore(path)))

    def test_each_operation_requires_its_own_observation(self) -> None:
        with self.assertRaises(StoppedActionUnavailable):
            prepare_cancellation(self.store, SNAPSHOT, CANCEL)
        self.store.activate_emergency_stop()
        self.assertEqual(
            prepare_cancellation(self.store, replace(SNAPSHOT, positions=()), CANCEL),
            CANCEL,
        )
        self.assertEqual(
            prepare_close(self.store, replace(SNAPSHOT, open_orders=()), CLOSE), CLOSE
        )
        self.assertTrue(self.store.emergency_stop_active())

    def test_unknown_remainder_denies_cancellation(self) -> None:
        self.store.activate_emergency_stop()
        for order in (
            replace(ORDER, quantity=None),
            replace(ORDER, filled_quantity=None),
        ):
            group = replace(SNAPSHOT.open_orders[0], orders=(order,))
            with self.subTest(order=order), self.assertRaises(StoppedActionUnavailable):
                prepare_cancellation(
                    self.store, replace(SNAPSHOT, open_orders=(group,)), CANCEL
                )

    def test_incorrect_scope_quantity_and_unknown_identity_deny_operations(
        self,
    ) -> None:
        self.store.activate_emergency_stop()
        with self.assertRaises(StoppedActionUnavailable):
            prepare_cancellation(
                self.store,
                SNAPSHOT,
                replace(CANCEL, environment=WebullEnvironment.PRODUCTION),
            )
        with self.assertRaises(StoppedActionUnavailable):
            prepare_cancellation(
                self.store, SNAPSHOT, replace(CANCEL, order_id="missing")
            )
        with self.assertRaises(StoppedActionUnavailable):
            prepare_close(self.store, SNAPSHOT, replace(CLOSE, quantity=2))
        with self.assertRaises(StoppedActionUnavailable):
            prepare_close(
                self.store, replace(SNAPSHOT, positions=(POSITION, POSITION)), CLOSE
            )
