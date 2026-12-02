"""Authenticate a read-only Webull market streaming client on macOS."""

import subprocess
from pathlib import Path
from uuid import uuid4

from webull.core.retry.retry_condition import RetryCondition  # type: ignore[import-untyped,import-not-found]
from webull.data.data_streaming_client import DataStreamingClient  # type: ignore[import-untyped,import-not-found]

KEYCHAIN_SERVICES = ("Webull OpenAPI App Key", "Webull OpenAPI App Secret")


class NoRetry:
    def should_retry(self, context):
        return RetryCondition.NO_RETRY


class PreauthenticatedClient(DataStreamingClient):
    _prepared = False

    def prepare(self):
        # Run SDK 3.1.2's normal authentication, including any app approval.
        super()._init_client()
        self._prepared = True

    def _init_client(self):
        # The scheduled SDK loop uses the very same authenticated API client.
        if not self._prepared:
            raise RuntimeError("Webull authentication must complete before scheduling")


def read_credentials():
    values = []
    for label, service in zip(
        ("app_key", "app_secret"), KEYCHAIN_SERVICES, strict=True
    ):
        try:
            result = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
                capture_output=True,
                text=True,
                timeout=8,
            )
        except subprocess.TimeoutExpired:
            raise SystemExit(f"FAIL keychain_timeout field={label}") from None
        value = result.stdout.rstrip("\r\n")
        if result.returncode or not value:
            raise SystemExit(
                f"FAIL keychain_unavailable field={label} exit={result.returncode}"
            )
        values.append(value)
    return values


def safe_error(exc):
    codes = []
    for name in ("status_code", "http_status", "error_code", "errno"):
        value = getattr(exc, name, None)
        if type(value) is int:
            codes.append(f"{name}={value}")
    if getattr(exc, "status_code", None) in (401, 403):
        return "authentication_or_permission_denied " + " ".join(codes)
    return " ".join([type(exc).__name__, *codes])


def create_client(token_dir: str | Path) -> PreauthenticatedClient:
    client = PreauthenticatedClient(
        *read_credentials(),
        "jp",
        uuid4().hex,
        http_host="api.webull.co.jp",
        mqtt_host="data-api.webull.co.jp",
        mqtt_port=8883,
        tls_enable=True,
        transport="websockets",
        retry_policy=NoRetry(),
    )
    client.set_token_dir(str(token_dir))
    return client
