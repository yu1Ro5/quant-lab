import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from quant_lab.market_data.five_minute_bars import TradeDisposition
from quant_lab.market_data.market_data_store import (
    MarketDataStore,
    read_recorded_trades,
)
from quant_lab.market_data.models import MarketTrade
from scripts.replay_five_minute_bars import main


class ReplayRecordingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "quotes?#"
        self.directory.mkdir()
        self.db = self.directory / "market.sqlite"
        self.counts = self.directory / "counts.json"
        self.args = [
            "replay",
            "--directory",
            str(self.directory),
            "--date",
            "2026-12-18",
        ]

    def record(self):
        opened = datetime(2026, 12, 18, 14, 30, tzinfo=UTC)
        times = [0, *range(0, 600, 20), 599]
        with closing(MarketDataStore(self.db)) as store:
            for i, second in enumerate(times):
                when = opened + timedelta(seconds=second)
                trade = MarketTrade(
                    "AAPL", when, when, Decimal("123.45678") + i, Decimal("2.5")
                )
                store.save_trade(str(len(times) - i), trade, TradeDisposition.ACCEPTED)
        self.counts.write_text(
            json.dumps(
                {
                    "observation_ok": True,
                    "m2": len(times),
                    "sdk": len(times),
                    "dispositions": {"accepted": len(times)},
                }
            )
        )

    def run_cli(self, expected_status):
        output = StringIO()
        with patch("sys.argv", self.args), redirect_stdout(output):
            self.assertEqual(main(), expected_status)
        return output.getvalue()

    def test_read_only_replay_uses_sequence_and_prints_only_aggregates(self):
        self.record()
        before = [p.read_bytes() for p in (self.db, self.counts)]
        with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
            output = self.run_cli(0)
            connect.assert_called_once_with(
                self.db.resolve().as_uri() + "?mode=ro", uri=True
            )
        self.assertEqual(before, [p.read_bytes() for p in (self.db, self.counts)])
        self.assertIn("intervals=78 empty=76 strict=1 estimated=1 missing=76", output)
        self.assertIn("receipt_order_ohlcv_checked=2", output)
        self.assertNotIn("123.45678", output)
        self.assertEqual(next(read_recorded_trades(self.db))[0], "32")

    def test_does_not_create_missing_file(self):
        with self.assertRaises(sqlite3.OperationalError):
            list(read_recorded_trades(self.db))
        self.assertFalse(self.db.exists())

    def test_fails_closed_on_count_mismatch_and_malformed_recording(self):
        self.record()
        summary = json.loads(self.counts.read_text())
        self.counts.write_text(json.dumps({**summary, "m2": 0}))
        self.assertIn("FAIL", self.run_cli(1))
        self.counts.write_text(json.dumps(summary))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE receipts SET payload=?", ('"private row"',))
        self.assertEqual(self.run_cli(1), "FAIL ValueError\n")
