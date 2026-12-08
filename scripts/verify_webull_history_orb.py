"""Observe the first seven AAPL RTH bars, or compare a saved run after close."""

import argparse
import json
import logging
import select
import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pandas as pd
from webull.data.quotes.market_data import MarketData  # type: ignore[import-untyped]

from quant_lab.integrations.webull.market_history import WebullMarketHistory, select_m5
from quant_lab.integrations.webull.market_stream import MarketStream, StreamStatus
from quant_lab.live.orb_observation import INTERVAL, Observation, OrbObservation
from quant_lab.live.signal_service import DEFAULT_MAX_AGE
from quant_lab.market_data.five_minute_bars import BarResult, complete_from_history
from quant_lab.market_data.models import Bar, Session
from quant_lab.market_data.sessions import regular_session_schedule
from quant_lab.strategies.entry import Orb
from scripts.verify_market_data_store import (
    MarketDataStreaming,
    NoRetry,
    PreauthenticatedClient,
    read_credentials,
    safe_error,
)
from scripts.verify_signal_service import (
    ET,
    SYMBOL,
    ObservationComplete,
    ObservationTimeout,
    ProbeClient,
    _timeout,
)

WINDOWS = 7
HTTP_LIMIT = 140


def _values(bar: Bar | None) -> list[float] | None:
    if bar is None:
        return None
    return [bar.open, bar.high, bar.low, bar.close, bar.volume]


def _record(observed: Observation) -> dict:
    result = observed.result
    evaluation = observed.evaluation
    return {
        "symbol": result.symbol,
        "start": result.start.isoformat(),
        "end": result.end.isoformat(),
        "source": result.source,
        "issues": list(result.issues),
        "http_received_at": (
            observed.http_received_at.isoformat() if observed.http_received_at else None
        ),
        "attempts": observed.attempts,
        "skip_reason": observed.skip_reason,
        "ohlcv": _values(result.bar),
        "evaluation": evaluation.status if evaluation else None,
        "signal_id": evaluation.signal.signal_id
        if evaluation and evaluation.signal
        else None,
    }


def _observe(client: ProbeClient, http: WebullMarketHistory, session: Session) -> dict:
    end = session.open + WINDOWS * INTERVAL
    deadline = end + DEFAULT_MAX_AGE
    observation: OrbObservation | None = None
    rows: list[dict] = []
    ticks = calls = 0
    disconnected = False
    original_select = select.select

    def lookup(symbol: str, start: pd.Timestamp, stop: pd.Timestamp):
        nonlocal calls
        if calls >= HTTP_LIMIT:
            raise RuntimeError("history_request_limit")
        calls += 1
        return http(symbol, start, stop)

    def on_trade(trade):
        nonlocal ticks
        if observation is not None and session.open <= trade.trade_time < end:
            ticks += 1
            observation.add_trade(trade)

    stream = MarketStream(client, MarketDataStreaming, [SYMBOL], on_trade)
    connect = client.on_connect_success

    with ThreadPoolExecutor(max_workers=1) as worker:

        def registered(sdk_client: object, api_client: object, session_id: str) -> None:
            nonlocal observation
            connect(sdk_client, api_client, session_id)
            now = datetime.now(UTC)
            if observation is None:
                if now > session.open:
                    raise ObservationTimeout
                observation = OrbObservation(
                    SYMBOL,
                    session,
                    now,
                    Orb(),
                    lookup,
                    worker.submit,
                )
                signal.setitimer(
                    signal.ITIMER_REAL, (deadline - now).total_seconds() + 5
                )
                print("REGISTERED AAPL RTH", flush=True)

        def polling_select(read, write, exceptional, timeout=None):
            nonlocal disconnected
            if observation is not None:
                if stream.status(SYMBOL) is StreamStatus.DISCONNECTED:
                    disconnected = True
                    observation.disconnect()
                for outcome in observation.poll():
                    if outcome.result.start >= end:
                        continue
                    row = _record(outcome)
                    rows.append(row)
                    print(
                        json.dumps(
                            {key: value for key, value in row.items() if key != "ohlcv"}
                        ),
                        flush=True,
                    )
                if len(rows) == WINDOWS or datetime.now(UTC) >= deadline:
                    raise ObservationComplete
            return original_select(read, write, exceptional, timeout)

        client.on_connect_success = registered
        previous_alarm = signal.signal(signal.SIGALRM, _timeout)
        select.select = polling_select
        problem = None
        try:
            signal.setitimer(signal.ITIMER_REAL, 30)
            client.connect_and_loop_forever(timeout=0.25, logger_enable=False)
            if len(rows) != WINDOWS:
                problem = "sdk_loop_ended_early"
        except ObservationComplete:
            pass
        except ObservationTimeout:
            problem = (
                "observation_timeout"
                if observation is not None
                else "registration_too_late_or_timed_out"
            )
        except Exception as exc:
            problem = safe_error(exc)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_alarm)
            select.select = original_select
            try:
                if client.socket() is not None:
                    client.disconnect()
            except Exception as exc:
                problem = problem or safe_error(exc)

    if disconnected:
        problem = problem or "remote_disconnect"
    return {
        "date": session.date,
        "ticks": ticks,
        "http_calls": calls,
        "problem": problem,
        "bars": rows,
    }


def _compare(history: WebullMarketHistory, session: Session, run: dict) -> int:
    end = session.open + WINDOWS * INTERVAL
    payload, _ = history.fetch(SYMBOL, session.open, end, count=WINDOWS)
    failed = False
    incomplete = False
    rows = {row["start"]: row for row in run["bars"]}
    for i in range(WINDOWS):
        start = session.open + i * INTERVAL
        stop = start + INTERVAL
        row = rows.get(start.isoformat())
        candidate = select_m5(payload, SYMBOL, start, stop)
        reference = complete_from_history(
            BarResult(SYMBOL, start, stop, None, None, ()), candidate
        )
        if candidate is not None and reference.bar is None:
            print(f"FAIL invalid_reference {start.isoformat()}")
            failed = True
        elif row is None or row["ohlcv"] is None or reference.bar is None:
            print(f"UNCONFIRMED missing_bar {start.isoformat()}")
            incomplete = True
        elif row["ohlcv"] != _values(reference.bar):
            print(f"FAIL ohlcv_mismatch {start.isoformat()} source={row['source']}")
            failed = True
        else:
            print(f"PASS ohlcv_match {start.isoformat()} source={row['source']}")
    complete = _report_run(run)
    return 1 if failed or complete == 1 else 2 if incomplete or complete == 2 else 0


def _report_run(run: dict) -> int:
    if run["problem"]:
        print(f"FAIL {run['problem']}")
        return 1
    if any(
        row["skip_reason"] in ("history_failed", "history_invalid")
        for row in run["bars"]
    ):
        print("FAIL history_response")
        return 1
    rows = run["bars"]
    confirmed = (
        run["ticks"] > 0
        and len(rows) == WINDOWS
        and any(row["source"] == "history" for row in rows)
        and all(row["evaluation"] in ("signal", "no_signal") for row in rows)
    )
    print(
        f"{'PASS' if confirmed else 'UNCONFIRMED'} observation "
        f"ticks={run['ticks']} bars={len(rows)} http_calls={run['http_calls']}"
    )
    return 0 if confirmed else 2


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
    path = args.file.resolve()
    if Path(__file__).resolve().parents[1] in path.parents:
        parser.error("file must be outside the repository")
    day = args.session_date.isoformat()
    now = datetime.now(UTC)
    schedule = regular_session_schedule(day, day)
    if schedule.empty:
        print("UNCONFIRMED no_RTH_session")
        return 2
    row = schedule.iloc[0]
    session = Session(day, pd.Timestamp(row["open"]), pd.Timestamp(row["close"]))
    if args.mode == "observe":
        if not session.open - timedelta(minutes=15) <= now < session.open:
            print(
                f"UNCONFIRMED start_within_15_min_before_open open_ET={session.open.tz_convert(ET)}"
            )
            return 2
        if path.exists():
            parser.error("observation file already exists")
    else:
        if now < session.close + timedelta(minutes=30):
            print("UNCONFIRMED wait_until_close_plus_30_min")
            return 2
        run = json.loads(path.read_text())
        if run["date"] != day:
            parser.error("saved observation has a different session date")

    logging.disable(logging.CRITICAL)
    with TemporaryDirectory(prefix="quant-lab-webull-orb-token-") as token_dir:
        client = PreauthenticatedClient(
            *read_credentials(),
            "jp",
            uuid4().hex,
            http_host="api.webull.co.jp",
            mqtt_host="data-api.webull.co.jp",
            mqtt_port=8883,
            tls_enable=True,
            transport="websockets",
            retry_policy=NoRetry(),
        )
        client.set_token_dir(token_dir)
        print(
            "AUTH_START Webullアプリに承認が表示されたら手元で承認してください。",
            flush=True,
        )
        client.prepare()
        history = WebullMarketHistory(MarketData(client.api_client))
        if args.mode == "compare":
            return _compare(history, session, run)
        run = _observe(client, history, session)
        with path.open("x") as output:
            json.dump(run, output, indent=2)
        return _report_run(run)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("UNCONFIRMED cancelled")
        raise SystemExit(130) from None
    except Exception as exc:
        print(f"FAIL {safe_error(exc)}")
        raise SystemExit(1) from None
