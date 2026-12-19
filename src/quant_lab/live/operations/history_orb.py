"""Observe the first seven AAPL RTH bars, or compare a saved run after close."""

import json
import logging
import select
import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
from webull.data.quotes.market_data import MarketData  # type: ignore[import-untyped]

from quant_lab.integrations.webull.market_history import WebullMarketHistory, select_m5
from quant_lab.integrations.webull.market_stream import MarketStream, StreamStatus
from quant_lab.integrations.webull.recording_client import create_client, safe_error
from quant_lab.live.operations.market_recording import ET, SYMBOL, MarketDataStreaming
from quant_lab.live.operations.stream_probe import (
    ObservationComplete,
    ObservationTimeout,
    ProbeClient,
)
from quant_lab.live.operations.stream_probe import (
    timeout as _timeout,
)
from quant_lab.live.orb_observation import INTERVAL, Observation, OrbObservation
from quant_lab.live.signal_service import DEFAULT_MAX_AGE
from quant_lab.market_data.five_minute_bars import BarResult, complete_from_history
from quant_lab.market_data.models import Bar, Session
from quant_lab.market_data.sessions import regular_session_schedule
from quant_lab.strategies.entry import Orb

ROOT = Path(__file__).resolve().parents[4]
WINDOWS = 7
HTTP_LIMIT = 140
LEAD = timedelta(minutes=15)
SETTLE = timedelta(minutes=30)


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


def _execute(mode: str, day: str, path: Path, sha: str | None) -> int:
    now = datetime.now(UTC)
    schedule = regular_session_schedule(day, day)
    if schedule.empty:
        print("UNCONFIRMED no_RTH_session")
        return 2
    row = schedule.iloc[0]
    session = Session(day, pd.Timestamp(row["open"]), pd.Timestamp(row["close"]))
    if mode == "observe":
        if not session.open - LEAD <= now < session.open:
            print(
                f"UNCONFIRMED start_within_15_min_before_open open_ET={session.open.tz_convert(ET)}"
            )
            return 2
        if path.exists() or path.is_symlink():
            print("FAIL observation_file_already_exists")
            return 1
        if sha is not None:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        if now < session.close + SETTLE:
            print("UNCONFIRMED wait_until_close_plus_30_min")
            return 2
        saved = json.loads(path.read_text())
        if saved["date"] != day:
            print("FAIL different_session_date")
            return 1
        if sha is not None and saved.get("sha") != sha:
            print("FAIL different_observation_commit")
            return 1

    with TemporaryDirectory(prefix="quant-lab-webull-orb-token-") as token_dir:
        client = create_client(token_dir)
        print(
            "AUTH_START Webullアプリに承認が表示されたら手元で承認してください。",
            flush=True,
        )
        client.prepare()
        history = WebullMarketHistory(MarketData(client.api_client))
        if mode == "compare":
            return _compare(history, session, saved)
        if datetime.now(UTC) >= session.open:
            print("FAIL authentication_completed_after_open")
            return 1
        # Reserve the file before subscribing so a second launch cannot race us.
        with path.open("x") as output:
            try:
                result = _observe(client, history, session)
                if sha is not None:
                    result["sha"] = sha
                json.dump(result, output, indent=2)
                output.flush()
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        return _report_run(result)


def run(mode: str, day: str, path: Path, *, sha: str | None = None) -> int:
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        if path.resolve().is_relative_to(ROOT):
            print("FAIL file_must_be_outside_repository")
            return 1
        return _execute(mode, day, path, sha)
    except KeyboardInterrupt:
        print("UNCONFIRMED cancelled")
        return 130
    except Exception as exc:
        print(f"FAIL {safe_error(exc)}")
        return 1
    finally:
        logging.disable(previous)
