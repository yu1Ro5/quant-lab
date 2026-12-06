"""Opt-in read-only verification for one Japanese Webull UAT account."""

import argparse
import logging
import signal
import sys
import warnings
from getpass import GetPassWarning, getpass
from importlib.metadata import version
from types import FrameType, SimpleNamespace

from webull.core.client import ApiClient  # type: ignore[import-untyped]
from webull.trade.trade.v2.account_info_v2 import AccountV2  # type: ignore[import-untyped]
from webull.trade.trade.v3.order_operation_v3 import OrderOperationV3  # type: ignore[import-untyped]

from quant_lab.integrations.webull.account_reader import (
    AccountReadError,
    WebullAccountReader,
    WebullEnvironment,
)


class _ReadProbe(OrderOperationV3):
    pages = 0

    def list_order_open(
        self, account_id: str, pagination_key: str | None = None
    ) -> object:
        self.pages += 1
        return super().list_order_open(account_id, pagination_key)


class _Deadline(Exception):
    pass


def _timeout(_signum: int, _frame: FrameType | None) -> None:
    raise _Deadline


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-uat-read", action="store_true")
    parser.add_argument("--currency", required=True)
    args = parser.parse_args()
    if not args.allow_uat_read:
        parser.error("--allow-uat-read is required")
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        parser.error("an interactive terminal is required for hidden input")

    logging.disable(sys.maxsize)
    warnings.simplefilter("error", GetPassWarning)
    try:
        if version("webull-openapi-python-sdk") != "3.1.2":
            print("setup_failed: unexpected SDK version")
            return 2
        account_id = getpass("UAT account ID: ")
        app_key = getpass("UAT app key: ")
        app_secret = getpass("UAT app secret: ")
        if not all((account_id, app_key, app_secret)):
            print("setup_failed: missing input")
            return 2

        api = ApiClient(
            app_key,
            app_secret,
            "jp",
            connect_timeout=4,
            timeout=4,
            verify=True,
            auto_retry=False,
        )
        probe = _ReadProbe(api)

        def sdk(host: str) -> SimpleNamespace:
            api.add_endpoint("jp", host)
            return SimpleNamespace(account_v2=AccountV2(api), order_v3=probe)

        reader = WebullAccountReader(
            environment=WebullEnvironment.UAT,
            account_id=account_id,
            currency=args.currency,
            client_for_endpoint=sdk,
            max_order_pages=2,
        )
        signal.signal(signal.SIGALRM, _timeout)
        signal.alarm(25)
        try:
            result = reader.read()
        finally:
            signal.alarm(0)
    except KeyboardInterrupt:
        print("cancelled")
        return 130
    except _Deadline:
        print("read_failed: deadline")
        return 1
    except AccountReadError as error:
        print(f"read_failed: {error}")
        return 1
    except Exception:
        print("verification_failed: SDK or setup error")
        return 2

    positions = len(result.positions)
    orders = sum(len(group.orders) for group in result.open_orders)
    print(
        f"read_ok: positions={positions} open_orders={orders} order_pages={probe.pages}"
    )
    if not positions or not orders or probe.pages < 2:
        print(
            "inconclusive: need nonempty positions, nonempty orders and a second page"
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
