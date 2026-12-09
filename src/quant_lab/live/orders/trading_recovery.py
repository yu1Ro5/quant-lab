"""Compare startup evidence before an operator may approve new orders."""

from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal

from quant_lab.integrations.webull.account_reader import AccountBalance, AccountRead

from .account_reconciliation import (
    InternalPositionSnapshot,
    OpenOrderReconciliation,
    PositionReconciliation,
    ReconciliationStatus,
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
    balance = executions = ReconciliationStatus.INDETERMINATE
    if account is not None:
        if (account.environment, account.account_id) != (
            scope.environment,
            scope.account_id,
        ):
            balance = executions = ReconciliationStatus.MISMATCH
        else:
            if expected_balance is not None and all(
                isinstance(value, Decimal) and value.is_finite()
                for reading in (account.balance, expected_balance)
                for value in (
                    reading.total_cash_balance,
                    reading.cash_balance,
                    reading.buying_power,
                )
            ):
                balance = _comparison(account.balance == expected_balance)
            if broker_executions is not None and local_executions is not None:
                executions = _compare_executions(
                    broker_executions,
                    local_executions,
                    scope=(scope.environment, scope.account_id),
                )
    return RecoveryAssessment(
        orders.status,
        positions.status,
        balance,
        executions,
        None if unresolved_submissions is None else tuple(unresolved_submissions),
    )


def _comparison(matches: bool) -> ReconciliationStatus:
    return ReconciliationStatus.MATCH if matches else ReconciliationStatus.MISMATCH


def _compare_executions(
    broker: tuple[FillNotification, ...],
    local: tuple[FillNotification, ...],
    *,
    scope: tuple[str, str],
) -> ReconciliationStatus:
    for executions in (broker, local):
        if len({entry.fill.execution_id for entry in executions}) != len(executions):
            return ReconciliationStatus.INDETERMINATE
        if any((entry.environment, entry.account_id) != scope for entry in executions):
            return ReconciliationStatus.MISMATCH
    return _comparison(set(broker) == set(local))
