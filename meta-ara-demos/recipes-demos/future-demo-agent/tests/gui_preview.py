"""Look at the agent's window on a PC, with a fake board and a fake model:

  QT_QPA_PLATFORM=offscreen python3 tests/gui_preview.py out.png      # screenshot after a short chat
  python3 tests/gui_preview.py                                         # in a window, to click around
"""
import os
import sys

os.environ.setdefault("AGENT_START_CHECK_S", "0.2")
from fakes import DEMOS_D, FakeConnector, FakeSystem, FakeUpdater  # noqa: E402

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import gui  # noqa: E402
from agent import Agent  # noqa: E402
from llm_client import Connector  # noqa: E402
from registry import Registry  # noqa: E402

shot = sys.argv[1] if len(sys.argv) > 1 else None
sysm = FakeSystem()
sysm.active.add("bacnet-backend.service")
reg = Registry(dirs=[DEMOS_D], runner=sysm, updater_module=FakeUpdater())
fake = FakeConnector("ready")
fake.replies = ["You have two Ara240 demos here: **Future Beets the Weeds** for precision agriculture, "
                "and the **Agentic AI Network Monitoring System**, which is running now.",
                "Nearly: there's a newer **Future Beets** in the feed. Want me to install it?"]
conn = Connector(fake.url)
conn.last_rate = 9.6
conn.model_downloaded = lambda: True
app = QApplication([])
w = gui.AgentWindow(Agent(reg, conn), reg, conn, windowed=True)
w.resize(1920, 1080)
QTimer.singleShot(2500, lambda: w.send("What demos are available?"))
QTimer.singleShot(6000, lambda: w.send("Are the demos up to date?"))
if shot:
    QTimer.singleShot(10000, lambda: (w.grab().save(shot), print("saved", shot), app.quit()))
app.exec()
