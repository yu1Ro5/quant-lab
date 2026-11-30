import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from quant_lab.integrations.webull.market_subscription import (
    MarketSubscriptionHTTPError,
    register_market_subscription,
)


class MarketSubscriptionTest(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.subscribe.return_value = SimpleNamespace(status_code=200)

    def test_registers_symbols_and_data_types_against_each_session(self):
        for session_id in ("initial", "reconnected"):
            with self.subTest(session_id=session_id):
                self.api.reset_mock()
                result = register_market_subscription(
                    self.api, session_id, ("AAPL", "MSFT"), ("QUOTE", "SNAPSHOT", "TICK")
                )
                self.assertIsNone(result)
                self.api.subscribe.assert_called_once_with(
                    session_id, ["AAPL", "MSFT"], "US_STOCK",
                    ["QUOTE", "SNAPSHOT", "TICK"], depth=1,
                )

    def test_tick_only_leaves_depth_unset(self):
        register_market_subscription(self.api, "session", ["AAPL"], ["TICK"])
        self.api.subscribe.assert_called_once_with(
            "session", ["AAPL"], "US_STOCK", ["TICK"], depth=None,
        )

    def test_reports_http_rejection(self):
        self.api.subscribe.return_value = SimpleNamespace(status_code=417)
        with self.assertRaises(MarketSubscriptionHTTPError) as caught:
            register_market_subscription(self.api, "session", ["AAPL"], ["TICK"])
        self.assertEqual(caught.exception.status_code, 417)

    def test_preserves_transport_exception(self):
        failure = TimeoutError()
        self.api.subscribe.side_effect = failure
        with self.assertRaises(TimeoutError) as caught:
            register_market_subscription(self.api, "session", ["AAPL"], ["TICK"])
        self.assertIs(caught.exception, failure)
