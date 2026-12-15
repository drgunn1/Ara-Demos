"""Future Electronics Ara240 Demo Agent: the Qt (PySide6) window on the i.MX95's Weston display.

Left: the conversation with the agent (typed questions or the quick-question buttons).
Right: the demos on this board with Run / Stop buttons and their state, and Check for updates.
Header: the model's state on the Ara240 (loading / ready / offline) and its speed.
Loading screen: over the whole window, with a progress bar, while a demo loads (and while the
AI model loads onto the Ara240 when the agent starts).
"""
import math
import os
import subprocess
import threading
import time

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton, QScrollArea,
    QScroller, QSizePolicy, QVBoxLayout, QWidget,
)

from llm_client import LLM_DIR, MODEL_REPO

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
                "not installed": "#5f696e"}
LLM_PILLS = {
    "ready": ("● Qwen2.5-7B on Ara240: ready", GREEN, "white"),
    "loading": ("◌ Loading Qwen2.5-7B onto the Ara240…", "#f5b301", "#15181a"),
    "absent": ("◌ Loading Qwen2.5-7B onto the Ara240…", "#f5b301", "#15181a"),
    "down": ("● AI model offline (connector not answering)", "#7a2a25", "white"),
    "missing": ("● Model not downloaded", "#7a2a25", "white"),
    "downloading": ("◌ Downloading Qwen2.5-7B (10.5 GB)…", "#f5b301", "#15181a"),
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

    def open_model(self, step):
        self.demo, self.started_at = None, time.time()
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
        elapsed = time.time() - self.started_at if self.started_at else 0.0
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
        self.states_running = False
        self.last_states = []
        self.bridge = Bridge()
        self.bridge.event.connect(self._on_event)
        self.bridge.states.connect(self._on_states)
        self.bridge.llm.connect(self._on_llm)
        self.bridge.install.connect(self._on_install)
        self.bridge.load.connect(self._on_load)
        self.boot_done = False       # the start-up loading screen (AI model) was shown or isn't needed
        agent.llm_ready = lambda: self.llm_state == "ready"

        self.setObjectName("root")
        self.setWindowTitle("Future Electronics Ara240 Demo Agent")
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
        threading.Thread(target=self._watch_llm, daemon=True).start()
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.refresh_states)
        self.poll.start(4000)
        self.refresh_states()
        if windowed:
            self.resize(1600, 900)
            self.show()
        else:
            self.showFullScreen()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "loading"):
            self.loading.setGeometry(self.rect())

    def changeEvent(self, e):
        super().changeEvent(e)
        # a gui demo's window takes the keyboard focus from ours when it appears: it is loaded
        if e.type() == QEvent.ActivationChange and not self.isActiveWindow():
            ld = self.loading
            if ld.kind == "demo" and ld.started_at and ld.demo["kind"] == "gui" \
                    and time.time() - ld.started_at > 0.5:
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
        titles.addWidget(_label("Ara240 Demo Agent", "title"))
        titles.addWidget(_label("Ask about the Ara240 demos on this NXP i.MX95 board. "
                                "The AI runs right here on the Ara240, with no cloud.", "subtitle"))
        lay.addLayout(titles, 1)
        self.pill = _label("", "pill", wrap=False)
        lay.addWidget(self.pill, 0, Qt.AlignVCenter)
        self.rate = _label("", "small", wrap=False)
        lay.addWidget(self.rate, 0, Qt.AlignVCenter)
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
                     "Who is Future Electronics?"]
        questions += [f"Run {m.get('short_title', m['title'])}" for m in self.reg.visible()[:4]]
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
        self.input.setPlaceholderText("Ask me about the Ara240 demos…")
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
        url = _label("", "small", rich=True)
        url.hide()
        v.addWidget(url)
        self.tiles[m["id"]] = {"state": state, "ver": ver, "run": run, "stop": stop, "url": url}
        return t

    # -- conversation ---------------------------------------------------------------------
    def _add(self, widget):
        self.msgs.insertWidget(self.msgs.count() - 1, widget)
        self._scroll_down()

    def _scroll_down(self):
        QTimer.singleShot(30, lambda: self.scroll.verticalScrollBar().setValue(
            self.scroll.verticalScrollBar().maximum()))

    def welcome(self):
        t = Turn(False, "Hi! I'm the **Future Electronics** demo assistant. I'm Qwen2.5-7B-Instruct running on "
                        "the **NXP Ara240** NPU on this i.MX95 board, with no cloud involved.\n\nAsk me "
                        "*what demos are available*, *are the demos up to date?* or *run Future Beets*. "
                        "I can also tell you the *weather* and answer questions about *Future Electronics*. "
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
        turn.set_hint("Thinking…")
        self._add(turn)
        self.set_busy(True)
        emit = lambda kind, data: self.bridge.event.emit(turn, kind, data)  # noqa: E731

        def work():
            try:
                self.agent.ask(text, emit)
            except Exception as e:  # noqa: BLE001
                emit("text", f"Sorry, something went wrong: {e}")
                emit("done", "")
        threading.Thread(target=work, daemon=True).start()

    def direct(self, tool, args):
        """A button: run a tool without asking the model, and show the result."""
        if self.busy:
            return
        if tool == "run_demo":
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
        while self.loading.job == job:
            try:
                state, msg = self.reg.load_check(m, started_at)
            except Exception as e:  # noqa: BLE001
                print(f"[gui] load check failed: {e}", flush=True)
                state, msg = "loading", ""
            if state == "loading" and time.time() - started_at > limit:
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
        if state in ("ready", "missing", "downloading"):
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
            ld.expected = 90.0 if state == "down" else 55.0
            ld.phase = state
        elif ld.kind == "model":
            if state != "down" and getattr(ld, "phase", None) == "down":
                ld.phase = state      # the connector is up: the model load itself takes about 50 s
                ld.expected = time.time() - ld.started_at + 55.0
                print("[gui] loading screen (model): the connector is up, loading the model", flush=True)
            ld.set_step(step)
            if state == "down" and time.monotonic() - self.llm_since > 120:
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
                    else:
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
            self.update_label.setText(time.strftime("Last checked %H:%M") + (
                f": {len(c['updates'])} update(s) available" if c.get("updates") else
                (": couldn't reach the feed" if c.get("error") else ": up to date")))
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
            if c.get("installed") and c.get("state") not in ("running", "starting"):
                row = QHBoxLayout()
                row.addStretch(1)
                row.addWidget(_button(f"Run {c['title']}",
                                      lambda _=False, i=c["id"]: self.direct("run_demo", {"demo": i}), "primary"))
                v.addLayout(row)
        elif kind == "weather":
            self._weather_card(v, c)
        elif kind == "knowledge":
            for sec in c["sections"]:
                v.addWidget(_label(sec["title"], "cardtitle"))
                v.addWidget(_label(sec["text"], "small"))
            v.addWidget(_label("From the Future Electronics information on this board.", "hint"))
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

    def _confirm_install(self, c, card=None):
        """An install needs a tap on Install now: the model can only offer it."""
        new = card is None
        card = card or Card()
        v = card.v
        ups = c["updates"]
        v.addWidget(_label("Install these updates?", "cardtitle"))
        for u in ups:
            v.addWidget(_label(f"{u['demo']}: {u['installed']} → {u['candidate']}"))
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
            t["stop"].setVisible(active)
            t["url"].setVisible(bool(d.get("url")) and active)
            if d.get("url"):
                t["url"].setText(f"Dashboard: **{d['url']}**")

    def _watch_llm(self):
        """Keep the model loaded in the connector, and report its state (thread)."""
        asked = 0.0
        while True:
            if not self.conn.model_downloaded():
                fetching = subprocess.run(["systemctl", "is-active", "--quiet", FETCH_UNIT]).returncode == 0 \
                    if os.path.isdir("/run/systemd/system") else False
                state = "downloading" if fetching else "missing"
            elif self.busy and self.llm_state == "ready":
                state = "ready"     # we are using it right now; a status request would only wait
            else:
                state = self.conn.model_state()
                if state == "busy":  # generating for someone else: keep what we knew
                    state = self.llm_state if self.llm_state in ("ready", "loading", "absent") else "ready"
                if state == "absent" and time.monotonic() - asked > 30:
                    asked = time.monotonic()
                    self.conn.request_load()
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
        if hasattr(self, "loading"):
            self._boot_screen(state)
        text, bg, fg = LLM_PILLS.get(state, LLM_PILLS["down"])
        self.pill.setText(text)
        self.pill.setStyleSheet(f"background:{bg}; color:{fg};")
        self.rate.setText(f"{rate:.1f} tok/s" if rate and state == "ready" else "")
        if state == "missing" and not self.told_missing:
            self.told_missing = True
            t = self.say(f"The AI model isn't on this board yet ({LLM_DIR}). I can still list, update "
                         "and run the demos. Download the model (about 10.5 GB, needs internet) to chat with me.")
            card = Card()
            row = QHBoxLayout()
            row.addStretch(1)
            row.addWidget(_button("Download the model", lambda _=False: self._fetch_model(), "primary"))
            card.v.addLayout(row)
            t.add_card(card)
        if state == "down" and not self.told_down and time.monotonic() - self.llm_since > 90:
            self.told_down = True
            self.say("The eIQ AAF Connector, which runs the AI model on the Ara240, isn't answering. "
                     "If it isn't installed yet, run `/usr/share/eiq/aaf-connector/install.sh` once; otherwise "
                     "check `systemctl status eiq-aaf-connector`. The buttons still work in the meantime.")

    def _fetch_model(self):
        r = subprocess.run(["systemd-run", f"--unit={FETCH_UNIT}", "--collect", "--quiet",
                            "--description=Download Qwen2.5-7B for the Ara240 (demo agent)",
                            "ara2-fetch-models", "--repo-id", MODEL_REPO], capture_output=True, text=True)
        self.say("Downloading the model. This takes a while; I'll tell you when it is loaded."
                 if r.returncode == 0 else f"Couldn't start the download: {r.stderr.strip()}")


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
