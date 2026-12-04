"""Finalize regular-session trade bars without depending on a broker SDK."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from math import isfinite
from typing import Protocol

import pandas as pd

from .models import Bar
from .sessions import regular_session_schedule

DEFAULT_GRACE = timedelta(seconds=5)
_INTERVAL = pd.Timedelta(minutes=5)


class Trade(Protocol):
    """Structural input contract, also implemented by Webull MarketTrade."""

    @property
    def symbol(self) -> str: ...
    @property
    def trade_time(self) -> datetime: ...
    @property
    def received_at(self) -> datetime: ...
    @property
    def price_usd(self) -> Decimal: ...
    @property
    def quantity_shares(self) -> Decimal: ...


class TradeDisposition(StrEnum):
    ACCEPTED = "accepted"
    WRONG_SYMBOL = "wrong_symbol"
    OUTSIDE_SESSION = "outside_session"
    BEFORE_COVERAGE = "before_coverage"
    DISCONNECTED = "disconnected"
    INVALID = "invalid"
    LATE = "late"


class BarSource(StrEnum):
    STREAM = "stream"
    HISTORY = "history"


class BarIssue(StrEnum):
    PARTIAL_START = "partial_start"
    STALLED = "stalled"
    DISCONNECTED = "disconnected"
    NO_TRADES = "no_trades"
    LATE_TRADE = "late_trade"
    INVALID_TRADE = "invalid_trade"
    AMBIGUOUS_OPEN = "ambiguous_open"
    AMBIGUOUS_CLOSE = "ambiguous_close"
    HISTORY_UNAVAILABLE = "history_unavailable"
    HISTORY_INVALID = "history_invalid"
    HISTORY_FAILED = "history_failed"


@dataclass(frozen=True)
class HistoricalBar:
    """Provider-verified final bar, unadjusted USD prices and volume in shares.

    The provider must resolve the source's time label into UTC start/end,
    verify finality and match the symbol, session and market-data coverage.
    Return None when any of these facts is unknown.
    """

    symbol: str
    bar: Bar


@dataclass(frozen=True)
class HistoryReply:
    """An observation-path candidate with its HTTP response time."""

    candidate: HistoricalBar | None
    received_at: datetime


class HistoryError(Exception):
    def __init__(
        self,
        issue: BarIssue,
        received_at: datetime | None = None,
        *,
        retryable: bool = True,
    ) -> None:
        super().__init__(issue.value)
        self.retryable = retryable
        self.issue = issue
        self.received_at = received_at


HistoryProvider = Callable[[str, pd.Timestamp, pd.Timestamp], HistoricalBar | None]


@dataclass(frozen=True)
class BarResult:
    symbol: str
    start: pd.Timestamp
    end: pd.Timestamp
    bar: Bar | None
    source: BarSource | None
    issues: tuple[BarIssue, ...]


def _utc(value: datetime) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp) or timestamp.tzinfo is None:
        raise ValueError("a timezone-aware timestamp is required")
    return timestamp.tz_convert("UTC")


def _valid_bar(bar: Bar) -> bool:
    return (
        all(isfinite(value) for value in (bar.open, bar.high, bar.low, bar.close, bar.volume))
        and 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
        and bar.volume > 0
    )


def complete_from_history(result: BarResult, candidate: HistoricalBar | None) -> BarResult:
    if candidate is None:
        issue = BarIssue.HISTORY_UNAVAILABLE
    elif (
        candidate.symbol == result.symbol
        and candidate.bar.start == result.start
        and candidate.bar.end == result.end
        and _valid_bar(candidate.bar)
    ):
        return replace(result, bar=candidate.bar, source=BarSource.HISTORY)
    else:
        issue = BarIssue.HISTORY_INVALID
    return replace(result, issues=tuple(sorted((*result.issues, issue))))


class FiveMinuteBars:
    """One symbol and session. Serialize calls in receipt order before polling.

    covered_from is the earliest known time of continuous subscribed coverage.
    When registration timing is unknown, use the first received tick's time of
    receipt. A disconnected instance remains disconnected through session end.
    """

    def __init__(
        self,
        symbol: str,
        session_date: date,
        covered_from: datetime,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        grace: timedelta = DEFAULT_GRACE,
        stall_after: timedelta = timedelta(seconds=30),
        history: HistoryProvider | None = None,
    ) -> None:
        if grace < timedelta(0) or stall_after <= timedelta(0):
            raise ValueError("grace must be nonnegative and stall_after must be positive")
        self._symbol = symbol
        self._clock = clock
        self._grace = pd.Timedelta(grace)
        self._stall_after = pd.Timedelta(stall_after)
        self._history = history
        self._covered_from = _utc(covered_from)
        self._last_received = self._covered_from
        self._disconnected = False
        self._trades: dict[pd.Timestamp, list[tuple[pd.Timestamp, Decimal, Decimal]]] = (
            defaultdict(list)
        )
        self._issues: dict[pd.Timestamp, set[BarIssue]] = defaultdict(set)
        self._next = 0
        day = session_date.isoformat()
        schedule = regular_session_schedule(day, day)
        self._starts: tuple[pd.Timestamp, ...] = ()
        if not schedule.empty:
            row = schedule.iloc[0]
            self._starts = tuple(pd.date_range(row["open"], row["close"] - _INTERVAL, freq=_INTERVAL))

    def _mark_gap(self, start: pd.Timestamp, end: pd.Timestamp, issue: BarIssue) -> None:
        for window in self._starts[self._next:]:
            if window <= end and window + _INTERVAL + self._grace > start:
                self._issues[window].add(issue)

    def _check_silence(self, now: pd.Timestamp) -> None:
        if now - self._last_received >= self._stall_after:
            self._mark_gap(self._last_received, now, BarIssue.STALLED)

    def add_trade(self, trade: Trade) -> TradeDisposition:
        """Accept a normalized trade, or return a reason it could not be used."""
        if trade.symbol != self._symbol:
            return TradeDisposition.WRONG_SYMBOL
        if self._disconnected:
            return TradeDisposition.DISCONNECTED

        try:
            traded, received = _utc(trade.trade_time), _utc(trade.received_at)
        except ValueError:
            return TradeDisposition.INVALID
        start = traded.floor(_INTERVAL)
        if not self._starts or not self._starts[0] <= start <= self._starts[-1]:
            return TradeDisposition.OUTSIDE_SESSION
        if received < self._covered_from:
            return TradeDisposition.BEFORE_COVERAGE
        if self._next == len(self._starts) or start < self._starts[self._next]:
            return TradeDisposition.LATE
        if traded > received or received < self._last_received or any(
            not value.is_finite() or value <= 0
            for value in (trade.price_usd, trade.quantity_shares)
        ):
            self._issues[start].add(BarIssue.INVALID_TRADE)
            return TradeDisposition.INVALID

        self._check_silence(received)
        # A replay or stale tick cannot reset the silence timer.
        if received >= start + _INTERVAL + self._grace:
            self._issues[start].add(BarIssue.LATE_TRADE)
            return TradeDisposition.LATE

        self._last_received = received
        self._trades[start].append((traded, trade.price_usd, trade.quantity_shares))
        return TradeDisposition.ACCEPTED

    def disconnect(self) -> None:
        """Record loss of the subscription on the serialized consumer."""
        if not self._disconnected:
            self._disconnected = True
            # Without a disconnect timestamp from M2, coverage is only known
            # up to the last accepted trade (or the initial coverage time).
            for start in self._starts[self._next:]:
                if start + _INTERVAL + self._grace > self._last_received:
                    self._issues[start].add(BarIssue.DISCONNECTED)

    def finalize(self) -> tuple[BarResult, ...]:
        """Emit each due interval once. Only usable results carry a Bar."""
        now = _utc(self._clock())
        if not self._disconnected:
            self._check_silence(now)
        results = []
        for start in self._starts[self._next:]:
            if now < start + _INTERVAL + self._grace:
                break
            results.append(self._finalize_interval(start))
            self._next += 1
        return tuple(results)

    def _finalize_interval(self, start: pd.Timestamp) -> BarResult:
        end = start + _INTERVAL
        issues = self._issues.pop(start, set())
        if start < self._covered_from:
            issues.add(BarIssue.PARTIAL_START)
        trades = self._trades.pop(start, [])
        if not trades:
            issues.add(BarIssue.NO_TRADES)
        else:
            trades.sort(key=lambda trade: trade[0])
            first_time, opening, _ = trades[0]
            last_time, closing, _ = trades[-1]
            if any(t == first_time and price != opening for t, price, _ in trades):
                issues.add(BarIssue.AMBIGUOUS_OPEN)
            if any(t == last_time and price != closing for t, price, _ in trades):
                issues.add(BarIssue.AMBIGUOUS_CLOSE)
            if not issues:
                prices = [price for _, price, _ in trades]
                bar = Bar(
                    start, end, float(opening), float(max(prices)), float(min(prices)),
                    float(closing), float(sum(quantity for _, _, quantity in trades)),
                )
                if _valid_bar(bar):
                    return BarResult(self._symbol, start, end, bar, BarSource.STREAM, ())
                issues.add(BarIssue.INVALID_TRADE)

        result = BarResult(self._symbol, start, end, None, None, tuple(sorted(issues)))
        if self._history is None:
            return result
        try:
            candidate = self._history(self._symbol, start, end)
        except Exception:
            return replace(result, issues=tuple(sorted((*issues, BarIssue.HISTORY_FAILED))))
        return complete_from_history(result, candidate)
