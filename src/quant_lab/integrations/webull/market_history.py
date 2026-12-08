"""Read and normalize Webull's unadjusted US stock M5 RTH response."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

import pandas as pd
from webull.core.exception.exceptions import ServerException  # type: ignore[import-untyped]

from quant_lab.market_data.five_minute_bars import (
    BarIssue,
    HistoricalBar,
    HistoryError,
    HistoryReply,
)
from quant_lab.market_data.models import Bar


class HistoryResponse(Protocol):
    @property
    def status_code(self) -> int: ...

    def json(self) -> object: ...


class MarketHistoryAPI(Protocol):
    def get_batch_history_bar(
        self,
        symbols: list[str],
        category: str,
        timespan: str,
        *,
        count: str,
        real_time_required: bool,
        trading_sessions: str,
        start_time: int,
        end_time: int,
    ) -> HistoryResponse: ...


def _timestamp(value: object) -> pd.Timestamp:
    if type(value) is int:
        return pd.Timestamp(value, unit="ms", tz="UTC")
    if isinstance(value, str):
        if value.isascii() and value.isdecimal():
            return pd.Timestamp(int(value), unit="ms", tz="UTC")
        parsed = pd.Timestamp(value)
        if not pd.isna(parsed) and parsed.tzinfo is not None:
            return parsed.tz_convert("UTC")
    raise ValueError("Invalid Webull bar timestamp")


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("Invalid Webull bar value")
    return float(value)


def select_m5(
    payload: object,
    symbol: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> HistoricalBar | None:
    """Reject ambiguous or mismatched identities before validating OHLCV in M3."""
    if end - start != timedelta(minutes=5) or start != start.floor("5min"):
        raise ValueError("Expected a five-minute interval")
    groups = payload
    if isinstance(payload, dict):
        groups = [payload] if "symbol" in payload else payload.get("result")
    if isinstance(groups, list) and not groups:
        return None
    if (
        not isinstance(groups, list)
        or len(groups) != 1
        or not isinstance(groups[0], dict)
    ):
        raise ValueError("Expected a single Webull symbol group")
    group = groups[0]
    rows = group.get("result")
    if group.get("symbol") != symbol or not isinstance(rows, list):
        raise ValueError("Unexpected Webull symbol or bar container")

    matches = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid Webull bar row")
        if _timestamp(row.get("time")) != start:
            continue
        labels = [
            row[key] for key in ("trading_session", "trading_sessions") if key in row
        ]
        if (
            not labels
            or any(label != "RTH" for label in labels)
            or row.get("symbol", symbol) != symbol
        ):
            raise ValueError("Unexpected Webull bar symbol or trading session")
        matches.append(row)
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("Duplicate Webull bar interval")
    row = matches[0]
    return HistoricalBar(
        symbol,
        Bar(
            start,
            end,
            _number(row["open"]),
            _number(row["high"]),
            _number(row["low"]),
            _number(row["close"]),
            _number(row["volume"]),
        ),
    )


class WebullMarketHistory:
    def __init__(
        self,
        api: MarketHistoryAPI,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._api = api
        self._clock = clock

    def fetch(
        self,
        symbol: str,
        start: pd.Timestamp,
        end: pd.Timestamp,
        *,
        count: int,
    ) -> tuple[object, datetime]:
        try:
            response = self._api.get_batch_history_bar(
                [symbol],
                "US_STOCK",
                "M5",
                count=str(count),
                trading_sessions="RTH",
                real_time_required=True,
                start_time=start.value // 1_000_000,
                end_time=end.value // 1_000_000 - 1,
            )
        except ServerException as error:
            raise self._http_error(error.get_http_status(), self._clock()) from None
        received_at = self._clock()
        if response.status_code != 200:
            raise self._http_error(response.status_code, received_at)
        try:
            return response.json(), received_at
        except ValueError:
            raise HistoryError(BarIssue.HISTORY_INVALID, received_at) from None

    def __call__(
        self, symbol: str, start: pd.Timestamp, end: pd.Timestamp
    ) -> HistoryReply:
        payload, received_at = self.fetch(symbol, start, end, count=1)
        try:
            return HistoryReply(select_m5(payload, symbol, start, end), received_at)
        except KeyError, TypeError, ValueError, OverflowError:
            raise HistoryError(BarIssue.HISTORY_INVALID, received_at) from None

    @staticmethod
    def _http_error(status: int, received_at: datetime) -> HistoryError:
        return HistoryError(
            BarIssue.HISTORY_FAILED,
            received_at,
            retryable=status in (408, 429) or status >= 500,
        )
