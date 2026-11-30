"""日中足の日次集計と日足の比較。"""

from __future__ import annotations

from typing import Any

import pandas as pd

from .data import validate_data
from .us_equity import VALUES, DailyError


def aggregate(data: pd.DataFrame, quality: dict[str, Any]) -> pd.DataFrame:
    result = data.sort_values("datetime").groupby("date").agg(
        open=("open", "first"), high=("high", "max"), low=("low", "min"),
        close=("close", "last"), volume=("volume", "sum"), bars=("close", "size")).reset_index()
    complete = {item["date"]: item["complete"] for item in quality["sessions"]}
    result["complete"] = result.date.map(complete)
    return result


def compare(aggregated: pd.DataFrame, reference: pd.DataFrame) -> pd.DataFrame:
    """外部データ側だけの日も隠さず残す。差分に勝手な許容差を設けない。"""
    ref = reference.copy()
    ref.columns = [str(name).lower() for name in ref.columns]
    if not {"date", *VALUES}.issubset(ref):
        raise DailyError("比較CSVはdate,open,high,low,close,volumeが必要です（未調整）")
    ref["date"] = pd.to_datetime(ref.date, errors="raise").dt.strftime("%Y-%m-%d")
    if ref.date.duplicated().any():
        raise DailyError("比較データの日付重複")
    check = ref[VALUES].copy()
    check["datetime"] = pd.to_datetime(ref.date, utc=True)
    validate_data(check)
    out = aggregated.merge(ref[["date", *VALUES]], on="date", how="outer",
                           suffixes=("_5m", "_reference"), indicator=True)
    out["match_status"] = out["_merge"].astype(str).map(
        {"both": "compared", "left_only": "aggregate_only", "right_only": "reference_only"})
    for col in VALUES:
        out[col + "_delta"] = out[col + "_5m"] - pd.to_numeric(out[col + "_reference"])
    return out.drop(columns="_merge").sort_values("date")
