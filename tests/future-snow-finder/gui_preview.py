"""Look at Snow Finder's window on a PC, with a fake model (and real Open-Meteo data unless --fake-data):

  QT_QPA_PLATFORM=offscreen python3 tests/gui_preview.py out.png      # screenshot after a short chat
  python3 tests/gui_preview.py                                         # in a window, to click around
"""
import os
import sys

from fakes import NOW, FakeConnector, FakeOpenMeteo  # noqa: E402

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import gui  # noqa: E402
from agent import Agent  # noqa: E402
from llm_client import Connector  # noqa: E402
from snow import SnowData  # noqa: E402

args = [a for a in sys.argv[1:] if not a.startswith("--")]
shot = args[0] if args else None
if "--fake-data" in sys.argv:
    snow = SnowData(fetch=FakeOpenMeteo({50.115: 22, 46.02: 31, 42.86: 14, 45.448: 12, 40.588: 9}),
                    clock=lambda: NOW)
else:
    snow = SnowData()
fake = FakeConnector("ready")
fake.replies = ["Head for the top spot: it had the most new snow overnight anywhere in the world.",
                "Solid conditions: fresh snow on top of a decent base and more on the way. "
                "Expect soft snow up high; the lower runs may be heavier."]
conn = Connector(fake.url)
conn.model_downloaded = lambda: True
app = QApplication([])
w = gui.SnowWindow(Agent(snow, conn), snow, conn, windowed=True)
w.resize(1920, 1080)
QTimer.singleShot(3000, lambda: w.send(os.environ.get("PREVIEW_Q1", "Where's the best powder right now?")))
QTimer.singleShot(5500, lambda: w.send(os.environ.get("PREVIEW_Q2", "How are conditions at Whistler?")))
if os.environ.get("PREVIEW_QR") == "1":
    QTimer.singleShot(8000, lambda: getattr(w, "qr_overlay", None) and w.qr_overlay.open())
if shot:
    QTimer.singleShot(9000, lambda: (w.grab().save(shot), print("saved", shot), app.quit()))
app.exec()
