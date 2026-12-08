from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from quant_lab.integrations.webull.account_reader import (
    AccountBalance,
    AccountRead,
    OpenOrder,
    OpenOrderGroup,
    WebullEnvironment,
)
from quant_lab.live.orders.account_reconciliation import (
    ReconciliationReason,
    ReconciliationStatus,
    reconcile_open_orders,
)
from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.order_intent import (
    OrderIntentStore,
    SubmissionOutcome,
    SubmissionRecord,
    SubmissionRequest,
)
from quant_lab.live.orders.trade_state_store import TradeStateStore


class TradeStateReconciliationTests(TestCase):
    def test_reopened_mapping_and_submission_match_open_order(self) -> None:
        environment = WebullEnvironment.UAT
        account_id = "test-account"
        candidate = OrderCandidate(
            "signal-1", "AAPL", "BUY", 10, OrderType.LIMIT, Decimal("100.25")
        )
        client_id = "client-1"
        external = OpenOrder(
            order_id="webull-1",
            client_order_id=client_id,
            symbol="AAPL",
            side="BUY",
            status="PARTIALLY_FILLED",
            quantity=Decimal("10"),
            filled_quantity=Decimal("3"),
            limit_price=Decimal("100.250"),
        )
        read = AccountRead(
            environment,
            account_id,
            AccountBalance("USD", Decimal(3000), "USD", Decimal(3000), Decimal(2000)),
            (),
            (OpenOrderGroup("group-1", None, "NORMAL", (external,)),),
        )
        directory = self.enterContext(TemporaryDirectory())
        path = Path(directory) / "orders.sqlite3"
        with closing(OrderIntentStore(path)) as original:
            intent = original.save(
                candidate, environment=environment, account_id=account_id
            )
            request = SubmissionRequest(intent.key, candidate, "mock-1")
            original.begin_submission(intent.key, request_id=request.request_id)
            original.record_submission_outcome(request, SubmissionOutcome.ACCEPTED)

        with closing(TradeStateStore(path)) as writer:
            stored_record = writer.get_submission(intent.key)
            assert stored_record is not None
            unlinked = reconcile_open_orders(
                read,
                (stored_record,),
                environment=environment,
                account_id=account_id,
                client_order_ids=writer.client_order_ids(
                    environment=environment, account_id=account_id
                ),
            )
            self.assertEqual(unlinked.status, ReconciliationStatus.INDETERMINATE)
            self.assertEqual(
                unlinked.reasons,
                (
                    ReconciliationReason.MISSING_CLIENT_ORDER_ID,
                    ReconciliationReason.NO_INTERNAL_LINK,
                ),
            )
            writer.record_client_order_id(intent.key, client_order_id=client_id)

        with closing(TradeStateStore(path)) as reopened:
            record = reopened.get_submission(intent.key)
            mappings = reopened.client_order_ids(
                environment=environment, account_id=account_id
            )

        self.assertEqual(record, SubmissionRecord(request, SubmissionOutcome.ACCEPTED))
        self.assertEqual(mappings, {intent.key: client_id})
        assert record is not None
        result = reconcile_open_orders(
            read,
            (record,),
            environment=environment,
            account_id=account_id,
            client_order_ids=mappings,
        )
        self.assertEqual(result.status, ReconciliationStatus.MATCH)
        (comparison,) = result.orders
        self.assertEqual(comparison.status, ReconciliationStatus.MATCH)
        self.assertEqual(comparison.internal, record)
        self.assertEqual(comparison.external, external)
