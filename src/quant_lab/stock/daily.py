"""moomoo行情API専用の日足取得CLI。取引APIは使用しない。"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import socket
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pandas as pd

from quant_lab.integrations.moomoo.daily import SYMBOL as SYMBOL
from quant_lab.integrations.moomoo.daily import history as history
from quant_lab.integrations.moomoo.daily import normalize as normalize
from quant_lab.market_data.data import validate_data as validate_data
from quant_lab.market_data.us_equity import NY as NY
from quant_lab.market_data.us_equity import VALUES as VALUES
from quant_lab.market_data.us_equity import DailyError as DailyError
from quant_lab.market_data.us_equity import completed_end as completed_end
from quant_lab.market_data.us_equity import save as save


def fetch(ctx: Any, sdk: Any, start: date, requested_end: date,
          output: Path) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    calendar_end = min(requested_end, now.astimezone(NY).date())
    if start > calendar_end:
        raise DailyError("開始日は確定済みの終了日以前を指定してください")
    ret, calendar = ctx.request_trading_days(
        code=SYMBOL, start=start.isoformat(), end=calendar_end.isoformat())
    if ret != sdk.RET_OK:
        raise DailyError(f"取引日カレンダーAPIエラー: {calendar}")
    sessions = sorted({item["time"] for item in calendar
                       if date.fromisoformat(item["time"]) <= completed_end(
                           requested_end, now,
                           13 if item["trade_date_type"] == "MORNING" else 16)})
    if not sessions:
        raise DailyError("対象期間に確定済み営業日がありません")
    end = date.fromisoformat(sessions[-1])
    raw = history(ctx, sdk, start, end)
    data = normalize(raw, sessions, start, end)
    metadata = dict(source="moomoo", symbol=SYMBOL, ktype="K_DAY", autype="NONE",
                    session="regular", fetched_at=datetime.now(timezone.utc).isoformat(),
                    request_start=start.isoformat(), request_end=requested_end.isoformat(),
                    effective_end=end.isoformat(), timezone="America/New_York",
                    datetime_timezone="UTC", expected_sessions=len(sessions),
                    source_dates_ascending=bool(pd.to_datetime(raw.time_key).is_monotonic_increasing),
                    sdk_version=version("moomoo-api"),
                    quality="passed", missing_sessions=[], unexpected_sessions=[])
    paths = save(data, output, metadata)
    return dict(status="fetched", count=len(data), first_date=data.date.iloc[0],
                last_date=data.date.iloc[-1], paths=paths,
                head=data[["date", *VALUES]].head().to_dict("records"),
                tail=data[["date", *VALUES]].tail().to_dict("records"))


def probe(ctx: Any, sdk: Any, output: Path) -> dict[str, Any]:
    """短い期間の先頭最大10本だけを取得。全履歴の最古とは断定しない。"""
    results = []
    for year in (2025, 2020, 2010, 2006):
        start, end = date(year, 1, 1), date(year, 1, 15)
        result: dict[str, Any] = dict(start=start.isoformat(), end=end.isoformat())
        try:
            raw = history(ctx, sdk, start, end, sample=True)
            if raw.empty:
                result.update(status="empty", count=0)
            else:
                days = pd.to_datetime(raw.time_key).dt.date
                # 誤った銘柄・範囲の応答を成功として記録しない。
                data = normalize(raw, [d.isoformat() for d in days], start, end)
                result.update(status="sampled", count=len(data),
                              first_date=data.date.iloc[0], last_date=data.date.iloc[-1])
        except ValueError as error:
            result.update(status="error", error=str(error), count=0)
        results.append(result)
        time.sleep(2.1)
    confirmed = [r["first_date"] for r in results if r["status"] == "sampled"]
    report = dict(symbol=SYMBOL, source="moomoo", autype="NONE", ktype="K_DAY",
                  fetched_at=datetime.now(timezone.utc).isoformat(), results=results,
                  earliest_confirmed=min(confirmed) if confirmed else None,
                  absolute_earliest=None,
                  scope="各年1月1〜15日の先頭最大10本のみ。その他の期間と全履歴の最古は未確認")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["fetch", "probe"])
    parser.add_argument("--from", dest="start", type=date.fromisoformat,
                        default=date(2026, 1, 1))
    parser.add_argument("--to", dest="end", type=date.fromisoformat,
                        default=date(2026, 11, 18))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeoutは正の有限な秒数を指定してください")
    if not args.worker:
        try:
            return subprocess.run(
                [sys.executable, "-m", "quant_lab.stock.daily",
                 *(argv if argv is not None else sys.argv[1:]), "--worker"],
                timeout=args.timeout, check=False).returncode
        except subprocess.TimeoutExpired:
            print(json.dumps(dict(status="error", stage="timeout",
                                  error="OpenD/API処理の制限時間超過")))
            return 2
    stage = "connection"
    ctx = None
    try:
        with socket.create_connection(("127.0.0.1", 11111), timeout=3):
            pass
        stage = "sdk"
        sdk = importlib.import_module("moomoo")
        stage = "handshake"
        ctx = sdk.OpenQuoteContext(host="127.0.0.1", port=11111)
        stage = "authentication"
        ret, state = ctx.get_global_state()
        if ret != sdk.RET_OK or state.get("qot_logined") is not True:
            raise DailyError("行情サーバーへのログインを確認できません")
        stage = args.command
        if args.command == "fetch":
            result = fetch(ctx, sdk, args.start, args.end,
                           args.output or Path("data/stock/aapl_daily_2026"))
        else:
            result = probe(ctx, sdk, args.output or Path("data/stock/aapl_history_probe.json"))
        print(json.dumps(result, ensure_ascii=False))
        if args.command == "probe" and any(r["status"] == "error" for r in result["results"]):
            return 2
        return 0
    except (OSError, ImportError, ValueError, RuntimeError) as error:
        print(json.dumps(dict(status="error", stage=stage, error=str(error)),
                         ensure_ascii=False))
        return 2
    finally:
        if ctx is not None:
            ctx.close()


if __name__ == "__main__":
    raise SystemExit(main())
