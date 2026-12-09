"""Evaluate production order permission from explicit decisions and readiness."""

from dataclasses import dataclass


@dataclass(frozen=True, kw_only=True)
class LiveTradingPermission:
    """Independent V7/B8 approvals and the operator's enablement setting."""

    strategy_approved: bool | None = None
    production_approved: bool | None = None
    enabled: bool = False

    def allows_submission(self, *, operationally_ready: bool | None) -> bool:
        """Require explicit approval, enablement and current readiness together."""
        return (
            self.strategy_approved is True
            and self.production_approved is True
            and self.enabled is True
            and operationally_ready is True
        )
