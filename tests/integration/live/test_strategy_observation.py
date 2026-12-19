from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest import TestCase
from unittest.mock import Mock

from quant_lab.integrations.webull.market_history import WebullMarketHistory
from quant_lab.integrations.webull.market_stream import MarketStream
from quant_lab.live.observation import StrategyObservation
from quant_lab.live.signal_service import SignalService
from quant_lab.market_data.five_minute_bars import BarIssue, BarSource
from quant_lab.strategies.entry import Orb
from scripts.verify_signal_service import session_at
from tests.live.signal_replay_fixtures import OPEN, mock_sdk, window_ticks


class HistoryOrbIntegrationTest(TestCase):
    def test_real_worker_does_not_block_sdk_ticks_and_completed_bar_reaches_orb(self):
        now = OPEN
        session = session_at(OPEN)
        assert session is not None
        first_end = OPEN + timedelta(minutes=5)
        entered, release = Event(), Event()
        api = Mock()

        def http(*args, **kwargs):
            entered.set()
            if not release.wait(timeout=5):
                raise TimeoutError("Mock HTTP response was never released")
            response = Mock(status_code=200)
            response.json.return_value = [
                {
                    "symbol": "AAPL",
                    "result": [
                        {
                            "time": OPEN.isoformat(),
                            "open": "100",
                            "high": "102",
                            "low": "99",
                            "close": "101",
                            "volume": "40",
                            "trading_session": "RTH",
                        }
                    ],
                }
            ]
            return response

        api.get_batch_history_bar.side_effect = http
        history = WebullMarketHistory(api, clock=lambda: now)
        with ThreadPoolExecutor(max_workers=1) as worker:
            submitted = Mock(side_effect=worker.submit)
            observation = StrategyObservation(
                "AAPL",
                session,
                OPEN,
                SignalService.for_flat_entry(
                    Orb(5).evaluate_close,
                    strategy_name="orb",
                    settings={"opening_range_minutes": 5},
                ),
                history,
                submitted,
                clock=lambda: now,
            )
            client, stream_api = mock_sdk()
            on_trade = Mock(side_effect=observation.add_trade)
            MarketStream(
                client, lambda _: stream_api, ["AAPL"], on_trade, utc_now=lambda: now
            )
            client.on_connect_success(client, object(), "session")

            for received_at, payload in window_ticks(
                OPEN,
                ("100", "99", "102", "101"),
                conflicting_open="102",
            ):
                now = received_at
                client.on_quotes_message(client, "tick", payload)
            now = first_end + timedelta(seconds=5)
            self.assertEqual(observation.poll(), ())
            api.get_batch_history_bar.assert_not_called()

            breakout = iter(window_ticks(first_end, ("101", "100", "104", "103")))
            now, payload = next(breakout)
            client.on_quotes_message(client, "tick", payload)
            now = first_end + timedelta(seconds=10)
            self.assertEqual(observation.poll(), ())
            try:
                self.assertTrue(entered.wait(timeout=2))
                now, payload = next(breakout)
                client.on_quotes_message(client, "tick", payload)
                self.assertEqual(on_trade.call_count, 19)
                self.assertEqual(observation.poll(), ())
            finally:
                release.set()
            worker.submit(lambda: None).result(timeout=2)

            (opening,) = observation.poll()
            self.assertEqual(opening.result.source, BarSource.HISTORY)
            self.assertEqual(opening.result.issues, (BarIssue.AMBIGUOUS_OPEN,))
            self.assertEqual(opening.http_received_at, now)
            submitted.assert_called_once()
            for received_at, payload in breakout:
                now = received_at
                client.on_quotes_message(client, "tick", payload)
            now = first_end + timedelta(minutes=5, seconds=5)
            (current,) = observation.poll()
            self.assertEqual(current.result.source, BarSource.STREAM)
            assert (
                current.evaluation is not None and current.evaluation.signal is not None
            )
            self.assertEqual(
                dict(current.evaluation.signal.reasons),
                {"orb_high": 102, "orb_low": 99},
            )
            self.assertEqual(observation.poll(), ())
            api.get_batch_history_bar.assert_called_once()
