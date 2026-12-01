"""Yahoo Financeの日足比較用データ。"""

import importlib
from datetime import timedelta

import pandas as pd

from quant_lab.market_data.us_equity import VALUES, DailyError


def yahoo(start: str, end: str) -> pd.DataFrame:
    yf = importlib.import_module("yfinance")
    raw = yf.download("AAPL", start=start,
                      end=(pd.Timestamp(end).date() + timedelta(days=1)).isoformat(),
                      interval="1d", auto_adjust=False, prepost=False, progress=False, threads=False)
    if raw.empty:
        raise DailyError("Yahoo Financeの応答が空です")
    if isinstance(raw.columns, pd.MultiIndex):
        raw = raw.xs("AAPL", axis=1, level=-1)
    result = raw[["Open", "High", "Low", "Close", "Volume"]].copy()
    result.columns = VALUES
    result.insert(0, "date", pd.to_datetime(raw.index).strftime("%Y-%m-%d"))
    return result.reset_index(drop=True)
