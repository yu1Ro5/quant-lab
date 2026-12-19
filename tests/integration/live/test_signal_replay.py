from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch

from quant_lab.integrations.webull.market_stream import MarketStream
from quant_lab.live.signal_service import (
    Evaluation,
    EvaluationStatus,
    PositionState,
    SignalService,
)
from quant_lab.market_data.five_minute_bars import (
    BarIssue,
    BarResult,
    BarSource,
    FiveMinuteBars,
)
from quant_lab.market_data.models import Bar
from quant_lab.strategies.entry import Orb
from scripts.verify_signal_service import session_at
from tests.live.signal_replay_fixtures import OPEN, mock_sdk, window_ticks


class SignalReplayTests(TestCase):
    def test_offline_replay_buy_is_reproducible(self) -> None:
        opening, buy = self.replay(EvaluationStatus.SIGNAL)
        repeated = self.replay(EvaluationStatus.SIGNAL)[1]
        signal = buy.signal
        assert signal is not None
        assert repeated.signal is not None
        self.assertEqual(signal.direction, "BUY")
        self.assertEqual(signal.position, PositionState.FLAT)
        self.assertEqual(signal.input_bar, buy.input_bar)
        self.assertEqual(signal.history, (opening.input_bar, buy.input_bar))
        self.assertEqual(dict(signal.reasons), {"orb_high": 102, "orb_low": 99})
        self.assertRegex(signal.signal_id, r"^[0-9a-f]{64}$")
        self.assertEqual(repeated.signal.signal_id, signal.signal_id)

    def test_offline_replay_close_at_range_high_is_evaluated_without_signal(self) -> None:
        _, decision = self.replay(EvaluationStatus.NO_SIGNAL, close="102")
        self.assertIsNone(decision.signal)

    def test_offline_replay_ambiguous_open_leaves_evaluation_pending(self) -> None:
        _, decision = self.replay(EvaluationStatus.PENDING, conflicting_open="102")
        self.assertIsNone(decision.signal)

    def replay(
        self,
        expected: EvaluationStatus,
        *,
        close: str = "103",
        conflicting_open: str | None = None,
    ) -> tuple[Evaluation, Evaluation]:
        now = OPEN
        session = session_at(now)
        assert session is not None

        def clock() -> datetime:
            return now

        bars = FiveMinuteBars("AAPL", OPEN.date(), OPEN, clock=clock)
        normalized = Mock(side_effect=bars.add_trade)
        client, api = mock_sdk()
        MarketStream(client, lambda _: api, ["AAPL"], normalized, utc_now=clock)
        client.on_connect_success(client, object(), "session")
        api.subscribe.assert_called_once_with(
            "session", ["AAPL"], "US_STOCK", ["TICK"], depth=None
        )

        second_start = OPEN + timedelta(minutes=5)
        results: list[BarResult] = []
        decisions = []
        callbacks = 0
        windows = (
            (OPEN, window_ticks(OPEN, ("100", "99", "102", "101"))),
            (
                second_start,
                window_ticks(
                    second_start, ("101", "100", "104", close),
                    conflicting_open=conflicting_open,
                ),
            ),
        )
        with patch.object(
            Orb, "on_close", autospec=True, side_effect=Orb.on_close
        ) as strategy:
            service = SignalService.for_flat_entry(
                Orb(5).on_close,
                strategy_name="orb",
                settings={"opening_range_minutes": 5},
            )
            for start, ticks in windows:
                for received_at, payload in ticks:
                    now = received_at
                    client.on_quotes_message(client, "tick", payload)
                    callbacks += 1
                end = start + timedelta(minutes=5)
                now = end + timedelta(seconds=4)
                self.assertEqual(bars.finalize(), ())
                now = end + timedelta(seconds=5)
                (result,) = bars.finalize()
                self.assertEqual(bars.finalize(), ())
                self.assertEqual(
                    (result.symbol, result.start, result.end), ("AAPL", start, end)
                )
                decision = service.evaluate(
                    result, session, PositionState.FLAT, now, results
                )
                self.assertEqual(decision.input_bar, result)
                self.assertEqual(decision.evaluated_at, now)
                decisions.append(decision)
                results.append(result)
                if start == OPEN:
                    strategy.assert_called_once()
                    strategy.reset_mock()
            if expected == EvaluationStatus.PENDING:
                strategy.assert_not_called()
            else:
                strategy.assert_called_once()

        self.assertEqual(callbacks, 33 if conflicting_open else 32)
        self.assertEqual(normalized.call_count, callbacks)
        opening, current = results
        self.assertEqual(opening.source, BarSource.STREAM)
        self.assertEqual(opening.issues, ())
        self.assertEqual(
            opening.bar,
            Bar(opening.start, opening.end, 100, 102, 99, 101, 40),
        )
        if conflicting_open:
            self.assertIsNone(current.bar)
            self.assertIsNone(current.source)
            self.assertEqual(current.issues, (BarIssue.AMBIGUOUS_OPEN,))
        else:
            self.assertEqual(current.source, BarSource.STREAM)
            self.assertEqual(current.issues, ())
            self.assertEqual(
                current.bar,
                Bar(current.start, current.end, 101, 104, 100, float(close), 40),
            )

        first, decision = decisions
        self.assertEqual(first.status, EvaluationStatus.NO_SIGNAL)
        self.assertIsNone(first.signal)
        self.assertEqual(decision.status, expected)
        return first, decision
