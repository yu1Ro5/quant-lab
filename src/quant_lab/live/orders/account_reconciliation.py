"""Compare Webull account observations with local records."""

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction

from quant_lab.integrations.webull.account_reader import (
    AccountBalance,
    AccountRead,
    AccountReadError,
    FlatPosition,
    OpenOrder,
    OpenOrderGroup,
    Position,
    WebullEnvironment,
)

from .fill_application import FillNotification
from .order_intent import OrderIntentKey, SubmissionOutcome, SubmissionRecord


class ReconciliationStatus(StrEnum):
    MATCH = "match"
    MISMATCH = "mismatch"
    INDETERMINATE = "indeterminate"


class ReconciliationReason(StrEnum):
    ACCOUNT_READ_UNAVAILABLE = "account_read_unavailable"
    ENVIRONMENT_MISMATCH = "environment_mismatch"
    ACCOUNT_MISMATCH = "account_mismatch"
    MISSING_CLIENT_ORDER_ID = "missing_client_order_id"
    DUPLICATE_INTERNAL_KEY = "duplicate_internal_key"
    AMBIGUOUS_CLIENT_ORDER_ID = "ambiguous_client_order_id"
    DUPLICATE_WEBULL_ORDER_ID = "duplicate_webull_order_id"
    UNSUPPORTED_ORDER_GROUP = "unsupported_order_group"
    NOT_IN_OPEN_ORDERS = "not_in_open_orders"
    NO_INTERNAL_LINK = "no_internal_link"
    REJECTED_SUBMISSION_IS_OPEN = "rejected_submission_is_open"
    ORDER_TERMS_DIFFER = "order_terms_differ"
    TOTAL_QUANTITY_UNAVAILABLE = "total_quantity_unavailable"
    LIMIT_PRICE_UNAVAILABLE = "limit_price_unavailable"
    NO_MANAGED_POSITIONS = "no_managed_positions"
    AMBIGUOUS_POSITION_IDENTITY = "ambiguous_position_identity"
    EXTERNAL_POSITION_QUANTITY_UNAVAILABLE = "external_position_quantity_unavailable"
    INTERNAL_POSITION_QUANTITY_UNAVAILABLE = "internal_position_quantity_unavailable"
    POSITION_QUANTITIES_MATCH = "position_quantities_match"
    POSITION_QUANTITIES_DIFFER = "position_quantities_differ"


class OrderField(StrEnum):
    SYMBOL = "symbol"
    SIDE = "side"
    TOTAL_QUANTITY = "total_quantity"
    LIMIT_PRICE = "limit_price"
    ORDER_TYPE = "order_type"
    STATUS = "status"
    FILLED_QUANTITY = "filled_quantity"
    ENTRUST_TYPE = "entrust_type"


@dataclass(frozen=True)
class OrderComparison:
    """MATCH covers only compared_fields. Unreported terms remain unverified."""

    status: ReconciliationStatus
    reason: ReconciliationReason | None = None
    internal: SubmissionRecord | None = None
    external: OpenOrder | None = None
    compared_fields: tuple[OrderField, ...] = ()
    differing_fields: tuple[OrderField, ...] = ()

    @property
    def unverified_fields(self) -> tuple[OrderField, ...]:
        return tuple(field for field in OrderField if field not in self.compared_fields)


@dataclass(frozen=True)
class OpenOrderReconciliation:
    status: ReconciliationStatus
    reasons: tuple[ReconciliationReason, ...] = ()
    orders: tuple[OrderComparison, ...] = ()
    read_error: AccountReadError | None = None


@dataclass(frozen=True)
class InternalPositionSnapshot:
    """Holdings restored from committed fills for one environment and account."""

    environment: WebullEnvironment
    account_id: str
    quantities: Mapping[str, int | None]


@dataclass(frozen=True)
class PositionComparison:
    symbol: str
    external_quantity: Decimal | None
    internal_quantity: int | None
    status: ReconciliationStatus
    reason: ReconciliationReason


@dataclass(frozen=True)
class PositionReconciliation:
    status: ReconciliationStatus
    reasons: tuple[ReconciliationReason, ...] = ()
    positions: tuple[PositionComparison, ...] = ()
    read_error: AccountReadError | None = None


def reconcile_balance_and_executions(
    *,
    account: AccountRead | None,
    scope: InternalPositionSnapshot,
    expected_balance: AccountBalance | None,
    broker_executions: tuple[FillNotification, ...] | None,
    local_executions: tuple[FillNotification, ...] | None,
) -> tuple[ReconciliationStatus, ReconciliationStatus]:
    """Return balance and execution statuses for one account and history window.

    Pass None for incomplete history, failed observations, or unverified baselines.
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
    return balance, executions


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


def reconcile_positions(
    account_read: AccountRead | AccountReadError | None,
    internal: InternalPositionSnapshot,
    *,
    zero_start_instruments: Mapping[str, str],
) -> PositionReconciliation:
    """Compare managed US cash stocks with verified zero starting holdings.

    The caller supplies their exact symbols (shared by C1 and C3) and verified
    Webull instrument IDs, and reads internal quantities with
    TradeStateStore.get_position_quantity() in the snapshot's scope. Missing
    internal quantities are unknown. A successful C1 list with no row for a
    verified instrument establishes an external quantity of zero.
    """
    if isinstance(account_read, AccountRead):
        scope_reasons = []
        if account_read.environment != internal.environment:
            scope_reasons.append(ReconciliationReason.ENVIRONMENT_MISMATCH)
        if account_read.account_id != internal.account_id:
            scope_reasons.append(ReconciliationReason.ACCOUNT_MISMATCH)
        if scope_reasons:
            return PositionReconciliation(
                ReconciliationStatus.MISMATCH, tuple(scope_reasons)
            )

    read_error = account_read if isinstance(account_read, AccountReadError) else None
    reasons: dict[ReconciliationReason, None] = {}
    if not isinstance(account_read, AccountRead):
        reasons[ReconciliationReason.ACCOUNT_READ_UNAVAILABLE] = None
    if not zero_start_instruments:
        reasons[ReconciliationReason.NO_MANAGED_POSITIONS] = None

    comparisons: list[PositionComparison] = []
    instrument_counts = Counter(zero_start_instruments.values())
    for symbol, instrument_id in zero_start_instruments.items():
        internal_quantity = internal.quantities.get(symbol)
        if type(internal_quantity) is not int or internal_quantity < 0:
            internal_quantity = None
        external_quantity = None
        reason: ReconciliationReason | None
        if not isinstance(account_read, AccountRead):
            reason = ReconciliationReason.ACCOUNT_READ_UNAVAILABLE
        elif (
            not _has_id(symbol)
            or not _has_id(instrument_id)
            or instrument_counts[instrument_id] > 1
        ):
            reason = ReconciliationReason.AMBIGUOUS_POSITION_IDENTITY
        else:
            external_quantity, reason = _external_position_quantity(
                account_read.positions, symbol, instrument_id
            )

        status = ReconciliationStatus.INDETERMINATE
        if reason is None:
            if internal_quantity is None:
                reason = ReconciliationReason.INTERNAL_POSITION_QUANTITY_UNAVAILABLE
            elif external_quantity == internal_quantity:
                reason = ReconciliationReason.POSITION_QUANTITIES_MATCH
                status = ReconciliationStatus.MATCH
            else:
                reason = ReconciliationReason.POSITION_QUANTITIES_DIFFER
                status = ReconciliationStatus.MISMATCH
        if status is not ReconciliationStatus.MATCH:
            reasons[reason] = None
        comparisons.append(
            PositionComparison(
                symbol, external_quantity, internal_quantity, status, reason
            )
        )

    if ReconciliationReason.POSITION_QUANTITIES_DIFFER in reasons:
        status = ReconciliationStatus.MISMATCH
    elif reasons:
        status = ReconciliationStatus.INDETERMINATE
    else:
        status = ReconciliationStatus.MATCH
    return PositionReconciliation(
        status, tuple(reasons), tuple(comparisons), read_error
    )


def _external_position_quantity(
    positions: tuple[Position | FlatPosition, ...], symbol: str, instrument_id: str
) -> tuple[Decimal | None, ReconciliationReason | None]:
    identity = (symbol, instrument_id)
    matching_rows: list[Position | FlatPosition] = []
    for position in positions:
        items = position.items if isinstance(position, Position) else (position,)
        if not items:
            return None, ReconciliationReason.AMBIGUOUS_POSITION_IDENTITY
        if any(
            item.symbol == symbol or item.instrument_id == instrument_id
            for item in items
        ):
            if any((item.symbol, item.instrument_id) != identity for item in items):
                return None, ReconciliationReason.AMBIGUOUS_POSITION_IDENTITY
            matching_rows.append(position)

    if not matching_rows:
        return Decimal(0), None
    if len(matching_rows) > 1:
        # C1 does not establish whether multiple top-level rows overlap.
        return None, ReconciliationReason.AMBIGUOUS_POSITION_IDENTITY

    (position,) = matching_rows
    unavailable = ReconciliationReason.EXTERNAL_POSITION_QUANTITY_UNAVAILABLE
    quantity = position.quantity
    if not _is_position_quantity(quantity):
        return None, unavailable
    if isinstance(position, FlatPosition):
        if position.instrument_type != "EQUITY":
            return None, unavailable
    else:
        if any(
            item.side != "BUY" or not _is_position_quantity(item.quantity)
            for item in position.items
        ):
            return None, unavailable
        # Check the aggregate without rounding the detail quantities.
        if sum(Fraction(item.quantity) for item in position.items) != quantity:
            return None, unavailable
    return quantity, None


def _is_position_quantity(quantity: Decimal) -> bool:
    return isinstance(quantity, Decimal) and quantity.is_finite() and quantity >= 0


def reconcile_open_orders(
    account_read: AccountRead | AccountReadError | None,
    internal_orders: Sequence[SubmissionRecord],
    *,
    environment: WebullEnvironment,
    account_id: str,
    client_order_ids: Mapping[OrderIntentKey, str],
) -> OpenOrderReconciliation:
    """Compare all supplied records for the expected scope against a complete read.

    The caller supplies the known Webull client order ID for each local order
    key and passes the C1 error or None if there is no complete AccountRead.
    Local request IDs and group IDs are outside the order ID mapping.
    A scope mismatch returns reasons without per-order comparisons. For a
    unique pair, an explicitly rejected submission conflicts with open-list
    membership. A match covers only the compared terms. Absence from the list
    does not establish a submission or lifecycle state. Buying power,
    reservation coverage, positions and executions are outside this comparison.
    """
    if not isinstance(account_read, AccountRead):
        return OpenOrderReconciliation(
            ReconciliationStatus.INDETERMINATE,
            (ReconciliationReason.ACCOUNT_READ_UNAVAILABLE,),
            read_error=account_read,
        )

    scope = (environment, account_id)
    scope_reasons: list[ReconciliationReason] = []
    if account_read.environment != environment or any(
        record.request.key.environment != environment for record in internal_orders
    ):
        scope_reasons.append(ReconciliationReason.ENVIRONMENT_MISMATCH)
    if account_read.account_id != account_id or any(
        record.request.key.account_id != account_id for record in internal_orders
    ):
        scope_reasons.append(ReconciliationReason.ACCOUNT_MISMATCH)
    if scope_reasons:
        return OpenOrderReconciliation(
            ReconciliationStatus.MISMATCH, tuple(scope_reasons)
        )

    key_counts = Counter(record.request.key for record in internal_orders)
    link_counts = Counter(
        client_id
        for key, client_id in client_order_ids.items()
        if (key.environment, key.account_id) == scope
    )
    external_orders = [
        (group, order) for group in account_read.open_orders for order in group.orders
    ]
    order_id_counts = Counter(order.order_id for _, order in external_orders)
    by_client_id: dict[str, list[int]] = defaultdict(list)
    for index, (_, order) in enumerate(external_orders):
        if _has_id(order.client_order_id):
            assert order.client_order_id is not None
            by_client_id[order.client_order_id].append(index)

    external_reasons = [
        _external_reason(
            group,
            order,
            order_id_counts[order.order_id],
            len(by_client_id.get(order.client_order_id or "", ())),
            link_counts[order.client_order_id or ""],
        )
        for group, order in external_orders
    ]
    comparisons: list[OrderComparison] = []
    paired: set[int] = set()
    for record in internal_orders:
        key = record.request.key
        client_id = client_order_ids.get(key)
        indices = by_client_id.get(client_id or "", ())
        reason: ReconciliationReason | None
        if key_counts[key] > 1:
            reason = ReconciliationReason.DUPLICATE_INTERNAL_KEY
        elif not _has_id(client_id):
            reason = ReconciliationReason.MISSING_CLIENT_ORDER_ID
        elif link_counts[client_id or ""] > 1 or len(indices) > 1:
            reason = ReconciliationReason.AMBIGUOUS_CLIENT_ORDER_ID
        elif not indices:
            reason = ReconciliationReason.NOT_IN_OPEN_ORDERS
        else:
            (index,) = indices
            reason = external_reasons[index]
            if reason is None:
                paired.add(index)
                comparisons.append(_compare_terms(record, external_orders[index][1]))
                continue
        comparisons.append(
            OrderComparison(ReconciliationStatus.INDETERMINATE, reason, internal=record)
        )

    for index, (_, order) in enumerate(external_orders):
        if index not in paired:
            comparisons.append(
                OrderComparison(
                    ReconciliationStatus.INDETERMINATE,
                    external_reasons[index] or ReconciliationReason.NO_INTERNAL_LINK,
                    external=order,
                )
            )

    statuses = {comparison.status for comparison in comparisons}
    status = ReconciliationStatus.MATCH
    if ReconciliationStatus.MISMATCH in statuses:
        status = ReconciliationStatus.MISMATCH
    elif ReconciliationStatus.INDETERMINATE in statuses:
        status = ReconciliationStatus.INDETERMINATE
    reasons = tuple(
        dict.fromkeys(c.reason for c in comparisons if c.reason is not None)
    )
    return OpenOrderReconciliation(status, reasons, tuple(comparisons))


def _has_id(value: str | None) -> bool:
    return value is not None and bool(value) and value == value.strip()


def _external_reason(
    group: OpenOrderGroup,
    order: OpenOrder,
    order_id_count: int,
    client_id_count: int,
    link_count: int,
) -> ReconciliationReason | None:
    if order_id_count > 1:
        return ReconciliationReason.DUPLICATE_WEBULL_ORDER_ID
    if not _has_id(order.client_order_id):
        return ReconciliationReason.MISSING_CLIENT_ORDER_ID
    if client_id_count > 1 or link_count > 1:
        return ReconciliationReason.AMBIGUOUS_CLIENT_ORDER_ID
    if group.combo_type != "NORMAL" or len(group.orders) != 1:
        return ReconciliationReason.UNSUPPORTED_ORDER_GROUP
    return None


def _compare_terms(record: SubmissionRecord, order: OpenOrder) -> OrderComparison:
    candidate = record.request.candidate
    terms = {
        OrderField.SYMBOL: candidate.symbol == order.symbol,
        OrderField.SIDE: candidate.direction == order.side,
    }
    if order.quantity is not None:
        terms[OrderField.TOTAL_QUANTITY] = candidate.quantity == order.quantity
    if order.entrust_type is not None:
        terms[OrderField.ENTRUST_TYPE] = order.entrust_type == "QTY"
    if order.limit_price is not None:
        terms[OrderField.LIMIT_PRICE] = candidate.limit_price == order.limit_price

    differing = tuple(field for field, equal in terms.items() if not equal)
    if record.outcome is SubmissionOutcome.REJECTED:
        status = ReconciliationStatus.MISMATCH
        reason = ReconciliationReason.REJECTED_SUBMISSION_IS_OPEN
    elif differing:
        status = ReconciliationStatus.MISMATCH
        reason = ReconciliationReason.ORDER_TERMS_DIFFER
    elif order.quantity is None:
        status = ReconciliationStatus.INDETERMINATE
        reason = ReconciliationReason.TOTAL_QUANTITY_UNAVAILABLE
    elif candidate.limit_price is not None and order.limit_price is None:
        status = ReconciliationStatus.INDETERMINATE
        reason = ReconciliationReason.LIMIT_PRICE_UNAVAILABLE
    else:
        return OrderComparison(
            ReconciliationStatus.MATCH,
            internal=record,
            external=order,
            compared_fields=tuple(terms),
        )
    return OrderComparison(status, reason, record, order, tuple(terms), differing)
