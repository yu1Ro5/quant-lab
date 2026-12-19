import unittest
from concurrent.futures import Future
from datetime import timedelta
from decimal import Decimal

import pandas as pd

from quant_lab.live.observation import StrategyObservation
from quant_lab.live.signal_service import SignalService
from quant_lab.market_data.five_minute_bars import (
    BarIssue,
    BarSource,
    HistoricalBar,
    HistoryReply,
)
from quant_lab.market_data.models import Bar, MarketTrade, Session
from quant_lab.strategies.entry import Orb


class ControlledWorker:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, *args):
        future = Future()
        self.jobs.append((future, fn, args))
        return future

    def finish(self):
        future, fn, args = self.jobs[-1]
        try:
            future.set_result(fn(*args))
        except Exception as exc:
            future.set_exception(exc)


class OrbObservationTest(unittest.TestCase):
    def setUp(self):
        self.start = pd.Timestamp("2026-12-03T14:30:00Z")
        self.end = self.start + timedelta(minutes=5)
        self.now = self.start
        self.worker = ControlledWorker()
        self.reply = None
        self.error = None
        self.observation = StrategyObservation(
            "AAPL",
            Session(
                "2026-12-03", self.start, self.start + timedelta(hours=6, minutes=30)
            ),
            self.start,
            SignalService.for_flat_entry(
                Orb(5).evaluate_close,
                strategy_name="orb",
                settings={"opening_range_minutes": 5},
            ),
            self.lookup,
            self.worker.submit,
            clock=lambda: self.now,
        )

    def lookup(self, *_):
        if self.error:
            raise self.error
        return HistoryReply(self.reply, self.now)

    def poll(self, offset):
        self.now = self.end + timedelta(seconds=offset)
        return self.observation.poll()

    def bar(self, start, price):
        return HistoricalBar(
            "AAPL",
            Bar(
                start,
                start + timedelta(minutes=5),
                price,
                price,
                price,
                price,
                1,
            ),
        )

    def trade_window(self, start, price, first=0, stop=300):
        for offset in range(first, stop, 15):
            time = start + timedelta(seconds=offset)
            self.observation.add_trade(
                MarketTrade(
                    "AAPL",
                    time,
                    time,
                    Decimal(price),
                    Decimal(1),
                )
            )

    def test_stream_does_not_query_history(self):
        self.trade_window(self.start, 100)
        self.assertEqual(self.poll(5)[0].result.source, BarSource.STREAM)
        self.assertEqual(self.poll(10), ())
        self.assertEqual(self.worker.jobs, [])

    def test_first_attempt_success(self):
        self.assertEqual(self.poll(5), ())
        self.assertEqual(self.poll(9), ())
        self.assertEqual(self.worker.jobs, [])
        self.poll(10)
        self.reply = self.bar(self.start, 100)
        self.worker.finish()
        (outcome,) = self.poll(11)
        self.assertEqual(outcome.result.source, BarSource.HISTORY)
        self.assertEqual(outcome.http_received_at, self.end + timedelta(seconds=10))
        self.assertIn(BarIssue.NO_TRADES, outcome.result.issues)
        self.assertEqual(self.poll(12), ())

    def test_retry_and_receive_while_waiting_then_signal_once(self):
        self.trade_window(self.start, 100, first=30)
        self.poll(10)
        self.worker.finish()
        self.poll(11)
        self.trade_window(self.end, 103, stop=30)
        self.poll(24)
        self.assertEqual(len(self.worker.jobs), 1)
        self.poll(25)
        self.reply = self.bar(self.start, 100)
        self.worker.finish()
        self.assertEqual(self.poll(26)[0].attempts, 2)
        self.trade_window(self.end, 103, first=30)
        (outcome,) = self.poll(305)
        self.assertEqual(outcome.evaluation.status, "signal")
        self.assertEqual(outcome.result.source, BarSource.STREAM)
        self.assertEqual(self.poll(306), ())
        self.assertEqual(len(self.worker.jobs), 2)

    def test_expired_response_does_not_backfill_or_evaluate_breakout(self):
        self.trade_window(self.start, 100, first=30)
        self.poll(10)
        self.trade_window(self.end, 103)
        self.reply = self.bar(self.start, 100)
        self.now = self.end + timedelta(minutes=5)
        self.worker.finish()
        self.assertEqual(self.poll(300)[0].skip_reason, "history_deadline")
        (outcome,) = self.poll(305)
        self.assertEqual(outcome.skip_reason, "opening_range_missing")
        self.assertIsNone(outcome.evaluation)

    def test_completed_http_while_consumer_delayed_past_deadline(self):
        self.poll(10)
        self.reply = self.bar(self.start, 100)
        self.worker.finish()
        (outcome,) = self.poll(300)
        self.assertEqual(outcome.skip_reason, "history_deadline")
        self.assertIsNone(outcome.result.bar)

    def test_wrong_interval_is_rejected(self):
        self.poll(10)
        self.reply = self.bar(self.end, 100)
        self.worker.finish()
        (outcome,) = self.poll(11)
        self.assertEqual(outcome.skip_reason, "history_invalid")
        self.assertIsNone(outcome.result.bar)

    def test_temporary_http_failure_can_be_retried(self):
        self.poll(10)
        self.error = TimeoutError()
        self.worker.finish()
        self.assertEqual(self.poll(11), ())
        self.poll(26)
        self.error = None
        self.reply = self.bar(self.start, 100)
        self.worker.finish()
        self.assertEqual(self.poll(27)[0].result.source, BarSource.HISTORY)

    def test_late_inflight_reply_cannot_emit_again(self):
        self.poll(10)
        self.assertEqual(self.poll(300)[0].skip_reason, "history_deadline")
        self.reply = self.bar(self.start, 100)
        self.worker.finish()
        self.assertEqual(self.poll(301), ())
