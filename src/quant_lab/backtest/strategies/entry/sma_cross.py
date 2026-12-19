"""米国株バックテスト用の終値SMA上抜け。"""

from dataclasses import dataclass
from math import isfinite
from statistics import mean

import pandas as pd

from quant_lab._validation import ConfigError
from quant_lab.market_data.models import Bar, Session
from quant_lab.strategies.entry.models import EntrySignal

BAR_DURATION = pd.Timedelta(minutes=5)


@dataclass(frozen=True)
class SmaCross:
    short_period: int = 5
    long_period: int = 20

    def __post_init__(self) -> None:
        for name, period in (
            ("short_period", self.short_period),
            ("long_period", self.long_period),
        ):
            if type(period) is not int or period < 1:
                raise ConfigError(f"{name}: 正整数が必要です")
        if self.short_period >= self.long_period:
            raise ConfigError("short_period: long_period より小さい値が必要です")

    def on_close(
        self, history: tuple[Bar, ...], session: Session
    ) -> EntrySignal | None:
        required = self.long_period + 1
        if len(history) < required:
            return None

        window = history[-required:]
        if window[0].start < session.open or window[-1].end > session.close:
            return None
        if any(
            bar.start != window[0].start + index * BAR_DURATION
            or bar.end != bar.start + BAR_DURATION
            or not isfinite(bar.close)
            or bar.close <= 0
            for index, bar in enumerate(window)
        ):
            return None

        closes = [bar.close for bar in window]
        previous = closes[:-1]
        previous_short = mean(previous[-self.short_period :])
        previous_long = mean(previous)
        short = mean(closes[-self.short_period :])
        long = mean(closes[1:])
        if previous_short <= previous_long and short > long:
            return EntrySignal(
                {
                    "previous_short_sma": previous_short,
                    "previous_long_sma": previous_long,
                    "short_sma": short,
                    "long_sma": long,
                }
            )
        return None
