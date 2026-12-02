"""Observe one complete AAPL window on the read-only M2 → M3 → M5 path."""

import argparse
import logging
import select
import signal
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from importlib.metadata import version
from tempfile import TemporaryDirectory
from typing import Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd

from quant_lab.integrations.webull.market_stream import MarketStream, MarketStreamClient
from quant_lab.integrations.webull.market_subscription import (
    MarketSubscriptionAPI,
    MarketSubscriptionHTTPError,
)
from quant_lab.live.signal_service import EvaluationStatus, PositionState, SignalService
from quant_lab.market_data.five_minute_bars import DEFAULT_GRACE, FiveMinuteBars
from quant_lab.market_data.models import MarketTrade, Session
from quant_lab.market_data.sessions import regular_session_schedule
from quant_lab.strategies.entry import Orb

SYMBOL = "AAPL"
ET = ZoneInfo("America/New_York")
INTERVAL = pd.Timedelta(minutes=5)


class ProbeClient(MarketStreamClient, Protocol):
    """SDK methods used by the read-only probe."""

    def connect_and_loop_forever(
        self, *, timeout: float, logger_enable: bool
    ) -> None: ...

    def socket(self) -> object | None: ...

    def disconnect(self) -> int: ...


class ObservationComplete(BaseException):
    """Leave the synchronous SDK receive loop without invoking SDK retries."""


class InsufficientTime(Exception):
    """Registration crossed the last viable start of a window."""


class ObservationTimeout(BaseException):
    """The SDK stopped returning to the polling loop."""


def session_at(now: datetime) -> Session | None:
    day = now.astimezone(ET).date().isoformat()
    schedule = regular_session_schedule(day, day)
    if schedule.empty:
        return None
    row = schedule.iloc[0]
    opened, closed = pd.Timestamp(row["open"]), pd.Timestamp(row["close"])
    if opened <= now < closed:
        return Session(day, opened, closed)
    return None


def first_full_window(
    now: datetime, session: Session
) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """Choose a window starting strictly after subscription confirmation."""
    if not session.open <= now < session.close:
        return None
    steps = (pd.Timestamp(now) - session.open) // INTERVAL + 1
    start = session.open + steps * INTERVAL
    end = start + INTERVAL
    if end > session.close:
        return None
    return start, end + DEFAULT_GRACE


def show_window(label: str, start: pd.Timestamp, deadline: pd.Timestamp) -> None:
    print(
        f"{label} start_ET={start.tz_convert(ET).isoformat()} "
        f"end_ET={deadline.tz_convert(ET).isoformat()} "
        f"start_local={start.to_pydatetime().astimezone().isoformat()} "
        f"end_local={deadline.to_pydatetime().astimezone().isoformat()}",
        flush=True,
    )


def _timeout(*_: object) -> None:
    raise ObservationTimeout


def observe(
    client: ProbeClient,
    subscription_api: Callable[[object], MarketSubscriptionAPI],
    session: Session,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    """Run the SDK on this thread so receipts and finalization are serialized."""
    bars: FiveMinuteBars | None = None
    window: tuple[pd.Timestamp, pd.Timestamp] | None = None
    sdk_ticks = m2_ticks = usable = 0
    outcomes: Counter[str] = Counter()
    issues: Counter[str] = Counter()
    service = SignalService.for_orb(Orb())
    problem = None
    disconnected_early = False

    def on_trade(trade: MarketTrade) -> None:
        nonlocal m2_ticks
        m2_ticks += 1
        if bars is not None:
            bars.add_trade(trade)

    MarketStream(client, subscription_api, [SYMBOL], on_trade, utc_now=clock)
    connect = client.on_connect_success
    receive = client.on_quotes_message
    disconnect = client.on_disconnect

    def registered(sdk_client: object, api_client: object, session_id: str) -> None:
        nonlocal bars, window
        connect(sdk_client, api_client, session_id)
        if bars is not None:
            return
        covered_from = clock()
        window = first_full_window(covered_from, session)
        if window is None:
            raise InsufficientTime
        start, deadline = window
        bars = FiveMinuteBars(
            SYMBOL, covered_from.astimezone(ET).date(), covered_from, clock=clock
        )
        show_window("registered", start, deadline)
        signal.setitimer(
            signal.ITIMER_REAL, (deadline - covered_from).total_seconds() + 5
        )

    def counted(sdk_client: object, topic: str, payload: object) -> None:
        nonlocal sdk_ticks
        sdk_ticks += int(topic == "tick")
        receive(sdk_client, topic, payload)

    def disconnected(sdk_client: object, userdata: object, rc: int) -> None:
        nonlocal disconnected_early
        disconnect(sdk_client, userdata, rc)
        disconnected_early = True
        if bars is not None:
            bars.disconnect()

    def polling_select(read, write, exceptional, timeout=None):
        nonlocal usable
        if bars is not None and window is not None and clock() >= window[1]:
            for result in bars.finalize():
                if result.start != window[0]:
                    continue
                usable += int(result.bar is not None)
                decision = service.evaluate(
                    result, session, PositionState.FLAT, clock()
                )
                outcomes[decision.status.value] += 1
                issues.update(issue.value for issue in result.issues)
            raise ObservationComplete
        return original_select(read, write, exceptional, timeout)

    client.on_connect_success = registered
    client.on_quotes_message = counted
    client.on_disconnect = disconnected
    original_select = select.select
    previous_alarm = signal.signal(signal.SIGALRM, _timeout)
    select.select = polling_select
    try:
        signal.setitimer(signal.ITIMER_REAL, 30)
        # SDK 3.1.2 uses Paho's select loop. Poll between callbacks so the
        # aggregation sees every receipt delivered by the loop in order.
        client.connect_and_loop_forever(timeout=0.25, logger_enable=False)
        problem = "sdk_loop_ended_early"
    except ObservationComplete:
        pass
    except ObservationTimeout:
        problem = "registration_timeout" if bars is None else "observation_timeout"
    except MarketSubscriptionHTTPError as exc:
        problem = f"registration_http_status={exc.status_code}"
    except InsufficientTime:
        problem = "registration_too_late_for_complete_bar"
    except Exception as exc:
        problem = f"sdk_error={type(exc).__name__}"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_alarm)
        select.select = original_select
        try:
            if client.socket() is not None:
                client.disconnect()
        except Exception as exc:
            problem = problem or f"disconnect_error={type(exc).__name__}"

    received = bars is not None and m2_ticks > 0
    evaluated = outcomes[EvaluationStatus.SIGNAL] + outcomes[EvaluationStatus.NO_SIGNAL]
    skipped = {
        status.value: outcomes[status.value]
        for status in (
            EvaluationStatus.PENDING,
            EvaluationStatus.STALE,
            EvaluationStatus.FUTURE,
        )
        if outcomes[status.value]
    }
    counts_match = (
        sdk_ticks >= m2_ticks
        and sum(outcomes.values()) == 1
        and usable
        == evaluated
        + outcomes[EvaluationStatus.STALE]
        + outcomes[EvaluationStatus.FUTURE]
    )
    print(f"sdk_tick_callbacks={sdk_ticks} m2_normalized={m2_ticks}")
    print(
        f"m3_usable={usable} m5_evaluated={evaluated} m5_signals={outcomes[EvaluationStatus.SIGNAL]}"
    )
    print(f"m5_skipped={skipped} m3_issues={dict(sorted(issues.items()))}")
    print(
        f"connection_receive={'PASS' if received else 'UNCONFIRMED'} "
        f"final_bar={'PASS' if usable else 'UNCONFIRMED'} "
        f"m5_evaluation={'PASS' if evaluated else 'UNCONFIRMED'} "
        f"counts_match={'PASS' if counts_match else 'FAIL'}"
    )
    if disconnected_early:
        print("FAIL remote_disconnect")
    if problem:
        print(f"FAIL {problem}")
    return int(
        not (
            received
            and evaluated
            and counts_match
            and not problem
            and not disconnected_early
        )
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--preflight",
        action="store_true",
        help="check XNYS calendar without SDK or credentials",
    )
    mode.add_argument(
        "--check-sdk",
        action="store_true",
        help="verify SDK imports without authentication",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="authenticate and observe read-only AAPL ticks",
    )
    args = parser.parse_args()

    now = datetime.now(UTC)
    session = session_at(now)
    if not args.check_sdk:
        if session is None:
            print("UNCONFIRMED outside_regular_session")
            return 1
        candidate = first_full_window(now, session)
        if candidate is None:
            print("UNCONFIRMED too_late_for_complete_bar")
            return 1
        show_window("earliest_if_registered_now", *candidate)
        if args.preflight:
            return 0

    # Reuse the M4 probe's SDK and Keychain handling only in its CLI modes.
    logging.disable(logging.CRITICAL)
    try:
        from scripts.verify_market_data_store import (
            MarketDataStreaming,
            NoRetry,
            PreauthenticatedClient,
            read_credentials,
            safe_error,
        )

        if version("webull-openapi-python-sdk") != "3.1.2":
            print("FAIL expected Webull SDK 3.1.2")
            return 1
    except Exception as exc:
        print(f"FAIL sdk_import={type(exc).__name__}")
        return 1
    if args.check_sdk:
        print("PASS Webull SDK 3.1.2 imports")
        return 0

    assert session is not None
    with TemporaryDirectory(prefix="quant-lab-m5-token-") as token_dir:
        try:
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
                "AUTH_START Webullアプリに承認が表示されたら、手元で承認してください。",
                flush=True,
            )
            client.prepare()
        except Exception as exc:
            print(f"FAIL authentication {safe_error(exc)}")
            return 1
        candidate = first_full_window(datetime.now(UTC), session)
        if candidate is None:
            print("UNCONFIRMED authentication_completed_too_late_for_complete_bar")
            return 1
        show_window("authenticated_earliest_if_registered_now", *candidate)
        return observe(client, MarketDataStreaming, session)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("UNCONFIRMED cancelled")
        raise SystemExit(130) from None
