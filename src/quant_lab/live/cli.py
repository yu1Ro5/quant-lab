"""Command-line entry point for live market operations."""

import argparse
import logging
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from quant_lab.integrations.webull.recording_client import create_client, safe_error
from quant_lab.live.operations import strategy_check
from quant_lab.live.operations.market_recording import ET, SYMBOL, observe, verify
from quant_lab.live.signal_service import SignalService
from quant_lab.market_data.five_minute_bars import DEFAULT_GRACE
from quant_lab.market_data.market_data_store import MarketDataStore
from quant_lab.market_data.sessions import regular_session_schedule
from quant_lab.strategies.entry import Orb


def recording_window(day: date) -> tuple[datetime, datetime]:
    schedule = regular_session_schedule(day.isoformat(), day.isoformat())
    if schedule.empty:
        raise ValueError("no_regular_session")
    session = schedule.iloc[0]
    start = session["open"].to_pydatetime().astimezone(ET) - timedelta(seconds=25)
    end = (
        session["close"].to_pydatetime().astimezone(ET)
        + DEFAULT_GRACE
        + timedelta(seconds=10)
    )
    return start, end


def record(day: date, directory: Path) -> int:
    if version("webull-openapi-python-sdk") != "3.1.2":
        print("FAIL expected Webull SDK 3.1.2")
        return 1
    try:
        start, end = recording_window(day)
    except ValueError:
        print("FAIL no_regular_session")
        return 1
    if datetime.now(ET) >= start:
        print(f"FAIL scheduled_start_in_past start_et={start.isoformat()}")
        return 1
    try:
        directory.mkdir(mode=0o700)
    except OSError as exc:
        print(f"FAIL create_output_directory {safe_error(exc)}")
        return 1

    print(
        f"symbol={SYMBOL} start_et={start.isoformat()} end_et={end.isoformat()}",
        flush=True,
    )
    try:
        with TemporaryDirectory(prefix="quant-lab-webull-") as token_dir:
            client = create_client(token_dir)
            print(
                "AUTH_START Webullアプリに承認が出た場合は今操作してください",
                flush=True,
            )
            client.prepare()
            if datetime.now(ET) >= start:
                print("FAIL authentication_completed_after_scheduled_start")
                return 1
            print("AUTH_OK", flush=True)
            while (remaining := (start - datetime.now(ET)).total_seconds()) > 0:
                time.sleep(min(remaining, 1))
            if (datetime.now(ET) - start).total_seconds() >= 10:
                print("FAIL scheduled_start_missed")
                return 1
            with closing(MarketDataStore(directory / "market.sqlite")) as store:
                return observe(day, end, client, store, directory)
    except Exception as exc:
        print(f"FAIL recording {safe_error(exc)}")
        return 1


def orb_check_settings() -> strategy_check.CheckSettings:
    orb = Orb()
    return strategy_check.CheckSettings(
        symbol="AAPL",
        bar_count=7,
        history_limit=140,
        directory_name="webull-orb",
        service=SignalService.for_flat_entry(
            orb.evaluate_close,
            strategy_name="orb",
            settings={"opening_range_minutes": orb.opening_range_minutes},
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    recorder = commands.add_parser(
        "record", help="Record AAPL for a Webull regular session"
    )
    recorder.add_argument(
        "--date",
        type=date.fromisoformat,
        required=True,
        help="US trading date (YYYY-MM-DD)",
    )
    recorder.add_argument(
        "--directory", type=Path, required=True, help="New output directory"
    )
    verifier = commands.add_parser(
        "verify-recording", help="Verify a recorded market data database"
    )
    verifier.add_argument("--directory", type=Path, required=True)
    checks = {"orb": orb_check_settings}
    for command, help_text in (
        ("doctor", "Check local strategy setup without connecting to Webull"),
        ("observe", "Observe a strategy during a Webull regular session"),
        ("verify", "Compare a saved strategy observation after close"),
    ):
        command_parser = commands.add_parser(command, help=help_text)
        command_parser.add_argument("strategy", choices=checks)
    args = parser.parse_args(argv)
    if args.command in {"doctor", "observe", "verify"}:
        return strategy_check.run_command(args.command, checks[args.strategy]())
    if args.command == "record":
        previous = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        try:
            return record(args.date, args.directory)
        except KeyboardInterrupt:
            print("UNCONFIRMED cancelled")
            return 130
        finally:
            logging.disable(previous)
    try:
        return verify(args.directory)
    except Exception as exc:
        print(f"FAIL incomplete_or_unreadable_run {safe_error(exc)}")
        return 1
