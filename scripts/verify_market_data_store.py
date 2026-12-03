"""One-shot read-only AAPL probe; emits counts and quality codes only."""

import argparse
import hashlib
import json
import logging
import math
import select
import signal
import subprocess
import time
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from datetime import time as wall_time
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zoneinfo import ZoneInfo

from webull.core.retry.retry_condition import RetryCondition  # type: ignore[import-untyped,import-not-found]
from webull.data.data_streaming_client import DataStreamingClient  # type: ignore[import-untyped,import-not-found]
from webull.data.quotes.market_streaming_data import MarketDataStreaming  # type: ignore[import-untyped,import-not-found]

from quant_lab.integrations.webull.market_stream import MarketStream, StreamStatus
from quant_lab.market_data.five_minute_bars import FiveMinuteBars, TradeDisposition
from quant_lab.market_data.market_data_store import MarketDataStore
from quant_lab.market_data.sessions import regular_session_schedule

ET = ZoneInfo("America/New_York")
SYMBOL = "AAPL"
KEYCHAIN_SERVICES = ("Webull OpenAPI App Key", "Webull OpenAPI App Secret")
logging.disable(logging.CRITICAL)


class Deadline(BaseException):
    pass


class NoRetry:
    def should_retry(self, context):
        return RetryCondition.NO_RETRY


class PreauthenticatedClient(DataStreamingClient):
    _prepared = False

    def prepare(self):
        # Run SDK 3.1.2's normal authentication, including any app approval.
        super()._init_client()
        self._prepared = True

    def _init_client(self):
        # The scheduled SDK loop uses the very same authenticated API client.
        if not self._prepared:
            raise RuntimeError("Webull authentication must complete before scheduling")


def stop(*_):
    raise TimeoutError("SDK loop exceeded observation deadline")


def read_credentials():
    values = []
    for label, service in zip(
        ("app_key", "app_secret"), KEYCHAIN_SERVICES, strict=True
    ):
        try:
            result = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
                capture_output=True,
                text=True,
                timeout=8,
            )
        except subprocess.TimeoutExpired:
            raise SystemExit(f"FAIL keychain_timeout field={label}") from None
        value = result.stdout.rstrip("\r\n")
        if result.returncode or not value:
            raise SystemExit(
                f"FAIL keychain_unavailable field={label} exit={result.returncode}"
            )
        values.append(value)
    return values


def safe_error(exc):
    codes = []
    for name in ("status_code", "http_status", "error_code", "errno"):
        value = getattr(exc, name, None)
        if type(value) is int:
            codes.append(f"{name}={value}")
    if getattr(exc, "status_code", None) in (401, 403):
        return "authentication_or_permission_denied " + " ".join(codes)
    return " ".join([type(exc).__name__, *codes])


def bar_digest(result):
    bar = result.bar
    fields = [
        result.symbol,
        result.start.isoformat(),
        result.end.isoformat(),
        bar.open,
        bar.high,
        bar.low,
        bar.close,
        bar.volume,
        result.source,
        result.issues,
    ]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def verify(directory):
    if not (directory / "market.sqlite").is_file():
        raise FileNotFoundError
    summary = json.loads((directory / "counts.json").read_text())
    with closing(MarketDataStore(directory / "market.sqlite")) as store:
        receipts = Counter(
            reason.value if reason else "not_ready" for _, _, reason in store.trades()
        )
        saved = [bar_digest(result) for result in store.bars()]
    trades_ok = (
        receipts == summary["dispositions"]
        and sum(receipts.values()) == summary["m2"]
        and summary["sdk"] >= summary["m2"]
        and receipts["accepted"] > 0
    )
    bars_ok = saved == summary["bars"]
    print(
        f"sdk_callbacks={summary['sdk']} m2_normalized={summary['m2']} m3={summary['dispositions']}"
    )
    print(f"saved_receipts={sum(receipts.values())} receipt_match={trades_ok}")
    print(
        f"m3_usable={len(summary['bars'])} saved_bars={len(saved)} content_match={bars_ok}"
    )
    print(
        "bar_storage="
        + ("PASS" if saved and bars_ok else "UNCONFIRMED" if bars_ok else "FAIL")
    )
    return int(not (trades_ok and saved and bars_ok and summary["observation_ok"]))


def next_complete_bar_end(now):
    boundary = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    return boundary + timedelta(minutes=10, seconds=5)


def observe(day, end, client, store, directory, *, immediate=False):
    raw_ticks = m2_ticks = 0
    dispositions = Counter()
    confirmed = []
    bars = None
    disconnect_rc = None
    registration_before_open = False
    problem = None
    original_select = select.select

    def on_trade(trade):
        nonlocal m2_ticks
        m2_ticks += 1
        reason = bars.add_trade(trade) if bars is not None else None
        dispositions[reason.value if reason else "not_ready"] += 1
        store.save_trade(str(m2_ticks), trade, reason)

    stream = MarketStream(client, MarketDataStreaming, [SYMBOL], on_trade)
    connect = client.on_connect_success
    receive = client.on_quotes_message
    disconnect = client.on_disconnect

    def registered(*args):
        nonlocal bars, registration_before_open
        connect(*args)
        if bars is not None or stream.status(SYMBOL) in (
            StreamStatus.WAITING_FOR_REGISTRATION, StreamStatus.DISCONNECTED
        ):
            return
        covered_from = datetime.now(UTC)
        registration_before_open = covered_from.astimezone(ET).time() <= wall_time(
            9, 30
        )
        if immediate and next_complete_bar_end(covered_from) >= end:
            raise RuntimeError("subscription_too_late_for_complete_bar")
        bars = FiveMinuteBars(SYMBOL, day, covered_from)
        print(f"registered_before_open={registration_before_open}")

    def counted(sdk_client, topic, payload):
        nonlocal raw_ticks
        raw_ticks += int(topic == "tick")
        receive(sdk_client, topic, payload)

    def disconnected(sdk_client, userdata, rc):
        nonlocal disconnect_rc
        disconnect(sdk_client, userdata, rc)
        disconnect_rc = rc
        if bars is not None:
            bars.disconnect()

    def poll():
        if bars is None:
            return
        for result in bars.finalize():
            window = result.start.tz_convert(ET).strftime("%H:%M")
            if result.bar is not None:
                confirmed.append(bar_digest(result))
                store.save_bar(result)
            reasons = ",".join(issue.value for issue in result.issues) or "-"
            print(f"window_et={window} source={result.source or '-'} reasons={reasons}")

    def polling_select(read, write, exceptional, timeout=None):
        poll()
        if datetime.now(ET) >= end:
            raise Deadline
        return original_select(read, write, exceptional, timeout)

    client.on_connect_success = registered
    client.on_quotes_message = counted
    client.on_disconnect = disconnected
    select.select = polling_select
    previous_alarm = signal.signal(signal.SIGALRM, stop)
    signal.alarm(max(1, 5 + math.ceil((end - datetime.now(ET)).total_seconds())))
    try:
        client.connect_and_loop_forever(timeout=0.25, logger_enable=False)
        problem = "sdk_loop_ended_early"
    except Deadline:
        pass
    except Exception as exc:
        problem = (
            str(exc)
            if type(exc) is RuntimeError
            and exc.args == ("subscription_too_late_for_complete_bar",)
            else f"sdk_error {safe_error(exc)}"
        )
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_alarm)
        select.select = original_select
        poll()
        remote_rc = disconnect_rc
        try:
            if client.socket() is not None:
                print(f"disconnect_request_rc={client.disconnect()}")
        except Exception as exc:
            problem = problem or f"disconnect_error {safe_error(exc)}"

    accepted = dispositions.pop(TradeDisposition.ACCEPTED.value, 0)
    print(
        f"sdk_tick_callbacks={raw_ticks} m2_normalized={m2_ticks} m3_accepted={accepted}"
    )
    print(
        f"sdk_not_forwarded_by_m2={raw_ticks - m2_ticks} m3_exclusions={dict(sorted(dispositions.items()))}"
    )
    failures = []
    if problem:
        failures.append(problem)
    if remote_rc is not None:
        failures.append(f"remote_disconnect rc={remote_rc}")
    if not immediate and not registration_before_open:
        failures.append("coverage_did_not_start_by_open")
    if not raw_ticks:
        failures.append("no_sdk_tick_callbacks")
    if not accepted:
        failures.append("no_m3_accepted_trades")
    if raw_ticks < m2_ticks or m2_ticks != accepted + sum(dispositions.values()):
        failures.append("counter_mismatch")
    dispositions["accepted"] = accepted
    (directory / "counts.json").write_text(
        json.dumps(
            dict(
                dispositions=dispositions,
                sdk=raw_ticks,
                m2=m2_ticks,
                bars=confirmed,
                observation_ok=not failures,
            )
        )
    )

    if failures:
        print("FAIL " + " | ".join(failures))
        return 1
    print("observation_finished")
    return 0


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
            read_credentials()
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
        credentials = read_credentials()
        with TemporaryDirectory(prefix="quant-lab-webull-") as token_dir:
            client = PreauthenticatedClient(
                *credentials,
                "jp",
                uuid4().hex,
                http_host="api.webull.co.jp",
                mqtt_host="data-api.webull.co.jp",
                mqtt_port=8883,
                tls_enable=True,
                transport="websockets",
                retry_policy=NoRetry(),
            )
            del credentials
            client.set_token_dir(token_dir)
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
