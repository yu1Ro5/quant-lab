"""Read order details through the Japanese Webull Trading API."""

from functools import partial

from .account_reader import (
    AccountReadError,
    OpenOrder,
    Section,
    _array,
    _object,
    _OrderAPI,
    _parse_order,
    _read_json,
    _text,
)


def read_order_detail(
    orders_api: _OrderAPI, account_id: str, client_order_id: str
) -> OpenOrder:
    """Read a known broker client ID for a single, non-combination order.

    Missing or mismatched results leave the submission unresolved. The
    caller must use a broker client ID, never an offline request ID.
    """
    section: Section = "order_detail"
    client_order_id = _text(client_order_id, section)
    payload = _read_json(
        section,
        partial(
            orders_api.get_order_detail,
            account_id,
            client_order_id,
        ),
    )
    if isinstance(payload, list) and len(payload) == 1:
        (payload,) = payload
    group = _object(payload, section, account_id)
    orders = _array(group.get("orders"), section)
    if group.get("combo_type") != "NORMAL" or len(orders) != 1:
        raise AccountReadError(section, "invalid_response")
    if group.get("client_order_id", client_order_id) != client_order_id:
        raise AccountReadError(section, "invalid_response")
    order = _parse_order(orders[0], account_id, section)
    if order.client_order_id != client_order_id:
        raise AccountReadError(section, "invalid_response")
    return order
