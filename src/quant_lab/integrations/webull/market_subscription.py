"""Register U.S. stock market data on an established Webull MQTT session."""

from collections.abc import Sequence
from typing import Literal, Protocol

MarketDataType = Literal["QUOTE", "SNAPSHOT", "TICK"]


class _SubscriptionResponse(Protocol):
    @property
    def status_code(self) -> int: ...


class MarketSubscriptionAPI(Protocol):
    """The subscribe interface of Webull SDK's MarketDataStreaming."""

    def subscribe(
        self,
        session_id: str,
        symbols: list[str],
        category: str,
        sub_types: list[str],
        *,
        depth: int | None = None,
    ) -> _SubscriptionResponse: ...


class MarketSubscriptionHTTPError(Exception):
    """The subscription endpoint returned a non-success HTTP response."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"Webull subscription returned HTTP {status_code}")


def register_market_subscription(
    api: MarketSubscriptionAPI,
    session_id: str,
    symbols: Sequence[str],
    data_types: Sequence[MarketDataType],
) -> None:
    """Register the requested symbols and types using the current session ID.

    Use MarketDataStreaming(connected_client.api_client) for api and
    connected_client.get_session_id() for session_id. Pass the current session
    ID again after reconnecting. A normal return means HTTP 200 was received.
    SDK server and transport exceptions propagate with their original types.
    """
    depth = 1 if "QUOTE" in data_types else None
    response = api.subscribe(session_id, list(symbols), "US_STOCK", list(data_types), depth=depth)
    if response.status_code != 200:
        raise MarketSubscriptionHTTPError(response.status_code)
