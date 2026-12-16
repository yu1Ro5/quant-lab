import unittest
from decimal import Decimal
from unittest.mock import Mock, call

from quant_lab.integrations.webull.account_reader import (
    AccountRead,
    AccountReadError,
    WebullAccountReader,
    WebullEnvironment,
)
from quant_lab.live.orders.account_reconciliation import (
    OpenOrderReconciliation,
    OrderField,
    ReconciliationReason,
    ReconciliationStatus,
    reconcile_open_orders,
)
from quant_lab.live.orders.order_candidate import OrderCandidate, OrderType
from quant_lab.live.orders.order_intent import (
    OrderIntentKey,
    SubmissionOutcome,
    SubmissionRecord,
    SubmissionRequest,
)

ENVIRONMENT = WebullEnvironment.UAT
ACCOUNT_ID = "test-account"
NEXT_PAGE = "next-page"


def response(payload: object) -> Mock:
    result = Mock(status_code=200)
    result.json.return_value = payload
    return result


def submitted_order(
    label: str, symbol: str, quantity: int, limit_price: str
) -> SubmissionRecord:
    key = OrderIntentKey(ENVIRONMENT, ACCOUNT_ID, f"signal-{label}")
    candidate = OrderCandidate(
        key.signal_id, symbol, "BUY", quantity, OrderType.LIMIT, Decimal(limit_price)
    )
    return SubmissionRecord(
        SubmissionRequest(key, candidate, f"request-{label}"),
        SubmissionOutcome.ACCEPTED,
    )


def open_order_group(
    label: str, symbol: str, quantity: str, limit_price: str
) -> dict[str, object]:
    return {
        "combo_type": "NORMAL",
        "orders": [
            {
                "order_id": f"webull-{label}",
                "client_order_id": f"client-{label}",
                "symbol": symbol,
                "side": "BUY",
                "status": "SUBMITTED",
                "total_quantity": quantity,
                "limit_price": limit_price,
            }
        ],
    }


class TestAccountReconciliation(unittest.TestCase):
    def setUp(self) -> None:
        self.order_a = submitted_order("a", "AAPL", 10, "100.25")
        self.order_b = submitted_order("b", "MSFT", 20, "200.50")
        self.sdk = Mock()
        self.sdk.account_v2.get_account_balance.return_value = response(
            {
                "total_asset_currency": "USD",
                "total_cash_balance": "10000",
                "account_currency_assets": [
                    {
                        "currency": "USD",
                        "cash_balance": "10000",
                        "buying_power": "10000",
                    }
                ],
            }
        )
        self.sdk.account_v2.get_account_position.return_value = response([])
        self.first_page = response(
            {
                "data": [open_order_group("a", "AAPL", "10.0", "100.250")],
                "pagination_key": NEXT_PAGE,
            }
        )
        self.reader = WebullAccountReader(
            environment=ENVIRONMENT,
            account_id=ACCOUNT_ID,
            currency="USD",
            client_for_endpoint=lambda _host: self.sdk,
        )

    def reconcile(
        self, account_read: AccountRead | AccountReadError
    ) -> OpenOrderReconciliation:
        return reconcile_open_orders(
            account_read,
            (self.order_a, self.order_b),
            environment=ENVIRONMENT,
            account_id=ACCOUNT_ID,
            client_order_ids={
                self.order_a.request.key: "client-a",
                self.order_b.request.key: "client-b",
            },
        )

    def assert_order_pages_requested(self) -> None:
        self.assertEqual(
            self.sdk.order_v3.list_order_open.call_args_list,
            [call(ACCOUNT_ID, None), call(ACCOUNT_ID, NEXT_PAGE)],
        )

    def test_missing_total_leaves_only_that_order_indeterminate(self) -> None:
        row = self.first_page.json.return_value["data"][0]["orders"][0]
        del row["total_quantity"]
        row["filled_quantity"] = "1"
        second_page = response(
            {"data": [open_order_group("b", "MSFT", "20", "200.50")]}
        )
        self.sdk.order_v3.list_order_open.side_effect = [self.first_page, second_page]

        result = self.reconcile(self.reader.read())

        self.assert_order_pages_requested()
        self.sdk.order_v3.get_order_detail.assert_not_called()
        self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
        self.assertEqual(
            result.reasons, (ReconciliationReason.TOTAL_QUANTITY_UNAVAILABLE,)
        )
        first, second = result.orders
        assert first.external is not None
        self.assertIsNone(first.external.quantity)
        self.assertIn(OrderField.TOTAL_QUANTITY, first.unverified_fields)
        self.assertEqual(second.status, ReconciliationStatus.MATCH)
        assert second.external is not None
        self.assertIsNone(second.external.entrust_type)
        self.assertIn(OrderField.ENTRUST_TYPE, second.unverified_fields)

    def test_both_pages_match_internal_orders(self) -> None:
        second_page = response(
            {"data": [open_order_group("b", "MSFT", "20.0", "200.500")]}
        )
        self.sdk.order_v3.list_order_open.side_effect = [self.first_page, second_page]

        result = self.reconcile(self.reader.read())

        self.assert_order_pages_requested()
        self.assertEqual(result.status, ReconciliationStatus.MATCH)
        self.assertEqual(result.reasons, ())
        self.assertIsNone(result.read_error)
        matched_orders = []
        for comparison in result.orders:
            self.assertEqual(comparison.status, ReconciliationStatus.MATCH)
            assert comparison.external is not None
            matched_orders.append((comparison.internal, comparison.external.order_id))
        self.assertCountEqual(
            matched_orders, [(self.order_a, "webull-a"), (self.order_b, "webull-b")]
        )

    def test_second_page_failure_discards_partial_read(self) -> None:
        self.sdk.order_v3.list_order_open.side_effect = [
            self.first_page,
            Mock(status_code=429),
        ]

        with self.assertRaises(AccountReadError) as raised:
            self.reader.read()
        result = self.reconcile(raised.exception)

        self.assert_order_pages_requested()
        self.assertEqual(result.status, ReconciliationStatus.INDETERMINATE)
        self.assertEqual(
            result.reasons, (ReconciliationReason.ACCOUNT_READ_UNAVAILABLE,)
        )
        self.assertIs(result.read_error, raised.exception)
        self.assertEqual(raised.exception.section, "open_orders")
        self.assertEqual(raised.exception.reason, "rate_limit")
        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(result.orders, ())
