"""日本株の5分足OHLCVを取得し、Parquet形式で保存する。"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Final

import pandas as pd

from quant_lab.integrations.yfinance.intraday import INTERVAL as INTERVAL
from quant_lab.integrations.yfinance.intraday import JAPAN_TIMEZONE as JAPAN_TIMEZONE
from quant_lab.integrations.yfinance.intraday import (
    MAX_LOOKBACK_DAYS as MAX_LOOKBACK_DAYS,
)
from quant_lab.integrations.yfinance.intraday import OUTPUT_COLUMNS as OUTPUT_COLUMNS
from quant_lab.integrations.yfinance.intraday import SOURCE_COLUMNS as SOURCE_COLUMNS
from quant_lab.integrations.yfinance.intraday import StockFetchError as StockFetchError
from quant_lab.integrations.yfinance.intraday import (
    _find_source_column as _find_source_column,
)
from quant_lab.integrations.yfinance.intraday import (
    _japan_datetime_index as _japan_datetime_index,
)
from quant_lab.integrations.yfinance.intraday import fetch_ohlcv as fetch_ohlcv
from quant_lab.integrations.yfinance.intraday import format_ohlcv as format_ohlcv
from quant_lab.integrations.yfinance.intraday import to_yahoo_symbol as to_yahoo_symbol
from quant_lab.integrations.yfinance.intraday import validate_period as validate_period

DEFAULT_OUTPUT_DIRECTORY: Final = Path("data/stock")


def parse_date(value: str, argument_name: str) -> date:
    """ISO形式の日付を解析し、引数名を含むエラーを返す。"""
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as error:
        raise StockFetchError(
            f"{argument_name}はYYYY-MM-DD形式で指定してください: {value}"
        ) from error
    if parsed.isoformat() != value:
        raise StockFetchError(
            f"{argument_name}はYYYY-MM-DD形式で指定してください: {value}"
        )
    return parsed


def output_path(
    symbol: str,
    from_date: date,
    to_date: date,
    output_directory: Path = DEFAULT_OUTPUT_DIRECTORY,
) -> Path:
    """Issue #30で定められた保存先パスを組み立てる。"""
    return output_directory / (
        f"{symbol}_{from_date.isoformat()}_{to_date.isoformat()}_{INTERVAL}.parquet"
    )


def save_parquet(frame: pd.DataFrame, path: Path) -> None:
    """保存先ディレクトリを作成し、Parquetファイルを書き出す。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
    except (OSError, ValueError, ImportError) as error:
        raise StockFetchError(
            f"Parquetファイルの保存に失敗しました: {error}"
        ) from error


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="日本株の5分足OHLCVを取得してParquetへ保存します。"
    )
    parser.add_argument("--symbol", required=True, help="4桁の東証銘柄コード")
    parser.add_argument("--from", dest="from_value", required=True, help="取得開始日")
    parser.add_argument(
        "--to", dest="to_value", required=True, help="取得終了日（当日を含む）"
    )
    return parser


def run(
    argv: list[str] | None = None,
    *,
    today: date | None = None,
    download: Callable[..., pd.DataFrame] | None = None,
    output_directory: Path = DEFAULT_OUTPUT_DIRECTORY,
) -> Path:
    """取得・整形・保存を順に実行し、保存先パスを返す。"""
    args = _build_argument_parser().parse_args(argv)
    yahoo_symbol = to_yahoo_symbol(args.symbol)
    from_date = parse_date(args.from_value, "--from")
    to_date = parse_date(args.to_value, "--to")
    validate_period(
        from_date,
        to_date,
        today=today or datetime.now(JAPAN_TIMEZONE).date(),
    )

    raw = fetch_ohlcv(
        yahoo_symbol,
        from_date,
        to_date,
        download=download,
    )
    frame = format_ohlcv(raw, from_date, to_date)
    path = output_path(args.symbol, from_date, to_date, output_directory)
    save_parquet(frame, path)

    print(f"保存しました: {path}")
    print(f"銘柄コード: {args.symbol}")
    print(f"データ件数: {len(frame):,}件")
    print(f"最初の日時: {frame['datetime'].iloc[0]}")
    print(f"最後の日時: {frame['datetime'].iloc[-1]}")
    return path


def main(argv: list[str] | None = None) -> int:
    """CLIを実行し、処理エラーを利用者向けメッセージへ変換する。"""
    try:
        run(argv)
    except StockFetchError as error:
        print(f"エラー: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
