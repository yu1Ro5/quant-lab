"""Send fault changes to a caller-supplied notification sink."""

from collections.abc import Callable

from .trading_health_check import TradingFault


class TradingNotifier:
    """Track a single monitored scope per instance, called serially."""

    def __init__(self, send: Callable[[tuple[TradingFault, ...]], None]) -> None:
        self._send = send
        self._reported: tuple[TradingFault, ...] = ()

    def report(self, faults: tuple[TradingFault, ...]) -> None:
        """Report changes while faulted, retrying on the next call if delivery fails."""
        if faults and faults != self._reported:
            self._send(faults)
        self._reported = faults
