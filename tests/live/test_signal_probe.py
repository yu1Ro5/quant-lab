import select
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from scripts.verify_signal_service import first_full_window, observe, session_at

OPEN = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)


class SignalProbeTests(TestCase):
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
        client = Mock()
        api = Mock()
        api.subscribe.return_value = SimpleNamespace(status_code=200)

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
