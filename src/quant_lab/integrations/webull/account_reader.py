"""Read one Japanese Webull account for later reconciliation."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from functools import partial
from typing import Literal, Protocol

from webull.core.exception.exceptions import ClientException, ServerException  # type: ignore[import-untyped]


class WebullEnvironment(StrEnum):
    UAT = "uat"
    PRODUCTION = "production"


_ENDPOINTS = {
    WebullEnvironment.UAT: "jp-openapi-alb.uat.webullbroker.com",
    WebullEnvironment.PRODUCTION: "api.webull.co.jp",
}
Section = Literal["balance", "positions", "open_orders", "order_detail"]
Reason = Literal[
    "transport",
    "permission",
    "rate_limit",
    "http",
    "sdk",
    "invalid_response",
    "incomplete_pagination",
]
_DECIMAL = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")
_CURRENCY = re.compile(r"[A-Z]{3}")


class AccountReadError(Exception):
    def __init__(
        self, section: Section, reason: Reason, status_code: int | None = None
    ):
        self.section = section
        self.reason = reason
        self.status_code = status_code
        message = f"Webull {section}: {reason}"
        if status_code is not None:
            message += f" (HTTP {status_code})"
        super().__init__(message)


class _Response(Protocol):
    @property
    def status_code(self) -> int: ...

    def json(self) -> object: ...


class _AccountAPI(Protocol):
    def get_account_balance(self, account_id: str) -> _Response: ...

    def get_account_position(self, account_id: str) -> _Response: ...


class _OrderAPI(Protocol):
    def get_order_detail(self, account_id: str, client_order_id: str) -> _Response: ...

    def list_order_open(
        self, account_id: str, pagination_key: str | None = None
    ) -> _Response: ...


class AccountReadClient(Protocol):
    """Read methods of the SDK's TradeClient, or a substitute with the same interface."""

    @property
    def account_v2(self) -> _AccountAPI: ...

    @property
    def order_v3(self) -> _OrderAPI: ...


@dataclass(frozen=True)
class AccountBalance:
    total_asset_currency: str
    total_cash_balance: Decimal
    currency: str
    cash_balance: Decimal
    buying_power: Decimal


@dataclass(frozen=True)
class PositionItem:
    item_id: str
    instrument_id: str
    symbol: str
    side: str
    quantity: Decimal
    available_quantity: Decimal
    account_tax_type: str


@dataclass(frozen=True)
class Position:
    position_id: str
    quantity: Decimal
    items: tuple[PositionItem, ...]


@dataclass(frozen=True)
class FlatPosition:
    position_id: str
    quantity: Decimal
    instrument_id: str
    symbol: str
    currency: str
    instrument_type: str
    available_quantity: Decimal
    account_tax_type: str


@dataclass(frozen=True)
class OpenOrder:
    order_id: str
    client_order_id: str | None
    symbol: str
    side: str
    status: str
    quantity: Decimal
    filled_quantity: Decimal | None
    limit_price: Decimal | None


@dataclass(frozen=True)
class OpenOrderGroup:
    client_order_id: str | None
    combo_order_id: str | None
    combo_type: str
    orders: tuple[OpenOrder, ...]


@dataclass(frozen=True)
class AccountRead:
    """Three separate observations. Their contents may change between API calls."""

    environment: WebullEnvironment
    account_id: str
    balance: AccountBalance
    positions: tuple[Position | FlatPosition, ...]
    open_orders: tuple[OpenOrderGroup, ...]


class WebullAccountReader:
    """Use an SDK client configured for the supplied JP endpoint only.

    The factory must bind the SDK to the host it receives and supply credentials
    for that environment. The caller owns SDK authentication and configuration.
    """

    def __init__(
        self,
        *,
        environment: WebullEnvironment,
        account_id: str,
        currency: str,
        client_for_endpoint: Callable[[str], AccountReadClient],
        max_order_pages: int = 20,
    ):
        if not isinstance(environment, WebullEnvironment):
            raise ValueError("a WebullEnvironment is required")
        if not account_id or account_id.strip() != account_id:
            raise ValueError("a Webull account ID is required")
        if not _CURRENCY.fullmatch(currency):
            raise ValueError("currency must be a three-letter uppercase code")
        if type(max_order_pages) is not int or max_order_pages < 1:
            raise ValueError("max_order_pages must be a positive integer")
        self._environment = environment
        self._account_id = account_id
        self._currency = currency
        self._max_order_pages = max_order_pages
        self._client = client_for_endpoint(_ENDPOINTS[environment])

    def read(self) -> AccountRead:
        """Return all three results, or raise before returning any account data."""
        client = self._client
        account_id = self._account_id
        balance = _read_json(
            "balance", lambda: client.account_v2.get_account_balance(account_id)
        )
        balance_result = _parse_balance(balance, account_id, self._currency)
        positions = _read_json(
            "positions", lambda: client.account_v2.get_account_position(account_id)
        )
        position_results = _parse_positions(positions, account_id)
        orders = self._read_open_orders()
        return AccountRead(
            self._environment, account_id, balance_result, position_results, orders
        )

    def read_order_detail(self, client_order_id: str) -> OpenOrder:
        """Read a known broker client ID for a single, non-combination order.

        Missing or mismatched results leave the submission unresolved. The
        caller must use a broker client ID, never an offline request ID.
        """
        section: Section = "order_detail"
        client_order_id = _text(client_order_id, section)
        payload = _read_json(
            section,
            partial(
                self._client.order_v3.get_order_detail,
                self._account_id,
                client_order_id,
            ),
        )
        if isinstance(payload, list) and len(payload) == 1:
            (payload,) = payload
        group = _object(payload, section, self._account_id)
        orders = _array(group.get("orders"), section)
        if group.get("combo_type") != "NORMAL" or len(orders) != 1:
            raise AccountReadError(section, "invalid_response")
        if group.get("client_order_id", client_order_id) != client_order_id:
            raise AccountReadError(section, "invalid_response")
        order = _parse_order(orders[0], self._account_id, section)
        if order.client_order_id != client_order_id:
            raise AccountReadError(section, "invalid_response")
        return order

    def _read_open_orders(self) -> tuple[OpenOrderGroup, ...]:
        section: Section = "open_orders"
        result: list[OpenOrderGroup] = []
        seen_keys: set[str] = set()
        seen_ids: set[str] = set()
        key: str | None = None
        for _ in range(self._max_order_pages):
            payload = _read_json(
                section,
                partial(self._client.order_v3.list_order_open, self._account_id, key),
            )
            page = _object(payload, section, self._account_id)
            if "has_next" in page:
                raise AccountReadError(section, "invalid_response")
            for raw_group in _array(page.get("data"), section):
                group = _object(raw_group, section, self._account_id)
                orders = tuple(
                    _parse_order(raw, self._account_id)
                    for raw in _array(group.get("orders"), section)
                )
                if not orders:
                    raise AccountReadError(section, "invalid_response")
                for order in orders:
                    if order.order_id in seen_ids:
                        raise AccountReadError(section, "invalid_response")
                    seen_ids.add(order.order_id)
                result.append(
                    OpenOrderGroup(
                        _optional_text(group, "client_order_id", section),
                        _optional_text(group, "combo_order_id", section),
                        _text(group.get("combo_type"), section),
                        orders,
                    )
                )
            if "pagination_key" not in page:
                return tuple(result)
            key = _text(page["pagination_key"], section)
            if key in seen_keys:
                raise AccountReadError(section, "incomplete_pagination")
            seen_keys.add(key)
        raise AccountReadError(section, "incomplete_pagination")


def _http_error(section: Section, status: int | None) -> AccountReadError:
    if status in (401, 403):
        return AccountReadError(section, "permission", status)
    if status == 429:
        return AccountReadError(section, "rate_limit", status)
    return AccountReadError(section, "http", status)


def _read_json(section: Section, request: Callable[[], _Response]) -> object:
    try:
        response = request()
    except ServerException as exc:
        raise _http_error(section, exc.get_http_status()) from None
    except ClientException as exc:
        reason: Reason = (
            "transport" if exc.get_error_code() == "SDK.HttpError" else "sdk"
        )
        raise AccountReadError(section, reason) from None
    except OSError:
        raise AccountReadError(section, "transport") from None
    if response.status_code != 200:
        raise _http_error(section, response.status_code)
    try:
        return response.json()
    except ValueError:
        raise AccountReadError(section, "invalid_response") from None


def _object(value: object, section: Section, account_id: str) -> dict[str, object]:
    if not isinstance(value, dict) or "error_code" in value:
        raise AccountReadError(section, "invalid_response")
    if "account_id" in value and value["account_id"] != account_id:
        raise AccountReadError(section, "invalid_response")
    return value


def _array(value: object, section: Section) -> list[object]:
    if not isinstance(value, list):
        raise AccountReadError(section, "invalid_response")
    return value


def _text(value: object, section: Section) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise AccountReadError(section, "invalid_response")
    return value


def _currency(value: object, section: Section) -> str:
    if not isinstance(value, str) or not _CURRENCY.fullmatch(value):
        raise AccountReadError(section, "invalid_response")
    return value


def _optional_text(row: dict[str, object], field: str, section: Section) -> str | None:
    value = row.get(field)
    return None if value is None else _text(value, section)


def _decimal(value: object, section: Section) -> Decimal:
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise AccountReadError(section, "invalid_response")
    return Decimal(value)


def _parse_balance(payload: object, account_id: str, currency: str) -> AccountBalance:
    section: Section = "balance"
    row = _object(payload, section, account_id)
    assets = [
        _object(raw, section, account_id)
        for raw in _array(row.get("account_currency_assets"), section)
    ]
    matches = [
        asset
        for asset in assets
        if _currency(asset.get("currency"), section) == currency
    ]
    if len(matches) != 1:
        raise AccountReadError(section, "invalid_response")
    return AccountBalance(
        _currency(row.get("total_asset_currency"), section),
        _decimal(row.get("total_cash_balance"), section),
        currency,
        _decimal(matches[0].get("cash_balance"), section),
        _decimal(matches[0].get("buying_power"), section),
    )


def _parse_positions(
    payload: object, account_id: str
) -> tuple[Position | FlatPosition, ...]:
    section: Section = "positions"
    result: list[Position | FlatPosition] = []
    seen_ids: set[str] = set()
    for raw in _array(payload, section):
        position = _object(raw, section, account_id)
        position_id = _text(position.get("position_id"), section)
        if position_id in seen_ids:
            raise AccountReadError(section, "invalid_response")
        seen_ids.add(position_id)
        quantity = _decimal(position.get("quantity"), section)
        if "items" not in position:
            available = _decimal(position.get("available_quantity"), section)
            if available < 0:
                raise AccountReadError(section, "invalid_response")
            result.append(
                FlatPosition(
                    position_id,
                    quantity,
                    _text(position.get("instrument_id"), section),
                    _text(position.get("symbol"), section),
                    _currency(position.get("currency"), section),
                    _text(position.get("instrument_type"), section),
                    available,
                    _text(position.get("account_tax_type"), section),
                )
            )
            continue
        items = tuple(
            _parse_position_item(item, account_id)
            for item in _array(position.get("items"), section)
        )
        if not items or len({item.item_id for item in items}) != len(items):
            raise AccountReadError(section, "invalid_response")
        result.append(Position(position_id, quantity, items))
    return tuple(result)


def _parse_position_item(value: object, account_id: str) -> PositionItem:
    section: Section = "positions"
    item = _object(value, section, account_id)
    available = _decimal(item.get("available_quantity"), section)
    if available < 0:
        raise AccountReadError(section, "invalid_response")
    return PositionItem(
        _text(item.get("item_id"), section),
        _text(item.get("instrument_id"), section),
        _text(item.get("symbol"), section),
        _text(item.get("side"), section),
        _decimal(item.get("quantity"), section),
        available,
        _text(item.get("account_tax_type"), section),
    )


def _parse_order(
    value: object, account_id: str, section: Section = "open_orders"
) -> OpenOrder:
    row = _object(value, section, account_id)
    quantity = _decimal(row.get("total_quantity"), section)
    filled = (
        _decimal(row["filled_quantity"], section) if "filled_quantity" in row else None
    )
    limit = _decimal(row["limit_price"], section) if "limit_price" in row else None
    if quantity <= 0 or (filled is not None and not 0 <= filled <= quantity):
        raise AccountReadError(section, "invalid_response")
    if limit is not None and limit <= 0:
        raise AccountReadError(section, "invalid_response")
    return OpenOrder(
        _text(row.get("order_id"), section),
        _optional_text(row, "client_order_id", section),
        _text(row.get("symbol"), section),
        _text(row.get("side"), section),
        _text(row.get("status"), section),
        quantity,
        filled,
        limit,
    )
