"""Tests of LoadWatchdog: a model load left stuck in the connector by a clock step."""
import os
import unittest

import fakes  # noqa: F401  (puts files/app on sys.path)
from llm_client import LoadWatchdog


class Clocks:
    def __init__(self):
        self.mono, self.wall = 100.0, 1_790_000_000.0

    def tick(self, s, step=0.0):
        self.mono += s
        self.wall += s + step


class TestLoadWatchdog(unittest.TestCase):
    def setUp(self):
        self.c = Clocks()
        self.w = LoadWatchdog(wall=lambda: self.c.wall, mono=lambda: self.c.mono)

    def run_for(self, seconds, state="loading", step_at=None, step=0.0):
        fired = []
        for t in range(0, int(seconds), 2):
            self.c.tick(2, step if t == step_at else 0.0)
            if self.w.check(state):
                fired.append(t)
        return fired

    def test_normal_load(self):
        self.assertEqual(self.run_for(60), [])
        self.assertEqual(self.run_for(600, "ready"), [])

    def test_clock_step_during_load(self):
        # ntpd sets the clock 49 days forward 40 s into the load, which then never finishes
        fired = self.run_for(200, step_at=40, step=49 * 86400)
        self.assertEqual(len(fired), 1)
        self.assertTrue(100 <= fired[0] <= 104, fired)

    def test_step_then_load_finishes(self):
        self.run_for(50, step_at=40, step=49 * 86400)
        self.assertFalse(self.w.check("ready"))
        self.assertEqual(self.run_for(120, "ready"), [])

    def test_small_adjustment_ignored(self):
        self.assertEqual(self.run_for(120, step_at=10, step=0.5), [])

    def test_stuck_without_step(self):
        self.assertEqual(self.run_for(600), [])        # a slow SD card: still loading, left alone
        fired = self.run_for(400)
        self.assertEqual(len(fired), 1)
        self.assertTrue(898 <= 600 + fired[0] <= 902, fired)

    def test_step_while_ready_does_not_count(self):
        self.run_for(20, "ready", step_at=10, step=86400)
        self.assertEqual(self.run_for(60), [])

    def test_restarts_are_limited(self):
        self.assertEqual(len(self.run_for(2000)), LoadWatchdog.MAX_RESTARTS)


class TestEstimateTokens(unittest.TestCase):
    def test_close_to_qwen(self):
        from llm_client import estimate_tokens
        # 28 tokens with the Qwen2.5 tokenizer
        self.assertAlmostEqual(estimate_tokens("The 1989 Stanley Cup was won by the Calgary Flames. Would "
                                               "you like to know more about the team or the season?"), 28, delta=2)
        self.assertEqual(estimate_tokens(""), 0)


class TestModelStorage(unittest.TestCase):
    def test_storage(self):
        import tempfile
        from llm_client import model_storage
        with tempfile.TemporaryDirectory() as t:
            st = os.stat(t)
            link = os.path.join(t, "sys", "dev", "block", f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}")
            os.makedirs(os.path.dirname(link))
            for name, want in (("nvme0n1p1", "nvme"), ("mmcblk1p2", "sd"), ("sda1", "sd")):
                target = os.path.join(t, "devices", name)
                os.makedirs(target, exist_ok=True)
                if os.path.lexists(link):
                    os.remove(link)
                os.symlink(target, link)
                self.assertEqual(model_storage(t, os.path.join(t, "sys")), want)
            self.assertEqual(model_storage(os.path.join(t, "missing")), "sd")


if __name__ == "__main__":
    unittest.main()
