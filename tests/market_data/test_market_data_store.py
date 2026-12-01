import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd

from quant_lab.integrations.webull.market_stream import MarketStream
from quant_lab.market_data.five_minute_bars import (
    BarIssue,
    BarResult,
    BarSource,
    FiveMinuteBars,
    HistoricalBar,
    TradeDisposition,
)
from quant_lab.market_data.market_data_store import MarketDataStore
from quant_lab.market_data.models import Bar, MarketTrade
from tests.integrations.webull.test_market_stream import TickResult


class MarketDataStoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "store"
        self.start = pd.Timestamp("2026-11-30T14:30Z")
        self.end = self.start + pd.Timedelta(minutes=5)
        self.trade = MarketTrade(
            "AAPL",
            self.start.to_pydatetime(),
            datetime(2026, 11, 30, 14, 30, 1, 123456, UTC),
            Decimal("123.12345678901234567890"),
            Decimal("0.000000010"),
        )
        self.result = BarResult(
            "AAPL",
            self.start,
            self.end,
            Bar(self.start, self.end, 1.0, 2.0, 1.0, 2.0, 3.0),
            BarSource.HISTORY,
            (BarIssue.STALLED,),
        )

    def test_receipt_roundtrip(self):
        with closing(MarketDataStore(self.path)) as store:
            for key in ("b", "a", "a"):
                store.save_trade(key, self.trade, None)
            with self.assertRaises(ValueError):
                store.save_trade("b", self.trade, TradeDisposition.ACCEPTED)
        with closing(MarketDataStore(self.path)) as store:
            rows = list(store.trades())
            self.assertEqual(rows, [(key, self.trade, None) for key in ("b", "a")])
            self.assertEqual(str(rows[0][1].price_usd), str(self.trade.price_usd))
            self.assertEqual(
                str(rows[0][1].quantity_shares), str(self.trade.quantity_shares)
            )

    def test_failure_and_conflicting_writer(self):
        with (
            closing(MarketDataStore(self.path)) as store,
            closing(sqlite3.connect(self.path)) as injector,
        ):
            injector.execute(
                "CREATE TRIGGER fault AFTER INSERT ON bars BEGIN SELECT RAISE(ABORT,'fault'); END"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                store.save_bar(self.result)
            self.assertEqual(list(store.bars()), [])
            injector.execute("DROP TRIGGER fault")
            store.save_bar(self.result)
            with closing(MarketDataStore(self.path)) as other:
                other.save_bar(self.result)
                with self.assertRaises(ValueError):
                    other.save_bar(replace(self.result, issues=()))
                self.assertEqual(list(other.bars()), [self.result])

    def test_mock_stream_to_reopened_store(self):
        client = Mock()
        api = Mock()
        api.subscribe.return_value = SimpleNamespace(status_code=200)
        now = self.end + timedelta(minutes=10, seconds=5)

        def history(symbol, start, end):
            if start == self.end:
                return HistoricalBar(symbol, Bar(start, end, 2.0, 3.0, 1.0, 2.0, 10.0))
            return None

        bars = FiveMinuteBars(
            "AAPL",
            self.start.date(),
            self.start,
            clock=lambda: now,
            stall_after=timedelta(hours=1),
            history=history,
        )
        normalized = []
        with closing(MarketDataStore(self.path)) as store:

            def consume(trade):
                normalized.append(trade)
                store.save_trade(str(len(normalized)), trade, bars.add_trade(trade))

            MarketStream(
                client,
                lambda _: api,
                ["AAPL"],
                consume,
                utc_now=lambda: self.trade.received_at,
            )
            client.on_connect_success(client, object(), "session")
            for tick in [
                TickResult(),
                TickResult(),
                TickResult(time="09:29:59"),
                object(),
            ]:
                client.on_quotes_message(client, "tick", tick)
            results = bars.finalize()
            for result in results:
                store.save_bar(result)
        with closing(MarketDataStore(self.path)) as store:
            self.assertEqual(len(normalized), 3)
            self.assertEqual(
                list(store.trades()),
                [
                    (str(i), trade, reason)
                    for i, (trade, reason) in enumerate(
                        zip(
                            normalized,
                            [
                                TradeDisposition.ACCEPTED,
                                TradeDisposition.ACCEPTED,
                                TradeDisposition.OUTSIDE_SESSION,
                            ],
                            strict=True,
                        ),
                        1,
                    )
                ],
            )
            self.assertIsNone(results[2].bar)
            end2 = self.end + timedelta(minutes=5)
            self.assertEqual(
                list(store.bars()),
                [
                    BarResult(
                        "AAPL",
                        self.start,
                        self.end,
                        Bar(
                            self.start,
                            self.end,
                            150.125,
                            150.125,
                            150.125,
                            150.125,
                            15.0,
                        ),
                        BarSource.STREAM,
                        (),
                    ),
                    BarResult(
                        "AAPL",
                        self.end,
                        end2,
                        Bar(self.end, end2, 2.0, 3.0, 1.0, 2.0, 10.0),
                        BarSource.HISTORY,
                        (BarIssue.NO_TRADES,),
                    ),
                ],
            )
