from decimal import Decimal
from typing import cast
from unittest import TestCase

from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.signal_service import PositionState, SignalService
from quant_lab.strategies.entry import Orb
from tests.live.test_signal_service import CURRENT, NOW, PREVIOUS, SESSION


class OrderCandidateTests(TestCase):
    def setUp(self) -> None:
        service = SignalService.for_flat_entry(
            Orb(5).on_close, strategy_name="orb", settings={"opening_range_minutes": 5}
        )
        signal = service.evaluate(
            CURRENT, SESSION, PositionState.FLAT, NOW, (PREVIOUS,)
        ).signal
        assert signal is not None
        self.signal = signal

    def test_market_order_preserves_signal_and_quantity(self) -> None:
        candidate = OrderCandidate.from_signal(
            self.signal, quantity=3, order_type=OrderType.MARKET
        )

        self.assertEqual(candidate.signal_id, self.signal.signal_id)
        self.assertEqual(candidate.symbol, "AAPL")
        self.assertEqual(candidate.direction, "BUY")
        self.assertEqual(candidate.quantity, 3)
        self.assertIs(candidate.order_type, OrderType.MARKET)
        self.assertIsNone(candidate.limit_price)

    def test_limit_order_preserves_explicit_price(self) -> None:
        price = Decimal("102.75")
        candidate = OrderCandidate.from_signal(
            self.signal, quantity=3, order_type=OrderType.LIMIT, limit_price=price
        )

        self.assertIs(candidate.order_type, OrderType.LIMIT)
        self.assertIsInstance(candidate.limit_price, Decimal)
        self.assertEqual(candidate.limit_price, price)

    def test_rejects_invalid_quantity(self) -> None:
        for quantity in (0, -1, True, 1.5):
            with self.subTest(quantity=quantity), self.assertRaises(ValueError):
                OrderCandidate.from_signal(
                    self.signal,
                    quantity=cast(int, quantity),
                    order_type=OrderType.MARKET,
                )

    def test_limit_order_rejects_invalid_price(self) -> None:
        for price in (
            None,
            Decimal("0"),
            Decimal("-1"),
            Decimal("NaN"),
            Decimal("Infinity"),
        ):
            with self.subTest(price=price), self.assertRaises(ValueError):
                OrderCandidate.from_signal(
                    self.signal,
                    quantity=3,
                    order_type=OrderType.LIMIT,
                    limit_price=price,
                )

    def test_market_order_rejects_limit_price(self) -> None:
        with self.assertRaises(ValueError):
            OrderCandidate.from_signal(
                self.signal,
                quantity=3,
                order_type=OrderType.MARKET,
                limit_price=Decimal("102.75"),
            )

    def test_rejects_unsupported_order_type(self) -> None:
        with self.assertRaises(ValueError):
            OrderCandidate.from_signal(
                self.signal, quantity=3, order_type=cast(OrderType, "STOP")
            )
