import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest import TestCase

from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.order_dispatch import (
    DispatchRiskInputs,
    DispatchSkipped,
    OrderDispatcher,
)
from quant_lab.live.orders.order_intent import (
    OrderIntent,
    OrderIntentConflict,
    OrderIntentKey,
    OrderIntentStore,
    SubmissionOutcome,
    SubmissionRequest,
)
from quant_lab.live.orders.order_submission import SubmissionSkipped, submit_order
from quant_lab.live.orders.risk_check import (
    AccountRiskSnapshot,
    ReconciliationStatus,
    RiskCheckReason,
    RiskCheckResult,
    RiskLimits,
)

TIMEOUT = 5
INTERRUPTED_EXIT_CODE = 17


def candidate(signal_id: str, *, market: bool = False) -> OrderCandidate:
    return OrderCandidate(
        signal_id=signal_id,
        symbol="AAPL",
        direction="BUY",
        quantity=3,
        order_type=OrderType.MARKET if market else OrderType.LIMIT,
        limit_price=None if market else Decimal("200"),
    )


def risk_inputs(
    buying_power: Decimal | None = Decimal("1000"),
    covered: frozenset[OrderIntentKey] | None = frozenset(),
    market_price_ceiling: Decimal | None = None,
) -> DispatchRiskInputs:
    return DispatchRiskInputs(
        account=AccountRiskSnapshot(
            reconciliation=ReconciliationStatus.MATCHED,
            symbol="AAPL",
            cash_trade_eligible=True,
            buying_power=buying_power,
            total_position_value=Decimal(0),
            symbol_position_value=Decimal(0),
            daily_loss=Decimal(0),
        ),
        limits=RiskLimits(
            max_order_value=Decimal("1000"),
            max_total_position_value=Decimal("2000"),
            max_symbol_position_value=Decimal("2000"),
            max_daily_loss=Decimal("100"),
        ),
        covered_reservations=covered,
        market_price_ceiling=market_price_ceiling,
    )


def default_inputs(_: OrderIntentKey, __: OrderCandidate) -> DispatchRiskInputs:
    return risk_inputs()


def allow(_: OrderIntent) -> bool:
    return True


def interrupt(_: SubmissionRequest) -> SubmissionOutcome:
    os._exit(INTERRUPTED_EXIT_CODE)


def dispatch_and_interrupt(path: Path) -> None:
    OrderDispatcher(path, default_inputs, allow, interrupt).dispatch(
        candidate("first"), environment="offline", account_id="cash"
    )
    raise AssertionError("expected a sender interruption")


class TestOrderDispatcher(TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "orders.sqlite"
        self.requests: list[SubmissionRequest] = []

    def send(self, request: SubmissionRequest) -> SubmissionOutcome:
        self.requests.append(request)
        return SubmissionOutcome.ACCEPTED

    @contextmanager
    def store(self) -> Iterator[OrderIntentStore]:
        store = OrderIntentStore(self.path)
        try:
            yield store
        finally:
            store.close()

    def test_same_account_waits_and_deducts_accepted_order(self) -> None:
        self.assert_serialized(SubmissionOutcome.ACCEPTED)

    def test_same_account_waits_and_deducts_unknown_order(self) -> None:
        self.assert_serialized(SubmissionOutcome.UNKNOWN)

    def test_same_account_also_serializes_different_dispatcher_instances(self) -> None:
        self.assert_serialized(SubmissionOutcome.ACCEPTED, another_instance=True)

    def assert_serialized(
        self, outcome: SubmissionOutcome, *, another_instance: bool = False
    ) -> None:
        account = "cash"
        first = OrderIntentKey("offline", account, "first")
        second = OrderIntentKey("offline", account, "second")
        first_sending = Event()
        release_first = Event()
        second_started = Event()
        second_read = Event()
        sent: list[SubmissionRequest] = []

        def read(key: OrderIntentKey, _: OrderCandidate) -> DispatchRiskInputs:
            if key == second:
                second_read.set()
                with self.store() as store:
                    record = store.get_submission(first)
                    assert record is not None
                    self.assertIs(record.outcome, outcome)
            return risk_inputs(market_price_ceiling=Decimal("200"))

        def send(request: SubmissionRequest) -> SubmissionOutcome:
            sent.append(request)
            if request.key == first:
                first_sending.set()
                self.assertTrue(release_first.wait(TIMEOUT))
            if outcome is SubmissionOutcome.UNKNOWN:
                raise TimeoutError
            return outcome

        dispatcher = OrderDispatcher(self.path, read, allow, send)
        second_dispatcher = (
            OrderDispatcher(self.path, read, allow, send)
            if another_instance
            else dispatcher
        )

        def dispatch_second() -> object:
            second_started.set()
            return second_dispatcher.dispatch(
                candidate("second"), environment="offline", account_id=account
            )

        with ThreadPoolExecutor(2) as pool:
            first_result = pool.submit(
                dispatcher.dispatch,
                candidate("first", market=True),
                environment="offline",
                account_id=account,
            )
            try:
                self.assertTrue(first_sending.wait(TIMEOUT))
                second_result = pool.submit(dispatch_second)
                self.assertTrue(second_started.wait(TIMEOUT))
                self.assertFalse(second_read.wait(0.1))
            finally:
                release_first.set()
            self.assertIs(first_result.result(TIMEOUT), outcome)
            self.assertEqual(
                second_result.result(TIMEOUT),
                (
                    DispatchSkipped.RESERVATIONS_UNCONFIRMED
                    if another_instance
                    else RiskCheckResult(RiskCheckReason.INSUFFICIENT_BUYING_POWER)
                ),
            )

        self.assertEqual([request.key for request in sent], [first])
        self.assertIs(
            dispatcher.dispatch(
                replace(candidate("fits"), quantity=2),
                environment="offline",
                account_id=account,
            ),
            outcome,
        )
        self.assertEqual(len(sent), 2)
        with self.store() as store:
            record = store.get_submission(first)
            assert record is not None
            self.assertEqual(record.request, sent[0])
            self.assertIs(record.outcome, outcome)
            self.assertIsNone(store.get(second))

    def test_explicit_rejection_allows_following_order(self) -> None:
        def send(request: SubmissionRequest) -> SubmissionOutcome:
            self.requests.append(request)
            if request.key.signal_id == "first":
                return SubmissionOutcome.REJECTED
            return SubmissionOutcome.ACCEPTED

        dispatcher = OrderDispatcher(self.path, default_inputs, allow, send)
        for signal_id, outcome in (
            ("first", SubmissionOutcome.REJECTED),
            ("second", SubmissionOutcome.ACCEPTED),
        ):
            self.assertIs(
                dispatcher.dispatch(
                    candidate(signal_id), environment="offline", account_id="cash"
                ),
                outcome,
            )
            with self.store() as store:
                record = store.get_submission(
                    OrderIntentKey("offline", "cash", signal_id)
                )
                assert record is not None
                self.assertIs(record.outcome, outcome)
        self.assertEqual(len(self.requests), 2)

    def test_reflected_reservation_is_not_deducted_again(self) -> None:
        first = OrderIntentKey("offline", "cash", "first")

        def read(key: OrderIntentKey, _: OrderCandidate) -> DispatchRiskInputs:
            if key == first:
                return risk_inputs(Decimal("1200"))
            return risk_inputs(Decimal("600"), frozenset({first}))

        dispatcher = OrderDispatcher(self.path, read, allow, self.send)
        for signal_id in ("first", "second"):
            self.assertIs(
                dispatcher.dispatch(
                    candidate(signal_id), environment="offline", account_id="cash"
                ),
                SubmissionOutcome.ACCEPTED,
            )
        self.assertEqual(len(self.requests), 2)

    def test_only_unreflected_reservation_is_deducted(self) -> None:
        reflected = OrderIntentKey("offline", "cash", "reflected")
        unreflected = OrderIntentKey("offline", "cash", "unreflected")
        exceeds = OrderIntentKey("offline", "cash", "exceeds")
        fits = OrderIntentKey("offline", "cash", "fits")

        def read(key: OrderIntentKey, _: OrderCandidate) -> DispatchRiskInputs:
            if key in (reflected, unreflected):
                return risk_inputs(Decimal("1800"))
            return risk_inputs(Decimal("1200"), frozenset({reflected}))

        dispatcher = OrderDispatcher(self.path, read, allow, self.send)
        for prior in (reflected, unreflected):
            self.assertIs(
                dispatcher.dispatch(
                    candidate(prior.signal_id),
                    environment=prior.environment,
                    account_id=prior.account_id,
                ),
                SubmissionOutcome.ACCEPTED,
            )

        # Reject the 800 USD order first so both checks use the same reservations.
        self.assertEqual(
            dispatcher.dispatch(
                replace(candidate(exceeds.signal_id), quantity=4),
                environment=exceeds.environment,
                account_id=exceeds.account_id,
            ),
            RiskCheckResult(RiskCheckReason.INSUFFICIENT_BUYING_POWER),
        )
        self.assertIs(
            dispatcher.dispatch(
                candidate(fits.signal_id),
                environment=fits.environment,
                account_id=fits.account_id,
            ),
            SubmissionOutcome.ACCEPTED,
        )
        self.assertEqual(
            [request.key for request in self.requests], [reflected, unreflected, fits]
        )
        with self.store() as store:
            self.assertIsNone(store.get(exceeds))

    def test_unconfirmed_buying_power_stops_before_saving(self) -> None:
        self.assert_unconfirmed(
            risk_inputs(None),
            RiskCheckResult(RiskCheckReason.MISSING_INPUT, "buying_power"),
        )

    def test_unconfirmed_reservation_coverage_stops_before_saving(self) -> None:
        self.assert_unconfirmed(
            risk_inputs(covered=None), DispatchSkipped.RESERVATIONS_UNCONFIRMED
        )

    def assert_unconfirmed(
        self, inputs: DispatchRiskInputs, expected: RiskCheckResult | DispatchSkipped
    ) -> None:
        dispatcher = OrderDispatcher(
            self.path, lambda _key, _candidate: inputs, allow, self.send
        )
        self.assertEqual(
            dispatcher.dispatch(
                candidate("first"), environment="offline", account_id="cash"
            ),
            expected,
        )
        with self.store() as store:
            self.assertIsNone(store.get(OrderIntentKey("offline", "cash", "first")))
        self.assertEqual(self.requests, [])

    def test_gate_runs_at_p4_after_save_and_leaves_no_reservation(self) -> None:
        permissions = {"False": False, "None": None, "True": True}

        def gate(intent: OrderIntent) -> bool | None:
            with self.store() as store:
                self.assertEqual(store.get(intent.key), intent)
                self.assertIsNone(store.get_submission(intent.key))
            return permissions[intent.key.signal_id]

        dispatcher = OrderDispatcher(self.path, default_inputs, gate, self.send)
        for signal_id, permission in permissions.items():
            expected = (
                SubmissionOutcome.ACCEPTED
                if permission
                else SubmissionSkipped.NOT_ALLOWED
            )
            self.assertIs(
                dispatcher.dispatch(
                    candidate(signal_id), environment="offline", account_id="cash"
                ),
                expected,
            )
            if permission is not True:
                self.assertEqual(self.requests, [])
        self.assertEqual(len(self.requests), 1)
        with self.store() as store:
            for signal_id in ("False", "None"):
                self.assertIsNotNone(
                    store.get(OrderIntentKey("offline", "cash", signal_id))
                )
                self.assertIsNone(
                    store.get_submission(OrderIntentKey("offline", "cash", signal_id))
                )

    def test_duplicate_keeps_one_send_and_one_reservation(self) -> None:
        dispatcher = OrderDispatcher(self.path, default_inputs, allow, self.send)
        order = candidate("first")
        self.assertIs(
            dispatcher.dispatch(order, environment="offline", account_id="cash"),
            SubmissionOutcome.ACCEPTED,
        )
        self.assertIs(
            dispatcher.dispatch(order, environment="offline", account_id="cash"),
            SubmissionSkipped.ALREADY_STARTED,
        )
        with self.assertRaises(OrderIntentConflict):
            dispatcher.dispatch(
                replace(order, quantity=2), environment="offline", account_id="cash"
            )
        self.assertEqual(len(self.requests), 1)
        self.assertIs(
            dispatcher.dispatch(
                replace(order, signal_id="fits", quantity=2),
                environment="offline",
                account_id="cash",
            ),
            SubmissionOutcome.ACCEPTED,
        )
        with self.store() as store:
            record = store.get_submission(self.requests[0].key)
            assert record is not None
            self.assertEqual(record.request, self.requests[0])

    def test_other_accounts_and_environments_can_send_during_external_processing(
        self,
    ) -> None:
        ready = Barrier(3)

        def send(request: SubmissionRequest) -> SubmissionOutcome:
            with self.store() as store:
                self.assertIsNotNone(store.get_submission(request.key))
            ready.wait(TIMEOUT)
            return self.send(request)

        dispatcher = OrderDispatcher(self.path, default_inputs, allow, send)
        accounts = (("offline", "cash"), ("offline", "other"), ("other", "cash"))
        with ThreadPoolExecutor(3) as pool:
            results = [
                pool.submit(
                    dispatcher.dispatch,
                    candidate("first"),
                    environment=environment,
                    account_id=account,
                )
                for environment, account in accounts
            ]
            for result in results:
                self.assertIs(result.result(TIMEOUT), SubmissionOutcome.ACCEPTED)
        self.assertCountEqual(
            [request.key for request in self.requests],
            [OrderIntentKey(*account, "first") for account in accounts],
        )

    def test_interrupted_process_blocks_fresh_dispatcher_until_coverage_is_confirmed(
        self,
    ) -> None:
        process = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys\n"
                "from pathlib import Path\n"
                "from tests.live.orders.test_order_dispatch import dispatch_and_interrupt\n"
                "dispatch_and_interrupt(Path(sys.argv[1]))",
                str(self.path),
            ],
            cwd=Path(__file__).resolve().parents[3],
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
        self.assertEqual(process.returncode, INTERRUPTED_EXIT_CODE, process.stderr)

        first = OrderIntentKey("offline", "cash", "first")
        second = OrderIntentKey("offline", "cash", "second")
        dispatcher = OrderDispatcher(self.path, default_inputs, allow, self.send)
        self.assertIs(
            dispatcher.dispatch(
                candidate("second"), environment="offline", account_id="cash"
            ),
            DispatchSkipped.RESERVATIONS_UNCONFIRMED,
        )
        self.assertEqual(self.requests, [])
        with self.store() as store:
            record = store.get_submission(first)
            assert record is not None
            self.assertIsNone(record.outcome)
            self.assertIsNone(store.get(second))

        confirmed = OrderDispatcher(
            self.path,
            lambda _key, _candidate: risk_inputs(Decimal("600"), frozenset({first})),
            allow,
            self.send,
        )
        self.assertIs(
            confirmed.dispatch(
                candidate("second"), environment="offline", account_id="cash"
            ),
            SubmissionOutcome.ACCEPTED,
        )
        self.assertEqual([request.key for request in self.requests], [second])

    def test_result_write_failure_keeps_reservation_and_prevents_retry(self) -> None:
        database: sqlite3.Connection

        def send(request: SubmissionRequest) -> SubmissionOutcome:
            nonlocal database
            self.requests.append(request)
            # Force the outcome write to fail after the committed start.
            with closing(sqlite3.connect(self.path, autocommit=True)) as database:
                database.execute("""
                    CREATE TRIGGER fail_outcome BEFORE UPDATE ON order_submissions
                    BEGIN SELECT RAISE(ABORT, 'test write failure'); END
                """)
            return SubmissionOutcome.REJECTED

        dispatcher = OrderDispatcher(self.path, default_inputs, allow, send)
        self.assertIs(
            dispatcher.dispatch(
                candidate("first"), environment="offline", account_id="cash"
            ),
            SubmissionOutcome.UNKNOWN,
        )
        with self.assertRaises(sqlite3.ProgrammingError):
            database.execute("SELECT 1")
        self.assertIs(
            dispatcher.dispatch(
                candidate("first"), environment="offline", account_id="cash"
            ),
            SubmissionSkipped.ALREADY_STARTED,
        )
        self.assertEqual(
            dispatcher.dispatch(
                candidate("second"), environment="offline", account_id="cash"
            ),
            RiskCheckResult(RiskCheckReason.INSUFFICIENT_BUYING_POWER),
        )
        self.assertEqual(len(self.requests), 1)
        with self.store() as store:
            record = store.get_submission(self.requests[0].key)
            assert record is not None
            self.assertIsNone(record.outcome)

    def test_existing_p3_or_p4_start_needs_confirmed_coverage(self) -> None:
        for account_id in ("p3", "p4"):
            with self.store() as store:
                intent = store.save(
                    candidate("first"), environment="offline", account_id=account_id
                )
                if account_id == "p3":
                    self.assertIsNotNone(store.begin_submission(intent.key))
                else:
                    self.assertIs(
                        submit_order(
                            store,
                            intent.key,
                            allow,
                            lambda _: SubmissionOutcome.ACCEPTED,
                        ),
                        SubmissionOutcome.ACCEPTED,
                    )
            dispatcher = OrderDispatcher(self.path, default_inputs, allow, self.send)
            self.assertIs(
                dispatcher.dispatch(
                    candidate("second"), environment="offline", account_id=account_id
                ),
                DispatchSkipped.RESERVATIONS_UNCONFIRMED,
            )
        self.assertEqual(self.requests, [])
