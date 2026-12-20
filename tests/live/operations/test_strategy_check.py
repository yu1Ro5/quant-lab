import json
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from quant_lab.live import cli
from quant_lab.live.operations import strategy_check
from scripts import verify_webull_history_orb

START = datetime(2026, 12, 18, 14, 15, tzinfo=UTC)


class OrbCliTests(TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        self.directory = home / ".quant-lab/webull-orb"
        self.path = self.directory / "2026-12-18.json"
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.enterContext(patch.object(strategy_check, "_revision", return_value="abc"))
        self.clock = self.enterContext(patch.object(strategy_check, "datetime"))
        self.now = START
        self.clock.now.side_effect = lambda zone: self.now.astimezone(zone)
        self.create = self.enterContext(patch.object(strategy_check, "create_client"))
        self.api = self.enterContext(
            patch.object(strategy_check, "MarketData")
        ).return_value
        self.output = self.enterContext(redirect_stdout(StringIO()))

    def test_requires_known_strategy_before_starting_checks(self):
        with redirect_stderr(StringIO()):
            for args in (["doctor"], ["observe", "unknown"]):
                with self.assertRaises(SystemExit) as error:
                    cli.main(args)
                self.assertEqual(error.exception.code, 2)
        self.create.assert_not_called()

    def test_manual_observe_keeps_explicit_date_and_path(self):
        self.directory.mkdir(parents=True)
        result = dict(date="2026-12-18", problem=None, ticks=0, http_calls=0, bars=[])
        argv = ["verify_webull_history_orb", "observe", "2026-12-18", str(self.path)]
        with (
            patch("sys.argv", argv),
            patch.object(strategy_check, "_observe", return_value=result),
        ):
            self.assertEqual(verify_webull_history_orb.main(), 2)
        self.assertEqual(json.loads(self.path.read_text()), result)

    @patch("sys.platform", "darwin")
    def test_doctor_next_session_and_metadata_only(self):
        # Friday afternoon in Japan is still Thursday in New York.
        self.now = START - timedelta(hours=10)
        with (
            patch.object(Path, "is_file", return_value=True),
            patch.object(subprocess, "run") as security,
        ):
            security.return_value.returncode = 0
            self.assertEqual(cli.main(["doctor", "orb"]), 0)
            self.assertEqual(security.call_count, 2)
            for call in security.call_args_list:
                self.assertNotIn("-w", call.args[0])
                self.assertEqual(call.kwargs["stdout"], subprocess.DEVNULL)
            security.return_value.returncode = 44
            self.assertEqual(cli.main(["doctor", "orb"]), 1)
        self.assertIn("observe_JST=2026-12-18 23:15", self.output.getvalue())
        self.assertIn("verify_from_JST=2026-12-19 06:30", self.output.getvalue())
        self.assertEqual(list(self.directory.iterdir()), [])
        self.create.assert_not_called()

    def test_doctor_checks_next_session_for_conflicts(self):
        self.now = START - timedelta(hours=10)
        self.directory.mkdir(parents=True)
        self.path.write_text("existing")
        with patch.object(strategy_check, "_credentials_ready", return_value=True):
            self.assertEqual(cli.main(["doctor", "orb"]), 1)
        self.assertIn("observation_file_already_exists", self.output.getvalue())
        self.assertEqual(self.path.read_text(), "existing")
        self.create.assert_not_called()

    @patch("sys.platform", "linux")
    def test_linux_doctor_checks_terminal_without_prompting(self):
        with (
            patch.object(strategy_check, "interactive_terminal") as terminal,
            patch("getpass.getpass") as prompt,
            patch.object(subprocess, "run") as security,
        ):
            terminal.return_value = True
            self.assertEqual(cli.main(["doctor", "orb"]), 0)
            terminal.return_value = False
            self.assertEqual(cli.main(["doctor", "orb"]), 1)
            prompt.assert_not_called()
            security.assert_not_called()
        self.create.assert_not_called()

    def test_missing_sdk_stops_cli_import(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys\n"
                'sys.modules["webull"] = None\n'
                "from quant_lab.live import cli\n",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ModuleNotFoundError: No module named 'webull", result.stderr)

    def test_wrong_python_stops_before_client_creation(self):
        with patch("sys.version_info", (3, 13)):
            self.assertEqual(cli.main(["doctor", "orb"]), 1)
            self.assertEqual(cli.main(["observe", "orb"]), 1)
        self.assertIn("FAIL expected Python 3.14", self.output.getvalue())
        self.create.assert_not_called()

    @patch("sys.platform", "darwin")
    def test_missing_keychain(self):
        with patch.object(Path, "is_file", return_value=False):
            self.assertEqual(cli.main(["doctor", "orb"]), 1)
        self.create.assert_not_called()

    def test_closed_or_outside_window(self):
        for instant in (
            START - timedelta(seconds=1),
            START + timedelta(minutes=15),
            START + timedelta(days=7),
        ):
            self.now = instant
            self.assertEqual(cli.main(["observe", "orb"]), 2)
        self.assertEqual(cli.main(["verify", "orb"]), 2)
        self.create.assert_not_called()
        self.assertFalse(self.directory.exists())

    def _observation_and_reference(self):
        bars, reference = [], []
        for i in range(7):
            start = START + timedelta(minutes=15 + i * 5)
            bars.append(
                dict(
                    symbol="AAPL",
                    start=start.isoformat(),
                    end=(start + timedelta(minutes=5)).isoformat(),
                    source="history",
                    skip_reason=None,
                    evaluation="no_signal",
                    ohlcv=[100, 102, 99, 101, 40],
                )
            )
            reference.append(
                dict(
                    time=start.isoformat(),
                    trading_session="RTH",
                    open=100,
                    high=102,
                    low=99,
                    close=101,
                    volume=40,
                )
            )
        return dict(
            date="2026-12-18", problem=None, ticks=10, http_calls=7, bars=bars
        ), reference

    def test_observe_then_compare_latest_in_another_session(self):
        result, reference = self._observation_and_reference()
        with patch.object(strategy_check, "_observe", return_value=result) as observe:
            self.assertEqual(cli.main(["observe", "orb"]), 0)
            self.assertEqual(cli.main(["observe", "orb"]), 1)
            observe.assert_called_once()
        self.assertEqual(json.loads(self.path.read_text())["sha"], "abc")
        (self.directory / "2026-12-17.json").write_text("older")
        self.now = START.replace(hour=21, minute=29, second=59)
        self.assertEqual(cli.main(["verify", "orb"]), 2)
        self.create.assert_called_once()
        self.now += timedelta(seconds=1)
        response = self.api.get_batch_history_bar.return_value
        response.status_code = 200
        response.json.return_value = [{"symbol": "AAPL", "result": reference}]
        self.assertEqual(cli.main(["verify", "orb"]), 0)
        self.assertEqual(self.output.getvalue().count("PASS ohlcv_match"), 7)
        self.api.get_batch_history_bar.assert_called_once()
        self.now += timedelta(days=2)
        reference[0]["volume"] = 41
        self.assertEqual(cli.main(["verify", "orb"]), 1)
        self.assertIn("FAIL ohlcv_mismatch", self.output.getvalue())
        reference[0]["volume"] = 40
        saved = json.loads(self.path.read_text())
        saved["bars"].pop(0)
        self.path.write_text(json.dumps(saved))
        self.assertEqual(cli.main(["verify", "orb"]), 2)
        self.assertIn("UNCONFIRMED missing_bar", self.output.getvalue())

    def test_verify_rejects_mismatched_saved_row_before_authentication(self):
        self.directory.mkdir(parents=True)
        self.now = START + timedelta(days=1)
        for field, value, reason in (
            ("symbol", "MSFT", "observation_symbol_mismatch"),
            ("start", "2026-12-18T14:31:00+00:00", "invalid_observation_interval"),
            ("end", "2026-12-18T14:31:00+00:00", "invalid_observation_interval"),
            ("end", "2026-12-18T14:35:00", "invalid_observation_interval"),
            ("end", None, "invalid_observation_interval"),
        ):
            with self.subTest(field=field, value=value):
                result, reference = self._observation_and_reference()
                response = self.api.get_batch_history_bar.return_value
                response.status_code = 200
                response.json.return_value = [{"symbol": "AAPL", "result": reference}]
                result["sha"] = "abc"
                result["bars"][0][field] = value
                self.path.write_text(json.dumps(result))
                self.output.truncate(0)
                self.output.seek(0)
                self.assertEqual(cli.main(["verify", "orb"]), 1)
                self.assertIn(f"FAIL {reason}", self.output.getvalue())
        self.create.assert_not_called()

    def test_reject_corrupt_or_unrelated_run_before_authentication(self):
        self.directory.mkdir(parents=True)
        self.now = START + timedelta(days=1)
        for data in ("{", '{"date":"2026-12-17"}', '{"date":"2026-12-18","sha":"def"}'):
            self.path.write_text(data)
            self.assertEqual(cli.main(["verify", "orb"]), 1)
        self.create.assert_not_called()

    def test_early_close_and_daylight_saving(self):
        self.now = datetime(2026, 7, 6, 13, 15, tzinfo=UTC)
        with patch.object(strategy_check, "_observe", side_effect=KeyboardInterrupt):
            self.assertEqual(cli.main(["observe", "orb"]), 130)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.now = datetime(2026, 11, 27, 18, 30, tzinfo=UTC)
        (self.directory / "2026-11-27.json").write_text(
            '{"date":"2026-11-27","sha":"abc","bars":[]}'
        )
        with patch.object(strategy_check, "_compare", return_value=0):
            self.assertEqual(cli.main(["verify", "orb"]), 0)

    def test_authentication_too_late_or_failed(self):
        client = self.create.return_value
        client.prepare.side_effect = RuntimeError("secret")
        self.assertEqual(cli.main(["observe", "orb"]), 1)
        self.assertNotIn("secret", self.output.getvalue())
        client.prepare.side_effect = lambda: setattr(
            self, "now", START + timedelta(minutes=15)
        )
        with patch.object(strategy_check, "_observe") as observe:
            self.assertEqual(cli.main(["observe", "orb"]), 1)
            observe.assert_not_called()
        self.assertFalse(self.path.exists())
