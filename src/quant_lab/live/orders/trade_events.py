"""Subscribe to normalized trade events and apply them to local order records."""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

from .fill_application import FillNotification
from .order_state import OrderState
from .trade_state_store import TradeStateStore


@dataclass(frozen=True)
class OrderStateNotification:
    environment: str
    account_id: str
    client_order_id: str
    state: OrderState


type TradeEvent = OrderStateNotification | FillNotification


class TradeEventSource(Protocol):
    def subscribe(self, *, environment: str, account_id: str) -> Iterator[TradeEvent]:
        """Establish a subscription and return its normalized events.

        Iterator exhaustion or ConnectionError signals a disconnected stream.
        """
        ...


class TradeEventSubscriber:
    """Process one environment and account on the store's owning thread."""

    def __init__(
        self,
        source: TradeEventSource,
        store: TradeStateStore,
        *,
        environment: str,
        account_id: str,
    ) -> None:
        self._source = source
        self._store = store
        self._environment = environment
        self._account_id = account_id
        self._events: Iterator[TradeEvent] | None = None
        self._reconciliation_required = False

    @property
    def reconciliation_required(self) -> bool:
        """Report whether this subscriber has detected a gap in delivery."""
        return self._reconciliation_required

    def process_next(self) -> None:
        """Apply one notification, or try to resubscribe once after a disconnect.

        A failed subscription raises to the caller and can be retried on the
        next call. The reconciliation requirement lasts for this subscriber's
        lifetime once a disconnect is detected.
        """
        if self._events is None:
            self._events = self._subscribe()
        try:
            event = next(self._events)
        except StopIteration, ConnectionError:
            self._reconciliation_required = True
            self._events = None
            self._events = self._subscribe()
            return

        if (event.environment, event.account_id) != (
            self._environment,
            self._account_id,
        ):
            raise ValueError("trade event is outside the subscription scope")

        if isinstance(event, OrderStateNotification):
            self._store.apply_order_event(
                environment=event.environment,
                account_id=event.account_id,
                client_order_id=event.client_order_id,
                status=event.state.status,
                filled_quantity=event.state.filled_quantity,
            )
        else:
            self._store.apply_fill(event)

    def _subscribe(self) -> Iterator[TradeEvent]:
        return self._source.subscribe(
            environment=self._environment, account_id=self._account_id
        )
