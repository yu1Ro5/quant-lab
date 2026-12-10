"""Evaluate startup readiness and operator approval for new orders."""

from collections.abc import Collection
from dataclasses import dataclass

from quant_lab.integrations.webull.account_reader import AccountBalance, AccountRead

from .account_reconciliation import (
    InternalPositionSnapshot,
    OpenOrderReconciliation,
    PositionReconciliation,
    ReconciliationStatus,
    reconcile_balance_and_executions,
)
from .fill_application import FillNotification
from .order_intent import OrderIntentKey


@dataclass(frozen=True)
class RecoveryAssessment:
    orders: ReconciliationStatus
    positions: ReconciliationStatus
    balance: ReconciliationStatus
    executions: ReconciliationStatus
    unresolved_submissions: tuple[OrderIntentKey, ...] | None

    def allows_new_orders(
        self, *, market_data_ready: bool | None, operator_approved: bool | None
    ) -> bool:
        """Evaluate this assessment with approval for these observations."""
        return (
            market_data_ready is True
            and operator_approved is True
            and self.unresolved_submissions is not None
            and not self.unresolved_submissions
            and all(
                status is ReconciliationStatus.MATCH
                for status in (
                    self.orders,
                    self.positions,
                    self.balance,
                    self.executions,
                )
            )
        )


def assess_recovery(
    *,
    account: AccountRead | None,
    scope: InternalPositionSnapshot,
    orders: OpenOrderReconciliation,
    positions: PositionReconciliation,
    expected_balance: AccountBalance | None,
    broker_executions: tuple[FillNotification, ...] | None,
    local_executions: tuple[FillNotification, ...] | None,
    unresolved_submissions: Collection[OrderIntentKey] | None,
) -> RecoveryAssessment:
    """Compare observations supplied for the same account and history window.

    Supply None when history is partial, an observation failed, or the local
    baseline cannot be verified. Re-read and assess before seeking approval.
    """
    balance, executions = reconcile_balance_and_executions(
        account=account,
        scope=scope,
        expected_balance=expected_balance,
        broker_executions=broker_executions,
        local_executions=local_executions,
    )
    return RecoveryAssessment(
        orders.status,
        positions.status,
        balance,
        executions,
        None if unresolved_submissions is None else tuple(unresolved_submissions),
    )
