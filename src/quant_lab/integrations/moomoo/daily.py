"""OpenDの日足履歴と応答の正規化。"""

from __future__ import annotations

import time
from datetime import date
from typing import Any

import pandas as pd

from quant_lab.market_data.data import validate_data
from quant_lab.market_data.us_equity import NY, VALUES, DailyError

SYMBOL = "US.AAPL"


def history(ctx: Any, sdk: Any, start: date, end: date, *,
            pause: Any = time.sleep, sample: bool = False) -> pd.DataFrame:
    pages = []
    key = None
    seen = set()
    for _ in range(100):
        ret, data, next_key = ctx.request_history_kline(
            SYMBOL, start=start.isoformat(), end=end.isoformat(),
            ktype=sdk.KLType.K_DAY, autype=sdk.AuType.NONE,
            extended_time=False, max_count=10 if sample else 500,
            page_req_key=key,
        )
        if ret != sdk.RET_OK:
            raise DailyError(f"history APIエラー（権限・履歴枠・頻度制限を確認）: {data}")
        pages.append(data)
        if next_key is None or sample:
            return pd.concat(pages, ignore_index=True)
        if next_key in seen:
            raise DailyError("ページキーが循環しています")
        seen.add(next_key)
        key = next_key
        pause(2.1)
    raise DailyError("ページ数が上限を超えました")


def normalize(raw: pd.DataFrame, sessions: list[str], start: date,
              end: date) -> pd.DataFrame:
    if raw.empty:
        raise DailyError("日足が空です")
    if not {"time_key", *VALUES}.issubset(raw.columns):
        raise DailyError("日足の必須列が不足しています")
    if "code" in raw and not raw.code.eq(SYMBOL).all():
        raise DailyError("応答の銘柄がUS.AAPLではありません")
    dates = pd.to_datetime(raw["time_key"], errors="raise").dt.date
    if dates.isna().any() or dates.duplicated().any():
        raise DailyError("日付の欠損または重複があります")
    if any(d < start or d > end for d in dates):
        raise DailyError("リクエスト範囲外の日足があります")
    if any(d.weekday() >= 5 for d in dates):
        raise DailyError("土日の日足があります")
    actual = {d.isoformat() for d in dates}
    expected = set(sessions)
    if actual != expected:
        raise DailyError(f"営業日不整合: missing={sorted(expected - actual)}, "
                         f"unexpected={sorted(actual - expected)}")
    result = raw[VALUES].copy()
    result["datetime"] = pd.to_datetime(dates).dt.tz_localize(NY).dt.tz_convert("UTC")
    result = validate_data(result)
    result.insert(0, "date", result.datetime.dt.tz_convert(NY).dt.strftime("%Y-%m-%d"))
    return result[["date", "datetime", *VALUES]]
