import unittest
from unittest.mock import Mock

import pandas as pd

from quant_lab.integrations.webull.market_history import WebullMarketHistory
from quant_lab.market_data.five_minute_bars import (
    BarIssue,
    BarResult,
    HistoryError,
    complete_from_history,
)


class MarketHistoryTest(unittest.TestCase):
    def setUp(self):
        self.start = pd.Timestamp("2026-12-03T14:30:00Z")
        self.end = self.start + pd.Timedelta(minutes=5)
        self.received = self.end + pd.Timedelta(seconds=11)
        self.api = Mock()
        self.response = self.api.get_batch_history_bar.return_value
        self.response.status_code = 200
        self.row = {
            "time": "2026-12-03T09:30:00-0500",
            "trading_session": "RTH",
            "open": "10",
            "high": "12",
            "low": "9",
            "close": "11",
            "volume": "100",
        }
        self.group = {"symbol": "AAPL", "result": [self.row]}
        self.response.json.return_value = [self.group]
        self.lookup = WebullMarketHistory(self.api, clock=lambda: self.received)

    def get(self):
        return self.lookup("AAPL", self.start, self.end)

    def test_request_bounds_and_utc_normalization(self):
        reply = self.get()
        self.api.get_batch_history_bar.assert_called_once_with(
            ["AAPL"],
            "US_STOCK",
            "M5",
            count="1",
            trading_sessions="RTH",
            real_time_required=True,
            start_time=1796308200000,
            end_time=1796308499999,
        )
        self.assertEqual(reply.received_at, self.received)
        bar = reply.candidate.bar
        self.assertEqual((bar.start, bar.end), (self.start, self.end))
        self.assertEqual(
            (bar.open, bar.high, bar.low, bar.close, bar.volume), (10, 12, 9, 11, 100)
        )

    def test_unrelated_interval_is_unavailable(self):
        self.row["time"] = self.end.value // 1_000_000
        self.assertIsNone(self.get().candidate)

    def test_wrong_session_symbol_or_duplicate_is_invalid(self):
        for symbol, session, row_count in [
            ("AAPL", "PRE", 1),
            ("MSFT", "RTH", 1),
            ("AAPL", "RTH", 2),
        ]:
            with self.subTest(symbol=symbol, session=session, row_count=row_count):
                self.group["symbol"] = symbol
                self.row["trading_session"] = session
                self.group["result"] = [self.row] * row_count
                with self.assertRaises(HistoryError) as exc:
                    self.get()
                self.assertEqual(exc.exception.issue, BarIssue.HISTORY_INVALID)

    def test_m3_rejects_nonfinite_and_inconsistent_ohlcv(self):
        pending = BarResult("AAPL", self.start, self.end, None, None, ())
        for field, value in [("volume", "nan"), ("high", "9"), ("low", "-1")]:
            with self.subTest(field=field):
                old, self.row[field] = self.row[field], value
                result = complete_from_history(pending, self.get().candidate)
                self.row[field] = old
                self.assertIsNone(result.bar)
                self.assertEqual(result.issues, (BarIssue.HISTORY_INVALID,))

    def test_auth_failure_is_terminal_and_service_errors_are_retryable(self):
        for status, retryable in [(401, False), (403, False), (429, True), (503, True)]:
            with self.subTest(status=status):
                self.response.status_code = status
                with self.assertRaises(HistoryError) as exc:
                    self.get()
                self.assertEqual(exc.exception.issue, BarIssue.HISTORY_FAILED)
                self.assertEqual(exc.exception.retryable, retryable)
