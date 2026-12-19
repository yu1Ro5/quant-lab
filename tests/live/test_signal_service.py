from dataclasses import replace
from datetime import date, timedelta
from unittest import TestCase
from unittest.mock import Mock

import pandas as pd

from quant_lab.live.signal_service import EvaluationStatus, PositionState, SignalService
from quant_lab.market_data.five_minute_bars import (
    BarIssue,
    BarResult,
    BarSource,
    FiveMinuteBars,
    HistoricalBar,
)
from quant_lab.market_data.models import Bar, Session
from quant_lab.strategies.entry import Orb

OPEN = pd.Timestamp("2026-12-01T14:30:00Z")
SESSION = Session("2026-12-01", OPEN, OPEN + pd.Timedelta(hours=6, minutes=30))
OPENING = Bar(OPEN, OPEN + pd.Timedelta(minutes=5), 100, 102, 99, 101, 20)
BREAKOUT = Bar(
    OPENING.end, OPENING.end + pd.Timedelta(minutes=5), 101, 104, 100, 103, 25
)
PREVIOUS = BarResult("AAPL", OPENING.start, OPENING.end, OPENING, BarSource.STREAM, ())
CURRENT = BarResult(
    "AAPL", BREAKOUT.start, BREAKOUT.end, BREAKOUT, BarSource.STREAM, ()
)
NOW = BREAKOUT.end + pd.Timedelta(seconds=5)


class SignalServiceTests(TestCase):
    def setUp(self) -> None:
        self.orb = SignalService.for_flat_entry(
            Orb(5).evaluate_close,
            strategy_name="orb",
            settings={"opening_range_minutes": 5},
        )
        self.strategy = Mock(return_value=None)
        self.service = SignalService(self.strategy, strategy_name="test", settings={})

    def test_fresh_stream_records_buy_and_evidence(self) -> None:
        result = self.orb.evaluate(
            CURRENT, SESSION, PositionState.FLAT, NOW, (PREVIOUS,)
        )
        self.assertEqual(result.status, EvaluationStatus.SIGNAL)
        signal = result.signal
        assert signal is not None
        self.assertEqual(signal.symbol, "AAPL")
        self.assertEqual(signal.direction, "BUY")
        self.assertEqual(signal.strategy_name, "orb")
        self.assertEqual(dict(signal.strategy_settings), {"opening_range_minutes": 5})
        self.assertEqual(signal.evaluated_at, NOW)
        self.assertEqual(signal.input_bar, CURRENT)
        self.assertEqual(signal.history, (PREVIOUS, CURRENT))
        self.assertEqual(signal.position, PositionState.FLAT)
        self.assertEqual(signal.session, SESSION)
        self.assertEqual(signal.max_age, timedelta(minutes=5))
        self.assertEqual(dict(signal.reasons), {"orb_high": 102, "orb_low": 99})
        self.assertEqual(
            signal.signal_id,
            "df30520c8d7b69e98232176f3d5e5b8150c9e614075e29d90ea862a48c86535d",
        )

    def test_pending_stale_and_future_do_not_call_strategy(self) -> None:
        pending = replace(CURRENT, bar=None, source=None, issues=(BarIssue.NO_TRADES,))
        for bar, now, status in (
            (pending, NOW, EvaluationStatus.PENDING),
            (CURRENT, CURRENT.end + pd.Timedelta(minutes=6), EvaluationStatus.STALE),
            (
                CURRENT,
                CURRENT.end - pd.Timedelta(nanoseconds=1),
                EvaluationStatus.FUTURE,
            ),
        ):
            with self.subTest(status=status):
                result = self.service.evaluate(bar, SESSION, PositionState.FLAT, now)
                self.assertEqual(result.status, status)
                self.assertEqual(result.input_bar, bar)
                self.assertIsNone(result.signal)
        self.strategy.assert_not_called()

    def test_fresh_history_fallback_preserves_stream_issues(self) -> None:
        def history(symbol, start, end):
            if (symbol, start, end) == ("AAPL", BREAKOUT.start, BREAKOUT.end):
                return HistoricalBar(symbol, BREAKOUT)
            return None

        bars = FiveMinuteBars(
            "AAPL", date(2026, 12, 1), OPEN, clock=lambda: NOW, history=history
        )
        _, fallback = bars.finalize()
        self.assertEqual(fallback.source, BarSource.HISTORY)
        signal = self.orb.evaluate(
            fallback, SESSION, PositionState.FLAT, NOW, (PREVIOUS,)
        ).signal
        assert signal is not None
        self.assertEqual(signal.input_bar, fallback)
        self.assertEqual(
            signal.input_bar.issues, (BarIssue.NO_TRADES, BarIssue.STALLED)
        )
        streamed = self.orb.evaluate(
            CURRENT, SESSION, PositionState.FLAT, NOW, (PREVIOUS,)
        ).signal
        assert streamed is not None
        self.assertEqual(signal.signal_id, streamed.signal_id)
        self.assertEqual(dict(signal.reasons), {"orb_high": 102, "orb_low": 99})
        result = self.service.evaluate(
            fallback,
            SESSION,
            PositionState.FLAT,
            fallback.end + pd.Timedelta(minutes=5),
        )
        self.assertEqual(result.status, EvaluationStatus.STALE)
        self.strategy.assert_not_called()

    def test_position_and_closed_history_are_forwarded(self) -> None:
        unavailable = replace(PREVIOUS, bar=None, source=None)
        for position in PositionState:
            with self.subTest(position=position):
                self.service.evaluate(
                    CURRENT,
                    replace(SESSION, bars=(BREAKOUT,)),
                    position,
                    NOW,
                    (CURRENT, replace(PREVIOUS, symbol="MSFT"), unavailable, PREVIOUS),
                )
                self.strategy.assert_called_with((OPENING, BREAKOUT), SESSION, position)
        held = self.orb.evaluate(CURRENT, SESSION, PositionState.LONG, NOW, (PREVIOUS,))
        self.assertEqual(held.status, EvaluationStatus.NO_SIGNAL)
        self.assertIsNone(held.signal)

    def test_evaluated_no_signal(self) -> None:
        weak = replace(CURRENT, bar=replace(BREAKOUT, close=102))
        result = self.orb.evaluate(weak, SESSION, PositionState.FLAT, NOW, (PREVIOUS,))
        self.assertEqual(result.status, EvaluationStatus.NO_SIGNAL)
        self.assertIsNone(result.signal)

    def test_fixed_inputs_reproduce_record_and_id(self) -> None:
        first = self.orb.evaluate(
            CURRENT, SESSION, PositionState.FLAT, NOW, (PREVIOUS,)
        )
        other = SignalService.for_flat_entry(
            Orb(5).on_close, strategy_name="orb", settings={"opening_range_minutes": 5}
        )
        second = other.evaluate(CURRENT, SESSION, PositionState.FLAT, NOW, (PREVIOUS,))
        self.assertEqual(first, second)
        later = other.evaluate(
            CURRENT,
            SESSION,
            PositionState.FLAT,
            NOW + pd.Timedelta(seconds=1),
            (PREVIOUS,),
        )
        assert first.signal is not None and later.signal is not None
        self.assertEqual(later.signal.signal_id, first.signal.signal_id)
        self.assertNotEqual(later.signal.evaluated_at, first.signal.evaluated_at)
        changed = replace(CURRENT, bar=replace(BREAKOUT, volume=26))
        revised = other.evaluate(changed, SESSION, PositionState.FLAT, NOW, (PREVIOUS,))
        assert revised.signal is not None
        self.assertNotEqual(first.signal.signal_id, revised.signal.signal_id)

    def test_freshness_boundaries_measure_from_end(self) -> None:
        for age, status in (
            (pd.Timedelta(0), EvaluationStatus.NO_SIGNAL),
            (
                pd.Timedelta(minutes=5) - pd.Timedelta(nanoseconds=1),
                EvaluationStatus.NO_SIGNAL,
            ),
            (pd.Timedelta(minutes=5), EvaluationStatus.STALE),
        ):
            with self.subTest(age=age):
                result = self.service.evaluate(
                    CURRENT, SESSION, PositionState.FLAT, CURRENT.end + age
                )
                self.assertEqual(result.status, status)
        self.assertEqual(self.strategy.call_count, 2)

    def test_custom_max_age(self) -> None:
        service = SignalService(
            self.strategy,
            strategy_name="test",
            settings={},
            max_age=timedelta(seconds=5),
        )
        self.assertEqual(
            service.evaluate(CURRENT, SESSION, PositionState.FLAT, NOW).status,
            EvaluationStatus.STALE,
        )
        self.strategy.assert_not_called()
