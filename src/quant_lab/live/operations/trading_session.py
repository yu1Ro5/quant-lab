"""Determine regular US equity trading hours from the shared calendar."""

from datetime import date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas as pd

from quant_lab.market_data.sessions import regular_session_schedule


def active_session(now: datetime) -> date | None:
    if now.utcoffset() is None:
        raise ValueError("trading session requires a timezone-aware clock")
    label = now.astimezone(ZoneInfo("America/New_York")).date()
    bounds = _session_bounds(label)
    return label if bounds is not None and bounds[0] <= now < bounds[1] else None


@lru_cache(maxsize=8)
def _session_bounds(label: date) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    day = label.isoformat()
    schedule = regular_session_schedule(day, day)
    if schedule.empty:
        return None
    row = schedule.iloc[0]
    return pd.Timestamp(row["open"]), pd.Timestamp(row["close"])
