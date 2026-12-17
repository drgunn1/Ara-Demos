"""The automatic update check: when it runs and what it offers."""
import os
import tempfile
import unittest

import fakes  # noqa: F401 - puts files/app on sys.path
import autoupdate
from autoupdate import AutoUpdate

BEETS = {"package": "future-beets", "installed": "1.0-r3", "candidate": "1.0-r4", "size": 1}
AGENT = {"package": "future-demo-agent", "installed": "1.0-r6", "candidate": "1.0-r7", "size": 1}


class Clock:
    def __init__(self):
        self.mono, self.wall = 1000.0, 1.8e9

    def advance(self, s):
        self.mono += s
        self.wall += s


class TestAutoUpdate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.offers = os.path.join(self.tmp.name, "state", "offers.json")
        self.clock = Clock()
        self.net = True
        self.result = {"updates": [BEETS], "error": None}
        self.checks = 0

    def tearDown(self):
        self.tmp.cleanup()

    def check(self):
        self.checks += 1
        if isinstance(self.result, Exception):
            raise self.result
        return dict(self.result, updates=list(self.result["updates"]))

    def make(self):
        return AutoUpdate(self.check, self.offers, every=6 * 3600, mono=lambda: self.clock.mono,
                          wall=lambda: self.clock.wall, is_online=lambda: self.net)

    def test_first_check_waits_for_start_up(self):
        a = self.make()
        self.assertFalse(a.due())
        self.clock.advance(autoupdate.FIRST_DELAY)
        self.assertTrue(a.due())
        self.assertEqual(a.run()["updates"], [BEETS])
        self.assertFalse(a.due())
        self.clock.advance(6 * 3600)
        self.assertTrue(a.due())

    def test_offline_is_silent_and_looks_again_soon(self):
        a = self.make()
        self.net = False
        self.assertIsNone(a.run())
        self.assertEqual(self.checks, 0)
        self.clock.advance(autoupdate.OFFLINE_RETRY)
        self.assertTrue(a.due())
        self.net = True
        self.assertEqual(a.run()["updates"], [BEETS])

    def test_feed_error_is_retried_not_shown(self):
        a = self.make()
        self.result = {"updates": [], "error": "the update server did not answer"}
        self.assertIsNone(a.run())
        self.assertEqual(a.last["error"], "the update server did not answer")
        self.clock.advance(autoupdate.ERROR_RETRY - 1)
        self.assertFalse(a.due())
        self.clock.advance(1)
        self.assertTrue(a.due())
        self.result = RuntimeError("apt is locked")
        self.assertIsNone(a.run())
        self.assertIn("locked", a.last["error"])

    def test_up_to_date_offers_nothing(self):
        self.result = {"updates": [], "error": None}
        self.assertIsNone(self.make().run())

    def test_same_versions_offered_once_a_day(self):
        a = self.make()
        res = a.run()
        a.offered(res["updates"])
        self.clock.advance(6 * 3600)
        self.assertIsNone(a.run())                       # already asked today
        self.assertIsNone(self.make().run())             # also after a restart
        self.result = {"updates": [BEETS, AGENT], "error": None}
        self.assertEqual(a.run()["updates"], [AGENT])    # a new version is offered at once
        self.clock.advance(autoupdate.REOFFER)
        self.result = {"updates": [BEETS], "error": None}
        self.assertEqual(a.run()["updates"], [BEETS])    # a day later, asked again

    def test_clock_set_back_does_not_hide_updates(self):
        a = self.make()
        a.offered([BEETS])
        self.clock.wall -= 49 * 86400                    # booted with an old clock
        self.assertEqual(a.run()["updates"], [BEETS])

    def test_offers_file_unwritable(self):
        a = AutoUpdate(self.check, "/proc/no/such/offers.json", every=3600, is_online=lambda: True)
        a.offered([BEETS])                               # logged, not raised
        self.assertEqual(a.run()["updates"], [BEETS])

    def test_online_reads_the_default_route(self):
        p = os.path.join(self.tmp.name, "route")
        head = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
        with open(p, "w") as f:
            f.write(head + "eth1\t0001A8C0\t00000000\t0001\t0\t0\t0\t00FFFFFF\n")
        self.assertFalse(autoupdate.online(p))
        with open(p, "w") as f:
            f.write(head + "eth1\t00000000\t0101A8C0\t0003\t0\t0\t0\t00000000\n")
        self.assertTrue(autoupdate.online(p))
        self.assertTrue(autoupdate.online(p + ".missing"))

    def test_settings(self):
        env = dict(os.environ)
        try:
            os.environ["AGENT_AUTO_UPDATE"] = "0"
            self.assertFalse(autoupdate.enabled())
            os.environ["AGENT_UPDATE_HOURS"] = "2"
            self.assertEqual(autoupdate.interval(), 7200)
            os.environ["AGENT_UPDATE_HOURS"] = "soon"
            self.assertEqual(autoupdate.interval(), 6 * 3600)
        finally:
            os.environ.clear()
            os.environ.update(env)


if __name__ == "__main__":
    unittest.main()
