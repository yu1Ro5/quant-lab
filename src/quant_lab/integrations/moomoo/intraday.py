"""OpenDの相場呼び出しと5分足応答の検証。"""

from __future__ import annotations

import time
from datetime import date, datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from quant_lab.market_data.data import validate_data
from quant_lab.market_data.us_equity import NY, VALUES, DailyError

from .daily import SYMBOL


class QuoteClient:
    """全APIを直列化。最大3回再試行し、権限・履歴枠不足は再試行しない。"""

    def __init__(self, ctx: Any, sdk: Any, *, pause: Any = time.sleep) -> None:
        self.ctx, self.sdk, self.pause = ctx, sdk, pause
        self.calls = 0
        self.retries = 0

    def call(self, method: str, **kwargs: Any) -> Any:
        for attempt in range(4):
            self.pause(1.1 if attempt == 0 else 5 * 2 ** (attempt - 1))
            self.calls += 1
            try:
                result = getattr(self.ctx, method)(**kwargs)
                if result[0] == self.sdk.RET_OK:
                    return result
                message = str(result[1])
            except (OSError, TimeoutError) as error:
                message = str(error)
            lower = message.lower()
            permanent = any(word in lower for word in
                            ("permission", "quota", "权限", "権限", "额度", "login", "登录"))
            transient = any(word in lower for word in (
                "frequen", "rate limit", "too many", "timeout", "timed out", "network",
                "temporar", "connection", "频", "頻", "超时", "连接"))
            if permanent or not transient or attempt == 3:
                raise DailyError(f"{method}失敗（再試行{attempt}回）: {message}")
            self.retries += 1
        raise AssertionError("unreachable")

    def history(self, start: date, end: date, *, daily: bool = False,
                sample: bool = False) -> pd.DataFrame:
        pages = []
        key = None
        seen = set()
        for _ in range(200):
            _, data, next_key = self.call(
                "request_history_kline", code=SYMBOL, start=start.isoformat(),
                end=end.isoformat(), ktype=self.sdk.KLType.K_DAY if daily else self.sdk.KLType.K_5M,
                autype=self.sdk.AuType.NONE, extended_time=False,
                max_count=1000, page_req_key=key)
            pages.append(data)
            if next_key is None or sample:
                return pd.concat(pages, ignore_index=True)
            if next_key in seen:
                raise DailyError("ページキー循環")
            seen.add(next_key)
            key = next_key
        raise DailyError("ページ数が上限200を超えました")


def completed_sessions(calendar: list[dict[str, str]], end: date,
                       now: datetime | None = None) -> list[dict[str, str]]:
    current = (now or datetime.now(timezone.utc)).astimezone(NY)
    sessions = []
    for entry in calendar:
        day = date.fromisoformat(entry["time"])
        if entry["trade_date_type"] not in ("WHOLE", "MORNING"):
            raise DailyError(f"未対応の立会種別: {entry}")
        closing = pd.Timestamp(f"{day} {'13:00' if entry['trade_date_type'] == 'MORNING' else '16:00'}",
                               tz=NY)
        # 引け直後の配信遅延も避けるため、終了から15分待つ。
        if day <= end and closing + pd.Timedelta(minutes=15) <= current:
            sessions.append(entry)
    return sorted(sessions, key=lambda item: item["time"])


def assess(raw: pd.DataFrame, sessions: list[dict[str, str]]) -> tuple[pd.DataFrame, dict[str, Any]]:
    """終了ラベルの仮説で検証。欠落は警告として列挙し、一切補間しない。"""
    if raw.empty or not {"time_key", *VALUES}.issubset(raw.columns):
        raise DailyError("空データまたは必須列不足")
    if "code" in raw and not raw.code.eq(SYMBOL).all():
        raise DailyError("銘柄不一致")
    eastern = pd.to_datetime(raw.time_key, errors="raise")
    if eastern.dt.tz is not None:
        raise DailyError("SDK time_keyはnaiveな米国東部時間を想定しています")
    eastern = eastern.dt.tz_localize(NY, ambiguous="raise", nonexistent="raise")
    data = raw[VALUES].copy()
    data["datetime"] = eastern.dt.tz_convert("UTC")
    data = validate_data(data)
    data["datetime_et"] = data.datetime.dt.tz_convert(NY)
    data["date"] = data.datetime_et.dt.strftime("%Y-%m-%d")
    data["interval_start_utc"] = data.datetime - pd.Timedelta(minutes=5)
    expected: dict[str, pd.DatetimeIndex] = {}
    for item in sessions:
        day = item["time"]
        close = "13:00" if item["trade_date_type"] == "MORNING" else "16:00"
        expected[day] = pd.date_range(day + " 09:35", day + " " + close, freq="5min", tz=NY)
    if not set(data.date).issubset(expected):
        raise DailyError("カレンダーに存在しない取引日の足があります")
    details: list[dict[str, Any]] = []
    for day, grid in sorted(expected.items()):
        observed = pd.DatetimeIndex(data.loc[data.date == day, "datetime_et"])
        extra = observed.difference(grid)
        if len(extra):
            raise DailyError(f"立会時間外・5分グリッド外（終了ラベル仮説）: {extra.tolist()[:5]}")
        missing = grid.difference(observed)
        details.append(dict(date=day, expected=len(grid), actual=len(observed),
                            missing=[stamp.isoformat() for stamp in missing],
                            complete=not len(missing)))
    missing_count = sum(len(item["missing"]) for item in details)
    quality = dict(status="needs_review" if missing_count else "passed",
                   expected_bars=sum(len(grid) for grid in expected.values()),
                   actual_bars=len(data), missing_bars=missing_count,
                   gap_cause="halt_or_provider_gap_unconfirmed", sessions=details,
                   zero_volume_bars=int(data.volume.eq(0).sum()),
                   fractional_volume_bars=int(np.not_equal(data.volume, np.floor(data.volume)).sum()),
                   duplicates=0, missing_ohlcv=0, outside_session=0,
                   source_sorted=bool(eastern.is_monotonic_increasing))
    return data[["datetime", "datetime_et", "interval_start_utc", "date", *VALUES]], quality
