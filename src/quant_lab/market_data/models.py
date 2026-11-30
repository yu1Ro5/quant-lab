"""相場データの値オブジェクト。価格はUSD、時刻はUTC。"""

from dataclasses import dataclass, field

import pandas as pd


@dataclass(frozen=True)
class Bar:
    start: pd.Timestamp
    end: pd.Timestamp
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Session:
    date: str
    open: pd.Timestamp
    close: pd.Timestamp
    bars: tuple[Bar, ...] = ()


@dataclass
class PreparedData:
    sessions: list[Session] = field(default_factory=list)
    exclusions: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    total_sessions: int = 0
