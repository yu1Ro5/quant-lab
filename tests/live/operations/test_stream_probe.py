import select
import signal
from unittest import TestCase
from unittest.mock import Mock, call, patch

from quant_lab.live.operations import stream_probe


class StreamProbeTests(TestCase):
    def test_polls_before_select_and_restores_loop_on_completion(self):
        client = Mock()
        poll = Mock(side_effect=[None, stream_probe.ObservationComplete])
        original_select = Mock(return_value=([], [], []))
        previous_alarm = Mock()

        def run(**_):
            self.assertEqual(select.select([], [], [], 0.25), ([], [], []))
            select.select([], [], [], 0.25)

        client.connect_and_loop_forever.side_effect = run
        with (
            patch.object(select, "select", original_select),
            patch.object(signal, "signal", return_value=previous_alarm) as handler,
            patch.object(stream_probe, "set_watchdog") as watchdog,
        ):
            with self.assertRaises(stream_probe.ObservationComplete):
                stream_probe.run_stream(client, poll, watchdog_seconds=30)
            self.assertIs(select.select, original_select)

        original_select.assert_called_once_with([], [], [], 0.25)
        client.connect_and_loop_forever.assert_called_once_with(
            timeout=0.25, logger_enable=False
        )
        self.assertEqual(watchdog.call_args_list, [call(30), call(0)])
        self.assertEqual(
            handler.call_args_list,
            [
                call(signal.SIGALRM, stream_probe.timeout),
                call(signal.SIGALRM, previous_alarm),
            ],
        )
