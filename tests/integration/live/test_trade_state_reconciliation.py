from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from quant_lab.integrations.webull.account_reader import (
    AccountBalance,
    AccountRead,
    FlatPosition,
    OpenOrder,
    OpenOrderGroup,
    WebullEnvironment,
)
from quant_lab.live.orders.account_reconciliation import (
    InternalPositionSnapshot,
    PositionComparison,
    ReconciliationReason,
    ReconciliationStatus,
    reconcile_open_orders,
    reconcile_positions,
)
from quant_lab.live.orders.fill_application import BuyFill, FillNotification
from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.order_intent import (
    OrderIntentStore,
    SubmissionOutcome,
    SubmissionRecord,
    SubmissionRequest,
)
from quant_lab.live.orders.order_state import OrderStatus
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
            entrust_type=None,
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

    def test_reopened_fills_reconcile_with_total_position_quantity_read_only(
        self,
    ) -> None:
        environment = WebullEnvironment.UAT
        account_id = "test-account"
        scope = {"environment": environment, "account_id": account_id}
        symbol = "AAPL"
        candidate = OrderCandidate("signal-1", symbol, "BUY", 10, OrderType.MARKET)
        client_id = "client-1"
        directory = self.enterContext(TemporaryDirectory())
        path = Path(directory) / "orders.sqlite3"
        flat = FlatPosition(
            "position-1",
            Decimal(10),
            "stock-1",
            symbol,
            "USD",
            "EQUITY",
            Decimal(3),
            "GENERAL",
        )
        balance = AccountBalance("USD", Decimal(0), "USD", Decimal(0), Decimal(0))
        mapped_instruments = {symbol: flat.instrument_id}

        with closing(TradeStateStore(path)) as store:
            intent = store.save(candidate, **scope)
            store.begin_submission(intent.key, request_id="mock-1")
            store.record_client_order_id(intent.key, client_order_id=client_id)
            order = {**scope, "client_order_id": client_id}
            store.apply_order_event(
                **order, status=OrderStatus.ACCEPTED, filled_quantity=0
            )
            store.apply_order_event(
                **order, status=OrderStatus.FILLED, filled_quantity=10
            )

        first = BuyFill("fill-1", 3, Decimal(100))
        second = BuyFill("fill-2", 7, Decimal(101))
        cases = (
            (
                (),
                (),
                0,
                Decimal(0),
                ReconciliationStatus.MATCH,
                ReconciliationReason.POSITION_QUANTITIES_MATCH,
            ),
            (
                (flat,),
                (first,),
                3,
                Decimal(10),
                ReconciliationStatus.MISMATCH,
                ReconciliationReason.POSITION_QUANTITIES_DIFFER,
            ),
            (
                (flat,),
                (first, second),
                10,
                Decimal(10),
                ReconciliationStatus.MATCH,
                ReconciliationReason.POSITION_QUANTITIES_MATCH,
            ),
        )
        for positions, fills, quantity, external, status, reason in cases:
            with self.subTest(quantity=quantity):
                read = AccountRead(environment, account_id, balance, positions, ())
                if fills:
                    with closing(TradeStateStore(path)) as writer:
                        writer.apply_fill(
                            FillNotification(
                                environment, account_id, client_id, fills[-1]
                            )
                        )

                with closing(TradeStateStore(path)) as reopened:
                    reopened._db.execute("PRAGMA query_only = ON")
                    restored = reopened.get_position_quantity(**scope, symbol=symbol)
                    self.assertEqual(restored, quantity)
                    snapshot = InternalPositionSnapshot(
                        environment, account_id, {symbol: restored}
                    )
                    result = reconcile_positions(
                        read, snapshot, zero_start_instruments=mapped_instruments
                    )
                    self.assertEqual(result.status, status)
                    self.assertEqual(
                        result.positions,
                        (
                            PositionComparison(
                                symbol, external, quantity, status, reason
                            ),
                        ),
                    )
                    self.assertEqual(reopened.get_fills(intent.key), fills)
                    self.assertEqual(
                        reopened.get_position_quantity(**scope, symbol=symbol), quantity
                    )
