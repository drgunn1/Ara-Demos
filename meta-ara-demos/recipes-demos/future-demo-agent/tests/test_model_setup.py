"""Tests of model_setup: room for the model, the download with progress, and the connector."""
import os
import shutil
import tempfile
import types
import unittest
from unittest import mock

import fakes  # noqa: F401  (puts files/app on sys.path)
import model_setup
from model_setup import Setup, describe, read_status


class FakeRun:
    """subprocess.run for systemctl, install.sh and the partition tools."""

    def __init__(self, unit=("loaded", "enabled", "active"), fail=()):
        self.calls, self.unit, self.fail = [], dict(zip(("LoadState", "UnitFileState", "ActiveState"), unit)), fail

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        out, rc = "", 0
        if cmd[:2] == ["systemctl", "show"]:
            out = self.unit[cmd[3]]
        elif cmd[:3] == ["systemctl", "enable", "--now"]:
            self.unit.update(UnitFileState="enabled", ActiveState="active")
        elif cmd[0] == "bash":
            self.unit["LoadState"] = "loaded"
        if any(cmd[0] == f or cmd[:2] == f for f in self.fail):
            rc = 1
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="")


class FakeDownload:
    """subprocess.Popen for ara2-fetch-models: writes the model a chunk per poll()."""

    def __init__(self, model_dir, chunks=4, chunk=250, rc=0):
        self.model_dir, self.chunks, self.chunk, self.rc, self.polls = model_dir, chunks, chunk, rc, 0

    def __call__(self, cmd, **kw):
        self.cmd = cmd
        return self

    def poll(self):
        self.polls += 1
        part = os.path.join(self.model_dir, ".cache", "huggingface", "download", "model.dvm.incomplete")
        os.makedirs(os.path.dirname(part), exist_ok=True)
        if self.polls <= self.chunks:
            with open(part, "ab") as f:
                f.write(b"x" * self.chunk)
            return None
        if self.rc == 0:
            os.replace(part, os.path.join(self.model_dir, "model.dvm"))
        return self.rc


class TestDescribe(unittest.TestCase):
    def test_download(self):
        step, frac, detail = describe({"stage": "download", "message": "Downloading…", "done": 2.5e9,
                                       "total": 10e9, "rate": 25e6, "updated": 100}, now=101)
        self.assertEqual(step, "Downloading…")
        self.assertAlmostEqual(frac, 0.25)
        self.assertEqual(detail, "2.5 GB of 10.0 GB  ·  25.0 MB/s  ·  about 5 min left")

    def test_short_wait_and_stall(self):
        _, _, detail = describe({"stage": "download", "done": 9.9e9, "total": 10e9, "rate": 10e6,
                                 "updated": 100}, now=200)
        self.assertIn("about 10 s left", detail)
        self.assertIn("no progress for a while", detail)

    def test_other_stages(self):
        self.assertEqual(describe(None), ("Starting…", None, ""))
        self.assertEqual(describe({"stage": "space", "message": "Making room…"}), ("Making room…", None, ""))
        self.assertEqual(describe({"stage": "done", "message": "Ready."})[:2], ("✓ Ready.", 1.0))
        step, frac, detail = describe({"stage": "failed", "message": "No internet."})
        self.assertEqual((step, frac), ("✕ No internet.", None))
        self.assertIn(model_setup.LOG, detail)


class TestSetup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.model_dir = os.path.join(self.tmp, "llm", "Qwen2.5-7B-Instruct")
        self.status = os.path.join(self.tmp, "run", "model-setup.json")
        conn = os.path.join(self.tmp, "aaf-connector")
        os.makedirs(os.path.join(conn, "venv", "bin"))
        open(os.path.join(conn, "install.sh"), "w").close()
        self.bin = os.path.join(conn, "venv", "bin", "connector")
        for name, val in (("CONNECTOR_DIR", conn), ("CONNECTOR_INSTALL", os.path.join(conn, "install.sh")),
                          ("CONNECTOR_BIN", self.bin), ("HEADROOM", 100)):
            p = mock.patch.object(model_setup, name, val)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def make(self, run=None, popen=None, total=1000):
        self.run = run or FakeRun()
        return Setup(run=self.run, popen=popen or FakeDownload(self.model_dir), model_dir=self.model_dir,
                     status=self.status, log=os.path.join(self.tmp, "setup.log"), sizes=lambda: total,
                     sleep=lambda s: None)

    def test_download_with_progress(self):
        open(self.bin, "w").close()
        seen = []
        s = self.make()
        orig = s.write
        s.write = lambda stage, message="", **kw: (seen.append((stage, kw.get("done"))), orig(stage, message, **kw))
        self.assertEqual(s.main(), 0)
        dl = [d for st, d in seen if st == "download" and d is not None]
        self.assertEqual(dl, [250, 500, 750, 1000, 1000])
        self.assertTrue(os.path.isfile(os.path.join(self.model_dir, "model.dvm")))
        self.assertEqual(read_status(self.status)["stage"], "done")
        self.assertEqual(s.popen.cmd, ["ara2-fetch-models", "--repo-id", model_setup.MODEL_REPO])

    def test_download_fails(self):
        open(self.bin, "w").close()
        s = self.make(popen=FakeDownload(self.model_dir, chunks=2, rc=1))
        self.assertEqual(s.main(), 1)
        st = read_status(self.status)
        self.assertEqual((st["stage"], st["done"], st["total"]), ("failed", 500, 1000))
        self.assertIn("Press Download again", st["message"])

    def test_model_already_there(self):
        os.makedirs(self.model_dir)
        open(os.path.join(self.model_dir, "model.dvm"), "w").close()
        open(self.bin, "w").close()
        s = self.make(popen=lambda *a, **k: self.fail("downloaded again"))
        self.assertEqual(s.main(), 0)
        self.assertNotIn(["systemctl", "enable", "--now", model_setup.CONNECTOR_UNIT], self.run.calls)

    def test_installs_and_enables_connector(self):
        s = self.make(run=FakeRun(unit=("not-found", "", "inactive")))
        self.assertEqual(s.main(), 0)
        self.assertIn(["bash", model_setup.CONNECTOR_INSTALL], self.run.calls)
        self.assertIn(["systemctl", "enable", "--now", model_setup.CONNECTOR_UNIT], self.run.calls)

    def test_enables_installed_connector(self):
        open(self.bin, "w").close()
        s = self.make(run=FakeRun(unit=("loaded", "disabled", "inactive")))
        self.assertEqual(s.main(), 0)
        self.assertNotIn(["bash", model_setup.CONNECTOR_INSTALL], self.run.calls)
        self.assertIn(["systemctl", "enable", "--now", model_setup.CONNECTOR_UNIT], self.run.calls)

    def test_connector_install_fails(self):
        s = self.make(run=FakeRun(unit=("not-found", "", "inactive"), fail=("bash",)))
        self.assertEqual(s.main(), 1)
        self.assertIn("install.sh failed", read_status(self.status)["message"])

    def test_grows_root_when_short_of_space(self):
        open(self.bin, "w").close()
        s = self.make()
        free = iter([500, 500, 5000, 5000, 5000])
        s._free = lambda: next(free)
        s.grow_root = mock.Mock()
        self.assertEqual(s.main(), 0)
        s.grow_root.assert_called_once()

    def test_no_room(self):
        open(self.bin, "w").close()
        s = self.make()
        s._free = lambda: 500
        s.grow_root = mock.Mock()
        self.assertEqual(s.main(), 1)
        st = read_status(self.status)
        self.assertEqual(st["stage"], "failed")
        self.assertIn("There isn't room for the model", st["message"])

    def test_enough_room_no_grow(self):
        open(self.bin, "w").close()
        s = self.make()
        s.grow_root = mock.Mock()
        self.assertEqual(s.main(), 0)
        s.grow_root.assert_not_called()


if __name__ == "__main__":
    unittest.main()
