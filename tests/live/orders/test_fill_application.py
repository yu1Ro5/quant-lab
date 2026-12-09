from dataclasses import replace
from decimal import Decimal
from unittest import TestCase

from quant_lab.live.orders.fill_application import (
    BuyFill,
    FillNotification,
    InvalidFill,
)


class FillApplicationTests(TestCase):
    def test_requires_a_positive_whole_share_count_and_a_finite_decimal_price(
        self,
    ) -> None:
        fill = BuyFill("F1", 3, Decimal("100"))
        for quantity in (0, -1, True):
            with self.subTest(quantity=quantity), self.assertRaises(InvalidFill):
                replace(fill, quantity=quantity)

        for price in map(Decimal, ("0", "-1", "NaN", "sNaN", "Infinity")):
            with self.subTest(price=price), self.assertRaises(InvalidFill):
                replace(fill, price=price)

    def test_rejects_blank_and_padded_identifiers(self) -> None:
        fill = BuyFill("F1", 3, Decimal("100"))
        notification = FillNotification("uat", "account-1", "client-1", fill)
        for invalid in ("", " ", " id", "id\t"):
            with self.subTest(execution_id=invalid), self.assertRaises(InvalidFill):
                replace(fill, execution_id=invalid)
            with self.subTest(environment=invalid), self.assertRaises(InvalidFill):
                replace(notification, environment=invalid)
            with self.subTest(account_id=invalid), self.assertRaises(InvalidFill):
                replace(notification, account_id=invalid)
            with self.subTest(client_order_id=invalid), self.assertRaises(InvalidFill):
                replace(notification, client_order_id=invalid)
