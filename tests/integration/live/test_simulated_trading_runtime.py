from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from quant_lab.live.operations.live_runtime import SimulatedTradingRuntime
from quant_lab.live.operations.trading_notification import TradingNotifier
from quant_lab.live.operations.trading_session import active_session
from quant_lab.live.orders.order_intent import (
    OrderIntentStore,
    SubmissionOutcome,
    SubmissionRequest,
)
from quant_lab.live.orders.order_submission import SubmissionSkipped
from tests.live.orders.test_order_dispatch import candidate, default_inputs


class SimulatedTradingRuntimeTests(TestCase):
    def test_calendar_closes_at_early_close_and_on_holiday(self) -> None:
        self.assertIsNone(active_session(datetime(2026, 11, 26, 16, tzinfo=UTC)))
        self.assertIsNotNone(active_session(datetime(2026, 11, 27, 17, 59, tzinfo=UTC)))
        self.assertIsNone(active_session(datetime(2026, 11, 27, 18, tzinfo=UTC)))
        self.assertIsNotNone(active_session(datetime(2026, 7, 6, 13, 30, tzinfo=UTC)))

    def test_multiple_sessions_and_persistent_stop_using_simulated_sender(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / "runtime.sqlite3"
        now = datetime(2026, 11, 27, 17, tzinfo=UTC)
        observed: list[str] = []
        requests: list[SubmissionRequest] = []

        @contextmanager
        def subscriptions() -> Iterator[None]:
            observed.append("subscribe")
            try:
                yield
            finally:
                observed.append("unsubscribe")

        def mock_send(request: SubmissionRequest) -> SubmissionOutcome:
            requests.append(request)
            return SubmissionOutcome.REJECTED

        runtime = self.enterContext(
            closing(
                SimulatedTradingRuntime(
                    path=path,
                    account_id="fake",
                    clock=lambda: now,
                    subscriptions=subscriptions,
                    reconcile=lambda: observed.append("reconcile"),
                    read_faults=lambda: (),
                    recovery_ready=lambda: True,
                    current_candidate=lambda: candidate(now.date().isoformat()),
                    read_risk_inputs=default_inputs,
                    mock_send=mock_send,
                    notifier=TradingNotifier(lambda _: self.fail("unexpected fault")),
                )
            )
        )
        self.assertIs(runtime.tick(), SubmissionOutcome.REJECTED)
        self.assertIs(runtime.tick(), SubmissionSkipped.ALREADY_STARTED)
        now = datetime(2026, 11, 30, 17, tzinfo=UTC)
        with closing(OrderIntentStore(path)) as store:
            store.activate_emergency_stop()
        self.assertIs(runtime.tick(), SubmissionSkipped.EMERGENCY_STOP)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].key.environment, "offline")
        now = datetime(2026, 11, 30, 21, tzinfo=UTC)
        self.assertIsNone(runtime.tick())
        self.assertEqual(
            observed,
            [
                "subscribe",
                "reconcile",
                "reconcile",
                "unsubscribe",
                "subscribe",
                "reconcile",
                "unsubscribe",
            ],
        )
