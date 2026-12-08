"""Observe one symbol and session without an order or notification path."""

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta

import pandas as pd

from quant_lab.live.signal_service import (
    DEFAULT_MAX_AGE,
    Evaluation,
    PositionState,
    SignalService,
)
from quant_lab.market_data.five_minute_bars import (
    BarIssue,
    BarResult,
    FiveMinuteBars,
    HistoryError,
    HistoryReply,
    Trade,
    TradeDisposition,
    complete_from_history,
)
from quant_lab.market_data.models import Session
from quant_lab.strategies.entry import Orb

FIRST_LOOKUP = timedelta(seconds=10)
RETRY_DELAY = timedelta(seconds=15)
INTERVAL = timedelta(minutes=5)


HistoryLookup = Callable[[str, pd.Timestamp, pd.Timestamp], HistoryReply]
SubmitLookup = Callable[
    [HistoryLookup, str, pd.Timestamp, pd.Timestamp], Future[HistoryReply]
]


@dataclass(frozen=True)
class Observation:
    result: BarResult
    evaluation: Evaluation | None = None
    skip_reason: str | None = None
    http_received_at: datetime | None = None
    attempts: int = 0


@dataclass
class _Pending:
    result: BarResult
    next_lookup: pd.Timestamp
    attempts: int = 0
    last_issue: BarIssue | None = None
    received_at: datetime | None = None

    def observed(
        self, result: BarResult, *, skip_reason: str | None = None
    ) -> Observation:
        return Observation(
            result,
            skip_reason=skip_reason,
            http_received_at=self.received_at,
            attempts=self.attempts,
        )


class OrbObservation:
    """Serialize trades and polling on the consumer. Submit HTTP on a dedicated worker."""

    def __init__(
        self,
        symbol: str,
        session: Session,
        covered_from: datetime,
        orb: Orb,
        lookup: HistoryLookup,
        submit: SubmitLookup,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._bars = FiveMinuteBars(
            symbol, date.fromisoformat(session.date), covered_from, clock=clock
        )
        self._session = session
        self._service = SignalService.for_orb(orb)
        self._clock = clock
        self._lookup = lookup
        self._submit = submit
        self._opening = tuple(
            session.open + i * INTERVAL for i in range(orb.opening_range_minutes // 5)
        )
        self._cutoff = self._opening[-1] + INTERVAL
        self._pending: dict[pd.Timestamp, _Pending] = {}
        self._usable: dict[pd.Timestamp, BarResult] = {}
        self._inflight: tuple[_Pending, Future[HistoryReply]] | None = None

    def add_trade(self, trade: Trade) -> TradeDisposition:
        return self._bars.add_trade(trade)

    def disconnect(self) -> None:
        self._bars.disconnect()

    def poll(self) -> tuple[Observation, ...]:
        outcomes: list[Observation] = []
        if self._inflight is not None:
            pending, future = self._inflight
            if future.done():
                self._inflight = None
                observed = self._read_reply(pending, future)
                if observed is not None:
                    outcomes.append(observed)

        now = pd.Timestamp(self._clock())
        for start, pending in tuple(self._pending.items()):
            result = pending.result
            if now >= result.end + DEFAULT_MAX_AGE:
                if pending.last_issue is not None:
                    result = self._with_issue(result, pending.last_issue)
                outcomes.append(
                    pending.observed(result, skip_reason="history_deadline")
                )
                del self._pending[start]

        for result in self._bars.finalize():
            if result.bar is not None:
                outcomes.append(self._evaluate(Observation(result), self._clock()))
            elif now >= result.end + DEFAULT_MAX_AGE:
                outcomes.append(Observation(result, skip_reason="history_deadline"))
            else:
                self._pending[result.start] = _Pending(
                    result, result.end + FIRST_LOOKUP
                )

        if self._inflight is None:
            now = pd.Timestamp(self._clock())
            for pending in self._pending.values():
                result = pending.result
                if pending.next_lookup <= now < result.end + DEFAULT_MAX_AGE:
                    pending.attempts += 1
                    self._inflight = (
                        pending,
                        self._submit(
                            self._lookup, result.symbol, result.start, result.end
                        ),
                    )
                    break
        return tuple(outcomes)

    def _read_reply(
        self,
        pending: _Pending,
        future: Future[HistoryReply],
    ) -> Observation | None:
        original = pending.result
        if original.start not in self._pending:
            return None

        retryable = True
        try:
            reply = future.result()
        except HistoryError as error:
            retryable = error.retryable
            pending.received_at = error.received_at
            completed = self._with_issue(original, error.issue)
        except Exception:
            pending.received_at = None
            completed = self._with_issue(original, BarIssue.HISTORY_FAILED)
        else:
            pending.received_at = reply.received_at
            completed = complete_from_history(original, reply.candidate)

        issue = next(
            (issue for issue in completed.issues if issue not in original.issues), None
        )
        pending.last_issue = issue
        now = pd.Timestamp(self._clock())
        finished = pd.Timestamp(pending.received_at or now)
        if max(now, finished) >= original.end + DEFAULT_MAX_AGE:
            return None

        if completed.bar is not None:
            del self._pending[original.start]
            return self._evaluate(pending.observed(completed), now)

        assert issue is not None
        if issue is BarIssue.HISTORY_INVALID or not retryable:
            del self._pending[original.start]
            return pending.observed(completed, skip_reason=issue.value)

        pending.next_lookup = finished + RETRY_DELAY
        return None

    @staticmethod
    def _with_issue(result: BarResult, issue: BarIssue) -> BarResult:
        return replace(result, issues=tuple(sorted((*result.issues, issue))))

    def _evaluate(self, observation: Observation, now: datetime) -> Observation:
        result = observation.result
        if now >= result.end + DEFAULT_MAX_AGE:
            return replace(observation, skip_reason="stale")
        if result.start >= self._cutoff and any(
            start not in self._usable for start in self._opening
        ):
            return replace(observation, skip_reason="opening_range_missing")
        evaluation = self._service.evaluate(
            result, self._session, PositionState.FLAT, now, tuple(self._usable.values())
        )
        self._usable[result.start] = result
        return replace(observation, evaluation=evaluation)
