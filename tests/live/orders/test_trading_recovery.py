from dataclasses import replace
from decimal import Decimal
from unittest import TestCase

from quant_lab.integrations.webull.account_reader import (
    AccountBalance,
    AccountRead,
    WebullEnvironment,
)
from quant_lab.live.orders.account_reconciliation import (
    InternalPositionSnapshot,
    ReconciliationStatus,
    reconcile_open_orders,
    reconcile_positions,
)
from quant_lab.live.orders.fill_application import BuyFill, FillNotification
from quant_lab.live.orders.order_intent import OrderIntentKey
from quant_lab.live.orders.trading_recovery import RecoveryAssessment, assess_recovery

ENV = WebullEnvironment.UAT
BALANCE = AccountBalance("USD", Decimal(10), "USD", Decimal(10), Decimal(9))
ACCOUNT = AccountRead(ENV, "mock-account", BALANCE, (), ())
SCOPE = InternalPositionSnapshot(ENV, ACCOUNT.account_id, {"AAPL": 0})
EXECUTION = FillNotification(
    ENV, ACCOUNT.account_id, "client-1", BuyFill("fill-1", 1, Decimal(10))
)


class RecoveryTests(TestCase):
    def assessment(
        self,
        *,
        account: AccountRead | None = ACCOUNT,
        broker: tuple[FillNotification, ...] | None = (EXECUTION,),
        unresolved: tuple[OrderIntentKey, ...] | None = (),
    ) -> RecoveryAssessment:
        return assess_recovery(
            account=account,
            scope=SCOPE,
            orders=reconcile_open_orders(
                account,
                (),
                environment=ENV,
                account_id=ACCOUNT.account_id,
                client_order_ids={},
            ),
            positions=reconcile_positions(
                account, SCOPE, zero_start_instruments={"AAPL": "aapl-id"}
            ),
            expected_balance=BALANCE,
            broker_executions=broker,
            local_executions=(EXECUTION,),
            unresolved_submissions=unresolved,
        )

    def test_clean_reconciliation_requires_operator_and_market_data(self) -> None:
        result = self.assessment()
        self.assertTrue(
            result.allows_new_orders(market_data_ready=True, operator_approved=True)
        )
        self.assertFalse(
            result.allows_new_orders(market_data_ready=True, operator_approved=None)
        )
        self.assertFalse(
            result.allows_new_orders(market_data_ready=False, operator_approved=True)
        )

    def test_reconciles_again_after_balance_changes(self) -> None:
        account = replace(ACCOUNT, balance=replace(BALANCE, buying_power=Decimal(8)))
        result = self.assessment(account=account)
        self.assertIs(result.balance, ReconciliationStatus.MISMATCH)
        self.assertFalse(
            result.allows_new_orders(market_data_ready=True, operator_approved=True)
        )

    def test_missing_or_different_execution_and_unknown_start_block_recovery(
        self,
    ) -> None:
        for result in (
            self.assessment(broker=None),
            self.assessment(broker=()),
            self.assessment(broker=(EXECUTION, EXECUTION)),
            self.assessment(account=None),
            self.assessment(unresolved=None),
            self.assessment(
                unresolved=(OrderIntentKey(ENV, ACCOUNT.account_id, "signal"),)
            ),
        ):
            self.assertFalse(
                result.allows_new_orders(market_data_ready=True, operator_approved=True)
            )
