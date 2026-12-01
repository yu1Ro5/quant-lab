"""yfinanceの日本株5分足取得と応答の整形。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from typing import Final
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf  # type: ignore[import-untyped]

INTERVAL: Final = "5m"


JAPAN_TIMEZONE: Final = ZoneInfo("Asia/Tokyo")


MAX_LOOKBACK_DAYS: Final = 60


OUTPUT_COLUMNS: Final = ["datetime", "open", "high", "low", "close", "volume"]


SOURCE_COLUMNS: Final = {
    "open": "Open",
    "high": "High",
    "low": "Low",
    "close": "Close",
    "volume": "Volume",
}


class StockFetchError(Exception):
    """CLIの利用者へそのまま表示できるエラー。"""


def to_yahoo_symbol(symbol: str) -> str:
    """東証銘柄コードを検証し、Yahoo Finance用の形式へ変換する。"""
    if len(symbol) != 4 or not symbol.isascii() or not symbol.isdigit():
        raise StockFetchError("銘柄コードは4桁の数字で指定してください")
    return f"{symbol}.T"


def validate_period(from_date: date, to_date: date, *, today: date) -> None:
    """日付の順序とyfinanceの日中足取得可能期間を検証する。"""
    if from_date > to_date:
        raise StockFetchError("開始日は終了日以前の日付を指定してください")
    earliest_date = today - timedelta(days=MAX_LOOKBACK_DAYS - 1)
    if from_date < earliest_date:
        raise StockFetchError("5分足は直近60日以内のデータのみ取得できます")
    if to_date > today:
        raise StockFetchError("終了日は今日以前の日付を指定してください")


def fetch_ohlcv(
    yahoo_symbol: str,
    from_date: date,
    to_date: date,
    *,
    download: Callable[..., pd.DataFrame] | None = None,
) -> pd.DataFrame:
    """終了日を含む指定期間の5分足データを取得する。"""
    downloader = download or yf.download
    exclusive_end = to_date + timedelta(days=1)
    try:
        frame = downloader(
            yahoo_symbol,
            start=from_date.isoformat(),
            end=exclusive_end.isoformat(),
            interval=INTERVAL,
            auto_adjust=False,
            progress=False,
            threads=False,
        )
    except Exception as error:
        raise StockFetchError(f"株価データの取得に失敗しました: {error}") from error
    if not isinstance(frame, pd.DataFrame):
        raise StockFetchError("株価データの取得結果が不正です")
    if frame.empty:
        raise StockFetchError("指定期間の株価データが見つかりませんでした")
    return frame


def _find_source_column(columns: pd.Index, source_name: str) -> object:
    expected = source_name.casefold()
    matches: list[object] = []
    for column in columns:
        parts = column if isinstance(column, tuple) else (column,)
        if any(str(part).casefold() == expected for part in parts):
            matches.append(column)
    if len(matches) != 1:
        raise StockFetchError(f"必須カラムが存在しません: {source_name}")
    return matches[0]


def _japan_datetime_index(index: pd.Index) -> pd.DatetimeIndex:
    try:
        converted = pd.DatetimeIndex(pd.to_datetime(index, errors="raise"))
        if converted.tz is None:
            return converted.tz_localize(JAPAN_TIMEZONE)
        return converted.tz_convert(JAPAN_TIMEZONE)
    except (TypeError, ValueError) as error:
        raise StockFetchError("datetimeを日本時間へ変換できません") from error


def format_ohlcv(
    raw: pd.DataFrame,
    from_date: date,
    to_date: date,
) -> pd.DataFrame:
    """yfinanceのOHLCVデータを整形し、期間抽出と品質検証を行う。"""
    if raw.empty:
        raise StockFetchError("指定期間の株価データが見つかりませんでした")

    selected = pd.DataFrame(index=raw.index)
    for output_name, source_name in SOURCE_COLUMNS.items():
        column = _find_source_column(raw.columns, source_name)
        selected[output_name] = raw[column]

    selected.index = _japan_datetime_index(selected.index)
    period_start = pd.Timestamp(from_date, tz=JAPAN_TIMEZONE)
    period_end = pd.Timestamp(to_date + timedelta(days=1), tz=JAPAN_TIMEZONE)
    selected = selected.loc[
        (selected.index >= period_start) & (selected.index < period_end)
    ]
    if selected.empty:
        raise StockFetchError("指定期間の株価データが見つかりませんでした")
    if selected.index.duplicated().any():
        raise StockFetchError("datetimeに重複があります")
    if selected.isna().any(axis=None):
        raise StockFetchError("OHLCVに欠損値があります")

    try:
        for column in ("open", "high", "low", "close"):
            selected[column] = pd.to_numeric(selected[column], errors="raise").astype(
                "float64"
            )
        volume = pd.to_numeric(selected["volume"], errors="raise").astype("float64")
    except (TypeError, ValueError, OverflowError) as error:
        raise StockFetchError("価格または出来高を数値型に変換できません") from error

    numeric_values = selected[["open", "high", "low", "close"]].to_numpy()
    if not np.isfinite(numeric_values).all() or not np.isfinite(volume).all():
        raise StockFetchError("価格または出来高を数値型に変換できません")
    if (selected[["open", "high", "low", "close"]] <= 0).any(axis=None):
        raise StockFetchError("価格は0より大きい値にしてください")
    if (volume < 0).any():
        raise StockFetchError("出来高は0以上にしてください")
    highest_price = selected[["open", "low", "close"]].max(axis=1)
    lowest_price = selected[["open", "high", "close"]].min(axis=1)
    if (selected["high"] < highest_price).any():
        raise StockFetchError("highがOHLCの最大値を下回っています")
    if (selected["low"] > lowest_price).any():
        raise StockFetchError("lowがOHLCの最小値を上回っています")
    if not np.equal(volume, np.floor(volume)).all():
        raise StockFetchError("出来高を整数型に変換できません")
    try:
        selected["volume"] = volume.astype("int64")
    except (TypeError, ValueError, OverflowError) as error:
        raise StockFetchError("出来高を整数型に変換できません") from error

    selected = selected.sort_index()
    result = selected.rename_axis("datetime").reset_index()
    return result[OUTPUT_COLUMNS]
