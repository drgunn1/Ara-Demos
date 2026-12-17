"""AraMetrics: parsing hw_metrics output, staleness, and a fake tool."""
import os
import stat
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fakes  # noqa: E402,F401  (puts files/app on sys.path)
import ara_metrics  # noqa: E402


class TestAraMetrics(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(ara_metrics.parse("Endpoint[0], Temperature : 46.910236 Celsius "), ("temp", 46.910236))
        self.assertEqual(ara_metrics.parse("Endpoint[0] NPU Utilization : 70%"), ("util", 70))
        self.assertIsNone(ara_metrics.parse("Press 6  to print % NPU Utilization, Temperature continuously"))

    def test_stale(self):
        now = [100.0]
        m = ara_metrics.AraMetrics(tool="/nonexistent", mono=lambda: now[0])
        self.assertIsNone(m.latest())
        m.feed("Endpoint[0], Temperature : 47.5 Celsius")
        m.feed("Endpoint[0] NPU Utilization : 80%")
        self.assertEqual(m.latest(), (80, 47.5))
        now[0] += ara_metrics.STALE_S + 1
        self.assertIsNone(m.latest())
        self.assertFalse(m.available())

    def test_fake_tool(self):
        d = tempfile.mkdtemp()
        tool = os.path.join(d, "hw_metrics.out")
        with open(tool, "w") as f:
            f.write("#!/bin/sh\nread opt\n[ \"$opt\" = 6 ] || exit 1\n"
                    "while true; do echo 'Endpoint[0], Temperature : 51.25 Celsius'; "
                    "echo 'Endpoint[0] NPU Utilization : 35%'; sleep 0.1; done\n")
        os.chmod(tool, os.stat(tool).st_mode | stat.S_IEXEC)
        m = ara_metrics.AraMetrics(tool=tool).start()
        try:
            for _ in range(50):
                if m.latest():
                    break
                time.sleep(0.1)
            self.assertEqual(m.latest(), (35, 51.25))
        finally:
            m.stop()
        time.sleep(0.2)
        self.assertIsNotNone(m.proc.poll())


if __name__ == "__main__":
    unittest.main()
