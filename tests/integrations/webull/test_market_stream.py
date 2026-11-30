import unittest
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from quant_lab.integrations.webull.market_stream import MarketStream, StreamStatus
from quant_lab.integrations.webull.market_subscription import (
    MarketSubscriptionHTTPError,
)


@dataclass
class BasicResult:
    symbol: str = "AAPL"
    timestamp: int | None = 1796049000123


@dataclass
class TickResult:
    basic: BasicResult = field(default_factory=BasicResult)
    time: str = "09:30:00"
    price: Decimal | None = Decimal("150.125")
    volume: str | None = "7.5"


class MarketStreamTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.api = Mock()
        self.api.subscribe.return_value = SimpleNamespace(status_code=200)
        self.api_client = object()
        self.api_factory = Mock(return_value=self.api)
        self.received_at = datetime(2026, 11, 30, 14, 30, 1, tzinfo=UTC)
        self.on_trade = Mock()
        self.monotonic = Mock(return_value=100.0)
        self.stream = MarketStream(
            self.client,
            self.api_factory,
            ["AAPL", "MSFT"],
            self.on_trade,
            monotonic=self.monotonic,
            utc_now=lambda: self.received_at,
        )

    def connect(self):
        self.client.on_connect_success(self.client, self.api_client, "session-id")

    def message(self, tick, topic="tick"):
        self.client.on_quotes_message(self.client, topic, tick)

    def test_connect_registers_tick_and_emits_normalized_trade(self):
        self.assertEqual(self.stream.status("AAPL"), StreamStatus.WAITING_FOR_REGISTRATION)
        self.connect()
        self.api_factory.assert_called_once_with(self.api_client)
        self.api.subscribe.assert_called_once_with(
            "session-id", ["AAPL", "MSFT"], "US_STOCK", ["TICK"], depth=None
        )
        self.message(TickResult())
        self.on_trade.assert_called_once()
        trade = self.on_trade.call_args.args[0]
        self.assertEqual(trade.symbol, "AAPL")
        self.assertEqual(trade.data_type, "TICK")
        self.assertEqual(trade.trade_time, datetime(2026, 11, 30, 14, 30, 0, tzinfo=UTC))
        self.assertEqual(trade.received_at, self.received_at)
        self.assertEqual(trade.price_usd, Decimal("150.125"))
        self.assertEqual(trade.quantity_shares, Decimal("7.5"))

    def test_trade_time_stays_in_its_interval_when_sdk_timestamp_crosses_boundary(self):
        self.connect()
        for anchor in (
            datetime(2026, 1, 5, 18, 15, 0, 23000, tzinfo=UTC),
            datetime(2026, 7, 1, 17, 15, 0, 23000, tzinfo=UTC),
        ):
            with self.subTest(anchor=anchor):
                self.message(TickResult(
                    basic=BasicResult(timestamp=int(anchor.timestamp() * 1000)),
                    time="13:14:59",
                ))
                trade = self.on_trade.call_args.args[0]
                self.assertEqual(trade.trade_time, anchor.replace(minute=14, second=59, microsecond=0))

    def test_registration_failure_does_not_arm_timeout_or_deliver_ticks(self):
        self.api.subscribe.return_value.status_code = 401
        with self.assertRaises(MarketSubscriptionHTTPError):
            self.connect()
        self.monotonic.return_value = 999.0
        self.message(TickResult())
        self.on_trade.assert_not_called()
        self.assertEqual(self.stream.status("AAPL"), StreamStatus.WAITING_FOR_REGISTRATION)

    def test_timeout_begins_with_registration_and_resets_per_symbol(self):
        self.monotonic.return_value = 200.0
        self.connect()
        self.monotonic.return_value = 229.9
        self.assertEqual(self.stream.status("AAPL"), StreamStatus.RECEIVING)
        self.message(TickResult())
        self.monotonic.return_value = 230.0
        self.assertEqual(self.stream.status("MSFT"), StreamStatus.STALLED)
        self.assertEqual(self.stream.status("AAPL"), StreamStatus.RECEIVING)
        self.monotonic.return_value = 260.0
        self.assertEqual(self.stream.status("AAPL"), StreamStatus.STALLED)
        self.message(TickResult())
        self.assertEqual(self.stream.status("AAPL"), StreamStatus.RECEIVING)

    def test_invalid_ticks_and_other_topics_do_not_reset_timeout(self):
        self.connect()
        self.monotonic.return_value = 130.0
        for tick in (
            object(),
            TickResult(basic=BasicResult("")),
            TickResult(basic=BasicResult("NVDA")),
            TickResult(time=""),
            TickResult(time="09:60:00"),
            TickResult(basic=BasicResult(timestamp=None)),
            TickResult(basic=BasicResult(timestamp=1796049000)),
            TickResult(
                basic=BasicResult(timestamp=1793514600000),
                time="01:30:00",
            ),
            TickResult(time="1796049000"),
            TickResult(time="1796049000123000"),
            TickResult(price=None),
            TickResult(price=Decimal("NaN")),
            TickResult(price=Decimal("Infinity")),
            TickResult(price=Decimal("-1")),
            TickResult(volume=None),
            TickResult(volume="0"),
            TickResult(volume="NaN"),
            TickResult(volume="bad"),
        ):
            with self.subTest(tick=tick):
                self.message(tick)
        for topic in ("notice", "echo", "quote", "snapshot", "event-tick"):
            self.message(TickResult(), topic)
        self.on_trade.assert_not_called()
        self.assertEqual(self.stream.status("AAPL"), StreamStatus.STALLED)

    def test_disconnect_overrides_timeout_and_ends_the_session(self):
        self.connect()
        self.monotonic.return_value = 140.0
        self.assertEqual(self.stream.status("AAPL"), StreamStatus.STALLED)
        self.client.on_disconnect(self.client, None, 7)
        self.message(TickResult())
        self.connect()
        self.on_trade.assert_not_called()
        self.api.subscribe.assert_called_once()
        self.assertEqual(self.stream.status("AAPL"), StreamStatus.DISCONNECTED)
