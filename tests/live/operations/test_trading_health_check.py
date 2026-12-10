from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import TestCase

from quant_lab.live.operations.trading_health_check import TradingFault, TradingHealth
from quant_lab.live.orders.account_reconciliation import ReconciliationStatus

NOW = datetime(2026, 12, 9, 15, tzinfo=UTC)
TIMEOUT = timedelta(seconds=15)
HEALTHY = TradingHealth(
    market_seen_at=NOW,
    trade_stream_seen_at=NOW,
    broker_available=True,
    reconciliation=ReconciliationStatus.MATCH,
)


class TradingHealthTests(TestCase):
    def test_healthy_and_unhealthy_observations(self) -> None:
        healthy = HEALTHY.faults(now=NOW, market_timeout=TIMEOUT, trade_timeout=TIMEOUT)
        unhealthy = replace(
            HEALTHY,
            market_seen_at=None,
            trade_stream_seen_at=NOW - TIMEOUT,
            broker_available=None,
            reconciliation=ReconciliationStatus.MISMATCH,
        ).faults(now=NOW, market_timeout=TIMEOUT, trade_timeout=TIMEOUT)
        self.assertEqual(healthy, ())
        self.assertEqual(unhealthy, tuple(TradingFault))

    def test_future_and_naive_observations_are_faults(self) -> None:
        faults = replace(
            HEALTHY,
            market_seen_at=NOW + TIMEOUT,
            trade_stream_seen_at=NOW.replace(tzinfo=None),
        ).faults(now=NOW, market_timeout=TIMEOUT, trade_timeout=TIMEOUT)
        self.assertEqual(
            faults, (TradingFault.MARKET_DATA_STALE, TradingFault.TRADE_STREAM_STALE)
        )
