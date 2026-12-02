from dataclasses import replace
from decimal import Decimal, localcontext
from typing import Any, cast
from unittest import TestCase

from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.risk_check import (
    AccountRiskSnapshot,
    ReconciliationStatus,
    RiskCheckReason,
    RiskLimits,
    check_order_risk,
)

CANDIDATE = OrderCandidate(
    "test-signal", "AAPL", "BUY", 3, OrderType.LIMIT, Decimal("102.75")
)
ACCOUNT = AccountRiskSnapshot(
    reconciliation=ReconciliationStatus.MATCHED,
    symbol="AAPL",
    cash_trade_eligible=True,
    buying_power=Decimal("400"),
    total_position_value=Decimal("600"),
    symbol_position_value=Decimal("200"),
    daily_loss=Decimal("49.99"),
)
LIMITS = RiskLimits(
    max_order_value=Decimal("308.25"),
    max_total_position_value=Decimal("908.25"),
    max_symbol_position_value=Decimal("508.25"),
    max_daily_loss=Decimal("50"),
)


class OrderRiskTests(TestCase):
    def assert_decision(
        self,
        reason: RiskCheckReason,
        *,
        candidate: OrderCandidate = CANDIDATE,
        account: AccountRiskSnapshot | None = ACCOUNT,
        limits: RiskLimits | None = LIMITS,
        market_price_ceiling: Decimal | None = None,
    ) -> None:
        result = check_order_risk(
            candidate, account, limits, market_price_ceiling=market_price_ceiling
        )
        self.assertIs(result.allowed, reason is RiskCheckReason.ALLOWED)
        self.assertIs(result.reason, reason)

    def test_limit_price_allows_order_at_order_and_position_caps(self) -> None:
        self.assert_decision(
            RiskCheckReason.ALLOWED, market_price_ceiling=Decimal("999")
        )

    def test_uses_confirmed_buying_power_for_900_dollar_order(self) -> None:
        candidate = replace(CANDIDATE, limit_price=Decimal("300"))
        limits = replace(
            LIMITS,
            max_order_value=Decimal("900"),
            max_total_position_value=Decimal("1500"),
            max_symbol_position_value=Decimal("1100"),
        )
        for buying_power, reason, field in (
            (Decimal("1000"), RiskCheckReason.ALLOWED, None),
            (Decimal("800"), RiskCheckReason.INSUFFICIENT_BUYING_POWER, None),
            (Decimal("900"), RiskCheckReason.ALLOWED, None),
            (None, RiskCheckReason.MISSING_INPUT, "buying_power"),
        ):
            with self.subTest(buying_power=buying_power):
                account = replace(ACCOUNT, buying_power=buying_power)
                result = check_order_risk(candidate, account, limits)
                self.assertIs(result.allowed, reason is RiskCheckReason.ALLOWED)
                self.assertIs(result.reason, reason)
                self.assertEqual(result.field, field)

    def test_rejects_order_value_above_cap(self) -> None:
        self.assert_decision(
            RiskCheckReason.ORDER_LIMIT_EXCEEDED,
            limits=replace(LIMITS, max_order_value=Decimal("308.24")),
        )

    def test_position_caps_include_existing_positions(self) -> None:
        for limits, reason in (
            (
                replace(LIMITS, max_total_position_value=Decimal("908.24")),
                RiskCheckReason.TOTAL_POSITION_LIMIT_EXCEEDED,
            ),
            (
                replace(LIMITS, max_symbol_position_value=Decimal("508.24")),
                RiskCheckReason.SYMBOL_POSITION_LIMIT_EXCEEDED,
            ),
        ):
            with self.subTest(reason=reason):
                self.assert_decision(reason, limits=limits)

    def test_daily_loss_at_or_above_cap(self) -> None:
        for loss in ("50", "50.01"):
            with self.subTest(loss=loss):
                self.assert_decision(
                    RiskCheckReason.DAILY_LOSS_LIMIT_REACHED,
                    account=replace(ACCOUNT, daily_loss=Decimal(loss)),
                )

    def test_account_reconciliation_must_match(self) -> None:
        for status, reason in (
            (None, RiskCheckReason.ACCOUNT_UNCONFIRMED),
            (ReconciliationStatus.UNCONFIRMED, RiskCheckReason.ACCOUNT_UNCONFIRMED),
            (ReconciliationStatus.MISMATCHED, RiskCheckReason.ACCOUNT_MISMATCH),
            (cast(ReconciliationStatus, "matched"), RiskCheckReason.INVALID_INPUT),
        ):
            with self.subTest(status=status):
                self.assert_decision(
                    reason, account=replace(ACCOUNT, reconciliation=status)
                )

    def test_cash_trade_restriction_and_unknown_eligibility_are_distinct(self) -> None:
        self.assert_decision(
            RiskCheckReason.CASH_TRADE_RESTRICTED,
            account=replace(ACCOUNT, cash_trade_eligible=False),
        )
        self.assert_decision(
            RiskCheckReason.CASH_TRADE_UNCONFIRMED,
            account=replace(ACCOUNT, cash_trade_eligible=None),
        )
        self.assert_decision(
            RiskCheckReason.INVALID_INPUT,
            account=replace(ACCOUNT, cash_trade_eligible=cast(bool, 1)),
        )

    def test_rejects_snapshot_for_another_symbol(self) -> None:
        self.assert_decision(
            RiskCheckReason.SYMBOL_MISMATCH, account=replace(ACCOUNT, symbol="MSFT")
        )

    def test_market_uses_supplied_ceiling(self) -> None:
        market = replace(CANDIDATE, order_type=OrderType.MARKET, limit_price=None)
        for ceiling, reason in (
            (None, RiskCheckReason.MARKET_PRICE_MISSING),
            (Decimal("NaN"), RiskCheckReason.MARKET_PRICE_INVALID),
            (Decimal("Infinity"), RiskCheckReason.MARKET_PRICE_INVALID),
            (Decimal("0"), RiskCheckReason.MARKET_PRICE_INVALID),
            (Decimal("-1"), RiskCheckReason.MARKET_PRICE_INVALID),
            (cast(Decimal, 102.75), RiskCheckReason.MARKET_PRICE_INVALID),
            (Decimal("102.75"), RiskCheckReason.ALLOWED),
            (Decimal("102.76"), RiskCheckReason.ORDER_LIMIT_EXCEEDED),
        ):
            with self.subTest(ceiling=ceiling):
                self.assert_decision(
                    reason, candidate=market, market_price_ceiling=ceiling
                )

    def test_missing_and_invalid_amounts_are_distinct(self) -> None:
        self.assert_decision(RiskCheckReason.MISSING_INPUT, account=None)
        self.assert_decision(RiskCheckReason.MISSING_INPUT, limits=None)
        for snapshot in (ACCOUNT, LIMITS):
            for field, value in vars(snapshot).items():
                if not isinstance(value, Decimal):
                    continue
                for bad, reason in (
                    (None, RiskCheckReason.MISSING_INPUT),
                    (Decimal("-0.01"), RiskCheckReason.INVALID_INPUT),
                    (Decimal("sNaN"), RiskCheckReason.INVALID_INPUT),
                    (Decimal("Infinity"), RiskCheckReason.INVALID_INPUT),
                    (0.0, RiskCheckReason.INVALID_INPUT),
                ):
                    with self.subTest(field=field, value=bad):
                        changes: dict[str, Any] = {field: bad}
                        if isinstance(snapshot, AccountRiskSnapshot):
                            self.assert_decision(
                                reason, account=replace(snapshot, **changes)
                            )
                        else:
                            self.assert_decision(
                                reason, limits=replace(snapshot, **changes)
                            )

    def test_rejects_inconsistent_position_values(self) -> None:
        self.assert_decision(
            RiskCheckReason.INVALID_INPUT,
            account=replace(ACCOUNT, total_position_value=Decimal("199.99")),
        )

    def test_decimal_context_cannot_round_an_order_down_to_the_limit(self) -> None:
        with localcontext() as context:
            context.prec = 3
            self.assert_decision(
                RiskCheckReason.ORDER_LIMIT_EXCEEDED,
                limits=replace(LIMITS, max_order_value=Decimal("308.24")),
            )
        self.assert_decision(
            RiskCheckReason.INVALID_INPUT,
            candidate=replace(
                CANDIDATE, limit_price=Decimal("102.75000000000000000000000001")
            ),
        )
