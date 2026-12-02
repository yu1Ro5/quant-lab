from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

OPEN = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
ET = ZoneInfo("America/New_York")


def mock_sdk() -> tuple[Mock, Mock]:
    api = Mock()
    api.subscribe.return_value = SimpleNamespace(status_code=200)
    return Mock(), api


def window_ticks(
    start: datetime,
    prices: tuple[str, str, str, str],
    *,
    conflicting_open: str | None = None,
) -> Iterator[tuple[datetime, SimpleNamespace]]:
    opening, low, high, close = prices
    quotes = [(0, 6, opening)]
    if conflicting_open is not None:
        quotes.append((0, 7, conflicting_open))
    quotes.extend([(20, 26, low), (40, 46, high)])
    quotes.extend((second, second + 6, opening) for second in range(60, 281, 20))
    quotes.append((299, 303, close))

    for trade_second, receipt_second, price in quotes:
        received = start + timedelta(seconds=receipt_second)
        traded = start + timedelta(seconds=trade_second)
        yield received, SimpleNamespace(
            basic=SimpleNamespace(
                symbol="AAPL", timestamp=int(received.timestamp() * 1000)
            ),
            time=traded.astimezone(ET).strftime("%H:%M:%S"),
            price=Decimal(price),
            volume="2.5",
        )
