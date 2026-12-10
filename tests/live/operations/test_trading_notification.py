from unittest import TestCase
from unittest.mock import Mock, call

from quant_lab.live.operations.trading_health_check import TradingFault
from quant_lab.live.operations.trading_notification import TradingNotifier

FAULTS = (TradingFault.MARKET_DATA_STALE,)


class TradingNotifierTests(TestCase):
    def test_reports_initial_and_recurring_fault_without_duplicates(self) -> None:
        reports: list[tuple[TradingFault, ...]] = []
        notifier = TradingNotifier(reports.append)

        for faults in ((), FAULTS, FAULTS, (), FAULTS):
            notifier.report(faults)

        self.assertEqual(reports, [FAULTS, FAULTS])

    def test_reports_changed_faults_without_recovery(self) -> None:
        reports: list[tuple[TradingFault, ...]] = []
        notifier = TradingNotifier(reports.append)
        changed_faults = (*FAULTS, TradingFault.TRADE_STREAM_STALE)

        notifier.report(FAULTS)
        notifier.report(changed_faults)

        self.assertEqual(reports, [FAULTS, changed_faults])

    def test_retries_failed_delivery_and_suppresses_duplicates_after_success(self) -> None:
        send = Mock(side_effect=[RuntimeError("delivery failed"), None])
        notifier = TradingNotifier(send)

        with self.assertRaisesRegex(RuntimeError, "delivery failed"):
            notifier.report(FAULTS)
        notifier.report(FAULTS)
        notifier.report(FAULTS)

        self.assertEqual(send.call_args_list, [call(FAULTS), call(FAULTS)])
