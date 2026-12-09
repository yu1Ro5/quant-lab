"""Validate individual, offline buy executions for application to holdings."""

from dataclasses import dataclass
from decimal import Decimal

from .order_intent import SubmissionOutcome, SubmissionRecord


class InvalidFill(ValueError):
    """The fill has invalid terms or cannot apply to the submitted order."""


class FillConflict(ValueError):
    """The execution ID already identifies a different fill or order."""


@dataclass(frozen=True)
class BuyFill:
    execution_id: str
    quantity: int
    price: Decimal

    def __post_init__(self) -> None:
        if not self.execution_id or self.execution_id != self.execution_id.strip():
            raise InvalidFill("execution ID must be non-empty and unpadded")
        if type(self.quantity) is not int or self.quantity <= 0:
            raise InvalidFill("fill quantity must be a positive whole share count")
        price = self.price
        if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
            raise InvalidFill("fill price must be a positive finite Decimal")


@dataclass(frozen=True)
class FillNotification:
    environment: str
    account_id: str
    client_order_id: str
    fill: BuyFill

    def __post_init__(self) -> None:
        if any(
            not value or value != value.strip()
            for value in (self.environment, self.account_id, self.client_order_id)
        ):
            raise InvalidFill("order identifiers must be non-empty and unpadded")


def validate_new_buy_fill(
    fill: BuyFill, *, submission: SubmissionRecord, recorded_quantity: int
) -> None:
    if submission.outcome is SubmissionOutcome.REJECTED:
        raise InvalidFill("cannot apply a fill to a rejected submission")
    if recorded_quantity + fill.quantity > submission.request.candidate.quantity:
        raise InvalidFill("recorded fills would exceed the submitted order quantity")
