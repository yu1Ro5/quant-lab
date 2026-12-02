import select
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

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
from scripts.verify_signal_service import first_full_window, observe, session_at
from tests.live.signal_replay_fixtures import OPEN, window_ticks


class SignalProbeTests(TestCase):
    def mock_sdk(self) -> tuple[Mock, Mock]:
        api = Mock()
        api.subscribe.return_value = SimpleNamespace(status_code=200)
        return Mock(), api

    def test_calendar_allows_last_complete_window_on_early_close(self) -> None:
        now = datetime(2026, 11, 27, 17, 54, 59, tzinfo=UTC)
        session = session_at(now)
        assert session is not None
        start, deadline = first_full_window(now, session) or (None, None)
        self.assertEqual(start, datetime(2026, 11, 27, 17, 55, tzinfo=UTC))
        self.assertEqual(deadline, datetime(2026, 11, 27, 18, 0, 5, tzinfo=UTC))
        assert start is not None
        self.assertIsNone(first_full_window(start, session))
        self.assertIsNone(session_at(datetime(2026, 11, 26, 16, tzinfo=UTC)))
        self.assertIsNone(session_at(OPEN - timedelta(minutes=1)))

    def test_mock_sdk_confirms_evaluation_with_zero_signals(self) -> None:
        self.check_observation(receive=True, expected_exit=0)

    def test_mock_sdk_pending_is_unconfirmed_even_when_ticks_arrive(self) -> None:
        self.check_observation(receive=False, expected_exit=1)

    def check_observation(self, *, receive: bool, expected_exit: int) -> None:
        now = OPEN + timedelta(seconds=10)
        session = session_at(now)
        assert session is not None
        client, api = self.mock_sdk()

        def run_loop(*, timeout, logger_enable):
            nonlocal now
            self.assertFalse(logger_enable)
            client.on_connect_success(client, object(), "session")
            seconds = range(20, 601, 20) if receive else (300,)
            for second in seconds:
                now = OPEN + timedelta(seconds=second)
                payload = SimpleNamespace(
                    basic=SimpleNamespace(
                        symbol="AAPL", timestamp=int(now.timestamp() * 1000)
                    ),
                    time=now.astimezone(ZoneInfo("America/New_York")).strftime(
                        "%H:%M:%S"
                    ),
                    price=Decimal("123.456"),
                    volume="17",
                )
                client.on_quotes_message(client, "tick", payload)
                select.select([], [], [], 0)
            now = OPEN + timedelta(seconds=605)
            select.select([], [], [], 0)

        client.connect_and_loop_forever.side_effect = run_loop
        output = StringIO()
        with redirect_stdout(output):
            exit_code = observe(client, lambda _: api, session, clock=lambda: now)
        api.subscribe.assert_called_once_with(
            "session", ["AAPL"], "US_STOCK", ["TICK"], depth=None
        )
        client.disconnect.assert_called_once()
        self.assertEqual(exit_code, expected_exit, output.getvalue())
        self.assertIn("connection_receive=PASS", output.getvalue())
        self.assertIn("counts_match=PASS", output.getvalue())
        self.assertNotIn("123.456", output.getvalue())
        if receive:
            self.assertIn("sdk_tick_callbacks=30 m2_normalized=30", output.getvalue())
            self.assertIn("m3_usable=1 m5_evaluated=1 m5_signals=0", output.getvalue())
            self.assertIn("final_bar=PASS m5_evaluation=PASS", output.getvalue())
        else:
            self.assertIn("sdk_tick_callbacks=1 m2_normalized=1", output.getvalue())
            self.assertIn("m3_usable=0 m5_evaluated=0 m5_signals=0", output.getvalue())
            self.assertIn(
                "final_bar=UNCONFIRMED m5_evaluation=UNCONFIRMED", output.getvalue()
            )
            self.assertIn("'pending': 1", output.getvalue())
            self.assertIn("'stalled': 1", output.getvalue())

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
        client, api = self.mock_sdk()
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
        service = SignalService.for_orb(Orb(opening_range_minutes=5))
        with patch.object(
            Orb, "on_close", autospec=True, side_effect=Orb.on_close
        ) as strategy:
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
