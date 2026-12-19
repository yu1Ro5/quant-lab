"""確定した寄り付きレンジを終値で突破したときの買い。"""

from dataclasses import dataclass

import pandas as pd

from quant_lab._validation import ConfigError, integer
from quant_lab.market_data.models import Bar, Session

from .base import EntryDecision, EntrySkip
from .models import EntrySignal


@dataclass(frozen=True)
class Orb:
    opening_range_minutes: int = 30

    def __post_init__(self) -> None:
        integer(
            self.opening_range_minutes, "opening_range_minutes", minimum=5, maximum=180
        )
        if self.opening_range_minutes % 5:
            raise ConfigError("opening_range_minutes: 5分の倍数が必要です")

    def on_close(
        self, history: tuple[Bar, ...], session: Session
    ) -> EntrySignal | None:
        decision = self.evaluate_close(history, session)
        return decision if isinstance(decision, EntrySignal) else None

    def opening_starts(self, session: Session) -> tuple[pd.Timestamp, ...]:
        return tuple(
            session.open + pd.Timedelta(minutes=offset)
            for offset in range(0, self.opening_range_minutes, 5)
        )

    def evaluate_close(
        self, history: tuple[Bar, ...], session: Session
    ) -> EntryDecision:
        cutoff = session.open + pd.Timedelta(minutes=self.opening_range_minutes)
        if not history or history[-1].start < cutoff:
            return None
        required = self.opening_starts(session)
        opening = history[: len(required)]
        if tuple(bar.start for bar in opening) != required:
            return EntrySkip("opening_range_missing")
        high = max(b.high for b in opening)
        low = min(b.low for b in opening)
        if history[-1].close > high:
            return EntrySignal({"orb_high": high, "orb_low": low})
        return None
