from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import traffic


class TrafficTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.device = root / "interface"
        self.marker = root / "owned"
        self.marker.touch()
        (self.device / "statistics").mkdir(parents=True)
        (self.device / "ifindex").write_text("9")
        (self.device / "address").write_text(traffic.MAC_HOST)
        for key, n in {"rx_bytes": 300, "tx_bytes": 900, "rx_packets": 3, "tx_packets": 6}.items():
            (self.device / "statistics" / key).write_text(str(n))
        stack.enter_context(patch.multiple(traffic, INTERFACE=self.device, MARKER=self.marker))

    def test_application_direction_and_totals(self):
        result = traffic.measure(0)
        self.assertEqual(result, {"profile": "default", "total": {"sent_bytes": 300, "received_bytes": 900,
                                                                 "sent_packets": 3, "received_packets": 6}})

    def test_timing_uses_actual_duration(self):
        def transfer(_):
            (self.device / "statistics/rx_bytes").write_text("310")
        with patch("traffic.time.sleep", side_effect=transfer), patch("traffic.time.monotonic", side_effect=[1, 3.5]):
            result = traffic.measure(2)
        self.assertEqual(result["seconds"], 2.5)
        self.assertEqual(result["interval"]["sent_bytes"], 10)
        self.assertEqual(result["bytes_per_second"], {"sent": 4, "received": 0})

    def test_unowned_or_missing_link(self):
        (self.device / "address").write_text("another interface")
        with self.assertRaisesRegex(traffic.Error, "Unexpected"):
            traffic.sample()
        self.marker.unlink()
        with self.assertRaisesRegex(traffic.Error, "unavailable"):
            traffic.sample()

    def test_interrupted_or_reset_counters_do_not_report_rates(self):
        for change in ("ifindex", "statistics/tx_packets"):
            with self.subTest(change=change), patch("traffic.time.sleep", side_effect=lambda _: (
                    self.device / change).write_text("1")):
                with self.assertRaisesRegex(traffic.Error, "changed"):
                    traffic.measure(1)

    def test_bad_interval_never_reads_counters(self):
        with patch("traffic.sample") as sample:
            for value in (-1, 61):
                with self.assertRaises(traffic.Error):
                    traffic.measure(value)
            sample.assert_not_called()
