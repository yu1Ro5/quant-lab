"""SDK loop controls shared by the read-only streaming probes."""

import select
import signal
from collections.abc import Callable
from typing import Protocol

from quant_lab.integrations.webull.market_stream import MarketStreamClient


class ProbeClient(MarketStreamClient, Protocol):
    """SDK methods used by the read-only probe."""

    def connect_and_loop_forever(
        self, *, timeout: float, logger_enable: bool
    ) -> None: ...

    def socket(self) -> object | None: ...

    def disconnect(self) -> int: ...


class ObservationComplete(BaseException):
    """Leave the synchronous SDK receive loop without invoking SDK retries."""


class ObservationTimeout(BaseException):
    """The SDK stopped returning to the polling loop."""


def timeout(*_: object) -> None:
    raise ObservationTimeout


def set_watchdog(seconds: float) -> None:
    signal.setitimer(signal.ITIMER_REAL, seconds)


def run_stream(
    client: ProbeClient,
    poll: Callable[[], None],
    *,
    watchdog_seconds: float,
    on_timeout: Callable[..., None] = timeout,
) -> None:
    """Poll on the SDK thread between callbacks in Webull 3.1.2's Paho loop."""
    original_select = select.select
    previous_alarm = signal.signal(signal.SIGALRM, on_timeout)

    def polling_select(read, write, exceptional, timeout=None):
        poll()
        return original_select(read, write, exceptional, timeout)

    try:
        select.select = polling_select
        set_watchdog(watchdog_seconds)
        client.connect_and_loop_forever(timeout=0.25, logger_enable=False)
    finally:
        select.select = original_select
        set_watchdog(0)
        signal.signal(signal.SIGALRM, previous_alarm)


def disconnect_stream(client: ProbeClient) -> int | None:
    if client.socket() is not None:
        return client.disconnect()
    return None
