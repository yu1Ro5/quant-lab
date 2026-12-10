import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from unittest import TestCase
from unittest.mock import patch

from quant_lab.live.orders.live_trading_gate import LiveTradingPermission
from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.order_intent import (
    OrderIntent,
    OrderIntentKey,
    OrderIntentState,
    OrderIntentStore,
    SubmissionOutcome,
    SubmissionRequest,
)
from quant_lab.live.orders.order_submission import SubmissionSkipped, submit_order

CANDIDATE = OrderCandidate(
    "orb-signal", "AAPL", "BUY", 3, OrderType.LIMIT, Decimal("102.75")
)
KEY = OrderIntentKey("offline", "test-account", CANDIDATE.signal_id)


def allow(_: OrderIntent) -> bool:
    return True


def deny_sqlite_action(
    denied_action: int, denied_target: str
) -> Callable[[int, str | None, str | None, str | None, str | None], int]:
    def authorize(action: int, target: str | None, *_: str | None) -> int:
        if (action, target) == (denied_action, denied_target):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    return authorize


def submit_and_exit(path: Path) -> None:
    def send(request: SubmissionRequest) -> SubmissionOutcome:
        print(request.request_id, flush=True)
        os._exit(23)

    with closing(OrderIntentStore(path)) as store:
        submit_order(store, KEY, allow, send)


class FakeSender:
    def __init__(self, reply: SubmissionOutcome = SubmissionOutcome.ACCEPTED):
        self.reply = reply
        self.calls: list[SubmissionRequest] = []
        self.received: list[SubmissionRequest] = []
        self._lock = Lock()

    def __call__(self, request: SubmissionRequest) -> SubmissionOutcome:
        with self._lock:
            self.calls.append(request)
            self.received.append(request)
        return self.reply


class OrderSubmissionTests(TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "intents.sqlite3"
        self.store = self.enterContext(closing(OrderIntentStore(self.path)))
        self.fake = FakeSender()

    def save_order(self) -> None:
        self.store.save(
            CANDIDATE, environment=KEY.environment, account_id=KEY.account_id
        )

    def assert_record(
        self,
        store: OrderIntentStore,
        outcome: SubmissionOutcome | None,
        *,
        expected_request_id: str | None = None,
    ) -> None:
        record = store.get_submission(KEY)
        assert record is not None
        if expected_request_id is None:
            self.assertEqual(record.request, self.fake.calls[0])
        else:
            self.assertEqual(record.request.request_id, expected_request_id)
        self.assertEqual(record.request.key, KEY)
        self.assertEqual(record.request.candidate, CANDIDATE)
        self.assertTrue(record.request.request_id.startswith("mock-"))
        self.assertEqual(record.outcome, outcome)
        self.assertEqual(
            store.get(KEY), OrderIntent(KEY, CANDIDATE, OrderIntentState.SENDING)
        )

    def test_acceptance_is_persisted_and_the_request_is_committed_before_send(
        self,
    ) -> None:
        self.save_order()

        def send(request: SubmissionRequest) -> SubmissionOutcome:
            self.fake(request)
            with closing(OrderIntentStore(self.path)) as reader:
                self.assert_record(reader, None)
                self.assertEqual(reader.unresolved_submission_keys(), (KEY,))
            return SubmissionOutcome.ACCEPTED

        self.assertIs(
            submit_order(self.store, KEY, allow, send), SubmissionOutcome.ACCEPTED
        )
        with closing(OrderIntentStore(self.path)) as reopened:
            self.assert_record(reopened, SubmissionOutcome.ACCEPTED)
            self.assertEqual(reopened.unresolved_submission_keys(), ())
            self.assertIs(
                submit_order(reopened, KEY, allow, self.fake),
                SubmissionSkipped.ALREADY_STARTED,
            )
        self.assertEqual(len(self.fake.calls), 1)

    def test_explicit_rejection_is_persisted_without_retry(self) -> None:
        self.save_order()
        self.fake.reply = SubmissionOutcome.REJECTED
        self.assertIs(
            submit_order(self.store, KEY, allow, self.fake), SubmissionOutcome.REJECTED
        )
        self.assert_record(self.store, SubmissionOutcome.REJECTED)
        self.assertEqual(self.store.unresolved_submission_keys(), ())
        self.assertIs(
            submit_order(self.store, KEY, allow, self.fake),
            SubmissionSkipped.ALREADY_STARTED,
        )
        self.assertEqual(len(self.fake.calls), 1)

    def test_denied_gate_leaves_saved_order_without_an_attempt(self) -> None:
        self.save_order()

        def deny(intent: OrderIntent) -> bool:
            self.assertEqual(
                intent, OrderIntent(KEY, CANDIDATE, OrderIntentState.SAVED)
            )
            return False

        self.assertIs(
            submit_order(self.store, KEY, deny, self.fake),
            SubmissionSkipped.NOT_ALLOWED,
        )
        self.assertEqual(
            self.store.get(KEY), OrderIntent(KEY, CANDIDATE, OrderIntentState.SAVED)
        )
        self.assertIsNone(self.store.get_submission(KEY))
        self.assertEqual(self.store.unresolved_submission_keys(), ())
        self.assertEqual(self.fake.calls, [])

    def test_production_approval_without_enablement_denies_mock_submission(
        self,
    ) -> None:
        self.save_order()
        permission = LiveTradingPermission(
            strategy_approved=True, production_approved=True
        )
        self.assertIs(
            submit_order(
                self.store,
                KEY,
                lambda intent: permission.allows_submission(
                    operationally_ready=allow(intent)
                ),
                self.fake,
            ),
            SubmissionSkipped.NOT_ALLOWED,
        )
        self.assertIsNone(self.store.get_submission(KEY))
        self.assertEqual(self.fake.calls, [])

    def test_gate_exception_propagates_without_starting_submission(self) -> None:
        self.save_order()
        failure = RuntimeError("trading permission check failed")

        def fail_gate(_: OrderIntent) -> bool:
            raise failure

        with self.assertRaises(RuntimeError) as raised:
            submit_order(self.store, KEY, fail_gate, self.fake)

        self.assertIs(raised.exception, failure)
        self.assertEqual(self.fake.calls, [])
        self.store.close()
        with closing(OrderIntentStore(self.path)) as reopened:
            self.assertEqual(
                reopened.get(KEY), OrderIntent(KEY, CANDIDATE, OrderIntentState.SAVED)
            )
            self.assertIsNone(reopened.get_submission(KEY))
            self.assertEqual(reopened.unresolved_submission_keys(), ())

    def test_committed_emergency_stop_survives_process_restart(self) -> None:
        self.save_order()
        process = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from pathlib import Path; from contextlib import closing\n"
                "from quant_lab.live.orders.order_intent import OrderIntentStore\n"
                "with closing(OrderIntentStore(Path(sys.argv[1]))) as store:\n"
                "    store.activate_emergency_stop()\n"
                "    store.activate_emergency_stop()\n",
                str(self.path),
            ],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        self.store.close()
        with closing(OrderIntentStore(self.path)) as reopened:
            self.assertIs(
                submit_order(reopened, KEY, allow, self.fake),
                SubmissionSkipped.EMERGENCY_STOP,
            )
            self.assertIsNone(reopened.get_submission(KEY))
        self.assertEqual(self.fake.calls, [])

    def test_unreadable_emergency_stop_blocks_submission(self) -> None:
        self.save_order()
        self.store._db.set_authorizer(
            deny_sqlite_action(sqlite3.SQLITE_READ, "emergency_stop")
        )
        self.assertIs(
            submit_order(self.store, KEY, allow, self.fake),
            SubmissionSkipped.STORAGE_ERROR,
        )
        self.assertIsNone(self.store.get_submission(KEY))
        self.assertEqual(self.fake.calls, [])

    def test_missing_emergency_stop_state_is_not_recreated_on_reopen(self) -> None:
        self.save_order()
        for statement in ("DELETE FROM emergency_stop", "DROP TABLE emergency_stop"):
            with self.subTest(statement=statement):
                self.store._db.execute(statement)
                with closing(OrderIntentStore(self.path)) as reopened:
                    self.assertIs(
                        submit_order(reopened, KEY, allow, self.fake),
                        SubmissionSkipped.STORAGE_ERROR,
                    )
                    self.assertIsNone(reopened.get_submission(KEY))
        self.assertEqual(self.fake.calls, [])

    def test_emergency_stop_after_committed_start_still_blocks_sender(self) -> None:
        self.save_order()
        begin = self.store.begin_submission

        def begin_and_stop(
            key: OrderIntentKey, *, request_id: str
        ) -> OrderIntent | None:
            started = begin(key, request_id=request_id)
            with closing(OrderIntentStore(self.path)) as writer:
                writer.activate_emergency_stop()
            return started

        with patch.object(self.store, "begin_submission", side_effect=begin_and_stop):
            self.assertIs(
                submit_order(self.store, KEY, allow, self.fake),
                SubmissionSkipped.EMERGENCY_STOP,
            )
        self.assertEqual(self.store.unresolved_submission_keys(), (KEY,))
        self.assertEqual(self.fake.calls, [])

    def test_failed_p3_save_leaves_no_sendable_order(self) -> None:
        self.store._db.set_authorizer(
            deny_sqlite_action(sqlite3.SQLITE_TRANSACTION, "COMMIT")
        )
        with self.assertRaises(sqlite3.DatabaseError):
            self.save_order()
        self.store._db.set_authorizer(None)

        self.assertIs(
            submit_order(self.store, KEY, allow, self.fake), SubmissionSkipped.NOT_SAVED
        )
        self.assertIsNone(self.store.get(KEY))
        self.assertIsNone(self.store.get_submission(KEY))
        self.assertEqual(self.fake.calls, [])

    def test_failed_start_or_request_insert_rolls_back_and_never_sends(self) -> None:
        self.save_order()
        for action_to_deny, table_or_operation in (
            (sqlite3.SQLITE_UPDATE, "order_intents"),
            (sqlite3.SQLITE_INSERT, "order_submissions"),
            (sqlite3.SQLITE_TRANSACTION, "COMMIT"),
        ):
            with self.subTest(action=action_to_deny, target=table_or_operation):
                self.store._db.set_authorizer(
                    deny_sqlite_action(action_to_deny, table_or_operation)
                )
                try:
                    self.assertIs(
                        submit_order(self.store, KEY, allow, self.fake),
                        SubmissionSkipped.STORAGE_ERROR,
                    )
                finally:
                    self.store._db.set_authorizer(None)
                with closing(OrderIntentStore(self.path)) as reopened:
                    self.assertEqual(
                        reopened.get(KEY),
                        OrderIntent(KEY, CANDIDATE, OrderIntentState.SAVED),
                    )
                    self.assertIsNone(reopened.get_submission(KEY))
                    self.assertEqual(reopened.unresolved_submission_keys(), ())
                self.assertEqual(self.fake.calls, [])

    def test_timeout_before_delivery_is_unknown_without_retry(self) -> None:
        self.save_order()

        def timeout(request: SubmissionRequest) -> SubmissionOutcome:
            self.fake.calls.append(request)
            raise TimeoutError

        self.assertIs(
            submit_order(self.store, KEY, allow, timeout), SubmissionOutcome.UNKNOWN
        )
        self.assert_record(self.store, SubmissionOutcome.UNKNOWN)
        self.assertEqual(self.store.unresolved_submission_keys(), (KEY,))
        self.assertIs(
            submit_order(self.store, KEY, allow, timeout),
            SubmissionSkipped.ALREADY_STARTED,
        )
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(self.fake.received, [])

    def test_lost_reply_after_delivery_is_also_unknown_after_reopen(self) -> None:
        self.save_order()

        def lose_reply(request: SubmissionRequest) -> SubmissionOutcome:
            self.fake(request)
            raise ConnectionResetError

        self.assertIs(
            submit_order(self.store, KEY, allow, lose_reply), SubmissionOutcome.UNKNOWN
        )
        with closing(OrderIntentStore(self.path)) as reopened:
            self.assert_record(reopened, SubmissionOutcome.UNKNOWN)
            self.assertEqual(reopened.unresolved_submission_keys(), (KEY,))
            self.assertIs(
                submit_order(reopened, KEY, allow, self.fake),
                SubmissionSkipped.ALREADY_STARTED,
            )
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(self.fake.received, self.fake.calls)

    def test_process_stop_before_result_record_leaves_request_for_recovery(
        self,
    ) -> None:
        self.save_order()
        self.store.close()

        process = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from pathlib import Path; "
                f"from {__name__} import submit_and_exit; "
                "submit_and_exit(Path(sys.argv[1]))",
                str(self.path),
            ],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(process.returncode, 23, process.stderr)
        self.assertEqual(len(process.stdout.splitlines()), 1)

        with closing(OrderIntentStore(self.path)) as reopened:
            self.assert_record(
                reopened, None, expected_request_id=process.stdout.strip()
            )
            self.assertEqual(reopened.unresolved_submission_keys(), (KEY,))
            self.assertIs(
                submit_order(reopened, KEY, allow, self.fake),
                SubmissionSkipped.ALREADY_STARTED,
            )
        self.assertEqual(self.fake.calls, [])

    def test_failed_result_commit_leaves_request_for_recovery(self) -> None:
        self.save_order()

        def send(request: SubmissionRequest) -> SubmissionOutcome:
            reply = self.fake(request)
            self.store._db.set_authorizer(
                deny_sqlite_action(sqlite3.SQLITE_TRANSACTION, "COMMIT")
            )
            return reply

        self.assertIs(
            submit_order(self.store, KEY, allow, send), SubmissionOutcome.UNKNOWN
        )
        self.store.close()
        with closing(OrderIntentStore(self.path)) as reopened:
            self.assert_record(reopened, None)
            self.assertEqual(reopened.unresolved_submission_keys(), (KEY,))
            self.assertIs(
                submit_order(reopened, KEY, allow, self.fake),
                SubmissionSkipped.ALREADY_STARTED,
            )
        self.assertEqual(len(self.fake.calls), 1)

    def test_simultaneous_starts_send_once(self) -> None:
        self.save_order()
        barrier = Barrier(2)

        def synchronized_gate(_: OrderIntent) -> bool:
            barrier.wait(timeout=5)
            return True

        def attempt(_: int) -> SubmissionOutcome | SubmissionSkipped:
            with closing(OrderIntentStore(self.path)) as store:
                return submit_order(store, KEY, synchronized_gate, self.fake)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(attempt, range(2)))
        self.assertCountEqual(
            results, [SubmissionOutcome.ACCEPTED, SubmissionSkipped.ALREADY_STARTED]
        )
        self.assert_record(self.store, SubmissionOutcome.ACCEPTED)
        self.assertEqual(len(self.fake.calls), 1)

    def test_saved_p3_database_without_p4_table_can_be_reopened(self) -> None:
        self.save_order()
        self.store._db.execute("DROP TABLE order_submissions")
        self.store._db.execute("DROP TABLE emergency_stop")
        self.store._db.execute("PRAGMA user_version = 0")
        self.store.close()
        with closing(OrderIntentStore(self.path)) as reopened:
            self.assertIs(
                submit_order(reopened, KEY, allow, self.fake),
                SubmissionOutcome.ACCEPTED,
            )
            self.assert_record(reopened, SubmissionOutcome.ACCEPTED)
        self.assertEqual(len(self.fake.calls), 1)

    def test_p3_start_without_p4_id_does_not_gain_one_on_retry(self) -> None:
        self.save_order()
        self.assertIsNotNone(self.store.begin_submission(KEY))
        with closing(OrderIntentStore(self.path)) as reopened:
            self.assertIs(
                submit_order(reopened, KEY, allow, self.fake),
                SubmissionSkipped.ALREADY_STARTED,
            )
            self.assertIsNone(reopened.get_submission(KEY))
            self.assertEqual(reopened.unresolved_submission_keys(), ())
        self.assertEqual(self.fake.calls, [])
