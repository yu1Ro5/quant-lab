import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from quant_lab.market_data.five_minute_bars import BarIssue, BarSource, TradeDisposition
from quant_lab.market_data.five_minute_replay import replay_five_minute_bars
from quant_lab.market_data.models import MarketTrade


class FiveMinuteReplayTests(unittest.TestCase):
    opened = datetime(2026, 11, 27, 14, 30, tzinfo=UTC)  # shortened session

    def receipt(self, second, price, arrival=None, reason=TradeDisposition.ACCEPTED):
        trade = MarketTrade(
            "AAPL",
            self.opened + timedelta(seconds=second),
            self.opened + timedelta(seconds=second if arrival is None else arrival),
            Decimal(price),
            Decimal("1.25"),
        )
        return "unused", trade, reason

    def replay(self, *rows):
        return replay_five_minute_bars("AAPL", self.opened.date(), iter(rows))

    def middle(self):
        return [self.receipt(i, 101) for i in range(20, 300, 20)]

    def test_trade_second_precedes_receipt_order_and_duplicates_count(self):
        intervals = self.replay(
            self.receipt(-1, 1, reason=TradeDisposition.OUTSIDE_SESSION),
            self.receipt(1, 105),
            self.receipt(0, 103, 2),
            self.receipt(0, 100, 2),
            *self.middle(),
            self.receipt(299, 99),
            self.receipt(300, 500),
            self.receipt(299, 102, 304),
            self.receipt(299, 102, 304),
            self.receipt(298, 110, 304),
        )
        self.assertEqual(len(intervals), 42)
        first = intervals[0]
        self.assertIsNone(first.strict.bar)
        self.assertIsNone(first.strict.source)
        self.assertCountEqual(
            first.strict.issues, (BarIssue.AMBIGUOUS_OPEN, BarIssue.AMBIGUOUS_CLOSE)
        )
        estimate = first.estimate
        self.assertEqual((estimate.open, estimate.close), (103, 102))
        self.assertEqual((estimate.high, estimate.low), (110, 99))
        self.assertEqual(first.trade_count, 21)
        self.assertEqual(estimate.volume, Decimal("26.25"))
        self.assertEqual(intervals[1].trade_count, 1)
        self.assertIsNone(intervals[1].estimate)
        self.assertIn(BarIssue.NO_TRADES, intervals[2].strict.issues)
        self.assertIsNone(intervals[2].estimate)

    def test_only_ambiguous_edges_are_estimated(self):
        for opening, closing, issues in (
            (100, 100, ()),
            (103, 100, (BarIssue.AMBIGUOUS_OPEN,)),
            (100, 104, (BarIssue.AMBIGUOUS_CLOSE,)),
        ):
            with self.subTest(issues=issues):
                first = self.replay(
                    self.receipt(0, opening),
                    self.receipt(0, 100),
                    *self.middle(),
                    self.receipt(299, 100),
                    self.receipt(299, closing),
                )[0]
                self.assertEqual(first.strict.issues, issues)
                if issues:
                    self.assertIsNone(first.strict.bar)
                    self.assertEqual(
                        (first.estimate.open, first.estimate.close), (opening, closing)
                    )
                else:
                    self.assertEqual(first.strict.source, BarSource.STREAM)
                    self.assertIsNone(first.estimate)

    def test_other_issues_block_estimation(self):
        for issue, rows in (
            (BarIssue.STALLED, [self.receipt(0, 100), self.receipt(0, 102)]),
            (
                BarIssue.PARTIAL_START,
                [
                    self.receipt(1, 100),
                    self.receipt(1, 102),
                    *self.middle(),
                    self.receipt(299, 100),
                ],
            ),
            (
                BarIssue.LATE_TRADE,
                [
                    self.receipt(0, 100),
                    self.receipt(0, 102),
                    *self.middle(),
                    self.receipt(299, 100),
                    self.receipt(299, 90, 305, TradeDisposition.LATE),
                ],
            ),
        ):
            with self.subTest(issue=issue):
                first = self.replay(*rows)[0]
                self.assertIn(issue, first.strict.issues)
                self.assertIn(BarIssue.AMBIGUOUS_OPEN, first.strict.issues)
                self.assertIsNone(first.strict.bar)
                self.assertIsNone(first.estimate)

    def test_disposition_mismatch_or_empty_recording_fails(self):
        with self.assertRaises(ValueError):
            self.replay(self.receipt(0, 100, reason=TradeDisposition.OUTSIDE_SESSION))
        with self.assertRaises(ValueError):
            self.replay()
