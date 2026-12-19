import csv
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import pandas as pd
import yaml

from quant_lab.backtest.cli import main
from quant_lab.backtest.config import parse_config
from quant_lab.backtest.registry import ENTRY
from quant_lab.backtest.sessions import prepare_sessions
from tests.backtest.fixtures import candles, configuration


class SmaCrossTests(unittest.TestCase):
    def test_warmup_equality_continuity_and_session_boundaries(self):
        raw = configuration()
        session = prepare_sessions(candles(), parse_config(raw)).sessions[0]
        strategy = ENTRY.create("sma_cross", {})
        history = tuple(
            replace(bar, close=close)
            for bar, close in zip(
                session.bars[:22], [100.0] * 20 + [101.0, 102.0], strict=True
            )
        )
        self.assertIsNone(strategy.on_close(history[:20], session))
        self.assertIsNotNone(strategy.on_close(history[:21], session))
        self.assertIsNone(strategy.on_close(history, session))
        gap = history[:10] + tuple(
            replace(bar, start=next_bar.start, end=next_bar.end)
            for bar, next_bar in zip(history[10:21], history[11:], strict=True)
        )
        self.assertIsNone(strategy.on_close(gap, session))
        self.assertIsNone(
            strategy.on_close(
                history[:20] + (replace(history[20], close=float("nan")),), session
            )
        )
        self.assertIsNone(
            strategy.on_close(history[:21], replace(session, open=history[1].start))
        )

    def test_invalid_parameters(self):
        for short, long in [(True, 20), (0, 20), (5, 5), (6, 5), (1, 2.0), ("1", 2)]:
            with (
                self.subTest(short=short, long=long),
                self.assertRaisesRegex(ValueError, "sma_cross.params"),
            ):
                ENTRY.create("sma_cross", {"short_period": short, "long_period": long})

    def test_cli_next_open_and_orb_compatibility(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "input.parquet"
            candles().to_parquet(source)
            raw = configuration()
            raw["data"]["path"] = str(source)
            path = root / "config.yaml"
            for name, params in (
                ("orb", {"opening_range_minutes": 30}),
                ("sma_cross", {"short_period": 2, "long_period": 5}),
            ):
                with self.subTest(entry=name):
                    output = root / name
                    raw["output"]["directory"] = str(output)
                    raw["entry"] = {"strategy": name, "params": params}
                    path.write_text(yaml.safe_dump(raw))
                    self.assertEqual(main(["--config", str(path), "--diagnostic"]), 0)
                    run = next(output.iterdir())
                    with (run / "trades.csv").open() as file:
                        (trade,) = csv.DictReader(file)
                    self.assertEqual(
                        pd.Timestamp(trade["signal_time"]),
                        candles().iloc[6]["datetime"],
                    )
                    self.assertEqual(trade["entry_time"], trade["signal_time"])
                    self.assertEqual(float(trade["entry_reference_price"]), 103.0)
                    details = json.loads(trade["entry_details"])
                    if name == "orb":
                        self.assertEqual(details, {"orb_high": 101.0, "orb_low": 99.0})
                        self.assertEqual(float(trade["orb_high"]), 101.0)
                    else:
                        self.assertEqual(trade["orb_high"], "")
                        self.assertGreater(details["short_sma"], details["long_sma"])
