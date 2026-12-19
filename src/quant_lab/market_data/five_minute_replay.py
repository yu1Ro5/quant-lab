"""Offline reconstruction from a completed, serial, single-session journal."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from .five_minute_bars import (
    DEFAULT_GRACE,
    BarIssue,
    BarResult,
    FiveMinuteBars,
    TradeDisposition,
)
from .market_data_store import Receipt
from .models import MarketTrade
from .sessions import regular_session_schedule

_ORDER_ISSUES = {BarIssue.AMBIGUOUS_OPEN, BarIssue.AMBIGUOUS_CLOSE}


@dataclass(frozen=True)
class ReceiptOrderEstimate:
    """Observed OHLCV in USD and shares. Never a strategy or history input."""

    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class ReplayInterval:
    strict: BarResult
    estimate: ReceiptOrderEstimate | None
    trade_count: int


def _estimate(trades: list[MarketTrade]) -> ReceiptOrderEstimate:
    # Stable sort keeps the journal's receipt order only within a trade second.
    trades.sort(key=lambda trade: trade.trade_time)
    return ReceiptOrderEstimate(
        trades[0].price_usd,
        max(t.price_usd for t in trades),
        min(t.price_usd for t in trades),
        trades[-1].price_usd,
        sum((t.quantity_shares for t in trades), Decimal(0)),
    )


def replay_five_minute_bars(
    symbol: str, session_date: date, receipts: Iterable[Receipt]
) -> tuple[ReplayInterval, ...]:
    """Replay in initial write order, retaining all strict M3 quality decisions.

    Registration and poll times aren't journaled. Use the first receipt as the
    coverage bound. Poll at each deadline after processing receipts up to and
    including that instant. As in live processing, emitted bars are never revised.
    """
    day = session_date.isoformat()
    schedule = regular_session_schedule(day, day)
    if schedule.empty:
        raise ValueError("not a trading session")
    session = schedule.iloc[0]
    interval = timedelta(minutes=5)
    deadline = session["open"] + interval + DEFAULT_GRACE
    last_deadline = session["close"] + DEFAULT_GRACE
    accepted: dict[datetime, list[MarketTrade]] = defaultdict(list)
    intervals: list[ReplayInterval] = []

    def poll(bars: FiveMinuteBars) -> None:
        nonlocal deadline
        for result in bars.finalize():
            trades = accepted.pop(result.start.to_pydatetime(), [])
            estimate = None
            if (
                result.bar is None
                and result.issues
                and _ORDER_ISSUES.issuperset(result.issues)
            ):
                estimate = _estimate(trades)
            intervals.append(ReplayInterval(result, estimate, len(trades)))
        deadline += interval

    bars = None
    for _, trade, recorded in receipts:
        if bars is None:
            bars = FiveMinuteBars(
                symbol, session_date, trade.received_at, clock=lambda: deadline
            )
        while deadline <= last_deadline and deadline < trade.received_at:
            poll(bars)
        disposition = bars.add_trade(trade)
        if disposition != recorded:
            raise ValueError("receipt disposition mismatch")
        if disposition == TradeDisposition.ACCEPTED:
            traded = trade.trade_time.astimezone(UTC)
            start = traded.replace(
                minute=traded.minute // 5 * 5, second=0, microsecond=0
            )
            accepted[start].append(trade)

    if bars is None:
        raise ValueError("empty recording")
    while deadline <= last_deadline:
        poll(bars)
    if accepted:
        raise ValueError("unassigned trades")
    if not any(item.trade_count for item in intervals):
        raise ValueError("no accepted trades for session")
    return tuple(intervals)
