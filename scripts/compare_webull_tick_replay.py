"""Compare offline tick replay with after-close Webull RTH M5 history."""

import argparse
import json
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

import pandas as pd
from webull.data.quotes.market_data import MarketData  # type: ignore[import-untyped,import-not-found]

from quant_lab.integrations.webull.market_history import WebullMarketHistory, select_m5
from quant_lab.integrations.webull.recording_client import create_client
from quant_lab.market_data.five_minute_bars import (
    BarIssue,
    TradeDisposition,
    complete_from_history,
)
from quant_lab.market_data.five_minute_replay import ReplayInterval
from quant_lab.market_data.market_data_store import read_recorded_trades
from scripts.replay_five_minute_bars import verify

_FIELDS = ("open", "high", "low", "close", "volume")


@dataclass(frozen=True)
class ComparedWindow:
    start: pd.Timestamp
    end: pd.Timestamp
    close_delta: Decimal
    history_close: Decimal
    volume_delta: Decimal
    volume_ratio: Decimal


def _diagnose(
    path: Path, symbol: str, windows: list[ComparedWindow], session_close: pd.Timestamp
) -> None:
    close = max(windows, key=lambda window: abs(window.close_delta))
    volume = max(windows, key=lambda window: abs(window.volume_delta))
    last = next((window for window in windows if window.end == session_close), None)
    final_second = None
    final_prices: set[Decimal] = set()
    boundary_quantity = Decimal(0)
    boundary_count = 0
    for _, trade, reason in read_recorded_trades(path):
        if trade.symbol != symbol:
            continue
        if (
            reason == TradeDisposition.OUTSIDE_SESSION
            and trade.trade_time == session_close
        ):
            boundary_count += 1
            boundary_quantity += trade.quantity_shares
        if (
            reason != TradeDisposition.ACCEPTED
            or not close.start <= trade.trade_time < close.end
        ):
            continue
        if final_second is None or trade.trade_time > final_second:
            final_second = trade.trade_time
            final_prices.clear()
        if trade.trade_time == final_second:
            final_prices.add(trade.price_usd)
    print(
        f"max_close_start_utc={close.start.isoformat()} history_minus_replay={close.close_delta} "
        f"history_close_in_final_trade_second={close.history_close in final_prices}"
    )
    print(
        f"max_volume_start_utc={volume.start.isoformat()} history_minus_replay={volume.volume_delta} "
        f"history_to_replay_ratio={volume.volume_ratio:.8g}"
    )
    print(
        f"volume_history_higher={sum(w.volume_delta > 0 for w in windows)}/{len(windows)} "
        f"volume_history_lower={sum(w.volume_delta < 0 for w in windows)}/{len(windows)} "
        f"median_history_to_replay_ratio={median(w.volume_ratio for w in windows):.8g}"
    )
    if last is not None:
        print(
            f"last_window_history_minus_replay={last.volume_delta} "
            f"excluded_close_boundary_ticks={boundary_count} "
            f"excluded_close_boundary_quantity={boundary_quantity} "
            f"last_window_residual_if_boundary_added={last.volume_delta - boundary_quantity}"
        )


def compare(
    symbol: str,
    intervals: tuple[ReplayInterval, ...],
    payload: object,
    *,
    diagnose_db: Path | None = None,
) -> int:
    differences: dict[str, list[Decimal]] = {field: [] for field in _FIELDS}
    differences.update({"ambiguous_open": [], "ambiguous_close": []})
    missing_history = missing_replay = matches = compared = 0
    windows: list[ComparedWindow] = []
    for item in intervals:
        result = item.strict
        candidate = select_m5(payload, symbol, result.start, result.end)
        reference = complete_from_history(result, candidate)
        if BarIssue.HISTORY_INVALID in reference.issues:
            raise ValueError("invalid history OHLCV")
        observed = item.estimate or result.bar
        missing_history += int(candidate is None)
        missing_replay += int(observed is None)
        if observed is None or candidate is None:
            continue
        history = [Decimal(str(getattr(candidate.bar, field))) for field in _FIELDS]
        replay = [Decimal(str(getattr(observed, field))) for field in _FIELDS]
        deltas = [h - r for h, r in zip(history, replay, strict=True)]
        errors = list(map(abs, deltas))
        if diagnose_db is not None:
            windows.append(
                ComparedWindow(
                    result.start,
                    result.end,
                    deltas[3],
                    history[3],
                    deltas[4],
                    history[4] / replay[4],
                )
            )
        for field, error in zip(_FIELDS, errors, strict=True):
            differences[field].append(error)
        if BarIssue.AMBIGUOUS_OPEN in result.issues:
            differences["ambiguous_open"].append(errors[0])
        if BarIssue.AMBIGUOUS_CLOSE in result.issues:
            differences["ambiguous_close"].append(errors[3])
        matches += int(not any(errors))
        compared += 1

    print(
        f"expected={len(intervals)} compared={compared} all_fields_exact={matches} "
        f"missing_history={missing_history} missing_replay={missing_replay}"
    )
    for field, errors in differences.items():
        if errors:
            print(
                f"{field} exact={errors.count(Decimal(0))}/{len(errors)} "
                f"mean_abs_error={sum(errors) / len(errors):.8g} max_abs_error={max(errors):.8g}"
            )
    if diagnose_db is not None and windows:
        _diagnose(diagnose_db, symbol, windows, intervals[-1].strict.end)
    return 2 if missing_replay or missing_history else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--symbol", default="AAPL")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--history-json", type=Path, help="Saved after-close Webull API response"
    )
    source.add_argument(
        "--webull", action="store_true", help="Authenticate and fetch history once"
    )
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="Show outlier intervals and close-boundary checks",
    )
    args = parser.parse_args(argv)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        intervals = verify(args.directory, args.symbol, args.date)
        start, end = intervals[0].strict.start, intervals[-1].strict.end
        if datetime.now(UTC) < end + timedelta(minutes=30):
            print("UNCONFIRMED wait_until_close_plus_30_min")
            return 2
        if args.history_json is not None:
            payload = json.loads(args.history_json.read_text())
        else:
            with TemporaryDirectory(prefix="quant-lab-webull-compare-") as token_dir:
                client = create_client(token_dir)
                client.prepare()
                history = WebullMarketHistory(MarketData(client.api_client))
                payload, _ = history.fetch(
                    args.symbol, start, end, count=len(intervals)
                )
        return compare(
            args.symbol,
            intervals,
            payload,
            diagnose_db=args.directory / "market.sqlite" if args.diagnose else None,
        )
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"FAIL {type(error).__name__}", file=sys.stderr)
        return 1
    finally:
        logging.disable(previous)


if __name__ == "__main__":
    raise SystemExit(main())
