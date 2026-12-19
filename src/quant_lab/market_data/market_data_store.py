"""SQLite journal for normalized receipts and usable M3 results."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd

from .five_minute_bars import BarIssue, BarResult, BarSource, Trade, TradeDisposition
from .models import Bar, MarketTrade

Receipt = tuple[str, MarketTrade, TradeDisposition | None]


def _trades(db: sqlite3.Connection) -> Iterator[Receipt]:
    for operation, payload in db.execute(
        "SELECT operation,payload FROM receipts ORDER BY sequence"
    ):
        symbol, traded, received, price, size, reason = json.loads(payload)
        yield (
            operation,
            MarketTrade(
                symbol,
                datetime.fromisoformat(traded),
                datetime.fromisoformat(received),
                Decimal(price),
                Decimal(size),
            ),
            TradeDisposition(reason) if reason else None,
        )


def read_recorded_trades(path: Path) -> Iterator[Receipt]:
    """Read a completed recording without running the writer's schema setup."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        yield from _trades(db)


class MarketDataStore:
    """Serialize one feed's receipts in callback order. One connection per thread."""

    def __init__(self, path: Path):
        self._db = sqlite3.connect(path)
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS receipts (
                sequence INTEGER PRIMARY KEY, operation TEXT NOT NULL UNIQUE, payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bars (
                symbol TEXT NOT NULL, start TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(symbol,start)
            );
        """)

    def close(self) -> None:
        self._db.close()

    def save_trade(
        self, operation: str, trade: Trade, disposition: TradeDisposition | None
    ) -> None:
        payload = json.dumps(
            [
                trade.symbol,
                trade.trade_time.isoformat(),
                trade.received_at.isoformat(),
                str(trade.price_usd),
                str(trade.quantity_shares),
                disposition,
            ]
        )
        with self._db:
            self._db.execute(
                "INSERT INTO receipts(operation,payload) VALUES (?,?) "
                "ON CONFLICT(operation) DO NOTHING",
                (operation, payload),
            )
            row = self._db.execute(
                "SELECT payload FROM receipts WHERE operation=?", (operation,)
            ).fetchone()
            if row != (payload,):
                raise ValueError("conflicting receipt operation")

    def trades(self) -> Iterator[Receipt]:
        return _trades(self._db)

    def save_bar(self, result: BarResult) -> None:
        bar = result.bar
        if bar is None:
            return
        if not result.source or (bar.start, bar.end) != (result.start, result.end):
            raise ValueError("inconsistent finalized bar")
        key = result.symbol, result.start.tz_convert("UTC").isoformat()
        payload = json.dumps(
            [
                result.end.tz_convert("UTC").isoformat(),
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.volume,
                result.source,
                result.issues,
            ],
            allow_nan=False,
        )
        with self._db:
            self._db.execute(
                "INSERT INTO bars VALUES (?,?,?) ON CONFLICT(symbol,start) DO NOTHING",
                (*key, payload),
            )
            row = self._db.execute(
                "SELECT payload FROM bars WHERE symbol=? AND start=?", key
            ).fetchone()
            if row != (payload,):
                raise ValueError("conflicting finalized bar")

    def bars(self) -> Iterator[BarResult]:
        for symbol, start, payload in self._db.execute(
            "SELECT symbol,start,payload FROM bars ORDER BY symbol,start"
        ):
            end, op, high, low, close, volume, source, issues = json.loads(payload)
            bar = Bar(
                pd.Timestamp(start), pd.Timestamp(end), op, high, low, close, volume
            )
            yield BarResult(
                symbol,
                bar.start,
                bar.end,
                bar,
                BarSource(source),
                tuple(map(BarIssue, issues)),
            )
