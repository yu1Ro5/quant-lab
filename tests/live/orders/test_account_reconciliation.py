import unittest
from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import Decimal

from quant_lab.integrations.webull.account_reader import (
    AccountBalance,
    AccountRead,
    AccountReadError,
    FlatPosition,
    OpenOrder,
    OpenOrderGroup,
    Position,
    PositionItem,
    WebullEnvironment,
)
from quant_lab.live.orders.account_reconciliation import (
    InternalPositionSnapshot,
    OpenOrderReconciliation,
    OrderField,
    PositionComparison,
    PositionReconciliation,
    ReconciliationReason,
    ReconciliationStatus,
    reconcile_balance_and_executions,
    reconcile_open_orders,
    reconcile_positions,
)
from quant_lab.live.orders.fill_application import BuyFill, FillNotification
from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.order_intent import (
    OrderIntentKey,
    SubmissionOutcome,
    SubmissionRecord,
    SubmissionRequest,
)

ENVIRONMENT = WebullEnvironment.UAT
ACCOUNT_ID = "test-account"
KEY = OrderIntentKey(ENVIRONMENT, ACCOUNT_ID, "signal-1")
CANDIDATE = OrderCandidate(
    KEY.signal_id, "AAPL", "BUY", 10, OrderType.LIMIT, Decimal("100.25")
)
INTERNAL = SubmissionRecord(SubmissionRequest(KEY, CANDIDATE, "mock-1"), None)
EXTERNAL = OpenOrder(
    "webull-1",
    "client-1",
    "AAPL",
    "BUY",
    "PARTIALLY_FILLED",
    Decimal("10.0"),
    Decimal("3"),
    Decimal("100.250"),
    entrust_type=None,
)
GROUP = OpenOrderGroup("client-1", None, "NORMAL", (EXTERNAL,))
READ = AccountRead(
    ENVIRONMENT,
    ACCOUNT_ID,
    AccountBalance("USD", Decimal("3000"), "USD", Decimal("3000"), Decimal("2000")),
    (),
    (GROUP,),
)
LINKS = {KEY: "client-1"}


def reconcile(
    read: AccountRead | AccountReadError | None = READ,
    internal: Sequence[SubmissionRecord] = (INTERNAL,),
    links: Mapping[OrderIntentKey, str] = LINKS,
) -> OpenOrderReconciliation:
    return reconcile_open_orders(
        read,
        internal,
        environment=ENVIRONMENT,
        account_id=ACCOUNT_ID,
        client_order_ids=links,
    )


def with_orders(*orders: OpenOrder) -> AccountRead:
    return replace(
        READ,
        open_orders=tuple(
            OpenOrderGroup(order.client_order_id, None, "NORMAL", (order,))
            for order in orders
        ),
    )


class TestBalanceAndExecutionReconciliation(unittest.TestCase):
    def test_reconciles_balance_and_execution_evidence_independently(self) -> None:
        scope = InternalPositionSnapshot(ENVIRONMENT, ACCOUNT_ID, {})
        execution = FillNotification(
            ENVIRONMENT, ACCOUNT_ID, "client-1", BuyFill("fill-1", 1, Decimal(10))
        )
        other_account = replace(execution, account_id="other-account")
        match = ReconciliationStatus.MATCH
        mismatch = ReconciliationStatus.MISMATCH
        unknown = ReconciliationStatus.INDETERMINATE
        for expected, broker, local, statuses in (
            (READ.balance, (), (), (match, match)),
            (READ.balance, None, (), (match, unknown)),
            (READ.balance, (), None, (match, unknown)),
            (READ.balance, (execution, execution), (execution,), (match, unknown)),
            (READ.balance, (other_account,), (other_account,), (match, mismatch)),
            (READ.balance, (), (execution,), (match, mismatch)),
            (None, (execution,), (execution,), (unknown, match)),
            (replace(READ.balance, buying_power=Decimal("NaN")), (), (), (unknown, match)),
            (replace(READ.balance, currency="EUR"), (), (), (mismatch, match)),
        ):
            with self.subTest(expected=expected, broker=broker, local=local):
                self.assertEqual(
                    reconcile_balance_and_executions(
                        account=READ,
                        scope=scope,
                        expected_balance=expected,
                        broker_executions=broker,
                        local_executions=local,
                    ),
                    statuses,
                )


class TestPositionReconciliation(unittest.TestCase):
    flat = FlatPosition(
        "position-flat",
        Decimal("10.00"),
        "stock-1",
        "AAPL",
        "USD",
        "EQUITY",
        Decimal(2),
        "GENERAL",
    )
    detail = PositionItem(
        "item-1", "stock-1", "AAPL", "BUY", Decimal(3), Decimal(0), "SPECIFIC"
    )
    grouped = Position(
        "position-grouped",
        Decimal(10),
        (
            detail,
            replace(
                detail,
                item_id="item-2",
                quantity=Decimal(7),
                account_tax_type="GENERAL",
            ),
        ),
    )
    internal = InternalPositionSnapshot(ENVIRONMENT, ACCOUNT_ID, {"AAPL": 10})

    def reconcile(self, *positions: Position | FlatPosition) -> PositionReconciliation:
        return reconcile_positions(
            replace(READ, positions=positions),
            self.internal,
            zero_start_instruments={"AAPL": "stock-1"},
        )

    def test_flat_and_grouped_shapes_use_total_quantity_once(self) -> None:
        other_stock = replace(
            self.flat, position_id="other", symbol="MSFT", instrument_id="stock-2"
        )
        expected = PositionComparison(
            "AAPL",
            Decimal(10),
            10,
            ReconciliationStatus.MATCH,
            ReconciliationReason.POSITION_QUANTITIES_MATCH,
        )
        for row in (self.flat, self.grouped):
            with self.subTest(row=row.position_id):
                result = self.reconcile(row, other_stock)
                self.assertEqual(
                    result,
                    PositionReconciliation(
                        ReconciliationStatus.MATCH, positions=(expected,)
                    ),
                )

    def test_conflicting_or_overlapping_instrument_rows_are_indeterminate(self) -> None:
        for rows in (
            (self.flat, self.grouped),
            (replace(self.flat, instrument_id="wrong-stock"),),
            (replace(self.flat, symbol="MSFT"),),
            (
                replace(
                    self.grouped,
                    items=(
                        self.detail,
                        replace(self.detail, item_id="item-2", symbol="MSFT"),
                    ),
                ),
            ),
        ):
            with self.subTest(rows=rows):
                result = self.reconcile(*rows)
                self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
                self.assertEqual(
                    result.positions,
                    (
                        PositionComparison(
                            "AAPL",
                            None,
                            10,
                            ReconciliationStatus.INDETERMINATE,
                            ReconciliationReason.AMBIGUOUS_POSITION_IDENTITY,
                        ),
                    ),
                )

    def test_unsupported_or_inconsistent_quantity_is_indeterminate(self) -> None:
        for row in (
            replace(self.flat, instrument_type="OPTION"),
            replace(self.flat, quantity=Decimal("NaN")),
            replace(self.flat, quantity=Decimal(-10)),
            replace(self.grouped, items=(self.detail,)),
            replace(
                self.grouped,
                items=(replace(self.detail, side="SELL", quantity=Decimal(10)),),
            ),
        ):
            with self.subTest(row=row):
                result = self.reconcile(row)
                self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
                self.assertEqual(
                    result.reasons,
                    (ReconciliationReason.EXTERNAL_POSITION_QUANTITY_UNAVAILABLE,),
                )
                self.assertIsNone(result.positions[0].external_quantity)

    def test_missing_internal_quantity_does_not_become_zero(self) -> None:
        result = reconcile_positions(
            READ,
            replace(self.internal, quantities={}),
            zero_start_instruments={"AAPL": "stock-1"},
        )
        self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
        self.assertEqual(
            result.positions,
            (
                PositionComparison(
                    "AAPL",
                    Decimal(0),
                    None,
                    ReconciliationStatus.INDETERMINATE,
                    ReconciliationReason.INTERNAL_POSITION_QUANTITY_UNAVAILABLE,
                ),
            ),
        )

    def test_returns_independent_results_for_managed_symbols(self) -> None:
        result = reconcile_positions(
            replace(READ, positions=(self.flat,)),
            replace(self.internal, quantities={"AAPL": 3, "MSFT": 0}),
            zero_start_instruments={"AAPL": "stock-1", "MSFT": "stock-2"},
        )
        self.assertEqual(result.status, ReconciliationStatus.MISMATCH)
        self.assertEqual(
            result.positions,
            (
                PositionComparison(
                    "AAPL",
                    Decimal(10),
                    3,
                    ReconciliationStatus.MISMATCH,
                    ReconciliationReason.POSITION_QUANTITIES_DIFFER,
                ),
                PositionComparison(
                    "MSFT",
                    Decimal(0),
                    0,
                    ReconciliationStatus.MATCH,
                    ReconciliationReason.POSITION_QUANTITIES_MATCH,
                ),
            ),
        )

    def test_missing_and_failed_read_preserve_internal_quantity(self) -> None:
        for read in (None, AccountReadError("positions", "transport")):
            with self.subTest(read=read):
                result = reconcile_positions(
                    read, self.internal, zero_start_instruments={"AAPL": "stock-1"}
                )
                self.assertIs(result.read_error, read)
                self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
                self.assertEqual(
                    result.positions,
                    (
                        PositionComparison(
                            "AAPL",
                            None,
                            10,
                            ReconciliationStatus.INDETERMINATE,
                            ReconciliationReason.ACCOUNT_READ_UNAVAILABLE,
                        ),
                    ),
                )

    def test_scope_mismatch_returns_no_symbol_results(self) -> None:
        for internal, reason in (
            (
                replace(self.internal, environment=WebullEnvironment.PRODUCTION),
                ReconciliationReason.ENVIRONMENT_MISMATCH,
            ),
            (
                replace(self.internal, account_id="different-account"),
                ReconciliationReason.ACCOUNT_MISMATCH,
            ),
        ):
            with self.subTest(reason=reason):
                result = reconcile_positions(
                    replace(READ, positions=(self.flat,)),
                    internal,
                    zero_start_instruments={"AAPL": "stock-1"},
                )
                self.assertEqual(
                    result,
                    PositionReconciliation(ReconciliationStatus.MISMATCH, (reason,)),
                )


class TestOpenOrderReconciliation(unittest.TestCase):
    def test_partial_fill_compares_total_quantity_and_limit_price(self) -> None:
        result = reconcile()
        self.assertEqual(result.status, ReconciliationStatus.MATCH)
        self.assertEqual(result.reasons, ())
        (comparison,) = result.orders
        self.assertEqual(comparison.status, ReconciliationStatus.MATCH)
        self.assertEqual(comparison.internal, INTERNAL)
        self.assertEqual(comparison.external, EXTERNAL)
        self.assertEqual(
            comparison.compared_fields,
            (
                OrderField.SYMBOL,
                OrderField.SIDE,
                OrderField.TOTAL_QUANTITY,
                OrderField.LIMIT_PRICE,
            ),
        )
        self.assertEqual(
            comparison.unverified_fields,
            (
                OrderField.ORDER_TYPE,
                OrderField.STATUS,
                OrderField.FILLED_QUANTITY,
                OrderField.ENTRUST_TYPE,
            ),
        )
        self.assertEqual(comparison.differing_fields, ())
        self.assertEqual(
            reconcile(
                replace(READ, balance=replace(READ.balance, buying_power=Decimal(0)))
            ),
            result,
        )

    def test_explicit_method_is_compared_even_when_quantity_matches(self) -> None:
        amount = reconcile(with_orders(replace(EXTERNAL, entrust_type="AMOUNT")))
        self.assertEqual(amount.status, ReconciliationStatus.MISMATCH)
        self.assertEqual(amount.orders[0].differing_fields, (OrderField.ENTRUST_TYPE,))
        qty = reconcile(with_orders(replace(EXTERNAL, entrust_type="QTY")))
        self.assertEqual(qty.status, ReconciliationStatus.MATCH)
        self.assertIn(OrderField.ENTRUST_TYPE, qty.orders[0].compared_fields)

    def test_reports_different_terms_for_the_same_identity(self) -> None:
        external = replace(
            EXTERNAL,
            symbol="MSFT",
            side="SELL",
            quantity=Decimal(11),
            limit_price=Decimal(101),
        )
        result = reconcile(with_orders(external))
        self.assertEqual(result.status, ReconciliationStatus.MISMATCH)
        self.assertEqual(result.reasons, (ReconciliationReason.ORDER_TERMS_DIFFER,))
        (comparison,) = result.orders
        self.assertEqual(comparison.status, ReconciliationStatus.MISMATCH)
        self.assertEqual(comparison.differing_fields, comparison.compared_fields)
        self.assertEqual(len(comparison.differing_fields), 4)

    def test_rejected_submission_with_matching_open_order_is_a_mismatch(self) -> None:
        rejected = replace(INTERNAL, outcome=SubmissionOutcome.REJECTED)
        result = reconcile(internal=(rejected,))
        self.assertEqual(result.status, ReconciliationStatus.MISMATCH)
        reason = ReconciliationReason.REJECTED_SUBMISSION_IS_OPEN
        self.assertEqual(result.reasons, (reason,))
        (comparison,) = result.orders
        self.assertEqual(comparison.status, ReconciliationStatus.MISMATCH)
        self.assertEqual(comparison.reason, reason)
        self.assertEqual(comparison.internal, rejected)
        self.assertEqual(comparison.external, EXTERNAL)
        self.assertEqual(comparison.differing_fields, ())
        self.assertIn(OrderField.STATUS, comparison.unverified_fields)

    def test_rejected_submission_without_open_order_is_indeterminate(self) -> None:
        rejected = replace(INTERNAL, outcome=SubmissionOutcome.REJECTED)
        result = reconcile(with_orders(), (rejected,))
        self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
        (comparison,) = result.orders
        self.assertEqual(comparison.reason, ReconciliationReason.NOT_IN_OPEN_ORDERS)
        self.assertEqual(comparison.internal, rejected)
        self.assertIsNone(comparison.external)

    def test_limit_price_missing_is_indeterminate(self) -> None:
        result = reconcile(with_orders(replace(EXTERNAL, limit_price=None)))
        self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
        self.assertEqual(
            result.reasons, (ReconciliationReason.LIMIT_PRICE_UNAVAILABLE,)
        )
        (comparison,) = result.orders
        self.assertIn(OrderField.LIMIT_PRICE, comparison.unverified_fields)

    def test_market_order_without_price_compares_only_available_terms(self) -> None:
        market = replace(CANDIDATE, order_type=OrderType.MARKET, limit_price=None)
        internal = replace(
            INTERNAL, request=replace(INTERNAL.request, candidate=market)
        )
        result = reconcile(
            with_orders(replace(EXTERNAL, limit_price=None)), (internal,)
        )
        self.assertEqual(result.status, ReconciliationStatus.MATCH)
        (comparison,) = result.orders
        self.assertIn(OrderField.LIMIT_PRICE, comparison.unverified_fields)
        self.assertIn(OrderField.ORDER_TYPE, comparison.unverified_fields)
        self.assertEqual(
            reconcile(READ, (internal,)).status, ReconciliationStatus.MISMATCH
        )

    def test_rejects_wrong_scope_on_either_side(self) -> None:
        for environment, account, reason in (
            (
                WebullEnvironment.PRODUCTION,
                ACCOUNT_ID,
                ReconciliationReason.ENVIRONMENT_MISMATCH,
            ),
            (ENVIRONMENT, "another-account", ReconciliationReason.ACCOUNT_MISMATCH),
        ):
            with self.subTest(reason=reason):
                wrong_read = replace(READ, environment=environment, account_id=account)
                wrong_request = replace(
                    INTERNAL.request,
                    key=OrderIntentKey(environment, account, KEY.signal_id),
                )
                wrong_internal = replace(INTERNAL, request=wrong_request)
                for result in (
                    reconcile(wrong_read),
                    reconcile(READ, (wrong_internal,)),
                ):
                    self.assertEqual(result.status, ReconciliationStatus.MISMATCH)
                    self.assertEqual(result.reasons, (reason,))
                    self.assertEqual(result.orders, ())

    def test_neither_mock_request_id_nor_equal_terms_provides_a_link(self) -> None:
        external = replace(EXTERNAL, client_order_id=INTERNAL.request.request_id)
        result = reconcile(with_orders(external), links={})
        self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
        local, webull = result.orders
        self.assertEqual(local.reason, ReconciliationReason.MISSING_CLIENT_ORDER_ID)
        self.assertEqual(local.internal, INTERNAL)
        self.assertEqual(webull.reason, ReconciliationReason.NO_INTERNAL_LINK)
        self.assertEqual(webull.external, external)

    def test_group_id_does_not_replace_missing_order_level_id(self) -> None:
        external = replace(EXTERNAL, client_order_id=None)
        read = replace(READ, open_orders=(replace(GROUP, orders=(external,)),))
        result = reconcile(read)
        self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
        local, webull = result.orders
        self.assertEqual(local.reason, ReconciliationReason.NOT_IN_OPEN_ORDERS)
        self.assertEqual(webull.reason, ReconciliationReason.MISSING_CLIENT_ORDER_ID)
        self.assertEqual(webull.external, external)

    def test_duplicate_and_ambiguous_identifiers_never_pair(self) -> None:
        other_key = KEY._replace(signal_id="signal-2")
        other_internal = SubmissionRecord(
            SubmissionRequest(
                other_key, replace(CANDIDATE, signal_id=other_key.signal_id), "mock-2"
            ),
            None,
        )
        duplicate_client = replace(EXTERNAL, order_id="webull-2")
        duplicate_order = replace(EXTERNAL, client_order_id="client-2")
        for result, reason, count in (
            (
                reconcile(READ, (INTERNAL, INTERNAL)),
                ReconciliationReason.DUPLICATE_INTERNAL_KEY,
                3,
            ),
            (
                reconcile(
                    READ, (INTERNAL, other_internal), {**LINKS, other_key: "client-1"}
                ),
                ReconciliationReason.AMBIGUOUS_CLIENT_ORDER_ID,
                3,
            ),
            (
                reconcile(with_orders(EXTERNAL, duplicate_client)),
                ReconciliationReason.AMBIGUOUS_CLIENT_ORDER_ID,
                3,
            ),
            (
                reconcile(with_orders(EXTERNAL, duplicate_order)),
                ReconciliationReason.DUPLICATE_WEBULL_ORDER_ID,
                3,
            ),
        ):
            with self.subTest(reason=reason, result=result.reasons):
                self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
                self.assertIn(reason, result.reasons)
                self.assertEqual(len(result.orders), count)
                for comparison in result.orders:
                    self.assertEqual(
                        comparison.status, ReconciliationStatus.INDETERMINATE
                    )
                    self.assertTrue(
                        comparison.internal is None or comparison.external is None
                    )

    def test_single_order_candidate_cannot_reconcile_a_combo_leg(self) -> None:
        read = replace(READ, open_orders=(replace(GROUP, combo_type="OCO"),))
        result = reconcile(read)
        self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
        self.assertEqual(
            result.reasons, (ReconciliationReason.UNSUPPORTED_ORDER_GROUP,)
        )
        self.assertEqual(result.orders[1].external, EXTERNAL)

    def test_absence_from_open_orders_keeps_local_record_without_state_inference(
        self,
    ) -> None:
        result = reconcile(with_orders())
        self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
        (comparison,) = result.orders
        self.assertEqual(comparison.reason, ReconciliationReason.NOT_IN_OPEN_ORDERS)
        self.assertIs(comparison.internal, INTERNAL)
        self.assertIsNone(comparison.external)

    def test_match_does_not_hide_unlinked_external_order(self) -> None:
        other = replace(EXTERNAL, order_id="webull-2", client_order_id="client-2")
        result = reconcile(with_orders(EXTERNAL, other))
        self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
        paired, unlinked = result.orders
        self.assertEqual(paired.status, ReconciliationStatus.MATCH)
        self.assertEqual(unlinked.reason, ReconciliationReason.NO_INTERNAL_LINK)
        self.assertEqual(unlinked.external, other)

    def test_empty_complete_lists_are_distinct_from_failed_or_missing_read(
        self,
    ) -> None:
        self.assertEqual(
            reconcile(with_orders(), (), {}),
            OpenOrderReconciliation(ReconciliationStatus.MATCH),
        )
        for failed_read in (
            None,
            AccountReadError("balance", "transport"),
            AccountReadError("open_orders", "incomplete_pagination"),
        ):
            with self.subTest(read=failed_read):
                result = reconcile(failed_read, (), {})
                self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
                self.assertEqual(
                    result.reasons, (ReconciliationReason.ACCOUNT_READ_UNAVAILABLE,)
                )
                self.assertIs(result.read_error, failed_read)
