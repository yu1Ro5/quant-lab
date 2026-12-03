"""Prevent reuse of buying power across offline ORB orders in the same account."""

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, replace
from decimal import Context, Decimal, DecimalException, Inexact, localcontext
from enum import StrEnum
from pathlib import Path
from threading import Lock

from .order_candidate import OrderCandidate, OrderType
from .order_intent import (
    OrderIntent,
    OrderIntentConflict,
    OrderIntentKey,
    OrderIntentState,
    OrderIntentStore,
    SubmissionOutcome,
    SubmissionRequest,
)
from .order_submission import SubmissionSkipped, submit_order
from .risk_check import (
    AccountRiskSnapshot,
    RiskCheckReason,
    RiskCheckResult,
    RiskLimits,
    check_order_risk,
)

_account_locks: dict[tuple[str, str], Lock] = {}
_account_locks_guard = Lock()


@dataclass(frozen=True, kw_only=True)
class DispatchRiskInputs:
    """Fresh inputs for the requested account and candidate, in USD.

    Buying power accounts for all other existing reservations. For orders
    with a committed start in the local database, covered_reservations lists
    the keys whose full effect is already reflected in this same snapshot.
    Omitted keys must be wholly unreflected. Use an empty set when none are
    reflected and None when coverage is uncertain or partial. P5 deducts
    only wholly unreflected starts, using its original P2 order estimates
    (quantity times limit price or the supplied market price ceiling).
    """

    account: AccountRiskSnapshot | None
    limits: RiskLimits | None
    covered_reservations: frozenset[OrderIntentKey] | None
    market_price_ceiling: Decimal | None = None


class DispatchSkipped(StrEnum):
    RESERVATIONS_UNCONFIRMED = "reservations_unconfirmed"


class OrderDispatcher:
    """Serialize offline submissions so each buy uses the remaining buying power.

    Threads and dispatcher instances in this process share a lock per
    (environment, account_id). Route all submissions for a scope through
    dispatch using canonical IDs and the same persistent database. Each
    call opens its own connection. Direct P3/P4 calls and concurrent
    processes are outside the serialization boundary. Callbacks must not
    reenter dispatch.

    Amounts known by this instance are retained for accepted and uncertain
    starts. If a start lacks a local amount (including after restart or
    when using another instance), require confirmed coverage in the input
    before sending for that scope again. A saved intent alone reserves
    nothing.
    """

    def __init__(
        self,
        path: Path,
        read_risk_inputs: Callable[
            [OrderIntentKey, OrderCandidate], DispatchRiskInputs
        ],
        can_submit: Callable[[OrderIntent], bool | None],
        send: Callable[[SubmissionRequest], SubmissionOutcome],
    ) -> None:
        self._path = path.resolve()
        self._read_risk_inputs = read_risk_inputs
        self._can_submit = can_submit
        self._send = send
        self._amounts: dict[OrderIntentKey, Decimal] = {}

    def dispatch(
        self, candidate: OrderCandidate, *, environment: str, account_id: str
    ) -> RiskCheckResult | DispatchSkipped | SubmissionSkipped | SubmissionOutcome:
        """Fetch fresh inputs under the account lock and attempt at most one send.

        P4 calls the injected gate immediately before committing the start.
        Only True permits submission. Input or gate exceptions propagate
        without sending.
        """
        key = OrderIntentKey(environment, account_id, candidate.signal_id)
        with _account_locks_guard:
            lock = _account_locks.setdefault((environment, account_id), Lock())

        with lock, closing(OrderIntentStore(self._path)) as store:
            existing = store.get(key)
            if existing is not None:
                if existing.candidate != candidate:
                    raise OrderIntentConflict(
                        "different order terms for the same intent key"
                    )
                if existing.state is OrderIntentState.SENDING:
                    return SubmissionSkipped.ALREADY_STARTED

            inputs = self._read_risk_inputs(key, candidate)
            covered = inputs.covered_reservations
            if covered is None:
                return DispatchSkipped.RESERVATIONS_UNCONFIRMED

            unreflected = set(
                store.potentially_reserved_keys(
                    environment=environment, account_id=account_id
                )
            ).difference(covered)
            if any(prior not in self._amounts for prior in unreflected):
                return DispatchSkipped.RESERVATIONS_UNCONFIRMED

            account = inputs.account
            if unreflected and account is not None:
                power = account.buying_power
                if isinstance(power, Decimal) and power.is_finite() and power >= 0:
                    try:
                        with localcontext(Context()) as context:
                            context.traps[Inexact] = True
                            remaining = power - sum(
                                (self._amounts[prior] for prior in unreflected),
                                Decimal(0),
                            )
                    except DecimalException:
                        return RiskCheckResult(
                            RiskCheckReason.INVALID_INPUT, "amount_arithmetic"
                        )
                    account = replace(account, buying_power=max(Decimal(0), remaining))

            risk = check_order_risk(
                candidate,
                account,
                inputs.limits,
                market_price_ceiling=inputs.market_price_ceiling,
            )
            if not risk.allowed:
                return risk

            price = (
                inputs.market_price_ceiling
                if candidate.order_type is OrderType.MARKET
                else candidate.limit_price
            )
            assert price is not None
            with localcontext(Context()) as context:
                context.traps[Inexact] = True
                amount = price * candidate.quantity

            def send_with_reservation(request: SubmissionRequest) -> SubmissionOutcome:
                self._amounts[key] = amount
                return self._send(request)

            store.save(candidate, environment=environment, account_id=account_id)
            result = submit_order(
                store,
                key,
                lambda intent: self._can_submit(intent) is True,
                send_with_reservation,
            )
            if result is SubmissionOutcome.REJECTED:
                del self._amounts[key]
            return result
