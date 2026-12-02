import json
import logging
import runpy
import sys
import unittest
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch

import pandas as pd

from quant_lab.market_data.five_minute_bars import (
    BarResult,
    BarSource,
    TradeDisposition,
)
from quant_lab.market_data.market_data_store import MarketDataStore
from quant_lab.market_data.models import Bar, MarketTrade


class MarketDataStoreVerificationTests(unittest.TestCase):
    def test_verify_requires_at_least_one_matching_final_bar(self) -> None:
        sdk_modules = {}
        for name, symbol in (
            ("webull.core.retry.retry_condition", "RetryCondition"),
            ("webull.data.data_streaming_client", "DataStreamingClient"),
            ("webull.data.quotes.market_streaming_data", "MarketDataStreaming"),
        ):
            module = ModuleType(name)
            setattr(module, symbol, type(symbol, (), {}))
            sdk_modules[name] = module

        script = (
            Path(__file__).resolve().parents[2] / "scripts/verify_market_data_store.py"
        )
        self.addCleanup(logging.disable, logging.root.manager.disable)
        with patch.dict(sys.modules, sdk_modules):
            verifier = runpy.run_path(str(script))

        traded = datetime(2026, 12, 1, 15, tzinfo=UTC)
        start = pd.Timestamp(traded)
        end = start + pd.Timedelta(minutes=5)
        trade = MarketTrade("AAPL", traded, traded, Decimal("100"), Decimal("1"))
        bar = BarResult(
            "AAPL",
            start,
            end,
            Bar(start, end, 100, 100, 100, 100, 1),
            BarSource.STREAM,
            (),
        )
        for save_bar, expected_bars, status, code in (
            (False, [], "UNCONFIRMED", 1),
            (True, [verifier["bar_digest"](bar)], "PASS", 0),
            (True, ["mismatched-digest"], "FAIL", 1),
        ):
            with self.subTest(status=status), TemporaryDirectory() as tmp:
                directory = Path(tmp)
                with closing(MarketDataStore(directory / "market.sqlite")) as store:
                    store.save_trade("1", trade, TradeDisposition.ACCEPTED)
                    if save_bar:
                        store.save_bar(bar)
                (directory / "counts.json").write_text(
                    json.dumps(
                        {
                            "sdk": 1,
                            "m2": 1,
                            "dispositions": {"accepted": 1},
                            "bars": expected_bars,
                            "observation_ok": True,
                        }
                    )
                )
                output = StringIO()
                with redirect_stdout(output):
                    exit_code = verifier["verify"](directory)
                self.assertIn("receipt_match=True", output.getvalue())
                self.assertIn(f"bar_storage={status}", output.getvalue())
                self.assertEqual(exit_code, code)
