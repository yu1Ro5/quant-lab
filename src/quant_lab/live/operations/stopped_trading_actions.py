"""Prepare explicit operator actions from a stopped account's observations."""

from dataclasses import dataclass
from decimal import Decimal

from quant_lab.integrations.webull.account_reader import (
    AccountRead,
    FlatPosition,
    WebullEnvironment,
)
from quant_lab.live.orders.order_intent import OrderIntentStore


class StoppedActionUnavailable(ValueError):
    """The requested single action could not be verified from the observations."""


@dataclass(frozen=True, kw_only=True)
class CancelOpenOrder:
    environment: WebullEnvironment
    account_id: str
    order_id: str


@dataclass(frozen=True, kw_only=True)
class CloseHolding:
    environment: WebullEnvironment
    account_id: str
    position_id: str
    quantity: int


def prepare_cancellation(
    store: OrderIntentStore, snapshot: AccountRead, request: CancelOpenOrder
) -> CancelOpenOrder:
    """Validate the explicitly identified open order for operator review."""
    _verify_scope(store, snapshot, request.environment, request.account_id)
    matches = [
        (group, order)
        for group in snapshot.open_orders
        for order in group.orders
        if order.order_id == request.order_id
    ]
    if len(matches) != 1:
        raise StoppedActionUnavailable("open order is missing or ambiguous")
    ((group, order),) = matches
    if (
        group.combo_type != "NORMAL"
        or len(group.orders) != 1
        or order.status not in {"PENDING", "SUBMITTED", "PARTIAL_FILLED"}
        or order.quantity is None
        or order.filled_quantity is None
        or order.filled_quantity >= order.quantity
    ):
        raise StoppedActionUnavailable("order has no verified cancelable remainder")
    return request


def prepare_close(
    store: OrderIntentStore, snapshot: AccountRead, request: CloseHolding
) -> CloseHolding:
    """Validate an explicit whole-share close for one observed long equity holding."""
    _verify_scope(store, snapshot, request.environment, request.account_id)
    matches = [
        row for row in snapshot.positions if row.position_id == request.position_id
    ]
    if len(matches) != 1:
        raise StoppedActionUnavailable("holding is missing or ambiguous")
    (position,) = matches
    quantity = request.quantity
    if (
        not isinstance(position, FlatPosition)
        or position.instrument_type != "EQUITY"
        or position.currency != "USD"
        or type(quantity) is not int
        or quantity <= 0
        or not _covers(position.quantity, quantity)
        or not _covers(position.available_quantity, quantity)
    ):
        raise StoppedActionUnavailable("holding cannot cover the requested close")
    return request


def _covers(available: Decimal, quantity: int) -> bool:
    return (
        isinstance(available, Decimal)
        and available.is_finite()
        and available >= quantity
    )


def _verify_scope(
    store: OrderIntentStore,
    account: AccountRead,
    environment: WebullEnvironment,
    account_id: str,
) -> None:
    if (account.environment, account.account_id) != (environment, account_id):
        raise StoppedActionUnavailable(
            "account scope differs from the requested operation"
        )
    if not store.emergency_stop_active():
        raise StoppedActionUnavailable("emergency stop must be active")
