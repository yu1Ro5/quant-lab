"""米国通常取引の終了時刻付き5分足を検証する。"""

from collections.abc import Mapping
from typing import Any

import numpy as np
import pandas as pd

from .data import validate_data
from .us_equity import NY, VALUES, DailyError


def assess_regular_m5(
    frame: pd.DataFrame, session_closes: Mapping[str, str]
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """UTCの終了ラベルを、取引日ごとの東部時間の引け時刻（HH:MM）で検証する。"""
    data = validate_data(frame)
    data["datetime_et"] = data.datetime.dt.tz_convert(NY)
    data["date"] = data.datetime_et.dt.strftime("%Y-%m-%d")
    data["interval_start_utc"] = data.datetime - pd.Timedelta(minutes=5)
    expected = {
        day: pd.date_range(day + " 09:35", day + " " + close, freq="5min", tz=NY)
        for day, close in session_closes.items()
    }
    if not set(data.date).issubset(expected):
        raise DailyError("カレンダーに存在しない取引日の足があります")
    details: list[dict[str, Any]] = []
    for day, grid in sorted(expected.items()):
        observed = pd.DatetimeIndex(data.loc[data.date == day, "datetime_et"])
        extra = observed.difference(grid)
        if len(extra):
            raise DailyError(
                f"立会時間外・5分グリッド外（終了ラベル仮説）: {extra.tolist()[:5]}"
            )
        missing = grid.difference(observed)
        details.append(
            dict(
                date=day,
                expected=len(grid),
                actual=len(observed),
                missing=[stamp.isoformat() for stamp in missing],
                complete=not len(missing),
            )
        )
    missing_count = sum(len(item["missing"]) for item in details)
    quality = dict(
        status="needs_review" if missing_count else "passed",
        expected_bars=sum(len(grid) for grid in expected.values()),
        actual_bars=len(data),
        missing_bars=missing_count,
        gap_cause="halt_or_provider_gap_unconfirmed",
        sessions=details,
        zero_volume_bars=int(data.volume.eq(0).sum()),
        fractional_volume_bars=int(
            np.not_equal(data.volume, np.floor(data.volume)).sum()
        ),
        duplicates=0,
        missing_ohlcv=0,
        outside_session=0,
        source_sorted=bool(frame.datetime.is_monotonic_increasing),
    )
    return data[
        ["datetime", "datetime_et", "interval_start_utc", "date", *VALUES]
    ], quality
