"""Compare a completed C1 open-order list with local submission records."""

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from quant_lab.integrations.webull.account_reader import (
    AccountRead,
    AccountReadError,
    OpenOrder,
    OpenOrderGroup,
    WebullEnvironment,
)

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
    LIMIT_PRICE_UNAVAILABLE = "limit_price_unavailable"


class OrderField(StrEnum):
    SYMBOL = "symbol"
    SIDE = "side"
    TOTAL_QUANTITY = "total_quantity"
    LIMIT_PRICE = "limit_price"
    ORDER_TYPE = "order_type"
    STATUS = "status"
    FILLED_QUANTITY = "filled_quantity"


@dataclass(frozen=True)
class OrderComparison:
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
        OrderField.TOTAL_QUANTITY: candidate.quantity == order.quantity,
    }
    if order.limit_price is not None:
        terms[OrderField.LIMIT_PRICE] = candidate.limit_price == order.limit_price

    differing = tuple(field for field, equal in terms.items() if not equal)
    if record.outcome is SubmissionOutcome.REJECTED:
        status = ReconciliationStatus.MISMATCH
        reason = ReconciliationReason.REJECTED_SUBMISSION_IS_OPEN
    elif differing:
        status = ReconciliationStatus.MISMATCH
        reason = ReconciliationReason.ORDER_TERMS_DIFFER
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
