import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from quant_lab.live import cli
from quant_lab.live.operations import market_recording


class MarketRecordingCliTests(unittest.TestCase):
    def test_window_uses_regular_close_and_daylight_saving(self) -> None:
        for day, start, end in (
            (date(2026, 12, 2), "09:29:35-05:00", "16:00:15-05:00"),
            (date(2026, 7, 6), "09:29:35-04:00", "16:00:15-04:00"),
            (date(2026, 11, 27), "09:29:35-05:00", "13:00:15-05:00"),
        ):
            with self.subTest(day=day):
                window = market_recording.recording_window(day)
                self.assertEqual(
                    [ts.isoformat() for ts in window],
                    [f"{day}T{start}", f"{day}T{end}"],
                )

    def test_record_runs_until_close_and_refuses_to_reuse_output(self) -> None:
        day = date(2026, 12, 2)
        start, end = market_recording.recording_window(day)
        before_start = datetime(2026, 12, 2, 9, 28, tzinfo=market_recording.ET)
        with (
            TemporaryDirectory() as tmp,
            patch.object(market_recording, "datetime") as clock,
            patch.object(market_recording.time, "sleep"),
            patch.object(market_recording, "create_client") as create_client,
            patch.object(market_recording, "observe", return_value=0) as observe,
        ):
            directory = Path(tmp) / "recording"
            clock.now.side_effect = [
                before_start,
                before_start,
                start,
                start,
                before_start,
            ]
            self.assertEqual(
                cli.main(["record", "--date", str(day), "--directory", str(directory)]),
                0,
            )
            observe.assert_called_once()
            args = observe.call_args.args
            self.assertEqual(args[:3], (day, end, create_client.return_value))
            self.assertEqual(args[4], directory)
            self.assertTrue((directory / "market.sqlite").is_file())
            self.assertEqual(market_recording.record(day, directory), 1)
            create_client.assert_called_once()

    def test_holiday_does_not_open_live_connection(self) -> None:
        with (
            TemporaryDirectory() as tmp,
            patch.object(market_recording, "create_client") as create_client,
        ):
            directory = Path(tmp) / "recording"
            self.assertEqual(market_recording.record(date(2026, 12, 25), directory), 1)
            self.assertFalse(directory.exists())
            create_client.assert_not_called()
