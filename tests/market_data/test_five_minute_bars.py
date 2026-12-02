import unittest
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd

from quant_lab.integrations.webull.market_stream import (
    MarketStream,
    MarketTrade,
    StreamStatus,
)
from quant_lab.market_data.five_minute_bars import (
    BarIssue,
    BarResult,
    BarSource,
    FiveMinuteBars,
    HistoricalBar,
    TradeDisposition,
)
from quant_lab.market_data.models import Bar


class FiveMinuteBarsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.open = datetime(2026, 7, 6, 13, 30, tzinfo=UTC)
        self.now = self.open
        self.bars = self.build()

    def at(self, seconds: int) -> datetime:
        return self.open + timedelta(seconds=seconds)

    def build(
        self, *, start: int = 0, history: Mock | None = None, stall: int = 30
    ) -> FiveMinuteBars:
        return FiveMinuteBars(
            "AAPL", self.open.date(), self.at(start),
            clock=lambda: self.now,
            stall_after=timedelta(seconds=stall), history=history,
        )

    def trade(
        self, second: int, *, arrival: int | None = None, price: str = "100",
        size: str = "2", symbol: str = "AAPL",
    ) -> TradeDisposition:
        self.now = self.at(second if arrival is None else arrival)
        return self.bars.add_trade(MarketTrade(
            symbol, self.at(second), self.now, Decimal(price), Decimal(size)
        ))

    def poll(self, seconds: int) -> tuple[BarResult, ...]:
        self.now = self.at(seconds)
        return self.bars.finalize()

    def test_boundary_grace_order_and_late_after_finalization(self) -> None:
        self.bars = self.build(stall=600)
        self.assertEqual(self.trade(20, price="105"), TradeDisposition.ACCEPTED)
        self.trade(1, arrival=21, price="101")
        self.trade(300, price="200")
        self.assertEqual(self.poll(304), ())
        self.trade(299, arrival=304, price="99")
        first, = self.poll(305)
        self.assertEqual(first.source, BarSource.STREAM)
        self.assertEqual(first.bar, Bar(
            pd.Timestamp(self.at(0)), pd.Timestamp(self.at(300)), 101, 105, 99, 99, 6
        ))
        self.assertEqual(self.trade(299, arrival=306), TradeDisposition.LATE)
        second, = self.poll(605)
        self.assertEqual(second.bar, Bar(
            pd.Timestamp(self.at(300)), pd.Timestamp(self.at(600)), 200, 200, 200, 200, 2
        ))

    def test_same_second_quantities_are_counted_including_identical_payloads(self) -> None:
        self.bars = self.build(stall=600)
        self.trade(1)
        self.trade(2, price="101")
        self.trade(2, price="102", size="4")
        self.trade(2, price="102", size="4")
        self.trade(3)
        result, = self.poll(305)
        self.assertEqual(result.bar, Bar(
            pd.Timestamp(self.at(0)), pd.Timestamp(self.at(300)), 100, 102, 100, 100, 14
        ))

    def test_same_second_order_can_make_both_edges_ambiguous(self) -> None:
        self.bars = self.build(stall=600)
        self.trade(1)
        self.trade(1, price="101")
        result, = self.poll(305)
        self.assertIsNone(result.bar)
        self.assertIn(BarIssue.AMBIGUOUS_OPEN, result.issues)
        self.assertIn(BarIssue.AMBIGUOUS_CLOSE, result.issues)

    def test_mid_interval_start_and_silence_that_ended_before_poll(self) -> None:
        self.bars = self.build(start=10)
        self.trade(11)
        self.trade(290)
        self.trade(300)
        result, = self.poll(305)
        self.assertIsNone(result.bar)
        self.assertIn(BarIssue.PARTIAL_START, result.issues)
        self.assertIn(BarIssue.STALLED, result.issues)

    def test_stall_recovery_does_not_taint_the_next_fully_covered_interval(self) -> None:
        self.trade(1)
        for offset in range(280, 606, 20):
            self.trade(offset)
        first, second = self.poll(605)
        self.assertIsNone(first.bar)
        self.assertIn(BarIssue.STALLED, first.issues)
        self.assertEqual(second.source, BarSource.STREAM)
        self.assertEqual(second.issues, ())

    def test_disconnection_during_grace_and_empty_interval(self) -> None:
        self.bars = self.build(stall=600)
        self.trade(299)
        self.now = self.at(301)
        self.bars.disconnect()
        self.assertEqual(self.trade(302), TradeDisposition.DISCONNECTED)
        first, second = self.poll(605)
        self.assertIsNone(first.bar)
        self.assertIn(BarIssue.DISCONNECTED, first.issues)
        self.assertIsNone(second.bar)
        self.assertIn(BarIssue.NO_TRADES, second.issues)

    def test_deadline_late_trade_before_poll_taints_interval(self) -> None:
        self.bars = self.build(stall=600)
        self.trade(299)
        self.assertEqual(self.trade(299, arrival=305), TradeDisposition.LATE)
        result, = self.poll(305)
        self.assertIsNone(result.bar)
        self.assertIn(BarIssue.LATE_TRADE, result.issues)

    def test_history_provenance_and_rejection(self) -> None:
        start, end = map(pd.Timestamp, (self.at(0), self.at(300)))
        bar = Bar(start, end, 100, 102, 99, 101, 30)
        for candidate, issue in (
            (HistoricalBar("AAPL", bar), None),
            (HistoricalBar("MSFT", bar), BarIssue.HISTORY_INVALID),
            (HistoricalBar("AAPL", Bar(end, end, 100, 102, 99, 101, 30)),
             BarIssue.HISTORY_INVALID),
            (None, BarIssue.HISTORY_UNAVAILABLE),
            (TimeoutError(), BarIssue.HISTORY_FAILED),
        ):
            with self.subTest(candidate=candidate):
                history = Mock(side_effect=candidate) if isinstance(candidate, Exception) else Mock(
                    return_value=candidate
                )
                self.bars = self.build(history=history)
                self.assertEqual(self.poll(304), ())
                history.assert_not_called()
                result, = self.poll(305)
                history.assert_called_once_with("AAPL", start, end)
                self.assertIn(BarIssue.NO_TRADES, result.issues)
                if issue is None:
                    self.assertEqual((result.bar, result.source), (bar, BarSource.HISTORY))
                else:
                    self.assertIsNone(result.bar)
                    self.assertIn(issue, result.issues)
                self.assertEqual(self.poll(305), ())

    def test_market_stream_normalizes_across_boundary_before_aggregation(self) -> None:
        self.bars = self.build(stall=600)
        client = Mock()
        api = Mock()
        api.subscribe.return_value = SimpleNamespace(status_code=200)
        received: list[TradeDisposition] = []

        def on_trade(trade: MarketTrade) -> None:
            received.append(self.bars.add_trade(trade))

        stream = MarketStream(client, lambda _: api, ["AAPL"], on_trade, utc_now=lambda: self.now)
        client.on_connect_success(client, object(), "session-id")
        self.now = self.at(300)
        payload = SimpleNamespace(
            basic=SimpleNamespace(symbol="AAPL", timestamp=int(self.now.timestamp() * 1000)),
            time="09:34:59", price=Decimal("100.25"), volume="2",
        )
        client.on_quotes_message(client, "tick", payload)
        self.assertEqual(received, [TradeDisposition.ACCEPTED])
        result, = self.poll(305)
        self.assertEqual(result.bar, Bar(
            pd.Timestamp(self.at(0)), pd.Timestamp(self.at(300)),
            100.25, 100.25, 100.25, 100.25, 2,
        ))
        client.on_disconnect(client, object(), 1)
        if stream.status("AAPL") is StreamStatus.DISCONNECTED:
            self.bars.disconnect()
        result, = self.poll(605)
        self.assertIn(BarIssue.DISCONNECTED, result.issues)

    def test_winter_short_session_and_holiday(self) -> None:
        self.open = datetime(2026, 11, 27, 14, 30, tzinfo=UTC)
        self.now = self.open
        self.bars = self.build(stall=20_000)
        last_start = 41 * 300
        self.assertEqual(self.trade(last_start), TradeDisposition.ACCEPTED)
        self.assertEqual(self.trade(42 * 300), TradeDisposition.OUTSIDE_SESSION)
        results = self.poll(42 * 300 + 5)
        self.assertEqual(len(results), 42)
        self.assertIsNotNone(results[-1].bar)
        holiday = FiveMinuteBars("AAPL", date(2026, 11, 26), self.open, clock=lambda: self.now)
        self.assertEqual(holiday.finalize(), ())
