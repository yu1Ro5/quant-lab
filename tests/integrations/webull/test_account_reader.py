import json
import unittest
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from requests import PreparedRequest
from requests import Response as HTTPResponse
from webull.core.client import ApiClient  # type: ignore[import-untyped]
from webull.core.exception.exceptions import ClientException, ServerException  # type: ignore[import-untyped]
from webull.trade.trade.v2.account_info_v2 import AccountV2  # type: ignore[import-untyped]
from webull.trade.trade.v3.order_operation_v3 import OrderOperationV3  # type: ignore[import-untyped]

from quant_lab.integrations.webull.account_reader import (
    AccountReadError,
    FlatPosition,
    Position,
    WebullAccountReader,
    WebullEnvironment,
)
from quant_lab.integrations.webull.webull_order_gateway import read_order_detail


@dataclass
class Response:
    payload: object
    status_code: int = 200

    def json(self) -> object:
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def balance() -> dict[str, object]:
    return {
        "total_asset_currency": "JPY",
        "total_cash_balance": "1200",
        "account_currency_assets": [
            {"currency": "JPY", "cash_balance": "1200", "buying_power": "1100"},
            {"currency": "USD", "cash_balance": "0.00", "buying_power": "0.00"},
        ],
    }


def position() -> dict[str, object]:
    return {
        "position_id": "position-1",
        "quantity": "0.125",
        "items": [
            {
                "item_id": "item-1",
                "instrument_id": "instrument-1",
                "symbol": "AAPL",
                "side": "BUY",
                "quantity": "0.125",
                "available_quantity": "0",
                "account_tax_type": "SPECIFIC",
            },
        ],
    }


def order(order_id: str) -> dict[str, object]:
    return {
        "client_order_id": f"client-{order_id}",
        "combo_type": "NORMAL",
        "orders": [
            {
                "client_order_id": f"client-{order_id}",
                "order_id": order_id,
                "symbol": "AAPL",
                "side": "BUY",
                "status": "SUBMITTED",
                "total_quantity": "1.625",
                "filled_quantity": "0.125",
                "limit_price": "100.12345678901234567890123456789",
            },
        ],
    }


@dataclass
class SDK:
    detail_response: Response | Exception = field(
        default_factory=lambda: Response(order("order-1"))
    )
    balance_response: Response | Exception = field(
        default_factory=lambda: Response(balance())
    )
    positions_response: Response | Exception = field(
        default_factory=lambda: Response([])
    )
    pages: dict[str | None, Response | Exception] = field(
        default_factory=lambda: {None: Response({"data": []})}
    )
    calls: list[tuple[str, str, str | None]] = field(default_factory=list)

    @property
    def account_v2(self) -> "SDK":
        return self

    @property
    def order_v3(self) -> "SDK":
        return self

    def get_account_balance(self, account_id: str) -> Response:
        return self._respond("balance", account_id, None, self.balance_response)

    def get_account_position(self, account_id: str) -> Response:
        return self._respond("positions", account_id, None, self.positions_response)

    def list_order_open(
        self, account_id: str, pagination_key: str | None = None
    ) -> Response:
        return self._respond(
            "open_orders", account_id, pagination_key, self.pages[pagination_key]
        )

    def get_order_detail(self, account_id: str, client_order_id: str) -> Response:
        return self._respond(
            "order_detail", account_id, client_order_id, self.detail_response
        )

    def _respond(
        self,
        endpoint: str,
        account_id: str,
        key: str | None,
        result: Response | Exception,
    ) -> Response:
        self.calls.append((endpoint, account_id, key))
        if isinstance(result, Exception):
            raise result
        return result


class TestWebullAccountReader(unittest.TestCase):
    def setUp(self) -> None:
        self.sdk = SDK()
        self.hosts: list[str] = []

    def create_sdk(self, host: str) -> SDK:
        self.hosts.append(host)
        return self.sdk

    def reader(
        self, *, currency: str = "USD", max_order_pages: int = 20
    ) -> WebullAccountReader:
        return WebullAccountReader(
            environment=WebullEnvironment.UAT,
            account_id="only-account",
            currency=currency,
            client_for_endpoint=self.create_sdk,
            max_order_pages=max_order_pages,
        )

    def test_order_detail_retains_status_and_partial_fill(self) -> None:
        result = self.reader().read_order_detail("client-order-1")
        self.assertEqual(result.order_id, "order-1")
        self.assertEqual(result.status, "SUBMITTED")
        self.assertEqual(result.filled_quantity, Decimal("0.125"))
        self.assertEqual(
            self.sdk.calls, [("order_detail", "only-account", "client-order-1")]
        )

    def test_missing_or_mismatched_detail_never_confirms_submission(self) -> None:
        for response, reason, status in (
            (Response([]), "invalid_response", None),
            (Response(order("another-order")), "invalid_response", None),
            (Response({}, 404), "http", 404),
            (Response({}, 403), "permission", 403),
            (Response({}, 429), "rate_limit", 429),
            (TimeoutError(), "transport", None),
        ):
            with self.subTest(response=response):
                self.sdk.calls.clear()
                self.sdk.detail_response = response
                with self.assertRaises(AccountReadError) as raised:
                    read_order_detail(self.sdk.order_v3, "only-account", "client-order-1")
                self.assertEqual(raised.exception.section, "order_detail")
                self.assertEqual(raised.exception.reason, reason)
                self.assertEqual(raised.exception.status_code, status)
                self.assertEqual(
                    self.sdk.calls, [("order_detail", "only-account", "client-order-1")]
                )

    def test_empty_and_explicit_zero_for_requested_currency(self) -> None:
        result = self.reader().read()
        self.assertEqual(self.hosts, ["jp-openapi-alb.uat.webullbroker.com"])
        self.assertEqual(
            self.sdk.calls,
            [
                ("balance", "only-account", None),
                ("positions", "only-account", None),
                ("open_orders", "only-account", None),
            ],
        )
        self.assertEqual(result.environment, WebullEnvironment.UAT)
        self.assertEqual(result.account_id, "only-account")
        self.assertEqual(result.balance.currency, "USD")
        self.assertEqual(result.balance.cash_balance, Decimal("0.00"))
        self.assertEqual(result.balance.buying_power, Decimal("0.00"))
        self.assertEqual(result.balance.total_asset_currency, "JPY")
        self.assertEqual(result.balance.total_cash_balance, Decimal("1200"))
        self.assertEqual(result.positions, ())
        self.assertEqual(result.open_orders, ())

    def test_production_is_an_explicit_distinct_endpoint(self) -> None:
        result = WebullAccountReader(
            environment=WebullEnvironment.PRODUCTION,
            account_id="production-fixture",
            currency="JPY",
            client_for_endpoint=self.create_sdk,
        ).read()
        self.assertEqual(self.hosts, ["api.webull.co.jp"])
        self.assertTrue(all(call[1] == "production-fixture" for call in self.sdk.calls))
        self.assertEqual(result.balance.cash_balance, Decimal("1200"))
        self.assertEqual(result.balance.buying_power, Decimal("1100"))

    def test_invalid_scope_never_builds_a_client(self) -> None:
        for account, currency, bound in [
            ("", "USD", 1),
            ("account", "usd", 1),
            ("a", "USD", 0),
        ]:
            with self.subTest(account=account, currency=currency, bound=bound):
                with self.assertRaises(ValueError):
                    WebullAccountReader(
                        environment=WebullEnvironment.UAT,
                        account_id=account,
                        currency=currency,
                        client_for_endpoint=self.create_sdk,
                        max_order_pages=bound,
                    )
        self.assertEqual(self.hosts, [])

    def test_nonempty_positions_and_all_open_order_pages(self) -> None:
        self.sdk.positions_response = Response([position()])
        self.sdk.pages = {
            None: Response({"data": [order("1")], "pagination_key": "next"}),
            "next": Response({"data": [order("2")]}),
        }
        result = self.reader().read()
        self.assertEqual(result.positions[0].position_id, "position-1")
        nested = result.positions[0]
        assert isinstance(nested, Position)
        item = nested.items[0]
        self.assertEqual(
            (item.symbol, item.instrument_id, item.account_tax_type),
            ("AAPL", "instrument-1", "SPECIFIC"),
        )
        self.assertEqual(item.quantity, Decimal("0.125"))
        self.assertEqual(item.available_quantity, Decimal("0"))
        self.assertEqual(
            [group.orders[0].order_id for group in result.open_orders], ["1", "2"]
        )
        trade = result.open_orders[1].orders[0]
        self.assertEqual(trade.client_order_id, "client-2")
        self.assertEqual(trade.quantity, Decimal("1.625"))
        self.assertEqual(trade.filled_quantity, Decimal("0.125"))
        self.assertEqual(
            trade.limit_price, Decimal("100.12345678901234567890123456789")
        )
        self.assertEqual(self.sdk.calls[-1], ("open_orders", "only-account", "next"))

    def test_invalid_balances_do_not_become_zero(self) -> None:
        for value in (None, "", "NaN", "Infinity", 0.0, True, "1_000"):
            with self.subTest(value=value):
                assets = [
                    {"currency": "USD", "cash_balance": "0", "buying_power": value}
                ]
                self.sdk.balance_response = Response(
                    balance() | {"account_currency_assets": assets}
                )
                self.assert_failure("balance", "invalid_response")
        missing_or_ambiguous: tuple[object, ...] = (
            [],
            [{"currency": "USD", "cash_balance": "0"}],
            [
                {"currency": "USD", "cash_balance": "0", "buying_power": "0"},
                {"currency": "USD", "cash_balance": "0", "buying_power": "0"},
            ],
        )
        for invalid_assets in missing_or_ambiguous:
            self.sdk.balance_response = Response(
                balance() | {"account_currency_assets": invalid_assets}
            )
            self.assert_failure("balance", "invalid_response")
        self.sdk.balance_response = Response(
            balance() | {"account_id": "wrong-account"}
        )
        self.assert_failure("balance", "invalid_response")

    def test_mixed_v3_position_shapes(self) -> None:
        flat: dict[str, object] = {
            "position_id": "flat-1",
            "instrument_id": "stock-1",
            "instrument_type": "EQUITY",
            "symbol": "TEST",
            "currency": "JPY",
            "quantity": "12.1250000000",
            "available_quantity": "0",
            "account_tax_type": "GENERAL",
        }
        self.sdk.positions_response = Response([flat, position()])
        flat_position, nested_position = self.reader().read().positions
        assert isinstance(flat_position, FlatPosition)
        assert isinstance(nested_position, Position)
        self.assertEqual(flat_position.position_id, "flat-1")
        self.assertEqual(flat_position.quantity, Decimal("12.1250000000"))
        self.assertEqual(flat_position.available_quantity, Decimal("0"))
        self.assertEqual(flat_position.instrument_id, "stock-1")
        self.assertEqual(flat_position.account_tax_type, "GENERAL")
        self.assertEqual(flat_position.currency, "JPY")
        self.assertEqual(nested_position.items[0].item_id, "item-1")

        for malformed in (
            flat | {"available_quantity": None},
            flat | {"items": None},
            flat | {"items": []},
        ):
            self.sdk.positions_response = Response([position(), malformed])
            self.assert_failure("positions", "invalid_response")

    def test_invalid_position_and_order_rows_are_not_dropped(self) -> None:
        invalid_positions: tuple[object, ...] = (
            {},
            [position() | {"items": []}],
            [position() | {"quantity": None}],
            [position(), position()],
        )
        for invalid in invalid_positions:
            self.sdk.positions_response = Response(invalid)
            self.assert_failure("positions", "invalid_response")
        self.sdk.positions_response = Response([])
        invalid_orders: tuple[object, ...] = (
            [],
            {},
            {"data": None},
            {"data": [], "has_next": True},
            {"data": [{"orders": []}]},
            {"data": [order("1"), order("1")]},
        )
        for invalid in invalid_orders:
            self.sdk.pages = {None: Response(invalid)}
            self.assert_failure("open_orders", "invalid_response")

    def test_detail_requires_quantity_and_validates_method(self) -> None:
        group = order("order-1")
        rows = group["orders"]
        assert isinstance(rows, list)
        self.sdk.detail_response = Response(group)
        for method in ("QTY", "AMOUNT"):
            rows[0]["entrust_type"] = method
            detail = self.reader().read_order_detail("client-order-1")
            self.assertEqual(detail.entrust_type, method)
        rows[0]["entrust_type"] = "OTHER"
        with self.assertRaises(AccountReadError):
            self.reader().read_order_detail("client-order-1")
        del rows[0]["entrust_type"], rows[0]["total_quantity"]
        with self.assertRaises(AccountReadError):
            self.reader().read_order_detail("client-order-1")

    def test_invalid_open_quantities_are_not_missing(self) -> None:
        group = order("1")
        rows = group["orders"]
        assert isinstance(rows, list)
        self.sdk.pages = {None: Response({"data": [group]})}
        for value in ("0", "-1", "bad", None, "0.1"):
            rows[0]["total_quantity"] = value
            self.assert_failure("open_orders", "invalid_response")
        del rows[0]["total_quantity"]
        rows[0]["filled_quantity"] = "-1"
        self.assert_failure("open_orders", "invalid_response")

    def test_missing_optional_order_values_remain_unknown(self) -> None:
        group = deepcopy(order("1"))
        trades = group["orders"]
        assert isinstance(trades, list)
        del trades[0]["filled_quantity"]
        del trades[0]["limit_price"]
        self.sdk.pages = {None: Response({"data": [group]})}
        trade = self.reader().read().open_orders[0].orders[0]
        self.assertIsNone(trade.filled_quantity)
        self.assertIsNone(trade.limit_price)

    def test_continuation_is_followed_even_when_a_page_is_empty(self) -> None:
        self.sdk.pages = {
            None: Response({"data": [], "pagination_key": "next"}),
            "next": Response({"data": [order("2")]}),
        }
        self.assertEqual(self.reader().read().open_orders[0].orders[0].order_id, "2")

    def test_preserves_group_and_distinct_orders(self) -> None:
        first = order("1")["orders"]
        second = order("2")["orders"]
        assert isinstance(first, list) and isinstance(second, list)
        grouped = {
            "combo_order_id": "group-1",
            "combo_type": "OCO",
            "orders": first + second,
        }
        self.sdk.pages = {None: Response({"data": [grouped]})}
        (group,) = self.reader().read().open_orders
        self.assertEqual(group.combo_order_id, "group-1")
        self.assertIsNone(group.client_order_id)
        self.assertEqual(tuple(trade.order_id for trade in group.orders), ("1", "2"))

    def test_incomplete_pagination_returns_no_account_data(self) -> None:
        first = Response({"data": [order("1")], "pagination_key": "next"})
        self.sdk.pages = {
            None: first,
            "next": Response({"data": [], "pagination_key": "next"}),
        }
        self.assert_failure("open_orders", "incomplete_pagination")
        self.sdk.pages["next"] = Response({"data": [], "pagination_key": None})
        self.assert_failure("open_orders", "invalid_response")
        self.sdk.pages["next"] = Response({"data": []})
        self.assert_failure("open_orders", "incomplete_pagination", max_order_pages=1)
        self.sdk.pages["next"] = Response({}, 429)
        self.assert_failure("open_orders", "rate_limit")

    def test_transport_and_http_failures_do_not_fall_back(self) -> None:
        for failure, reason in (
            (TimeoutError("private"), "transport"),
            (ClientException("SDK.HttpError", "private"), "transport"),
            (ServerException("UNAUTHORIZED", "private", 401), "permission"),
            (Response({}, 403), "permission"),
            (ServerException("TOO_MANY_REQUESTS", "private", 429), "rate_limit"),
            (Response({}, 500), "http"),
            (Response(ValueError("private")), "invalid_response"),
        ):
            with self.subTest(reason=reason, failure=type(failure).__name__):
                self.hosts.clear()
                self.sdk.calls.clear()
                self.sdk.balance_response = failure
                self.assert_failure("balance", reason)
                self.assertEqual(self.hosts, ["jp-openapi-alb.uat.webullbroker.com"])
                self.assertEqual(self.sdk.calls, [("balance", "only-account", None)])

    def test_locked_sdk_sends_only_expected_jp_get_requests(self) -> None:
        host = "jp-openapi-alb.uat.webullbroker.com"
        expected = [
            ("/trading/assets/balances/get", {}, balance()),
            ("/trading/assets/positions/list", {}, [position()]),
            (
                "/trading/orders/open-orders/list",
                {},
                {
                    "data": [order("1")],
                    "pagination_key": "next",
                },
            ),
            (
                "/trading/orders/open-orders/list",
                {"pagination_key": ["next"]},
                {"data": []},
            ),
        ]
        requests = iter(expected)

        def sdk(endpoint: str) -> SimpleNamespace:
            api = ApiClient("fixture-key", "fixture-secret", "jp")
            api.add_endpoint("jp", endpoint)
            return SimpleNamespace(
                account_v2=AccountV2(api), order_v3=OrderOperationV3(api)
            )

        def send(request: PreparedRequest, **options: object) -> HTTPResponse:
            path, query, body = next(requests)
            url = urlsplit(request.url)
            self.assertEqual(
                (request.method, url.scheme, url.hostname, url.path),
                ("GET", "https", host, path),
            )
            self.assertEqual(
                parse_qs(url.query), {"account_id": ["fixture-account"]} | query
            )
            self.assertEqual(request.headers["x-version"], "v3")
            self.assertIs(options["allow_redirects"], False)
            response = HTTPResponse()
            response.status_code = 200
            response._content = json.dumps(body).encode()
            return response

        reader = WebullAccountReader(
            environment=WebullEnvironment.UAT,
            account_id="fixture-account",
            currency="USD",
            client_for_endpoint=sdk,
        )
        with patch(
            "webull.core.http.response.Session.send", side_effect=send
        ) as transport:
            data = reader.read()
        self.assertEqual(transport.call_count, 4)
        self.assertEqual(data.balance.buying_power, Decimal("0.00"))
        self.assertEqual(data.positions[0].quantity, Decimal("0.125"))
        self.assertEqual(data.open_orders[0].orders[0].order_id, "1")

    def assert_failure(
        self, section: str, reason: str, *, max_order_pages: int = 20
    ) -> None:
        with self.assertRaises(AccountReadError) as error:
            self.reader(max_order_pages=max_order_pages).read()
        self.assertEqual(error.exception.section, section)
        self.assertEqual(error.exception.reason, reason)
        self.assertNotIn("private", str(error.exception))
