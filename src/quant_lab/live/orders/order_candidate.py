"""Build order candidates from recorded strategy signals."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Self

from quant_lab.live.signal_service import SignalRecord


class OrderType(StrEnum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"


@dataclass(frozen=True)
class OrderCandidate:
    signal_id: str
    symbol: str
    direction: Literal["BUY"]
    quantity: int
    order_type: OrderType
    limit_price: Decimal | None = None

    def __post_init__(self) -> None:
        if type(self.quantity) is not int or self.quantity <= 0:
            raise ValueError("quantity must be a positive whole share count")
        if not isinstance(self.order_type, OrderType):
            raise ValueError("order_type must be MARKET or LIMIT")

        price = self.limit_price
        if self.order_type is OrderType.MARKET:
            if price is not None:
                raise ValueError("market orders must omit limit_price")
        elif not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
            raise ValueError(
                "limit orders require a positive finite Decimal limit_price"
            )

    @classmethod
    def from_signal(
        cls,
        signal: SignalRecord,
        *,
        quantity: int,
        order_type: OrderType,
        limit_price: Decimal | None = None,
    ) -> Self:
        return cls(
            signal_id=signal.signal_id,
            symbol=signal.symbol,
            direction=signal.direction,
            quantity=quantity,
            order_type=order_type,
            limit_price=limit_price,
        )
