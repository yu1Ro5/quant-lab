"""Receive U.S. stock trades through the Webull SDK's decoded MQTT callbacks."""

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from math import isfinite
from threading import Lock
from time import monotonic as monotonic_clock
from typing import Literal, Protocol

from quant_lab.integrations.webull.market_subscription import (
    MarketSubscriptionAPI,
    register_market_subscription,
)

logger = logging.getLogger(__name__)
DEFAULT_STALL_SECONDS = 30.0
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class MarketTrade:
    """One trade with UTC timestamps, USD per share and quantity in shares."""

    symbol: str
    trade_time: datetime
    received_at: datetime
    price_usd: Decimal
    quantity_shares: Decimal
    data_type: Literal["TICK"] = "TICK"


class StreamStatus(Enum):
    WAITING_FOR_REGISTRATION = "waiting_for_registration"
    RECEIVING = "receiving"
    STALLED = "stalled"
    DISCONNECTED = "disconnected"


class MarketStreamClient(Protocol):
    """Callback slots on DataStreamingClient (Webull SDK 3.1.2)."""

    on_connect_success: Callable[[object, object, str], None]
    on_quotes_message: Callable[[object, str, object], None]
    on_disconnect: Callable[[object, object, int], None]


def _normalize_trade(payload: object, received_at: datetime) -> MarketTrade:
    basic = getattr(payload, "basic", None)
    symbol = getattr(basic, "symbol", None)
    trade_time = getattr(payload, "time", None)
    price = getattr(payload, "price", None)
    volume = getattr(payload, "volume", None)

    if not isinstance(symbol, str) or not symbol or any(c.isspace() for c in symbol):
        raise ValueError("invalid symbol")
    # Contemporary Unix milliseconds have 13 digits; reject seconds and
    # microseconds rather than converting them to plausible-looking trade times.
    if not isinstance(trade_time, str) or not re.fullmatch(r"[1-9][0-9]{12}", trade_time):
        raise ValueError("invalid trade time")
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
        raise ValueError("invalid trade price")
    if not isinstance(volume, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", volume):
        raise ValueError("invalid trade volume")
    quantity = Decimal(volume)
    if quantity <= 0:
        raise ValueError("invalid trade volume")

    return MarketTrade(
        symbol=symbol,
        trade_time=_EPOCH + timedelta(milliseconds=int(trade_time)),
        received_at=received_at,
        price_usd=price,
        quantity_shares=quantity,
    )


class MarketStream:
    """Install callbacks before starting the caller-owned SDK connection.

    Pass the SDK's MarketDataStreaming class as subscription_api_factory.
    Each instance handles one connection and one registration attempt. SDK
    callbacks run serially on the receive loop; callers can poll status from
    another thread. The trade callback runs on the SDK loop and should return
    promptly.
    """

    def __init__(
        self,
        client: MarketStreamClient,
        subscription_api_factory: Callable[[object], MarketSubscriptionAPI],
        symbols: Sequence[str],
        on_trade: Callable[[MarketTrade], None],
        *,
        stall_seconds: float = DEFAULT_STALL_SECONDS,
        monotonic: Callable[[], float] = monotonic_clock,
        utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not isfinite(stall_seconds) or stall_seconds <= 0:
            raise ValueError("stall_seconds must be finite and positive")
        self._symbols = tuple(symbols)
        if not self._symbols:
            raise ValueError("at least one symbol is required")
        self._subscription_api_factory = subscription_api_factory
        self._on_trade = on_trade
        self._stall_seconds = stall_seconds
        self._monotonic = monotonic
        self._utc_now = utc_now
        self._lock = Lock()
        self._registration_attempted = False
        self._disconnected = False
        self._last_received: dict[str, float] = {}

        client.on_quotes_message = self._receive
        client.on_disconnect = self._disconnect
        client.on_connect_success = self._register

    def _register(self, client: object, api_client: object, session_id: str) -> None:
        with self._lock:
            if self._registration_attempted or self._disconnected:
                return
            self._registration_attempted = True
        register_market_subscription(
            self._subscription_api_factory(api_client), session_id, self._symbols, ("TICK",)
        )
        with self._lock:
            registered_at = self._monotonic()
            self._last_received = dict.fromkeys(self._symbols, registered_at)

    def _receive(self, client: object, topic: str, payload: object) -> None:
        if topic != "tick":
            return
        received_at = self._utc_now()
        arrival = self._monotonic()
        try:
            trade = _normalize_trade(payload, received_at)
        except ValueError as exc:
            logger.debug("Discarded Webull tick: %s", exc)
            return

        with self._lock:
            if self._disconnected or trade.symbol not in self._last_received:
                return
            self._last_received[trade.symbol] = arrival
        self._on_trade(trade)

    def _disconnect(self, client: object, userdata: object, rc: int) -> None:
        with self._lock:
            self._disconnected = True

    def status(self, symbol: str) -> StreamStatus:
        """Report per-symbol silence since HTTP 200 or the last valid trade.

        Silence is measured with a monotonic clock. It can occur in a quiet
        market and does not establish data freshness or completeness.
        """
        with self._lock:
            if symbol not in self._symbols:
                raise KeyError(symbol)
            if self._disconnected:
                return StreamStatus.DISCONNECTED
            last_received = self._last_received.get(symbol)
            if last_received is None:
                return StreamStatus.WAITING_FOR_REGISTRATION
            if self._monotonic() - last_received >= self._stall_seconds:
                return StreamStatus.STALLED
            return StreamStatus.RECEIVING
