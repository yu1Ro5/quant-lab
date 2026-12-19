"""Check a completed recording offline. Print counts and quality codes only."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

from quant_lab.market_data.five_minute_bars import TradeDisposition
from quant_lab.market_data.five_minute_replay import (
    ReplayInterval,
    replay_five_minute_bars,
)
from quant_lab.market_data.market_data_store import read_recorded_trades
from quant_lab.market_data.models import MarketTrade


def _check_window(item: ReplayInterval, trades: list[MarketTrade]) -> None:
    if len(trades) != item.trade_count:
        raise ValueError("interval count mismatch")
    values = item.estimate or item.strict.bar
    if values is None:
        return
    # Independent of the replay's stable sort. min/max select the first tie.
    expected = (
        min(trades, key=lambda t: t.trade_time).price_usd,
        max(t.price_usd for t in trades),
        min(t.price_usd for t in trades),
        max(reversed(trades), key=lambda t: t.trade_time).price_usd,
        sum((t.quantity_shares for t in trades), Decimal(0)),
    )
    actual = (values.open, values.high, values.low, values.close, values.volume)
    if actual != (expected if item.estimate else tuple(map(float, expected))):
        raise ValueError("OHLCV mismatch")


def verify(directory: Path, symbol: str, day: date) -> tuple[ReplayInterval, ...]:
    summary = json.loads((directory / "counts.json").read_text())
    if summary["observation_ok"] is not True:
        raise ValueError("incomplete observation")
    counts: Counter[str] = Counter()
    windows: dict[int, list[MarketTrade]] = defaultdict(list)

    def receipts():
        for row in read_recorded_trades(directory / "market.sqlite"):
            _, trade, reason = row
            counts[reason.value if reason else "not_ready"] += 1
            if reason == TradeDisposition.ACCEPTED:
                windows[int(trade.trade_time.timestamp()) // 300].append(trade)
            yield row

    results = replay_five_minute_bars(symbol, day, receipts())
    if (
        counts != summary["dispositions"]
        or counts.total() != summary["m2"]
        or summary["sdk"] < counts.total()
    ):
        raise ValueError("recording count mismatch")
    reasons: Counter[str] = Counter()
    strict = estimated = empty = 0
    for item in results:
        result = item.strict
        _check_window(item, windows.pop(int(result.start.timestamp()) // 300, []))
        strict += int(result.bar is not None)
        estimated += int(item.estimate is not None)
        empty += int(item.trade_count == 0)
        reasons[",".join(issue.value for issue in result.issues) or "none"] += 1
    if windows:
        raise ValueError("unmatched windows")
    print(
        f"receipts={counts.total()} dispositions={dict(sorted(counts.items()))} match=True"
    )
    print(
        f"intervals={len(results)} empty={empty} strict={strict} estimated={estimated} "
        f"missing={len(results) - strict - estimated}"
    )
    print(f"strict_issues={dict(sorted(reasons.items()))}")
    print(f"trade_counts_match=True receipt_order_ohlcv_checked={strict + estimated}")
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--symbol", default="AAPL")
    args = parser.parse_args()
    try:
        verify(args.directory, args.symbol, args.date)
    except Exception as error:
        # Malformed rows may contain market data in exception messages.
        print(f"FAIL {type(error).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
