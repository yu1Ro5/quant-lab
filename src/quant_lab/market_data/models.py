"""相場データの値オブジェクト。価格はUSD、時刻はUTC。"""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Literal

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


@dataclass(frozen=True)
class MarketTrade:
    """One trade with UTC timestamps, USD per share and quantity in shares."""

    symbol: str
    trade_time: datetime
    received_at: datetime
    price_usd: Decimal
    quantity_shares: Decimal
    data_type: Literal["TICK"] = "TICK"
