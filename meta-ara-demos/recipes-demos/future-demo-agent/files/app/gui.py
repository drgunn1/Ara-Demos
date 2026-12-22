"""Future Electronics Ara240 Demo Agent: the Qt (PySide6) window on the i.MX95's Weston display.

Left: the conversation with the agent (typed questions or the quick-question buttons).
Right: the demos on this board with Run / Stop buttons and their state, and Check for updates.
Updates: the update feed is checked now and then by itself (autoupdate.py); updates found are offered.
Header: the model's state on the Ara240 (loading / ready / offline) and its speed.
Loading screen: over the whole window, with a progress bar, while a demo loads (and while the
AI model loads onto the Ara240 when the agent starts).
"""
import html
import math
import os
import subprocess
import threading
import time

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPainterPath, QPen, QShortcut
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton, QScrollArea,
    QScroller, QSizePolicy, QVBoxLayout, QWidget,
)

import autoupdate
from ara_metrics import AraMetrics
from agent import needs_controller
from registry import NEEDS_ARA
from bluetooth import PAIRING_HELP
from llm_client import LLM_DIR, LOAD_TIMES, LoadWatchdog, model_storage
from model_setup import STATUS as SETUP_STATUS, describe as describe_setup, read_status as read_setup
from stocks import Stocks

HERE = os.path.dirname(os.path.abspath(__file__))
LOGO = os.path.join(HERE, "assets", "future_electronics_logo.svg")
GREEN, DARK_GREEN = "#00ab67", "#008348"
FETCH_UNIT = "demo-agent-model-fetch"

STYLE = f"""
QWidget#root {{ background: #15181a; }}
QLabel {{ color: #e8ecee; font-size: 20px; }}
QLabel#title {{ font-size: 30px; font-weight: 800; color: white; }}
QLabel#subtitle {{ font-size: 17px; color: #a9b3b8; }}
QLabel#pill {{ font-size: 17px; font-weight: 700; border-radius: 16px; padding: 6px 16px; }}
QLabel#hint {{ color: #a9b3b8; font-size: 17px; font-style: italic; }}
QLabel#paneltitle {{ font-size: 22px; font-weight: 800; color: white; }}
QLabel#small {{ font-size: 16px; color: #a9b3b8; }}
QLabel#cardtitle {{ font-size: 20px; font-weight: 700; color: white; }}
QFrame#header {{ background: #1f2427; border-radius: 12px; }}
QFrame#logo {{ background: white; border-radius: 10px; }}
QFrame#panel {{ background: #1f2427; border-radius: 12px; }}
QFrame#tile {{ background: #2b3236; border-radius: 10px; }}
QFrame#bot {{ background: #262c30; border-radius: 14px; }}
QFrame#user {{ background: {DARK_GREEN}; border-radius: 14px; }}
QFrame#card {{ background: #2b3236; border: 1px solid #3a4348; border-radius: 10px; }}
QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}
QPushButton {{ background: #2b3236; color: white; font-size: 19px; font-weight: 600;
               border: 2px solid #3a4348; border-radius: 10px; padding: 10px 18px; }}
QPushButton:hover {{ border-color: {GREEN}; }}
QPushButton:pressed {{ background: #20262a; }}
QPushButton:disabled {{ background: #22282b; color: #5f696e; border-color: #2f363a; }}
QPushButton#primary {{ background: {GREEN}; border-color: {GREEN}; color: white; }}
QPushButton#primary:hover {{ border-color: white; }}
QPushButton#primary:disabled {{ background: #22282b; color: #5f696e; border-color: #2f363a; }}
QPushButton#danger {{ background: #5a1f1c; border-color: #7a2a25; }}
QPushButton#chip {{ background: transparent; border: 2px solid {DARK_GREEN}; border-radius: 18px;
                    font-size: 17px; padding: 6px 14px; color: #d8f5e8; }}
QPushButton#close {{ background: transparent; border: none; font-size: 26px; color: #a9b3b8; padding: 4px 10px; }}
QLineEdit {{ background: #262c30; color: white; font-size: 21px; border: 2px solid #3a4348;
             border-radius: 12px; padding: 12px 16px; }}
QLineEdit:focus {{ border-color: {GREEN}; }}
QFrame#veil {{ background: rgba(10, 12, 13, 225); }}
QFrame#loadbox {{ background: #1f2427; border: 2px solid #3a4348; border-radius: 16px; }}
QLabel#loadtitle {{ font-size: 34px; font-weight: 800; color: white; }}
QLabel#loadstep {{ font-size: 22px; color: #d8f5e8; }}
QProgressBar {{ background: #2b3236; border: none; border-radius: 14px; height: 28px;
                color: white; font-size: 17px; font-weight: 700; text-align: center; }}
QProgressBar::chunk {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {DARK_GREEN}, stop:1 {GREEN});
                       border-radius: 14px; }}
QScrollBar:vertical {{ background: transparent; width: 10px; }}
QScrollBar::handle:vertical {{ background: #3a4348; border-radius: 5px; min-height: 40px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
"""

STATE_COLORS = {"running": GREEN, "starting": "#f5b301", "failed": "#ff4d42", "stopped": "#7d888e",
                "not installed": "#5f696e", NEEDS_ARA: "#f5b301"}
LLM_PILLS = {
    "noara": ("● No Ara240 module: AI assistant off", "#7a2a25", "white"),
    "ready": ("● Qwen2.5-7B on Ara240: ready", GREEN, "white"),
    "loading": ("◌ Loading Qwen2.5-7B onto the Ara240…", "#f5b301", "#15181a"),
    "absent": ("◌ Loading Qwen2.5-7B onto the Ara240…", "#f5b301", "#15181a"),
    "down": ("● AI model offline (connector not answering)", "#7a2a25", "white"),
    "missing": ("● Model not downloaded", "#7a2a25", "white"),
    "downloading": ("◌ Downloading Qwen2.5-7B (10.5 GB)…", "#f5b301", "#15181a"),
    "setup": ("◌ Setting up the AI model…", "#f5b301", "#15181a"),
}


def _label(text, name=None, wrap=True, rich=False):
    lab = QLabel(text)
    if name:
        lab.setObjectName(name)
    lab.setWordWrap(wrap)
    lab.setTextFormat(Qt.MarkdownText if rich else Qt.PlainText)
    lab.setTextInteractionFlags(Qt.TextSelectableByMouse if not rich else Qt.TextBrowserInteraction)
    lab.setOpenExternalLinks(False)
    return lab


def _button(text, slot, name=None):
    b = QPushButton(text)
    if name:
        b.setObjectName(name)
    b.setCursor(Qt.PointingHandCursor)
    b.clicked.connect(slot)
    return b


def _dot(state):
    return f"<span style='color:{STATE_COLORS.get(state, '#7d888e')}'>●</span> {state}"


class Bridge(QObject):
    """Signals from worker threads to the GUI thread."""
    event = Signal(object, str, object)      # turn, kind, data
    states = Signal(object)                  # demo states
    llm = Signal(str, object)                # model state, tokens/s
    install = Signal(object, object)         # install card, status dict
    load = Signal(int, str, str)             # loading screen: job number, state, message
    updates = Signal(object, object)         # automatic update check: its result, what to offer


# ------------------------------------------------------------------------------------ chat
class Turn(QWidget):
    """One message: a bubble (user or agent), and for the agent the cards and a status hint."""

    def __init__(self, user, text=""):
        super().__init__()
        self.raw = text
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 4, 0, 4)
        v.setSpacing(8)
        row = QHBoxLayout()
        self.bubble = QFrame()
        self.bubble.setObjectName("user" if user else "bot")
        b = QVBoxLayout(self.bubble)
        b.setContentsMargins(18, 12, 18, 12)
        self.label = _label(text, rich=not user)
        b.addWidget(self.label)
        if text:
            self.raw = ""
            self.add_text(text)
        self.bubble.setMaximumWidth(1000)
        self.bubble.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        if user:
            row.addStretch(1)
            row.addWidget(self.bubble)
        else:
            row.addWidget(self.bubble)
            row.addStretch(1)
        v.addLayout(row)
        self.cards = QVBoxLayout()
        self.cards.setSpacing(8)
        v.addLayout(self.cards)
        self.hint = _label("", "hint")
        self.hint.hide()
        v.addWidget(self.hint)
        if not user and not text:
            self.bubble.hide()

    def add_text(self, text):
        self.raw += text
        if self.raw.strip():
            self.bubble.show()
            self.label.setText(self.raw.strip())
            # a wrapped label asks for little width: give it what its longest line needs (up to 900 px)
            fm = self.label.fontMetrics()
            longest = max(fm.horizontalAdvance(line) for line in self.raw.strip().splitlines() or [""])
            self.label.setMinimumWidth(min(longest + 30, 900))

    def set_text(self, text):
        self.raw = ""
        self.add_text(text)

    def set_hint(self, text):
        self.hint.setText(text)
        self.hint.setVisible(bool(text))

    def add_card(self, w):
        self.cards.addWidget(w)


class Sparkline(QWidget):
    """A small line chart of a price over the past month."""

    def __init__(self, values, color, parent=None):
        super().__init__(parent)
        self.values, self.color = values, QColor(color)
        self.setMinimumHeight(54)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def paintEvent(self, _):
        v = self.values
        if len(v) < 2:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h, pad = self.width(), self.height(), 4
        lo, hi = min(v), max(v)
        span = (hi - lo) or 1
        pts = [(pad + i * (w - 2 * pad) / (len(v) - 1), pad + (hi - x) * (h - 2 * pad) / span)
               for i, x in enumerate(v)]
        line = QPainterPath()
        line.moveTo(*pts[0])
        for x, y in pts[1:]:
            line.lineTo(x, y)
        fill = QPainterPath(line)
        fill.lineTo(pts[-1][0], h)
        fill.lineTo(pts[0][0], h)
        fill.closeSubpath()
        c = QColor(self.color)
        c.setAlpha(40)
        p.fillPath(fill, c)
        p.setPen(QPen(self.color, 2.5))
        p.drawPath(line)
        p.end()


class Card(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self.setMaximumWidth(1000)
        self.v = QVBoxLayout(self)
        self.v.setContentsMargins(16, 12, 16, 12)
        self.v.setSpacing(6)


# ------------------------------------------------------------------------------------ loading screen
class LoadingScreen(QFrame):
    """Covers the window while a demo (or the AI model) loads: title, progress bar, what it is
    doing now, and Cancel / keep-loading-in-the-background buttons.

    The demos don't report their progress, so the bar follows the time the demo usually takes
    (load_seconds in its manifest): 90 % at that time, then creeping towards 99 % until the
    demo is really up (its log line, its web page or its window), when it jumps to 100 %."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("veil")
        self.job = 0                 # bumped by every new loading: old threads' news is ignored
        self.kind = None             # "demo" / "model" / None (hidden)
        self.demo = None
        self.started_at = None       # time.time() the load began (None: waiting for the start)
        self.t0 = None               # the same moment on the monotonic clock, for timing: ntpd may
                                     # step the wall clock by weeks during a load at boot
        self.expected = 10.0
        self.done = False
        self.on_cancel = None
        self.on_background = None
        outer = QVBoxLayout(self)
        outer.addStretch(1)
        row = QHBoxLayout()
        row.addStretch(1)
        box = QFrame()
        box.setObjectName("loadbox")
        box.setFixedWidth(980)
        v = QVBoxLayout(box)
        v.setContentsMargins(44, 36, 44, 32)
        v.setSpacing(16)
        top = QHBoxLayout()
        top.setSpacing(18)
        if os.path.exists(LOGO):
            lb = QFrame()
            lb.setObjectName("logo")
            ll = QHBoxLayout(lb)
            ll.setContentsMargins(10, 6, 10, 6)
            logo = QSvgWidget(LOGO)
            logo.setFixedSize(133, 46)
            ll.addWidget(logo)
            top.addWidget(lb, 0, Qt.AlignVCenter)
        tt = QVBoxLayout()
        tt.setSpacing(2)
        self.title = _label("", "loadtitle")
        self.sub = _label("", "subtitle")
        tt.addWidget(self.title)
        tt.addWidget(self.sub)
        top.addLayout(tt, 1)
        v.addLayout(top)
        v.addSpacing(8)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setFormat("%p%")
        self.bar.setFixedHeight(28)
        v.addWidget(self.bar)
        self.step = _label("", "loadstep")
        v.addWidget(self.step)
        self.timeinfo = _label("", "small")
        v.addWidget(self.timeinfo)
        btns = QHBoxLayout()
        btns.addStretch(1)
        self.bg_btn = _button("", lambda: self._background())
        self.cancel_btn = _button("Cancel", lambda: self._cancel(), "danger")
        btns.addWidget(self.bg_btn)
        btns.addWidget(self.cancel_btn)
        v.addLayout(btns)
        row.addWidget(box)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)
        self.tick = QTimer(self)
        self.tick.timeout.connect(self._tick)
        self.hide()

    # -- what is loading ------------------------------------------------------------------
    def _open(self, kind, title, sub, step, expected, background_text):
        self.job += 1
        self.kind, self.done = kind, False
        self.expected = max(float(expected), 1.0)
        self.title.setText(title)
        self.sub.setText(sub)
        self.step.setText(step)
        self.timeinfo.setText("")
        self.bar.setValue(0)
        self.bar.show()
        self.bg_btn.setText(background_text)
        self.bg_btn.show()
        self.cancel_btn.setText("Cancel")
        self.cancel_btn.setObjectName("danger")
        self.cancel_btn.setStyleSheet("")
        self.cancel_btn.show()
        print(f"[gui] loading screen ({kind}): {title}: {step}", flush=True)
        self.setGeometry(self.parentWidget().rect())
        self.raise_()
        self.show()
        self.tick.start(100)
        return self.job

    def open_demo(self, m, expected, on_cancel, on_background):
        """A demo was asked to start; the clock starts with demo_started()."""
        self.demo, self.started_at = m, None
        self.on_cancel, self.on_background = on_cancel, on_background
        where = "a web dashboard" if m["kind"] == "web" else "the display"
        return self._open("demo", f"Starting {m['title']}", f"It opens on {where} when it is loaded.",
                          f"Starting {m.get('short_title', m['title'])}…", expected, "Keep loading in background")

    def demo_started(self, started_at):
        if self.kind == "demo" and self.started_at is None:
            self.started_at = started_at or time.time()
            self.t0 = time.monotonic() - max(0.0, time.time() - self.started_at)

    def open_model(self, step):
        self.demo, self.started_at, self.t0 = None, time.time(), time.monotonic()
        self.on_cancel = self.on_background = None
        job = self._open("model", "Starting the Ara240 Demo Agent",
                         "Loading the AI assistant, Qwen2.5-7B-Instruct, onto the NXP Ara240.",
                         step, 90, "Use the demos meanwhile")
        self.cancel_btn.hide()
        return job

    def set_step(self, text):
        if self.kind and not self.done and text:
            self.step.setText(text)

    def finish(self, text, linger_ms=1200):
        if not self.kind or self.done:
            return
        self.done = True
        self.tick.stop()
        self.bar.setValue(1000)
        print(f"[gui] loading screen ({self.kind}): done: {text}", flush=True)
        self.step.setText("✓ " + text)
        self.timeinfo.setText("")
        self.bg_btn.hide()
        self.cancel_btn.hide()
        job = self.job
        QTimer.singleShot(linger_ms, lambda: self.close_screen() if self.job == job else None)

    def fail(self, text):
        if not self.kind or self.done:
            return
        self.done = True
        self.tick.stop()
        print(f"[gui] loading screen ({self.kind}): failed: {text}", flush=True)
        self.bar.hide()
        if self.kind == "demo" and self.demo:
            self.title.setText(f"Couldn't start {self.demo['title']}")
        self.step.setText("✕ " + text)
        self.timeinfo.setText("")
        self.bg_btn.hide()
        self.cancel_btn.setText("Close")
        self.cancel_btn.setObjectName("primary")
        self.cancel_btn.setStyleSheet("")
        self.cancel_btn.show()
        self.on_cancel = None

    def close_screen(self):
        self.job += 1
        self.kind = None
        self.tick.stop()
        self.hide()

    # -- the bar --------------------------------------------------------------------------
    def progress(self, elapsed):
        """0..1: linear to 0.9 at the expected time, then slowly towards 0.99."""
        x = elapsed / self.expected
        return 0.9 * x if x < 1 else 0.9 + 0.09 * (1 - math.exp(-(x - 1) * 1.5))

    def _tick(self):
        if not self.kind or self.done:
            return
        elapsed = time.monotonic() - self.t0 if self.started_at and self.t0 is not None else 0.0
        self.bar.setValue(max(self.bar.value(), int(1000 * self.progress(elapsed))))
        if elapsed >= 1:
            usual = f"usually about {self.expected:.0f} s" if self.expected < 120 else \
                f"usually about {self.expected / 60:.0f} min"
            self.timeinfo.setText(f"{elapsed:.0f} s  ·  {usual}"
                                  + ("  ·  taking longer than usual" if elapsed > 2 * self.expected else ""))

    def _cancel(self):
        cb = self.on_cancel
        self.close_screen()
        if cb:
            cb()

    def _background(self):
        cb = self.on_background
        self.close_screen()
        if cb:
            cb()


# ------------------------------------------------------------------------------------ controllers
class AraNotice(QFrame):
    """Over the whole window when the agent starts on a board without an Ara240: what is missing.
    It closes with its button, or by itself so that an unattended board ends up in the menu."""
    SECONDS = 30

    def __init__(self, parent, off):
        super().__init__(parent)
        self.setObjectName("veil")
        outer = QVBoxLayout(self)
        outer.addStretch(1)
        box = QFrame()
        box.setObjectName("loadbox")
        box.setFixedWidth(980)
        v = QVBoxLayout(box)
        v.setContentsMargins(44, 36, 44, 32)
        v.setSpacing(18)
        v.addWidget(_label("No Ara240 module found", "loadtitle"))
        v.addWidget(_label("An NXP Ara240 module is needed for the full demo experience.", "loadstep"))
        text = ("Without it, the AI assistant can't answer open questions"
                + (f", and {' and '.join(off)} can't run" if off else "") + ". The other demos work, including "
                "Future Beets on the i.MX95's own Neutron NPU.\n\nTo use the Ara240, power the board off, fit the "
                "module and start again.")
        v.addWidget(_label(text))
        row = QHBoxLayout()
        row.addStretch(1)
        self.left = self.SECONDS
        self.ok = _button("", self.finish, "primary")
        row.addWidget(self.ok)
        v.addLayout(row)
        line = QHBoxLayout()
        line.addStretch(1)
        line.addWidget(box)
        line.addStretch(1)
        outer.addLayout(line)
        outer.addStretch(1)
        self.tick = QTimer(self)
        self.tick.timeout.connect(self._tick)
        self.tick.start(1000)
        self._show_left()
        self.setGeometry(parent.rect())
        self.raise_()
        self.show()
        self.ok.setFocus()

    def _show_left(self):
        self.ok.setText(f"Continue without the Ara240 ({self.left})")

    def _tick(self):
        self.left -= 1
        self._show_left()
        if self.left <= 0:
            self.finish()

    def finish(self, *_):
        self.tick.stop()
        self.hide()
        self.parentWidget().input.setFocus()


class ControllerFlow(QObject):
    """The game-controller card: before a game, ask whether to bring up Bluetooth; then wait for
    a paired controller to connect, or search for and pair a new one; then start the game. Each
    step replaces the card's content. The Bluetooth work (bluetooth.py) runs in threads."""
    result = Signal(object, object)          # callback, its result (or the exception)

    WAIT_S = 45                              # how long to wait for a paired controller to connect
    SCAN_S = 10

    def __init__(self, win, c):
        super().__init__(win)
        self.win, self.bt = win, win.agent.tools.bt
        self.demo_id, self.title, self.option = c.get("id"), c.get("title"), c.get("option")
        self.card = Card()
        self.body = None
        self.job = 0                         # a newer step makes older threads stop
        self.launched = False
        self.result.connect(lambda cb, r: cb(r))
        win.active_flow = self
        st = c.get("status") or {"on": False, "controllers": [], "connected": []}
        mode = c.get("mode")
        if mode == "ask":
            self.show_ask(st)
        elif mode == "pair":
            self.show_pair()
        elif mode == "on":
            self.after_on(st)
        else:
            self.show_status(st)

    # -- helpers ----------------------------------------------------------------------------
    def active(self):
        return self.win.active_flow is self

    def _page(self, title):
        """Clear the card and start a new page: (layout, button row)."""
        self.job += 1
        if self.body is not None:
            self.body.hide()
            self.body.deleteLater()
        self.body = QWidget()
        outer = QVBoxLayout(self.body)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)
        outer.addWidget(_label(title, "cardtitle"))
        v = QVBoxLayout()                    # the page's content
        v.setSpacing(8)
        outer.addLayout(v)
        row = QHBoxLayout()                  # its buttons, under the content
        row.addStretch(1)
        outer.addLayout(row)
        self.card.v.addWidget(self.body)
        self.win._scroll_down()
        return v, row

    def _bg(self, fn, cb):
        """Run fn() in a thread; cb(result) in the GUI thread, unless a newer step came."""
        job = self.job

        def work():
            try:
                r = fn()
            except Exception as e:  # noqa: BLE001 - shown on the card
                r = e
            try:
                self.result.emit(lambda res: cb(res) if job == self.job else None, r)
            except RuntimeError:     # the app is quitting
                pass
        threading.Thread(target=work, daemon=True).start()

    def _without(self, row):
        if self.demo_id:
            row.addWidget(_button("Start without a controller", lambda: self.launch(), None))

    def launch(self):
        if self.launched or not self.demo_id:
            return
        self.launched = True
        self.win.active_flow = None
        v, row = self._page(f"Starting {self.title}…")
        self.win.launch_demo(self.demo_id, self.option)

    def _busy(self, text):
        v, row = self._page(text)
        bar = QProgressBar()
        bar.setRange(0, 0)                   # busy
        bar.setTextVisible(False)
        bar.setFixedHeight(10)
        v.addWidget(bar)
        return v, row

    # -- pages ------------------------------------------------------------------------------
    def show_ask(self, st):
        v, row = self._page(f"🎮  {self.title} is played with a game controller")
        if st.get("on") and st.get("controllers"):
            v.addWidget(_label(f"Bluetooth is on. Connect your {st['controllers'][0]['name']} before the game "
                               "starts?"))
            yes = "Connect my controller"
        else:
            v.addWidget(_label("Turn on Bluetooth so you can connect a wireless controller (Xbox, PlayStation, "
                               "Switch Pro, 8BitDo…)? You can also play with a USB controller or a keyboard."))
            yes = "Turn on Bluetooth"
        self._without(row)
        row.addWidget(_button(yes, lambda: self.turn_on(), "primary"))

    def turn_on(self):
        self._busy("Turning on Bluetooth…")
        print("[gui] bluetooth: turning on", flush=True)
        self._bg(self.bt.up, self.after_on)

    def after_on(self, st):
        if isinstance(st, Exception):
            print(f"[gui] bluetooth: {st}", flush=True)
            v, row = self._page("⚠  Bluetooth didn't come up")
            v.addWidget(_label(str(st)))
            self._without(row)
            row.addWidget(_button("Try again", lambda: self.turn_on(), "primary"))
            return
        if st["connected"]:
            self.show_connected(st["connected"][0])
        elif st["controllers"]:
            self.show_waiting(st)
        else:
            self.show_pair(first=True)

    def show_waiting(self, st):
        names = " or ".join(c["name"] for c in st["controllers"][:2])
        v, row = self._page(f"🎮  Switch on your {names}")
        v.addWidget(_label("Press its Xbox, PS or Home button. A paired controller connects by itself; this "
                           "card goes on when it does."))
        hint = _label("Waiting for the controller to connect…", "small")
        v.addWidget(hint)
        row.addWidget(_button("Pair a different controller", lambda: self.show_pair()))
        if self.demo_id:
            row.addWidget(_button(f"Start {self.title} now", lambda: self.launch(), "primary"))
        job = self.job
        self._bg(lambda: self.bt.wait_connected(self.WAIT_S, should_stop=lambda: job != self.job
                                                or not self.active()), self.after_wait)

    def after_wait(self, dev):
        if isinstance(dev, Exception) or not dev:
            v, row = self._page("The controller didn't connect")
            v.addWidget(_label("Make sure it is switched on and charged. If it was paired with another device "
                               "since, pair it with this board again."))
            row.addWidget(_button("Pair a controller", lambda: self.show_pair()))
            self._without(row)
            row.addWidget(_button("Wait again", lambda: self.show_waiting(self.bt.status()), "primary"))
            return
        self.show_connected(dev)

    def show_connected(self, dev):
        print(f"[gui] bluetooth: {dev['name']} connected", flush=True)
        if self.demo_id and self.active():
            v, row = self._page(f"✓  {dev['name']} connected")
            v.addWidget(_label(f"Starting {self.title}…"))
            QTimer.singleShot(1200, self.launch)
        else:
            v, row = self._page(f"✓  {dev['name']} connected")
            v.addWidget(_label("Your controller is ready. Start a game from the list on the right."))

    def show_pair(self, first=False):
        v, row = self._page("🎮  Bluetooth is on: let's pair your controller" if first else
                            "🎮  Pair a wireless controller")
        v.addWidget(_label(("No controller is paired with this board yet. " if first else "")
                           + "Put your controller in pairing mode:"))
        v.addWidget(_label("\n".join(f"• {n}: {h}." for n, h in PAIRING_HELP), "small"))
        v.addWidget(_label("Then tap Search.", "small"))
        self._without(row)
        row.addWidget(_button("Search for controllers", lambda: self.search(), "primary"))

    def search(self):
        self._busy(f"Searching for controllers… (about {self.SCAN_S} s)")
        print("[gui] bluetooth: scanning", flush=True)
        self._bg(lambda: self.bt.scan(self.SCAN_S), self.show_found)

    def show_found(self, res):
        if isinstance(res, Exception):
            v, row = self._page("⚠  The search didn't work")
            v.addWidget(_label(str(res)))
            self._without(row)
            row.addWidget(_button("Search again", lambda: self.search(), "primary"))
            return
        ctrls, others = res
        if ctrls:
            v, row = self._page("🎮  Found " + ("a controller" if len(ctrls) == 1 else f"{len(ctrls)} controllers"))
            for d in ctrls:
                v.addLayout(self._device_row(d, "primary"))
        else:
            v, row = self._page("No controllers found")
            v.addWidget(_label("Check that the controller is in pairing mode (its light flashes quickly) and close "
                               "to the board, then search again."))
        if others:
            v.addWidget(_label("Other devices nearby (pick yours if it isn't listed above):" if ctrls else
                               "Other devices nearby: pick yours if it is one of these.", "small"))
            for d in others[:5]:
                v.addLayout(self._device_row(d))
        self._without(row)
        row.addWidget(_button("Search again", lambda: self.search(), None if ctrls else "primary"))

    def _device_row(self, d, style=None):
        r = QHBoxLayout()
        r.addWidget(_label(f"{d['name']}   ({d['mac']})", None if style else "small"), 1)
        r.addWidget(_button("Pair", lambda _=False, d=d: self.pair(d), style))
        return r

    def pair(self, d):
        self._busy(f"Pairing with {d['name']}…")
        print(f"[gui] bluetooth: pairing {d['mac']} ({d['name']})", flush=True)
        self._bg(lambda: self.bt.pair(d["mac"]), lambda r: self.after_pair(d, r))

    def after_pair(self, d, r):
        if isinstance(r, Exception):
            print(f"[gui] bluetooth: pairing failed: {r}", flush=True)
            v, row = self._page(f"⚠  Couldn't pair with {d['name']}")
            v.addWidget(_label(str(r)))
            self._without(row)
            row.addWidget(_button("Search again", lambda: self.search(), "primary"))
        elif r["connected"]:
            self.show_connected(r)
        else:
            self.show_waiting({"controllers": [r]})

    def show_status(self, st):
        if not st["on"]:
            v, row = self._page("Bluetooth is off")
            v.addWidget(_label("Turn it on to connect a wireless game controller."))
            row.addWidget(_button("Turn on Bluetooth", lambda: self.turn_on(), "primary"))
            return
        v, row = self._page("Bluetooth is on")
        if st["controllers"]:
            for c in st["controllers"]:
                v.addWidget(_label(f"🎮  {c['name']}: " + ("connected" if c["connected"] else
                                                           "paired, not connected (switch it on)")))
        else:
            v.addWidget(_label("No game controller is paired yet."))
        row.addWidget(_button("Pair a controller", lambda: self.show_pair(),
                              None if st["controllers"] else "primary"))


# ------------------------------------------------------------------------------------ window
class AgentWindow(QWidget):
    def __init__(self, agent, registry, connector, windowed=False):
        super().__init__()
        self.agent, self.reg, self.conn = agent, registry, connector
        self.busy = False
        self.llm_state = "down"
        self.llm_since = time.monotonic()
        self.told_down = False
        self.told_missing = False
        self.setup_card = None       # the model download / setup progress card
        self.download_btn = None     # "Download the model", disabled once pressed
        self.setup_started = 0.0     # monotonic time the Download button was pressed
        self.states_running = False
        self.last_states = []
        self.bridge = Bridge()
        self.bridge.event.connect(self._on_event)
        self.bridge.states.connect(self._on_states)
        self.bridge.llm.connect(self._on_llm)
        self.bridge.install.connect(self._on_install)
        self.bridge.load.connect(self._on_load)
        self.bridge.updates.connect(self._on_auto_update)
        # the update feed is checked by itself now and then; updates found are offered in the chat
        self.auto = autoupdate.AutoUpdate(lambda: self.agent.tools.execute("check_updates", {}).card) \
            if autoupdate.enabled() else None
        self.auto_running = False
        self.auto_offer = None       # updates found while the user was busy, offered when idle
        self.warming = False         # the warm-up request (agent.warm_up) is running
        self.boot_done = False       # the start-up loading screen (AI model) was shown or isn't needed
        self.active_flow = None      # the game-controller card that may still start a game
        agent.llm_ready = lambda: self.llm_state == "ready"

        self.setObjectName("root")
        self.setWindowTitle("Future Electronics Ara240 Demo Agent" if self.reg.ara else
                            "Future Electronics Demo Agent")
        self.setStyleSheet(STYLE)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(14)
        root.addWidget(self._header())
        body = QHBoxLayout()
        body.setSpacing(14)
        body.addWidget(self._chat(), 3)
        body.addWidget(self._panel(), 2)
        root.addLayout(body, 1)
        self.loading = LoadingScreen(self)

        QShortcut(QKeySequence("Ctrl+Q"), self, self.close)
        self.welcome()
        self.notice = None
        if self.reg.ara:
            threading.Thread(target=self._watch_llm, daemon=True).start()
        else:                        # nothing to run the AI model on: the demos and the clear requests only
            self.boot_done = True
            self._on_llm("noara", None)
            off = [m["title"] for m in self.reg.visible() if self.reg.blocked(m) and self.reg.version(m)]
            self.notice = AraNotice(self, off)
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.refresh_states)
        self.poll.start(4000)
        self.refresh_states()
        if self.auto:
            self.auto_timer = QTimer(self)
            self.auto_timer.timeout.connect(self._auto_update_tick)
            self.auto_timer.start(30000)
        if windowed:
            self.resize(1600, 900)
            self.show()
        else:
            self.showFullScreen()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "loading"):
            self.loading.setGeometry(self.rect())
        if getattr(self, "notice", None):
            self.notice.setGeometry(self.rect())

    def changeEvent(self, e):
        super().changeEvent(e)
        # a gui demo's window takes the keyboard focus from ours when it appears: it is loaded
        if e.type() == QEvent.ActivationChange and not self.isActiveWindow():
            ld = self.loading
            if ld.kind == "demo" and ld.started_at and ld.demo["kind"] == "gui" \
                    and time.monotonic() - ld.t0 > 0.5:
                ld.finish(f"{ld.demo['title']} is on the display.", 600)

    # -- layout ---------------------------------------------------------------------------
    def _header(self):
        h = QFrame()
        h.setObjectName("header")
        lay = QHBoxLayout(h)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(18)
        if os.path.exists(LOGO):
            box = QFrame()
            box.setObjectName("logo")
            bl = QHBoxLayout(box)
            bl.setContentsMargins(12, 8, 12, 8)
            logo = QSvgWidget(LOGO)
            logo.setFixedSize(186, 65)   # the SVG is 266 x 93
            bl.addWidget(logo)
            lay.addWidget(box)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        titles.addWidget(_label("Ara240 Demo Agent" if self.reg.ara else "Demo Agent", "title"))
        titles.addWidget(_label("Ask about the Ara240 demos on this NXP i.MX95 board. "
                                "The AI runs right here on the Ara240, with no cloud." if self.reg.ara else
                                "The demos on this NXP i.MX95 board. Add an NXP Ara240 module for the AI "
                                "assistant and all the demos.", "subtitle"))
        lay.addLayout(titles, 1)
        self.pill = _label("", "pill", wrap=False)
        lay.addWidget(self.pill, 0, Qt.AlignVCenter)
        self.rate = _label("", "small", wrap=False)
        lay.addWidget(self.rate, 0, Qt.AlignVCenter)
        self.npu = _label("", "small", wrap=False)   # Ara240 utilization and temperature
        self.npu.setToolTip("Ara240 NPU utilization and temperature (from ara2-metrics)")
        lay.addWidget(self.npu, 0, Qt.AlignVCenter)
        self.metrics, self.metrics_started = AraMetrics(), False
        self.npu_timer = QTimer(self)
        self.npu_timer.timeout.connect(self._show_npu)
        self.npu_timer.start(1000)
        lay.addWidget(_button("✕", self.close, "close"), 0, Qt.AlignTop)
        self._on_llm("down", None)
        return h

    def _chat(self):
        w = QFrame()
        w.setObjectName("panel")
        v = QVBoxLayout(w)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        QScroller.grabGesture(self.scroll.viewport(), QScroller.LeftMouseButtonGesture)  # touch drag
        inner = QWidget()
        self.msgs = QVBoxLayout(inner)
        self.msgs.setContentsMargins(4, 4, 12, 4)
        self.msgs.setSpacing(6)
        self.msgs.addStretch(1)
        self.scroll.setWidget(inner)
        v.addWidget(self.scroll, 1)

        # quick questions, three to a row (touch screens may have no keyboard)
        questions = ["What demos are available?", "Are the demos up to date?", "What's the weather?",
                     "What's in the news?", "How's the stock market?", "Who is Future Electronics?"]
        questions += [f"Run {m.get('short_title', m['title'])}" for m in [
            m for m in self.reg.visible() if not self.reg.blocked(m)][:3]]
        for i in range(0, len(questions), 3):
            chips = QHBoxLayout()
            chips.setSpacing(10)
            for q in questions[i:i + 3]:
                b = _button(q, lambda _=False, q=q: self.send(q), "chip")
                b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
                chips.addWidget(b, 1)
            v.addLayout(chips)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.input = QLineEdit()
        self.input.setPlaceholderText("Ask me about the Ara240 demos…" if self.reg.ara else
                                      "Try: what demos are available?")
        self.input.returnPressed.connect(lambda: self.send(self.input.text()))
        row.addWidget(self.input, 1)
        self.send_btn = _button("Send", self._send_clicked, "primary")
        self.send_btn.setMinimumWidth(130)
        row.addWidget(self.send_btn)
        v.addLayout(row)
        return w

    def _panel(self):
        w = QFrame()
        w.setObjectName("panel")
        w.setMinimumWidth(520)
        v = QVBoxLayout(w)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)
        v.addWidget(_label("Demos on this board", "paneltitle"))
        # The tiles scroll, so the panel (and the fullscreen window) stays the screen's height
        # however many demos are installed.  Weston kills a fullscreen client that asks to be
        # taller than the output.
        self.tiles = {}
        tiles = QScrollArea()
        tiles.setWidgetResizable(True)
        tiles.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        QScroller.grabGesture(tiles.viewport(), QScroller.LeftMouseButtonGesture)  # touch drag
        inner = QWidget()
        tv = QVBoxLayout(inner)
        tv.setContentsMargins(0, 0, 8, 0)
        tv.setSpacing(12)
        for m in self.reg.visible():
            tv.addWidget(self._tile(m))
        tv.addStretch(1)
        tiles.setWidget(inner)
        v.addWidget(tiles, 1)
        self.update_label = _label("", "small")
        v.addWidget(self.update_label)
        btns = QHBoxLayout()
        btns.addWidget(_button("Check for updates", lambda: self.send("Are the demos up to date?")))
        btns.addStretch(1)
        v.addLayout(btns)
        return w

    def _tile(self, m):
        t = QFrame()
        t.setObjectName("tile")
        v = QVBoxLayout(t)
        v.setContentsMargins(16, 14, 16, 14)
        v.setSpacing(6)
        v.addWidget(_label(m["title"], "cardtitle"))
        v.addWidget(_label(m.get("summary", ""), "small"))
        row = QHBoxLayout()
        state = QLabel(_dot("…"))
        state.setTextFormat(Qt.RichText)
        row.addWidget(state)
        ver = _label("", "small", wrap=False)
        row.addWidget(ver)
        row.addStretch(1)
        run = _button("Run", lambda _=False, i=m["id"]: self.direct("run_demo", {"demo": i}), "primary")
        stop = _button("Stop", lambda _=False, i=m["id"]: self.direct("stop_demo", {"demo": i}), "danger")
        info = _button("About", lambda _=False, i=m["id"]: self.direct("demo_info", {"demo": i}))
        for b in (info, stop, run):
            row.addWidget(b)
        v.addLayout(row)
        extra = self._option_buttons(m)
        if extra:
            v.addWidget(extra)
        url = _label("", "small", rich=True)
        url.hide()
        v.addWidget(url)
        self.tiles[m["id"]] = {"state": state, "ver": ver, "run": run, "stop": stop, "url": url, "extra": extra}
        return t

    def _option_buttons(self, m):
        """A row of buttons that start the demo with one of its options (run_buttons), or None."""
        if not m.get("run_buttons"):
            return None
        w = QWidget()
        row = QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(_label(m.get("run_buttons_title", ""), "small", wrap=False))
        row.addStretch(1)
        for text, opt in m["run_buttons"]:
            row.addWidget(_button(text, lambda _=False, i=m["id"], o=opt: self.direct(
                "run_demo", {"demo": i, "option": o})))
        return w

    # -- conversation ---------------------------------------------------------------------
    def _add(self, widget):
        self.msgs.insertWidget(self.msgs.count() - 1, widget)
        self._scroll_down()

    def _scroll_down(self):
        QTimer.singleShot(30, lambda: self.scroll.verticalScrollBar().setValue(
            self.scroll.verticalScrollBar().maximum()))

    def welcome(self):
        if not self.reg.ara:
            self._add(Turn(False, "Hi! This is the **Future Electronics** demo menu. There is no **NXP Ara240** module "
                                  "on this board, so the AI assistant is off.\n\nYou can start the demos with the "
                                  "buttons, or type a clear request: *what demos are available*, *run Future Beets*, "
                                  "*are the demos up to date?* The *weather*, the *latest news*, *stock prices* and "
                                  "*pairing a game controller* work too."))
            return
        t = Turn(False, "Hi! I'm the **Future Electronics** demo assistant. I'm Qwen2.5-7B-Instruct running on "
                        "the **NXP Ara240** NPU on this i.MX95 board, with no cloud involved.\n\nAsk me "
                        "*what demos are available*, *are the demos up to date?* or *run Future Beets*. "
                        "I can also tell you the *weather*, the *latest news* and *stock prices*, answer questions about *Future Electronics* "
                        "and *pair a game controller* over Bluetooth. "
                        "You can also use the buttons.")
        self._add(t)

    def say(self, text):
        t = Turn(False, text)
        self._add(t)
        return t

    def set_busy(self, busy):
        self.busy = busy
        self.send_btn.setText("Stop" if busy else "Send")
        self.send_btn.setObjectName("danger" if busy else "primary")
        self.send_btn.setStyleSheet("")   # re-apply the style for the new object name
        self.input.setEnabled(not busy)
        if not busy:
            self.input.setFocus()

    def _send_clicked(self):
        if self.busy:
            self.agent.stop()
        else:
            self.send(self.input.text())

    def send(self, text):
        if self.busy:
            return
        text = text.strip()
        if not text:
            return
        self.input.clear()
        self._add(Turn(True, text))
        turn = Turn(False)
        turn.set_hint("Thinking… (the first answer after start-up can take a minute longer)"
                      if self.warming else "Thinking…")
        self._add(turn)
        self.set_busy(True)
        emit = lambda kind, data: self.bridge.event.emit(turn, kind, data)  # noqa: E731

        def work():
            try:
                self.agent.ask(text, emit)
            except Exception as e:  # noqa: BLE001
                emit("text", f"Sorry, something went wrong: {e}")
                emit("done", "")
            if self.llm_state == "ready" and not self.warming:
                try:   # while the user reads the answer: the next question then starts sooner
                    dt = self.agent.prime()
                    if dt is not None:
                        print(f"[gui] prompt primed in {dt:.1f} s", flush=True)
                except Exception as e:  # noqa: BLE001 - only a head start
                    print(f"[gui] priming failed: {e}", flush=True)
        threading.Thread(target=work, daemon=True).start()

    def direct(self, tool, args):
        """A button: run a tool without asking the model, and show the result."""
        if self.busy:
            return
        if tool == "run_demo":
            m = self.reg.demos.get(args["demo"])
            if not (m and needs_controller(m) and not args.get("skip_ask")):   # a game asks first
                self._open_demo_loading(args["demo"])
        turn = Turn(False)
        turn.set_hint({"run_demo": "Starting…", "stop_demo": "Stopping…"}.get(tool, "Looking that up…"))
        self._add(turn)
        self.set_busy(True)

        def work():
            r = self.agent.tools.execute(tool, args)
            if r.card:
                self.bridge.event.emit(turn, "card", r.card)
            self.bridge.event.emit(turn, "text", r.lead)
            self.bridge.event.emit(turn, "done", r.lead)
        threading.Thread(target=work, daemon=True).start()

    def launch_demo(self, demo_id, option=None):
        """Start a demo from a card (the controller card), even while the agent is answering."""
        self._open_demo_loading(demo_id)
        turn = Turn(False)
        turn.set_hint("Starting…")
        self._add(turn)
        args = {"demo": demo_id, "skip_ask": True, **({"option": option} if option else {})}

        def work():
            r = self.agent.tools.execute("run_demo", args)
            if r.card:
                self.bridge.event.emit(turn, "card", r.card)
            self.bridge.event.emit(turn, "text", r.lead)
            self.bridge.event.emit(turn, "status", "")
        threading.Thread(target=work, daemon=True).start()

    def _on_event(self, turn, kind, data):
        if kind == "text":
            turn.add_text(data)
            turn.set_hint("")
        elif kind == "status":
            turn.set_hint(data)
        elif kind == "card":
            w = self._card(data)
            if w:
                turn.add_card(w)
            if data.get("type") in ("action", "updates"):
                self.refresh_states()
            if data.get("type") == "action" and data.get("action") == "run":
                self._demo_start_result(data)
        elif kind == "done":
            turn.set_hint("")
            if data:   # the final reply (cleaned, a cut-off sentence trimmed)
                turn.set_text(data)
            self.set_busy(False)
        self._scroll_down()

    # -- loading screen -------------------------------------------------------------------
    def _open_demo_loading(self, demo_id):
        m = self.reg.demos.get(demo_id) or self.reg.find(demo_id)
        if not m or m.get("hidden"):
            return
        ld = self.loading
        if ld.kind == "demo" and ld.demo is m and not ld.done:
            return
        if ld.kind == "model":
            self.boot_done = True     # the model keeps loading; the header pill shows it
        ld.open_demo(m, self.reg.load_seconds(m),
                     on_cancel=lambda: self._cancel_demo(m),
                     on_background=lambda: self.say(f"{m['title']} keeps loading in the background. "
                                                    "Its tile shows when it is running."))

    def _demo_start_result(self, c):
        """The answer of registry.start(): follow the loading, or say why it didn't start."""
        m = self.reg.demos.get(c.get("id"))
        if not m:
            return
        ld = self.loading
        mine = ld.kind == "demo" and ld.demo is m and not ld.done
        if not c.get("ok"):
            if mine:
                ld.fail(c.get("message", "It didn't start."))
            return
        if not c.get("started_at"):          # it was already running
            if mine:
                ld.finish(c.get("message", ""), 1500)
            return
        if not mine:                         # started from the chat: open the screen now
            self._open_demo_loading(m["id"])
        ld.demo_started(c["started_at"])
        threading.Thread(target=self._follow_load, args=(ld.job, m, c["started_at"]), daemon=True).start()

    def _follow_load(self, job, m, started_at):
        """Watch a demo load (thread): its log line, web page or service state, once a second."""
        expected = self.reg.load_seconds(m)
        limit = max(4 * expected, expected + 60)
        t0 = time.monotonic() - max(0.0, time.time() - started_at)
        while self.loading.job == job:
            try:
                state, msg = self.reg.load_check(m, started_at)
            except Exception as e:  # noqa: BLE001
                print(f"[gui] load check failed: {e}", flush=True)
                state, msg = "loading", ""
            if state == "loading" and time.monotonic() - t0 > limit:
                state, msg = "failed", (f"{m['title']} is taking much longer than usual to load. It may still "
                                        "come up: its tile on the right shows its state.")
            try:
                self.bridge.load.emit(job, state, msg)
            except RuntimeError:     # the app is quitting
                return
            if state != "loading":
                return
            time.sleep(1)

    def _on_load(self, job, state, msg):
        ld = self.loading
        if job != ld.job:
            return
        if state == "loading":
            ld.set_step(msg)
            return
        self.refresh_states()
        if state == "failed":
            ld.fail(msg)
            return
        url = self.reg.url(ld.demo) if ld.demo else None
        if url:
            ld.finish(f"{ld.demo['title']} is ready. Open {url} in a browser.", 4000)
        else:
            ld.finish(msg)

    def _cancel_demo(self, m):
        turn = Turn(False)
        turn.set_hint(f"Stopping {m['title']}…")
        self._add(turn)

        def work():
            r = self.reg.stop(m["id"])
            self.bridge.event.emit(turn, "text", r["message"])
            self.bridge.event.emit(turn, "status", "")
            self.refresh_states()
        threading.Thread(target=work, daemon=True).start()

    def _boot_screen(self, state):
        """At start-up: a loading screen until the AI model is ready on the Ara240."""
        if self.boot_done:
            return
        ld = self.loading
        if state in ("ready", "missing", "downloading", "setup"):
            self.boot_done = True
            if ld.kind == "model":
                if state == "ready":
                    ld.finish("Qwen2.5-7B is ready on the Ara240.", 1500)
                else:
                    ld.close_screen()
            return
        step = ("Waiting for the eIQ AAF Connector to start…" if state == "down"
                else "Loading Qwen2.5-7B-Instruct onto the Ara240…")
        if ld.kind is None:
            ld.open_model(step)
            ld.on_background = self._boot_skipped
            # the progress bar follows the usual times for where the model is stored (SD or SSD)
            ld.wait_s, ld.load_s = LOAD_TIMES[model_storage()]
            ld.expected = ld.wait_s + ld.load_s if state == "down" else ld.load_s
            ld.phase = state
        elif ld.kind == "model":
            if state != "down" and getattr(ld, "phase", None) == "down":
                ld.phase = state      # the connector is up: now the model load itself
                ld.expected = time.monotonic() - ld.t0 + ld.load_s
                print("[gui] loading screen (model): the connector is up, loading the model", flush=True)
            ld.set_step(step)
            # the connector itself takes over a minute to start from some SD cards
            if state == "down" and time.monotonic() - self.llm_since > 240:
                self.boot_done = True
                ld.fail("The eIQ AAF Connector isn't answering. The demo buttons work without it.")

    def _boot_skipped(self):
        self.boot_done = True

    # -- cards ----------------------------------------------------------------------------
    def _card(self, c):
        kind = c.get("type")
        card = Card()
        v = card.v
        if kind == "demos":
            for d in c["demos"]:
                row = QHBoxLayout()
                lab = QLabel(f"<b>{d['title']}</b> &nbsp; <span style='color:#a9b3b8'>"
                             f"{d['installed'] or ''}</span> &nbsp; {_dot(d['state'])}")
                lab.setTextFormat(Qt.RichText)
                row.addWidget(lab, 1)
                if d["installed"]:
                    if d["state"] in ("running", "starting"):
                        row.addWidget(_button("Stop", lambda _=False, i=d["id"]: self.direct("stop_demo", {"demo": i}),
                                              "danger"))
                    elif d["state"] != NEEDS_ARA:
                        row.addWidget(_button("Run", lambda _=False, i=d["id"]: self.direct("run_demo", {"demo": i}),
                                              "primary"))
                v.addLayout(row)
                v.addWidget(_label(d["summary"], "small"))
        elif kind == "updates":
            if c.get("error"):
                v.addWidget(_label("⚠ Couldn't check for updates", "cardtitle"))
                v.addWidget(_label(c["error"].strip()[:400], "small"))
            elif c["updates"]:
                v.addWidget(_label(f"⬆ {len(c['updates'])} update(s) available", "cardtitle"))
                for u in c["updates"]:
                    v.addWidget(_label(f"{u['demo']}  ({u['package']}):  {u['installed']}  →  {u['candidate']}"
                                       f"  ·  {u['size'] / 1e6:.1f} MB"))
                if c.get("news"):
                    v.addWidget(_label("What's new: " + c["news"].strip().split("\n\n")[0][:400], "small"))
                row = QHBoxLayout()
                row.addStretch(1)
                row.addWidget(_button("Install now", lambda _=False, c=c: self._confirm_install(c), "primary"))
                v.addLayout(row)
            else:
                v.addWidget(_label("✓ All demos are up to date", "cardtitle"))
            if c.get("installed"):
                v.addWidget(_label("Installed:\n" + "\n".join(f"  • {t}  {ver}" for t, ver in c["installed"].items()),
                                   "small"))
            if c.get("not_installed"):
                v.addWidget(_label("In the feed but not installed: " + ", ".join(c["not_installed"]), "small"))
            self._set_update_label(c)
        elif kind == "install_confirm":
            self._confirm_install(c, card)
        elif kind == "action":
            icon = "✓" if c.get("ok") else "✕"
            v.addWidget(_label(f"{icon}  {c.get('title', '')}: {c.get('state', '')}", "cardtitle"))
            v.addWidget(_label(c.get("message", "")))
            if c.get("url"):
                v.addWidget(_label(f"Dashboard: **{c['url']}**", rich=True))
        elif kind == "info":
            v.addWidget(_label(f"{c['title']}  ·  {c.get('installed') or 'not installed'}  ·  {c.get('state', '')}",
                               "cardtitle"))
            v.addWidget(_label(c["details"]))
            if c.get("how"):
                v.addWidget(_label(c["how"], "small"))
            if c.get("installed") and c.get("state") not in ("running", "starting", NEEDS_ARA):
                row = QHBoxLayout()
                row.addStretch(1)
                extra = self._option_buttons(self.reg.demos.get(c["id"], {}))
                if extra:
                    v.addWidget(extra)
                row.addWidget(_button(f"Run {c['title']}",
                                      lambda _=False, i=c["id"]: self.direct("run_demo", {"demo": i}), "primary"))
                v.addLayout(row)
        elif kind == "weather":
            self._weather_card(v, c)
        elif kind == "news":
            self._news_card(v, c)
        elif kind == "stocks":
            self._stocks_card(v, c)
        elif kind == "knowledge":
            for sec in c["sections"]:
                v.addWidget(_label(sec["title"], "cardtitle"))
                v.addWidget(_label(sec["text"], "small"))
            v.addWidget(_label("From the Future Electronics information on this board.", "hint"))
        elif kind == "controller":
            return ControllerFlow(self, c).card
        elif kind == "error":
            v.addWidget(_label("⚠ " + c.get("message", "error")))
        else:
            return None
        return card

    @staticmethod
    def _weather_card(v, c):
        imperial = c.get("units") == "imperial"
        t, w = ("°F", "mph") if imperial else ("°C", "km/h")
        cur = c["current"]
        top = QHBoxLayout()
        top.setSpacing(16)
        icon = QLabel(cur["icon"])
        icon.setStyleSheet("font-size: 58px;")
        top.addWidget(icon)
        col = QVBoxLayout()
        col.setSpacing(2)
        big = QLabel(f"<span style='font-size:38px; font-weight:800; color:white'>{cur['temp']:.0f}{t}</span>"
                     f"&nbsp;&nbsp;<span style='font-size:22px'>{cur['text'].capitalize()}</span>")
        big.setTextFormat(Qt.RichText)
        col.addWidget(big)
        col.addWidget(_label(f"{c['location']}  ·  feels like {cur['feels']:.0f}{t}  ·  "
                             f"wind {cur['wind']:.0f} {w}  ·  humidity {cur['humidity']:.0f}%", "small"))
        top.addLayout(col, 1)
        v.addLayout(top)
        days = QHBoxLayout()
        days.setSpacing(10)
        for d in c["days"]:
            box = QFrame()
            box.setObjectName("tile")
            b = QVBoxLayout(box)
            b.setContentsMargins(10, 8, 10, 8)
            b.setSpacing(2)
            chance = f" · {d['precip_chance']:.0f}% 💧" if d.get("precip_chance") else ""
            lab = QLabel(f"<b>{d['label']}</b><br><span style='font-size:32px'>{d['icon']}</span><br>"
                         f"{d['high']:.0f}{t} / <span style='color:#a9b3b8'>{d['low']:.0f}{t}</span>"
                         f"<br><span style='color:#a9b3b8; font-size:15px'>{d['text']}{chance}</span>")
            lab.setTextFormat(Qt.RichText)
            lab.setAlignment(Qt.AlignCenter)
            b.addWidget(lab)
            days.addWidget(box, 1)
        v.addLayout(days)
        v.addWidget(_label("Weather data: Open-Meteo.com", "hint"))

    @staticmethod
    def _news_card(v, c):
        v.addWidget(_label(f"📰  {c['title']}", "cardtitle"))
        for i in c["items"]:
            box = QFrame()
            box.setObjectName("tile")
            b = QVBoxLayout(box)
            b.setContentsMargins(12, 8, 12, 8)
            b.setSpacing(2)
            head = QLabel(f"<b>{html.escape(i['title'])}</b>")
            head.setTextFormat(Qt.RichText)
            head.setWordWrap(True)
            b.addWidget(head)
            meta = "  ·  ".join(x for x in (i.get("source") if i.get("source") != c["source"] else "",
                                            i.get("age")) if x)
            if i.get("summary"):
                b.addWidget(_label(i["summary"], "small"))
            if meta:
                b.addWidget(_label(meta, "hint"))
            v.addWidget(box)
        v.addWidget(_label(f"Headlines: {c['source']}", "hint"))

    @staticmethod
    def _stocks_card(v, c):
        v.addWidget(_label("📈  How the market is doing" if c.get("market") else "📈  Stock prices", "cardtitle"))
        quotes = c["quotes"]
        per_row = 3 if len(quotes) == 3 else 2 if len(quotes) > 1 else 1
        row = None
        for n, q in enumerate(quotes):
            if n % per_row == 0:
                row = QHBoxLayout()
                row.setSpacing(10)
                v.addLayout(row)
            up = q["change"] is None or q["change"] >= 0
            color = GREEN if up else "#e5534b"
            box = QFrame()
            box.setObjectName("tile")
            b = QVBoxLayout(box)
            b.setContentsMargins(14, 10, 14, 10)
            b.setSpacing(2)
            b.addWidget(_label(f"<b>{html.escape(q['name'])}</b>", rich=True))
            b.addWidget(_label(f"{q['symbol']}  ·  {q['exchange']}", "small"))
            arrow = "▲" if up else "▼"
            big = QLabel(f"<span style='font-size:34px; font-weight:800; color:white'>"
                         f"{html.escape(Stocks.price_text(q))}</span><br>"
                         f"<span style='font-size:19px; color:{color}'>{arrow} "
                         f"{html.escape(Stocks.change_text(q) or 'no change data')}</span>")
            big.setTextFormat(Qt.RichText)
            b.addWidget(big)
            if len(q.get("history") or []) > 1:
                month_up = q["history"][-1] >= q["history"][0]
                b.addWidget(Sparkline(q["history"], GREEN if month_up else "#e5534b"))
                b.addWidget(_label("Past month", "hint"))
            rng = []
            if q.get("day_low") is not None and q.get("day_high") is not None:
                rng.append(f"Day {q['day_low']:,.2f} – {q['day_high']:,.2f}")
            if q.get("year_low") is not None and q.get("year_high") is not None:
                rng.append(f"52 wk {q['year_low']:,.2f} – {q['year_high']:,.2f}")
            if rng:
                b.addWidget(_label("  ·  ".join(rng), "small"))
            b.addWidget(_label(("● Market open, " if q["open"] else "Market closed, last price ") + q["when"],
                               "small"))
            row.addWidget(box, 1)
        if row is not None and len(quotes) % per_row:
            row.addStretch(per_row - len(quotes) % per_row)
        for note in c.get("notes") or []:
            v.addWidget(_label(note, "small"))
        if c.get("missing"):
            v.addWidget(_label("Not found: " + ", ".join(c["missing"]), "small"))
        v.addWidget(_label("Prices: Yahoo Finance, may be delayed. For information only, not investment advice.",
                           "hint"))

    def _confirm_install(self, c, card=None):
        """An install needs a tap on Install now: the model can only offer it."""
        new = card is None
        card = card or Card()
        v = card.v
        ups = c["updates"]
        v.addWidget(_label("Install these updates?", "cardtitle"))
        twice = {u["demo"] for u in ups if sum(w["demo"] == u["demo"] for w in ups) > 1}
        for u in ups:
            name = f"{u['demo']} ({u['package']})" if u["demo"] in twice else u["demo"]
            v.addWidget(_label(f"{name}: new, {u['candidate']}" if u.get("new") else
                               f"{name}: {u['installed']} → {u['candidate']}"))
        if c.get("news"):
            v.addWidget(_label("What's new: " + c["news"].strip().split("\n\n")[0][:400], "small"))
        v.addWidget(_label("Running demos are restarted after the update. If this assistant itself is "
                           "updated, it restarts too.", "small"))
        row = QHBoxLayout()
        row.addStretch(1)
        no = _button("Not now", lambda: (yes.setEnabled(False), no.setEnabled(False)))
        yes = _button("Install now", lambda: self._install(card, [u["package"] for u in ups], yes, no), "primary")
        row.addWidget(no)
        row.addWidget(yes)
        v.addLayout(row)
        if new:
            self.say("").add_card(card)
        return card

    def _install(self, card, packages, *buttons):
        for b in buttons:
            b.setEnabled(False)
        card.progress = _label("Starting the update…", "small")
        card.v.addWidget(card.progress)
        try:
            self.reg.install_updates(packages)
        except Exception as e:  # noqa: BLE001
            card.progress.setText(f"Couldn't start the update: {e}")
            return

        def follow():
            while True:
                time.sleep(1)
                st = self.reg.install_status() or {}
                self.bridge.install.emit(card, st)
                if st.get("state") in ("done", "failed"):
                    return
        threading.Thread(target=follow, daemon=True).start()

    def _on_install(self, card, st):
        lines = [ln for ln in st.get("lines", []) if ln.strip()][-3:]
        text = "\n".join(lines)
        if st.get("state") in ("done", "failed"):
            text = ("✓ " if st["state"] == "done" else "✕ ") + st.get("message", "") + ("\n" + text if text else "")
            self.refresh_states()
        card.progress.setText(text or "Installing…")
        self._scroll_down()

    def _set_update_label(self, c):
        self.update_label.setText(time.strftime("Last checked %H:%M") + (
            f": {len(c['updates'])} update(s) available" if c.get("updates") else
            (": couldn't reach the feed" if c.get("error") else ": up to date")))

    # -- automatic update check -----------------------------------------------------------
    def _idle(self):
        """Nobody is in the middle of something an offer would interrupt."""
        return not (self.busy or self.loading.isVisible())

    def _installing(self):
        try:
            return (self.reg.install_status() or {}).get("state") == "running"
        except Exception:  # noqa: BLE001
            return False

    def _auto_update_tick(self):
        if self.auto_offer and self._idle():
            res, self.auto_offer = self.auto_offer, None
            self._offer_updates(res)
        if self.auto_running or not self.auto.due():
            return
        if not self._idle() or self._installing():
            return   # not now: the next tick tries again
        self.auto_running = True

        def work():
            res = None
            try:
                res = self.auto.run()
            except Exception as e:  # noqa: BLE001
                print(f"[gui] automatic update check failed: {e}", flush=True)
                self.auto.later(autoupdate.ERROR_RETRY)
            self.bridge.updates.emit(self.auto.last, res)
        threading.Thread(target=work, daemon=True).start()

    def _on_auto_update(self, last, res):
        self.auto_running = False
        if last and not last.get("error"):
            self._set_update_label(last)
            print(f"[gui] automatic update check: {len(last.get('updates', []))} update(s)", flush=True)
        if res:
            if self._idle() and not self._installing():
                self._offer_updates(res)
            else:
                self.auto_offer = res

    def _offer_updates(self, res):
        ups = res["updates"]
        names = sorted({u["demo"] for u in ups})
        what = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        one = len(ups) == 1
        t = self.say(f"🔔 I checked for updates: {'there is one' if one else f'there are {len(ups)}'} "
                     f"for **{what}**. Would you like to install {'it' if one else 'them'} now?")
        t.add_card(self._confirm_install({"updates": ups, "news": res.get("news")}, Card()))
        self.auto.offered(ups)
        self._scroll_down()

    # -- background state -----------------------------------------------------------------
    def refresh_states(self):
        if self.states_running:
            return
        self.states_running = True

        def work():
            try:
                self.bridge.states.emit(self.reg.states())
            except Exception as e:  # noqa: BLE001
                print(f"[gui] state refresh failed: {e}", flush=True)
                self.bridge.states.emit(None)
        threading.Thread(target=work, daemon=True).start()

    def _on_states(self, states):
        self.states_running = False
        if states is None:
            return
        self.last_states = states
        for d in states:
            t = self.tiles.get(d["id"])
            if not t:
                continue
            t["state"].setText(_dot(d["state"]))
            t["ver"].setText(d["installed"] or "")
            active = d["state"] in ("running", "starting")
            t["run"].setVisible(bool(d["installed"]) and not active)
            t["run"].setEnabled(d["state"] != NEEDS_ARA)
            t["stop"].setVisible(active)
            if t["extra"]:     # also while it runs: it is restarted with the option
                t["extra"].setVisible(bool(d["installed"]))
            t["url"].setVisible(bool(d.get("url")) and active)
            if d.get("url"):
                t["url"].setText(f"Dashboard: **{d['url']}**")

    def _watch_llm(self):
        """Keep the model loaded in the connector, and report its state (thread)."""
        asked = 0.0
        watchdog = LoadWatchdog()
        while True:
            setting_up = self._setup_active()
            if not self.conn.model_downloaded():
                state = "downloading" if setting_up else "missing"
            elif self.busy and self.llm_state == "ready":
                state = "ready"     # we are using it right now; a status request would only wait
            else:
                state = self.conn.model_state()
                if state == "busy":  # generating for someone else: keep what we knew
                    state = self.llm_state if self.llm_state in ("ready", "loading", "absent") else "ready"
                if state == "absent" and time.monotonic() - asked > 30:
                    asked = time.monotonic()
                    self.conn.request_load()
                if setting_up and state in ("down", "absent"):
                    state = "setup"     # the model is downloaded; the connector is being set up
                if watchdog.check(state):
                    # the load failed inside the connector (the clock was set during it): start over
                    print("[gui] the model load is stuck in the eIQ AAF Connector; restarting it", flush=True)
                    self.conn.restart_connector()
                    self.conn.request_load()
                    asked = time.monotonic()
            try:
                self.bridge.llm.emit(state, self.conn.last_rate)
            except RuntimeError:   # the window is gone (the app is quitting)
                return
            time.sleep(2 if state != "ready" else 5)

    def _on_llm(self, state, rate):
        if state != self.llm_state:
            was = self.llm_state
            self.llm_state, self.llm_since = state, time.monotonic()
            if state == "ready" and was in ("loading", "absent"):
                self.say("The AI model is loaded on the Ara240. Ask me anything about the demos.")
            if state == "ready":
                self._warm_up()
        if hasattr(self, "loading"):
            self._boot_screen(state)
        text, bg, fg = LLM_PILLS.get(state, LLM_PILLS["down"])
        self.pill.setText(text)
        self.pill.setStyleSheet(f"background:{bg}; color:{fg};")
        self.rate.setText(f"{rate:.1f} tok/s" if rate and state == "ready" else "")
        if state in ("downloading", "setup") and self.setup_card is None:
            self._show_setup_card()          # a setup started before this window (or from a shell)
        if state == "missing" and not self.told_missing and self.setup_card is None:
            self.told_missing = True
            t = self.say(f"The AI model isn't on this board yet ({LLM_DIR}). I can still list, update "
                         "and run the demos. Download the model (about 10.5 GB, needs internet) to chat with me. "
                         "I'll make room for it on the SD card if needed, and set up the eIQ AAF Connector "
                         "that runs it on the Ara240.")
            card = Card()
            row = QHBoxLayout()
            row.addStretch(1)
            self.download_btn = _button("Download the model", lambda _=False: self._fetch_model(), "primary")
            row.addWidget(self.download_btn)
            card.v.addLayout(row)
            t.add_card(card)
        if state == "down" and not self.told_down and time.monotonic() - self.llm_since > 90:
            self.told_down = True
            self.say("The eIQ AAF Connector, which runs the AI model on the Ara240, isn't answering. "
                     "If it isn't installed yet, run `/usr/share/eiq/aaf-connector/install.sh` once; otherwise "
                     "check `systemctl status eiq-aaf-connector`. The buttons still work in the meantime.")

    def _show_npu(self):
        """Once a second: the Ara240's utilization and temperature in the header. The metrics tool
        starts once the model isn't loading (it talks to the Ara240 too)."""
        if not self.metrics_started and self.llm_state in ("ready", "missing", "absent"):
            self.metrics_started = True
            self.metrics.start()
            QApplication.instance().aboutToQuit.connect(self.metrics.stop)
        v = self.metrics.latest()
        self.npu.setText(f"Ara240 {v[0] or 0}% · {v[1]:.0f} °C" if v else "")

    def _warm_up(self):
        """Each time the model becomes ready (the connector started or restarted, which empties its
        cache): a one-token request with the tools, so the first question isn't the one that waits
        about 45 s for the connector to build its tool-call index (see Agent.warm_up)."""
        if self.warming:
            return
        self.warming = True

        def work():
            try:
                print(f"[gui] warm-up done in {self.agent.warm_up():.1f} s", flush=True)
            except Exception as e:  # noqa: BLE001 - only a head start: the first question does it then
                print(f"[gui] warm-up failed: {e}", flush=True)
            finally:
                self.warming = False
        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _setup_active():
        """The model setup (model_setup.py, in its own systemd unit) is running."""
        if not os.path.isdir("/run/systemd/system"):
            return False
        return subprocess.run(["systemctl", "is-active", "--quiet", FETCH_UNIT]).returncode == 0

    def _fetch_model(self):
        """The Download button: room for the model, the download and the connector, in a systemd
        unit of its own (it carries on if this window closes), followed by a progress card."""
        if not self._setup_active():
            try:
                os.remove(SETUP_STATUS)          # not the last attempt's result
            except OSError:
                pass
            subprocess.run(["systemctl", "reset-failed", f"{FETCH_UNIT}.service"], capture_output=True)
            r = subprocess.run(["systemd-run", f"--unit={FETCH_UNIT}", "--collect", "--quiet",
                                "--description=Download Qwen2.5-7B for the Ara240 (demo agent)",
                                f"--working-directory={HERE}", "python3", os.path.join(HERE, "model_setup.py")],
                               capture_output=True, text=True)
            if r.returncode != 0:
                self.say(f"Couldn't start the download: {r.stderr.strip()}")
                return
        self.setup_started = time.monotonic()
        if self.download_btn is not None:
            self.download_btn.setEnabled(False)     # the card below has "Try again" if it fails
        self._show_setup_card()

    def _show_setup_card(self):
        card = self.setup_card
        if card is None:
            card = self.setup_card = Card()
            v = card.v
            v.addWidget(_label("📥 Getting the AI model ready", "cardtitle"))
            card.step = _label("Starting…")
            v.addWidget(card.step)
            card.bar = QProgressBar()
            card.bar.setTextVisible(True)
            card.bar.setStyleSheet("QProgressBar { background: #1a1f22; }")   # the card is #2b3236
            v.addWidget(card.bar)
            card.detail = _label("", "small")
            v.addWidget(card.detail)
            card.reboot_text = _label("Reboot the board to complete the setup: everything then starts the "
                                      "way it will at every boot. Running demos stop while it restarts, and "
                                      "the AI model takes a few minutes to load again.")
            card.reboot_text.hide()
            v.addWidget(card.reboot_text)
            row = QHBoxLayout()
            row.addStretch(1)
            card.retry = _button("Try again", lambda _=False: self._fetch_model(), "primary")
            row.addWidget(card.retry)
            card.later = _button("Later", lambda _=False: self._reboot_later())
            card.reboot = _button("Reboot now", lambda _=False: self._reboot(), "primary")
            card.later.hide()
            card.reboot.hide()
            row.addWidget(card.later)
            row.addWidget(card.reboot)
            v.addLayout(row)
            self.say("").add_card(card)
            self.setup_timer = QTimer(self)
            self.setup_timer.timeout.connect(self._poll_setup)
        card.retry.hide()
        card.bar.show()
        card.bar.setRange(0, 0)                  # busy until the first status
        self.setup_timer.start(1000)
        self._poll_setup()
        self._scroll_down()

    def _poll_setup(self):
        card = self.setup_card
        st = read_setup()
        stage = (st or {}).get("stage")
        if stage not in ("done", "failed") and not self._setup_active() \
                and time.monotonic() - self.setup_started > 5:
            st = dict(st or {}, stage="failed", message="The setup stopped before it finished.")
            stage = "failed"
        step, frac, detail = describe_setup(st, time.time())
        card.step.setText(step)
        card.detail.setText(detail)
        card.detail.setVisible(bool(detail))
        if stage == "failed":
            card.bar.hide()
        elif frac is None:
            card.bar.setRange(0, 0)
        else:
            card.bar.setRange(0, 1000)
            card.bar.setValue(int(frac * 1000))
            card.bar.setFormat(f"{frac * 100:.0f} %")
        if stage in ("done", "failed"):
            self.setup_timer.stop()
            card.retry.setVisible(stage == "failed")
            for w in (card.reboot_text, card.later, card.reboot):
                w.setVisible(stage == "done")
            if stage == "done":
                card.step.setText("✓ The AI model is downloaded and the eIQ AAF Connector is set up.")
            print(f"[gui] model setup: {stage}: {st.get('message', '')}", flush=True)
            self._scroll_down()

    def _reboot_later(self):
        card = self.setup_card
        card.later.setEnabled(False)
        card.reboot.setEnabled(False)
        card.reboot_text.setText("OK. The model is loading onto the Ara240 now, so the agent works in the "
                                 "meantime. Reboot the board when it suits you to complete the setup.")

    def _reboot(self):
        card = self.setup_card
        card.later.setEnabled(False)
        card.reboot.setEnabled(False)
        card.reboot_text.setText("Rebooting… The agent comes back by itself once the board has restarted.")
        print("[gui] rebooting the board to complete the model setup", flush=True)
        # after a short pause, so the message is on the screen first
        QTimer.singleShot(1500, self._do_reboot)

    def _do_reboot(self):
        r = subprocess.run(["systemctl", "reboot"], capture_output=True, text=True)
        if r.returncode != 0:
            card = self.setup_card
            card.reboot_text.setText(f"Couldn't reboot: {(r.stderr or r.stdout).strip()[:300]}. "
                                     "Restart the board with its power switch, or run reboot in a shell.")
            card.reboot.setEnabled(True)

def run(agent, registry, connector, windowed=False, screenshot=None, shot_after=8.0):
    if os.environ.get("AGENT_VIRTUAL_KEYBOARD", "0") != "1":
        # No on-screen keyboard: when a text box has the focus, Qt asks Weston for text input
        # and Weston shows weston-keyboard, which gets in the way of a real keyboard. An input
        # method name that doesn't exist gives Qt no input method, so it never asks. (Typing on
        # a USB keyboard is unaffected.)
        os.environ["QT_IM_MODULE"] = "none"
    app = QApplication.instance() or QApplication([])
    app.setApplicationName("future-demo-agent")
    f = app.font()
    f.setPixelSize(20)
    app.setFont(f)
    w = AgentWindow(agent, registry, connector, windowed=windowed)
    if screenshot:
        def shot():
            w.grab().save(screenshot)
            print(f"[gui] screenshot saved to {screenshot}", flush=True)
            app.quit()
        QTimer.singleShot(int(shot_after * 1000), shot)
    return app.exec()
