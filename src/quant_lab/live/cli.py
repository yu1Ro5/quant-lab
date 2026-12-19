"""Command-line entry point for live market operations."""

import argparse
import logging
from datetime import date
from pathlib import Path

from quant_lab.integrations.webull.recording_client import safe_error
from quant_lab.live.operations import strategy_check
from quant_lab.live.operations.market_recording import record, verify
from quant_lab.live.signal_service import SignalService
from quant_lab.strategies.entry import Orb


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
