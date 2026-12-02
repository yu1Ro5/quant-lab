"""Evaluate ORB buy candidates using confirmed account inputs."""

from dataclasses import dataclass
from decimal import Context, Decimal, DecimalException, Inexact, localcontext
from enum import StrEnum

from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType


class ReconciliationStatus(StrEnum):
    MATCHED = "matched"
    UNCONFIRMED = "unconfirmed"
    MISMATCHED = "mismatched"


@dataclass(frozen=True, kw_only=True)
class AccountRiskSnapshot:
    """Caller-supplied data for the same account and candidate, in USD.

    Pass the confirmed buying power as reported and include only reservations
    that have yet to reduce it in unreflected_reservations. Pass known zeroes
    explicitly for amounts such as no reservations, no position, or no loss.
    None represents unavailable data.

    Position values use the same valuation basis across the whole account and
    the candidate's symbol. Daily loss is a non-negative loss amount for the
    current risk day. The caller determines cash eligibility for this candidate
    and uses None if it could not be confirmed.
    """

    reconciliation: ReconciliationStatus | None
    symbol: str | None
    cash_trade_eligible: bool | None
    buying_power: Decimal | None
    unreflected_reservations: Decimal | None
    total_position_value: Decimal | None
    symbol_position_value: Decimal | None
    daily_loss: Decimal | None


@dataclass(frozen=True, kw_only=True)
class RiskLimits:
    """USD caps. Order and position values may reach their caps. Loss may not."""

    max_order_value: Decimal | None
    max_total_position_value: Decimal | None
    max_symbol_position_value: Decimal | None
    max_daily_loss: Decimal | None


class RiskCheckReason(StrEnum):
    ALLOWED = "allowed"
    MISSING_INPUT = "missing_input"
    INVALID_INPUT = "invalid_input"
    ACCOUNT_UNCONFIRMED = "account_unconfirmed"
    ACCOUNT_MISMATCH = "account_mismatch"
    SYMBOL_MISMATCH = "symbol_mismatch"
    CASH_TRADE_UNCONFIRMED = "cash_trade_unconfirmed"
    CASH_TRADE_RESTRICTED = "cash_trade_restricted"
    MARKET_PRICE_MISSING = "market_price_missing"
    MARKET_PRICE_INVALID = "market_price_invalid"
    INSUFFICIENT_BUYING_POWER = "insufficient_buying_power"
    ORDER_LIMIT_EXCEEDED = "order_limit_exceeded"
    TOTAL_POSITION_LIMIT_EXCEEDED = "total_position_limit_exceeded"
    SYMBOL_POSITION_LIMIT_EXCEEDED = "symbol_position_limit_exceeded"
    DAILY_LOSS_LIMIT_REACHED = "daily_loss_limit_reached"


@dataclass(frozen=True)
class RiskCheckResult:
    reason: RiskCheckReason
    field: str | None = None

    @property
    def allowed(self) -> bool:
        return self.reason is RiskCheckReason.ALLOWED


def check_order_risk(
    candidate: OrderCandidate,
    account: AccountRiskSnapshot | None,
    limits: RiskLimits | None,
    *,
    market_price_ceiling: Decimal | None = None,
) -> RiskCheckResult:
    """Return the first applicable reason for this candidate.

    For market buys, supply a current, conservative per-share USD estimate
    appropriate to the candidate. For limit buys, use the candidate's limit
    price. The check compares share quantity times price before fees.
    """
    if candidate.direction != "BUY":
        return RiskCheckResult(RiskCheckReason.INVALID_INPUT, "direction")
    if not isinstance(candidate.symbol, str) or not candidate.symbol.strip():
        return RiskCheckResult(RiskCheckReason.INVALID_INPUT, "candidate.symbol")
    if account is None:
        return RiskCheckResult(RiskCheckReason.MISSING_INPUT, "account")
    if (
        account.reconciliation is None
        or account.reconciliation is ReconciliationStatus.UNCONFIRMED
    ):
        return RiskCheckResult(RiskCheckReason.ACCOUNT_UNCONFIRMED)
    if account.reconciliation is ReconciliationStatus.MISMATCHED:
        return RiskCheckResult(RiskCheckReason.ACCOUNT_MISMATCH)
    if account.reconciliation is not ReconciliationStatus.MATCHED:
        return RiskCheckResult(RiskCheckReason.INVALID_INPUT, "reconciliation")
    if account.symbol is None:
        return RiskCheckResult(RiskCheckReason.MISSING_INPUT, "account.symbol")
    if not isinstance(account.symbol, str) or not account.symbol.strip():
        return RiskCheckResult(RiskCheckReason.INVALID_INPUT, "account.symbol")
    if account.symbol != candidate.symbol:
        return RiskCheckResult(RiskCheckReason.SYMBOL_MISMATCH)
    if account.cash_trade_eligible is None:
        return RiskCheckResult(RiskCheckReason.CASH_TRADE_UNCONFIRMED)
    if account.cash_trade_eligible is False:
        return RiskCheckResult(RiskCheckReason.CASH_TRADE_RESTRICTED)
    if account.cash_trade_eligible is not True:
        return RiskCheckResult(RiskCheckReason.INVALID_INPUT, "cash_trade_eligible")

    price = candidate.limit_price
    if candidate.order_type is OrderType.MARKET:
        price = market_price_ceiling
        if price is None:
            return RiskCheckResult(RiskCheckReason.MARKET_PRICE_MISSING)
        if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
            return RiskCheckResult(RiskCheckReason.MARKET_PRICE_INVALID)
    # A P1 limit candidate always has a positive finite Decimal price.
    assert price is not None

    if limits is None:
        return RiskCheckResult(RiskCheckReason.MISSING_INPUT, "limits")
    amounts = {
        "buying_power": account.buying_power,
        "unreflected_reservations": account.unreflected_reservations,
        "total_position_value": account.total_position_value,
        "symbol_position_value": account.symbol_position_value,
        "daily_loss": account.daily_loss,
        "max_order_value": limits.max_order_value,
        "max_total_position_value": limits.max_total_position_value,
        "max_symbol_position_value": limits.max_symbol_position_value,
        "max_daily_loss": limits.max_daily_loss,
    }
    confirmed: dict[str, Decimal] = {}
    for field, amount in amounts.items():
        if amount is None:
            return RiskCheckResult(RiskCheckReason.MISSING_INPUT, field)
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount < 0:
            return RiskCheckResult(RiskCheckReason.INVALID_INPUT, field)
        confirmed[field] = amount

    total_position = confirmed["total_position_value"]
    symbol_position = confirmed["symbol_position_value"]
    if symbol_position > total_position:
        return RiskCheckResult(RiskCheckReason.INVALID_INPUT, "symbol_position_value")

    try:
        with localcontext(Context()) as context:
            # A rounded amount can cross a buying-power or exposure boundary.
            context.traps[Inexact] = True
            order_value = price * candidate.quantity
            available = (
                confirmed["buying_power"] - confirmed["unreflected_reservations"]
            )
            if order_value > available:
                return RiskCheckResult(RiskCheckReason.INSUFFICIENT_BUYING_POWER)
            if order_value > confirmed["max_order_value"]:
                return RiskCheckResult(RiskCheckReason.ORDER_LIMIT_EXCEEDED)
            if total_position + order_value > confirmed["max_total_position_value"]:
                return RiskCheckResult(RiskCheckReason.TOTAL_POSITION_LIMIT_EXCEEDED)
            if symbol_position + order_value > confirmed["max_symbol_position_value"]:
                return RiskCheckResult(RiskCheckReason.SYMBOL_POSITION_LIMIT_EXCEEDED)
    except DecimalException:
        return RiskCheckResult(RiskCheckReason.INVALID_INPUT, "amount_arithmetic")

    if confirmed["daily_loss"] >= confirmed["max_daily_loss"]:
        return RiskCheckResult(RiskCheckReason.DAILY_LOSS_LIMIT_REACHED)
    return RiskCheckResult(RiskCheckReason.ALLOWED)
