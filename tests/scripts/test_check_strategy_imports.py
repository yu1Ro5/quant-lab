import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import check_strategy_imports

SCRIPT = Path(check_strategy_imports.__file__).resolve()


class StrategyImportsTest(unittest.TestCase):
    def run_check(self, files: dict[str, str]) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            for filename, source in files.items():
                path = Path(tmp, "src/quant_lab", filename)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(SCRIPT)], cwd=tmp, capture_output=True, text=True
            )

    def test_reports_direct_parent_and_relative_imports(self) -> None:
        source = (
            "import os, moomoo as sdk\n"
            "from webull.data import client\n"
            "from quant_lab import backtest as bt\n"
            "def nested():\n"
            "    from ...live import orders\n"
            "    from ... import integrations\n"
            "import yfinance\n"
            "from futu import OpenQuoteContext\n"
        )
        result = self.run_check({"strategies/entry/__init__.py": source})
        self.assertEqual(result.returncode, 1)
        for line, target in [
            (1, "moomoo"), (2, "webull.data"), (3, "quant_lab.backtest"),
            (5, "quant_lab.live"), (6, "quant_lab.integrations"), (7, "yfinance"), (8, "futu"),
        ]:
            self.assertIn(f"strategies/entry/__init__.py:{line}: forbidden strategy import: {target}", result.stderr)

    def test_allows_shared_types_siblings_and_similarly_named_modules(self) -> None:
        result = self.run_check({
            "strategies/entry/rule.py": (
                "from ...market_data import bars\nfrom . import live\n"
                "import quant_lab.live_helpers, webullish\n"
                "raise RuntimeError('source must never execute')\n"
            ),
            "live/adapter.py": "import moomoo\n",
        })
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_src_qualified_project_imports(self) -> None:
        for statement, target in (
            ("import src.quant_lab.integrations", "src.quant_lab.integrations"),
            ("from src.quant_lab import live", "src.quant_lab.live"),
            ("from src.quant_lab import backtest", "src.quant_lab.backtest"),
        ):
            with self.subTest(statement=statement):
                result = self.run_check({"strategies/rule.py": statement})
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"strategies/rule.py:1: forbidden strategy import: {target}", result.stderr)

    def test_unparseable_strategy_fails(self) -> None:
        result = self.run_check({"strategies/broken.py": "import (\n"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("strategies/broken.py", result.stderr)
