from itertools import product
from unittest import TestCase

from quant_lab.live.orders.live_trading_gate import LiveTradingPermission


class LiveTradingPermissionTests(TestCase):
    def test_disabled_by_default_even_with_both_approvals(self) -> None:
        permission = LiveTradingPermission(
            strategy_approved=True, production_approved=True
        )
        self.assertFalse(permission.allows_submission(operationally_ready=True))

    def test_all_conditions_must_be_explicitly_true(self) -> None:
        for strategy, production, enabled, ready in product(
            (True, False, None), repeat=4
        ):
            with self.subTest(
                strategy=strategy, production=production, enabled=enabled, ready=ready
            ):
                permission = LiveTradingPermission(
                    strategy_approved=strategy,
                    production_approved=production,
                    enabled=enabled is True,
                )
                self.assertIs(
                    permission.allows_submission(operationally_ready=ready),
                    all(
                        value is True
                        for value in (strategy, production, enabled, ready)
                    ),
                )
