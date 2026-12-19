"""SDK loop controls shared by the read-only streaming probes."""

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
