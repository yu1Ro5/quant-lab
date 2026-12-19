"""Evaluate M3 results against a caller-supplied position and decision time."""

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal

import pandas as pd

from quant_lab.market_data.five_minute_bars import BarResult
from quant_lab.market_data.models import Bar, Session
from quant_lab.strategies.entry.base import EntryDecision, EntryEvaluator, EntrySkip

DEFAULT_MAX_AGE = timedelta(minutes=5)
Strategy = Callable[[tuple[Bar, ...], Session, "PositionState"], EntryDecision]
Setting = str | int | float | bool


class PositionState(StrEnum):
    FLAT = "flat"
    LONG = "long"


class EvaluationStatus(StrEnum):
    PENDING = "pending"
    STALE = "stale"
    FUTURE = "future"
    NO_SIGNAL = "no_signal"
    SIGNAL = "signal"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class SignalRecord:
    signal_id: str
    symbol: str
    direction: Literal["BUY"]
    strategy_name: str
    strategy_settings: tuple[tuple[str, Setting], ...]
    evaluated_at: pd.Timestamp
    position: PositionState
    session: Session
    max_age: timedelta
    input_bar: BarResult
    history: tuple[BarResult, ...]
    reasons: tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class Evaluation:
    status: EvaluationStatus
    evaluated_at: pd.Timestamp
    input_bar: BarResult
    signal: SignalRecord | None = None
    skip_reason: str | None = None


def _bar_values(bar: Bar) -> tuple[str, str, float, float, float, float, float]:
    return (
        bar.start.tz_convert("UTC").isoformat(),
        bar.end.tz_convert("UTC").isoformat(),
        float(bar.open),
        float(bar.high),
        float(bar.low),
        float(bar.close),
        float(bar.volume),
    )


class SignalService:
    """Evaluate long-entry strategies with finalized bars from the same session.

    Prior results are caller-owned and contain at most one result per interval.
    Only the triggering result is subject to the freshness limit.
    """

    def __init__(
        self,
        strategy: Strategy,
        *,
        strategy_name: str,
        settings: Mapping[str, Setting],
        max_age: timedelta = DEFAULT_MAX_AGE,
    ) -> None:
        if max_age <= timedelta(0):
            raise ValueError("max_age must be positive")
        self._strategy = strategy
        self._strategy_name = strategy_name
        self._settings = tuple(sorted(settings.items()))
        self._max_age = max_age

    @classmethod
    def for_flat_entry(
        cls,
        evaluate_close: EntryEvaluator,
        *,
        strategy_name: str,
        settings: Mapping[str, Setting],
        max_age: timedelta = DEFAULT_MAX_AGE,
    ) -> "SignalService":
        def entry(
            history: tuple[Bar, ...], session: Session, position: PositionState
        ) -> EntryDecision:
            if position is PositionState.FLAT:
                return evaluate_close(history, session)
            return None

        return cls(
            entry, strategy_name=strategy_name, settings=settings, max_age=max_age
        )

    @property
    def max_age(self) -> timedelta:
        return self._max_age

    def evaluate(
        self,
        result: BarResult,
        session: Session,
        position: PositionState,
        now: datetime,
        previous: Sequence[BarResult] = (),
    ) -> Evaluation:
        """Return the decision and its audit record without storage or I/O."""
        evaluated_at = pd.Timestamp(now)
        if pd.isna(evaluated_at) or evaluated_at.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        evaluated_at = evaluated_at.tz_convert("UTC")
        if result.bar is None:
            return Evaluation(EvaluationStatus.PENDING, evaluated_at, result)
        age = evaluated_at - result.end
        if age < timedelta(0):
            return Evaluation(EvaluationStatus.FUTURE, evaluated_at, result)
        if age >= self._max_age:
            return Evaluation(EvaluationStatus.STALE, evaluated_at, result)
        if not session.open <= result.start < result.end <= session.close:
            raise ValueError("result must belong to the supplied session")

        prior = sorted(
            (
                item
                for item in previous
                if item.bar is not None
                and item.symbol == result.symbol
                and session.open <= item.start < item.end <= result.start
            ),
            key=lambda item: item.start,
        )
        history = (*prior, result)
        bars = tuple(item.bar for item in history if item.bar is not None)
        session = replace(session, bars=())
        decision = self._strategy(bars, session, position)
        if decision is None:
            return Evaluation(EvaluationStatus.NO_SIGNAL, evaluated_at, result)

        if isinstance(decision, EntrySkip):
            return Evaluation(
                EvaluationStatus.SKIPPED,
                evaluated_at,
                result,
                skip_reason=decision.reason,
            )

        reasons = tuple(sorted(decision.details.items()))
        # Identify the economic decision independently of when it was evaluated
        # and how M3 obtained the same OHLCV.
        identity = (
            result.symbol,
            "BUY",
            self._strategy_name,
            self._settings,
            position,
            session.date,
            session.open.tz_convert("UTC").isoformat(),
            session.close.tz_convert("UTC").isoformat(),
            tuple(_bar_values(bar) for bar in bars),
            reasons,
        )
        signal_id = hashlib.sha256(
            json.dumps(identity, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        signal = SignalRecord(
            signal_id,
            result.symbol,
            "BUY",
            self._strategy_name,
            self._settings,
            evaluated_at,
            position,
            session,
            self._max_age,
            result,
            history,
            reasons,
        )
        return Evaluation(EvaluationStatus.SIGNAL, evaluated_at, result, signal)
