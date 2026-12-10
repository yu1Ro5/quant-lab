"""Check current observations used to permit new orders."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from quant_lab.live.orders.account_reconciliation import ReconciliationStatus


class TradingFault(StrEnum):
    MARKET_DATA_STALE = "market_data_stale"
    TRADE_STREAM_STALE = "trade_stream_stale"
    BROKER_UNAVAILABLE = "broker_unavailable"
    ACCOUNT_UNRECONCILED = "account_unreconciled"


@dataclass(frozen=True, kw_only=True)
class TradingHealth:
    market_seen_at: datetime | None
    trade_stream_seen_at: datetime | None
    broker_available: bool | None
    reconciliation: ReconciliationStatus | None

    def faults(
        self, *, now: datetime, market_timeout: timedelta, trade_timeout: timedelta
    ) -> tuple[TradingFault, ...]:
        """Use a transport heartbeat for trade streams, including idle accounts."""
        faults = []
        if not _fresh(self.market_seen_at, now, market_timeout):
            faults.append(TradingFault.MARKET_DATA_STALE)
        if not _fresh(self.trade_stream_seen_at, now, trade_timeout):
            faults.append(TradingFault.TRADE_STREAM_STALE)
        if self.broker_available is not True:
            faults.append(TradingFault.BROKER_UNAVAILABLE)
        if self.reconciliation is not ReconciliationStatus.MATCH:
            faults.append(TradingFault.ACCOUNT_UNRECONCILED)
        return tuple(faults)


def _fresh(seen: datetime | None, now: datetime, timeout: timedelta) -> bool:
    return (
        seen is not None
        and seen.utcoffset() is not None
        and now.utcoffset() is not None
        and timedelta(0) <= now.astimezone(UTC) - seen.astimezone(UTC) < timeout
    )
