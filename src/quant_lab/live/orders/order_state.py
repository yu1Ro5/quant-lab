"""Validate accepted and filled states for a submitted whole-share order."""

from dataclasses import dataclass
from enum import StrEnum


class OrderStatus(StrEnum):
    ACCEPTED = "accepted"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"


@dataclass(frozen=True)
class OrderState:
    status: OrderStatus
    filled_quantity: int


class InvalidOrderStateTransition(ValueError):
    """The event is inconsistent with the order quantity or its current state."""


def validate_order_state_transition(
    current: OrderState | None, proposed: OrderState, *, order_quantity: int
) -> None:
    """Require acceptance first and a nondecreasing cumulative fill thereafter."""
    filled = proposed.filled_quantity
    if type(filled) is not int or not 0 <= filled <= order_quantity:
        raise InvalidOrderStateTransition(
            "cumulative filled quantity must be a whole share count within the order"
        )

    if filled == 0:
        expected_status = OrderStatus.ACCEPTED
    elif filled == order_quantity:
        expected_status = OrderStatus.FILLED
    else:
        expected_status = OrderStatus.PARTIALLY_FILLED
    if proposed.status is not expected_status:
        raise InvalidOrderStateTransition("order status does not match filled quantity")

    # Each status has a distinct quantity range, so this also guards terminal fills.
    if current is None:
        if proposed.status is not OrderStatus.ACCEPTED:
            raise InvalidOrderStateTransition("first order event must be accepted")
    elif filled < current.filled_quantity:
        raise InvalidOrderStateTransition("cumulative filled quantity cannot decrease")
