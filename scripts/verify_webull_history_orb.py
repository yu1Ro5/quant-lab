"""Observe the first seven AAPL RTH bars, or compare a saved run after close."""

import argparse
from datetime import date
from pathlib import Path

from quant_lab.live.cli import orb_check_settings
from quant_lab.live.operations.strategy_check import run


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("observe", "compare"))
    parser.add_argument(
        "session_date", type=date.fromisoformat, help="US Eastern session date"
    )
    parser.add_argument(
        "file", type=Path, help="local JSON file outside the repository"
    )
    args = parser.parse_args()
    return run(
        args.mode, args.session_date.isoformat(), args.file, orb_check_settings()
    )


if __name__ == "__main__":
    raise SystemExit(main())
