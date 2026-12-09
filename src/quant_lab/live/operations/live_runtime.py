"""Drive a simulated session from caller-supplied observations and clock ticks."""

import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager, closing
from datetime import date, datetime
from pathlib import Path

from quant_lab.live.orders.order_candidate import OrderCandidate
from quant_lab.live.orders.order_dispatch import (
    DispatchRiskInputs,
    DispatchSkipped,
    OrderDispatcher,
)
from quant_lab.live.orders.order_intent import (
    OrderIntentKey,
    OrderIntentStore,
    SubmissionOutcome,
    SubmissionRequest,
)
from quant_lab.live.orders.order_submission import SubmissionSkipped
from quant_lab.live.orders.risk_check import RiskCheckResult

from .trading_health_check import TradingFault
from .trading_notification import TradingNotifier
from .trading_session import active_session


class SimulatedTradingRuntime:
    """Manage simulated subscriptions and use the normal P5/P4 order path.

    Each tick consumes at most one current strategy decision. The caller
    reconciles account state and supplies health and recovery observations.
    A deployment loop and broker sender are outside this runtime.
    """

    def __init__(
        self,
        *,
        path: Path,
        account_id: str,
        clock: Callable[[], datetime],
        subscriptions: Callable[[], AbstractContextManager[None]],
        reconcile: Callable[[], None],
        read_faults: Callable[[], tuple[TradingFault, ...]],
        recovery_ready: Callable[[], bool | None],
        current_candidate: Callable[[], OrderCandidate | None],
        read_risk_inputs: Callable[
            [OrderIntentKey, OrderCandidate], DispatchRiskInputs
        ],
        mock_send: Callable[[SubmissionRequest], SubmissionOutcome],
        notifier: TradingNotifier,
    ) -> None:
        self._path = path.resolve()
        self._account_id = account_id
        self._clock = clock
        self._subscriptions = subscriptions
        self._reconcile = reconcile
        self._read_faults = read_faults
        self._recovery_ready = recovery_ready
        self._current_candidate = current_candidate
        self._notifier = notifier
        self._active: AbstractContextManager[None] | None = None
        self._session: date | None = None
        self._dispatcher = OrderDispatcher(
            self._path, read_risk_inputs, lambda _: self._can_submit(), mock_send
        )

    def close(self) -> None:
        active, self._active = self._active, None
        self._session = None
        if active is not None:
            active.__exit__(None, None, None)

    def tick(
        self,
    ) -> (
        RiskCheckResult | DispatchSkipped | SubmissionSkipped | SubmissionOutcome | None
    ):
        session = active_session(self._clock())
        if session != self._session:
            self.close()
        if session is None:
            return None
        if self._active is None:
            active = self._subscriptions()
            active.__enter__()
            self._active = active
            self._session = session

        self._reconcile()
        self._notifier.report(self._read_faults())
        if not self._can_submit():
            return None
        try:
            with closing(OrderIntentStore(self._path)) as store:
                if store.emergency_stop_active():
                    return SubmissionSkipped.EMERGENCY_STOP
        except sqlite3.Error:
            return SubmissionSkipped.STORAGE_ERROR
        candidate = self._current_candidate()
        if candidate is None:
            return None
        return self._dispatcher.dispatch(
            candidate, environment="offline", account_id=self._account_id
        )

    def _can_submit(self) -> bool:
        return (
            self._session is not None
            and active_session(self._clock()) == self._session
            and self._read_faults() == ()
            and self._recovery_ready() is True
        )
