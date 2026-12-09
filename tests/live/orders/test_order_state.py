from typing import cast
from unittest import TestCase

from quant_lab.live.orders.order_state import (
    InvalidOrderStateTransition,
    OrderState,
    OrderStatus,
    validate_order_state_transition,
)

ACCEPTED = OrderState(OrderStatus.ACCEPTED, 0)
PARTIAL = OrderState(OrderStatus.PARTIALLY_FILLED, 3)
FILLED = OrderState(OrderStatus.FILLED, 10)


class OrderStateTests(TestCase):
    def test_advances_and_accepts_exact_repeats(self) -> None:
        for current, proposed in (
            (None, ACCEPTED),
            (ACCEPTED, ACCEPTED),
            (ACCEPTED, PARTIAL),
            (PARTIAL, PARTIAL),
            (PARTIAL, OrderState(OrderStatus.PARTIALLY_FILLED, 7)),
            (PARTIAL, FILLED),
            (FILLED, FILLED),
            (ACCEPTED, FILLED),
        ):
            with self.subTest(current=current, proposed=proposed):
                validate_order_state_transition(current, proposed, order_quantity=10)

    def test_rejects_missing_acceptance_and_regressions(self) -> None:
        for current, proposed in (
            (None, PARTIAL),
            (None, FILLED),
            (PARTIAL, ACCEPTED),
            (PARTIAL, OrderState(OrderStatus.PARTIALLY_FILLED, 2)),
            (FILLED, PARTIAL),
            (FILLED, ACCEPTED),
        ):
            with (
                self.subTest(current=current, proposed=proposed),
                self.assertRaises(InvalidOrderStateTransition),
            ):
                validate_order_state_transition(current, proposed, order_quantity=10)

    def test_rejects_inconsistent_or_out_of_range_quantities(self) -> None:
        for proposed in (
            OrderState(OrderStatus.ACCEPTED, -1),
            OrderState(OrderStatus.ACCEPTED, 1),
            OrderState(OrderStatus.PARTIALLY_FILLED, 0),
            OrderState(OrderStatus.PARTIALLY_FILLED, 10),
            OrderState(OrderStatus.PARTIALLY_FILLED, True),
            OrderState(OrderStatus.PARTIALLY_FILLED, cast(int, 3.5)),
            OrderState(OrderStatus.FILLED, 9),
            OrderState(OrderStatus.FILLED, 11),
            OrderState(cast(OrderStatus, "canceled"), 0),
        ):
            with (
                self.subTest(proposed=proposed),
                self.assertRaises(InvalidOrderStateTransition),
            ):
                validate_order_state_transition(ACCEPTED, proposed, order_quantity=10)
