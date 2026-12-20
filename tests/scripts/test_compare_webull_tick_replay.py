import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from quant_lab.market_data.five_minute_bars import BarIssue, BarResult, TradeDisposition
from quant_lab.market_data.five_minute_replay import (
    ReceiptOrderEstimate,
    ReplayInterval,
)
from quant_lab.market_data.models import MarketTrade
from scripts.compare_webull_tick_replay import compare


class WebullComparisonTests(unittest.TestCase):
    def setUp(self):
        start = pd.Timestamp("2026-12-18T14:30Z")
        end = start + pd.Timedelta(minutes=5)
        strict = BarResult("AAPL", start, end, None, None, (BarIssue.AMBIGUOUS_OPEN,))
        self.interval = ReplayInterval(
            strict,
            ReceiptOrderEstimate(*map(Decimal, ["101", "105", "99", "103", "200"])),
            8,
        )
        self.row = dict(
            time=start.isoformat(),
            trading_session="RTH",
            open="102",
            high="105",
            low="99",
            close="103",
            volume="250",
        )

    def run_comparison(self, rows):
        output = StringIO()
        with redirect_stdout(output):
            status = compare(
                "AAPL", (self.interval,), [{"symbol": "AAPL", "result": rows}]
            )
        return status, output.getvalue()

    def test_field_differences_and_ambiguous_open(self):
        status, output = self.run_comparison([self.row])
        self.assertEqual(status, 0)
        self.assertIn("compared=1 all_fields_exact=0", output)
        self.assertIn("high exact=1/1", output)
        self.assertIn("volume exact=0/1 mean_abs_error=50", output)
        self.assertIn("ambiguous_open exact=0/1 mean_abs_error=1", output)

    def test_missing_wrong_session_duplicate_and_invalid_history(self):
        status, output = self.run_comparison([])
        self.assertEqual(status, 2)
        self.assertIn("compared=0 all_fields_exact=0 missing_history=1", output)
        for rows in (
            [{**self.row, "trading_session": "ETH"}],
            [self.row, self.row],
            [{**self.row, "volume": "0"}],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.run_comparison(rows)

    def test_diagnosis_checks_close_candidates_and_boundary_volume(self):
        end = self.interval.strict.end
        latest = (end - pd.Timedelta(seconds=1)).to_pydatetime()
        boundary = end.to_pydatetime()
        receipts = [
            (
                "1",
                MarketTrade("AAPL", latest, latest, Decimal("103.27"), Decimal(1)),
                TradeDisposition.ACCEPTED,
            ),
            (
                "2",
                MarketTrade("AAPL", latest, latest, Decimal("103"), Decimal(1)),
                TradeDisposition.ACCEPTED,
            ),
            (
                "3",
                MarketTrade("AAPL", boundary, boundary, Decimal("103.27"), Decimal(40)),
                TradeDisposition.OUTSIDE_SESSION,
            ),
        ]
        output = StringIO()
        with (
            patch(
                "scripts.compare_webull_tick_replay.read_recorded_trades",
                return_value=receipts,
            ),
            redirect_stdout(output),
        ):
            status = compare(
                "AAPL",
                (self.interval,),
                [{"symbol": "AAPL", "result": [{**self.row, "close": "103.27"}]}],
                diagnose_db=Path("market.sqlite"),
            )
        self.assertEqual(status, 0)
        self.assertIn(
            "history_minus_replay=0.27 history_close_in_final_trade_second=True",
            output.getvalue(),
        )
        self.assertIn("last_window_residual_if_boundary_added=10", output.getvalue())
        self.assertIn(
            "volume_history_higher=1/1 volume_history_lower=0/1", output.getvalue()
        )
