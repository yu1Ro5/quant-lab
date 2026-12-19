"""Record and verify a single Webull market data observation."""

import hashlib
import json
import math
import time
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from datetime import time as wall_time
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from webull.data.quotes.market_streaming_data import MarketDataStreaming  # type: ignore[import-untyped,import-not-found]

from quant_lab.integrations.webull.market_stream import MarketStream, StreamStatus
from quant_lab.integrations.webull.recording_client import create_client, safe_error
from quant_lab.live.operations.stream_probe import disconnect_stream, run_stream
from quant_lab.market_data.five_minute_bars import (
    DEFAULT_GRACE,
    FiveMinuteBars,
    TradeDisposition,
)
from quant_lab.market_data.market_data_store import MarketDataStore
from quant_lab.market_data.sessions import regular_session_schedule

ET = ZoneInfo("America/New_York")
SYMBOL = "AAPL"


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


class Deadline(BaseException):
    pass


def stop(*_):
    raise TimeoutError("SDK loop exceeded observation deadline")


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
            StreamStatus.WAITING_FOR_REGISTRATION,
            StreamStatus.DISCONNECTED,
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

    def collect():
        if bars is None:
            return
        for result in bars.finalize():
            window = result.start.tz_convert(ET).strftime("%H:%M")
            if result.bar is not None:
                confirmed.append(bar_digest(result))
                store.save_bar(result)
            reasons = ",".join(issue.value for issue in result.issues) or "-"
            print(f"window_et={window} source={result.source or '-'} reasons={reasons}")

    def poll():
        collect()
        if datetime.now(ET) >= end:
            raise Deadline

    client.on_connect_success = registered
    client.on_quotes_message = counted
    client.on_disconnect = disconnected
    try:
        run_stream(
            client,
            poll,
            watchdog_seconds=max(
                1, 5 + math.ceil((end - datetime.now(ET)).total_seconds())
            ),
            on_timeout=stop,
        )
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
        collect()
        remote_rc = disconnect_rc
        try:
            if (result := disconnect_stream(client)) is not None:
                print(f"disconnect_request_rc={result}")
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
