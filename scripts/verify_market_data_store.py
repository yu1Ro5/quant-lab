"""One-shot read-only AAPL probe; emits counts and quality codes only."""

import argparse
import logging
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from datetime import time as wall_time
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from quant_lab.integrations.webull.recording_client import (
    NoRetry as NoRetry,
)
from quant_lab.integrations.webull.recording_client import (
    PreauthenticatedClient as PreauthenticatedClient,
)
from quant_lab.integrations.webull.recording_client import (
    create_client,
    read_keychain,
)
from quant_lab.integrations.webull.recording_client import (
    read_credentials as read_credentials,
)
from quant_lab.integrations.webull.recording_client import (
    safe_error as safe_error,
)
from quant_lab.live.operations.market_recording import (
    ET,
    next_complete_bar_end,
    observe,
    verify,
)
from quant_lab.live.operations.market_recording import (
    SYMBOL as SYMBOL,
)
from quant_lab.live.operations.market_recording import (
    MarketDataStreaming as MarketDataStreaming,
)
from quant_lab.live.operations.market_recording import (
    bar_digest as bar_digest,
)
from quant_lab.market_data.market_data_store import MarketDataStore
from quant_lab.market_data.sessions import regular_session_schedule

logging.disable(logging.CRITICAL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--check-keychain", action="store_true")
    mode.add_argument("--date", type=date.fromisoformat, metavar="YYYY-MM-DD")
    mode.add_argument("--now", action="store_true")
    mode.add_argument("--verify", action="store_true")
    parser.add_argument("--directory", type=Path, required=True)
    options = parser.parse_args()
    if options.verify:
        try:
            return verify(options.directory)
        except Exception as exc:
            print(f"FAIL incomplete_or_unreadable_run {safe_error(exc)}")
            return 1
    if version("webull-openapi-python-sdk") != "3.1.2":
        raise SystemExit("FAIL expected Webull SDK 3.1.2")
    if options.check or options.check_keychain:
        if options.check_keychain:
            read_keychain()
        print(
            "PASS imports" + (" and keychain access" if options.check_keychain else "")
        )
        return 0

    if any(options.directory.iterdir()):
        raise SystemExit("FAIL directory_not_empty")
    day = datetime.now(ET).date() if options.now else options.date
    schedule = regular_session_schedule(day.isoformat(), day.isoformat())
    if schedule.empty or schedule.iloc[0]["open"].tz_convert(ET).time() != wall_time(
        9, 30
    ):
        raise SystemExit("FAIL no 09:30 ET regular session on the specified date")
    start = datetime.combine(day, wall_time(9, 29, 35), ET)
    end = datetime.combine(day, wall_time(9, 40, 15), ET)
    if options.now:
        now = datetime.now(ET)
        close = schedule.iloc[0]["close"].tz_convert(ET)
        if not schedule.iloc[0]["open"] <= now < close:
            raise SystemExit("FAIL outside_regular_session")
        if next_complete_bar_end(now) > close + timedelta(seconds=5):
            raise SystemExit("FAIL too_late_for_complete_bar")
    elif datetime.now(ET) >= start:
        raise SystemExit("FAIL scheduled_start_in_past")
    try:
        with TemporaryDirectory(prefix="quant-lab-webull-") as token_dir:
            client = create_client(token_dir)
            print("AUTH_START Webullアプリに承認が出た場合は今操作してください")
            try:
                client.prepare()
            except Exception as exc:
                print(f"FAIL authentication {safe_error(exc)}")
                return 1
            if options.now:
                now = datetime.now(ET)
                if now >= close or next_complete_bar_end(now) > close + timedelta(
                    seconds=5
                ):
                    raise SystemExit(
                        "FAIL authentication_completed_too_late_for_complete_bar"
                    )
                end = min(
                    next_complete_bar_end(now) + timedelta(minutes=5, seconds=10),
                    close + timedelta(seconds=15),
                )
                print(
                    f"AUTH_OK 観測開始 observation_end_local={end.astimezone().isoformat()}"
                )
                with closing(
                    MarketDataStore(options.directory / "market.sqlite")
                ) as store:
                    return observe(
                        day, end, client, store, options.directory, immediate=True
                    )
            if datetime.now(ET) >= start:
                raise SystemExit("FAIL authentication_completed_after_scheduled_start")
            print("AUTH_OK 初期認証完了。同じクライアントで待機します")
            print(
                f"scheduled_local={start.astimezone().isoformat()} scheduled_ET={start.isoformat()}"
            )
            while (remaining := (start - datetime.now(ET)).total_seconds()) > 0:
                time.sleep(min(remaining, 1))
            if (datetime.now(ET) - start).total_seconds() >= 10:
                raise SystemExit("FAIL scheduled_start_missed")
            with closing(MarketDataStore(options.directory / "market.sqlite")) as store:
                return observe(day, end, client, store, options.directory)
    except Exception as exc:
        print(f"FAIL setup_or_probe_error {safe_error(exc)}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
