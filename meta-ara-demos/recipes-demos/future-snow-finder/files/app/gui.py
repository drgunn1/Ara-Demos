"""Snow Finder: the Qt (PySide6) window on the i.MX95's Weston display.

Left: the top 5 ski resorts for fresh snow (last 24 hours, or the next 48 hours' forecast), for
the world or one region, refreshed every SNOW_REFRESH_MIN minutes. Report opens a resort's
conditions in the chat.
Right: the conversation with the agent (typed questions or the quick-question buttons): resort
reports and rankings as cards, with a short verdict from Qwen2.5-7B on the Ara240.
Header: the model's state on the Ara240 (loading / ready / offline) and its speed.
"""
import os
import threading
import datetime as dt
import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QShortcut
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton,
    QScrollArea, QScroller, QSizePolicy, QVBoxLayout, QWidget,
)

from llm_client import LLM_DIR, MODEL_REPO
from snow import PERIODS, REFRESH_S, REGIONS, SnowError
import qr
import web

HERE = os.path.dirname(os.path.abspath(__file__))
LOGO = os.path.join(HERE, "assets", "future_electronics_logo.svg")
GREEN, DARK_GREEN = "#00ab67", "#008348"
ICE, DEEP_ICE = "#7fd4ff", "#2f8fd0"

STYLE = f"""
QWidget#root {{ background: #121a20; }}
QLabel {{ color: #e8eef2; font-size: 20px; }}
QLabel#title {{ font-size: 32px; font-weight: 800; color: white; }}
QLabel#subtitle {{ font-size: 17px; color: #a5b4bd; }}
QLabel#pill {{ font-size: 17px; font-weight: 700; border-radius: 16px; padding: 6px 16px; }}
QLabel#hint {{ color: #a5b4bd; font-size: 17px; font-style: italic; }}
QLabel#paneltitle {{ font-size: 26px; font-weight: 800; color: white; }}
QLabel#small {{ font-size: 16px; color: #a5b4bd; }}
QLabel#cardtitle {{ font-size: 22px; font-weight: 700; color: white; }}
QLabel#rank {{ font-size: 40px; font-weight: 800; color: {ICE}; }}
QLabel#amount {{ font-size: 40px; font-weight: 800; color: {ICE}; }}
QLabel#statvalue {{ font-size: 28px; font-weight: 800; color: {ICE}; }}
QLabel#statlabel {{ font-size: 15px; color: #a5b4bd; }}
QFrame#header {{ background: #1b252c; border-radius: 12px; }}
QFrame#logo {{ background: white; border-radius: 10px; }}
QFrame#panel {{ background: #1b252c; border-radius: 12px; }}
QFrame#tile {{ background: #24313a; border-radius: 10px; }}
QFrame#first {{ background: #24313a; border: 2px solid {DEEP_ICE}; border-radius: 10px; }}
QFrame#bot {{ background: #22303a; border-radius: 14px; }}
QFrame#user {{ background: {DARK_GREEN}; border-radius: 14px; }}
QFrame#card {{ background: #24313a; border: 1px solid #344652; border-radius: 10px; }}
QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}
QPushButton {{ background: #24313a; color: white; font-size: 19px; font-weight: 600;
               border: 2px solid #344652; border-radius: 10px; padding: 10px 18px; }}
QPushButton:hover {{ border-color: {ICE}; }}
QPushButton:pressed {{ background: #1a242b; }}
QPushButton:disabled {{ background: #1e282f; color: #5d6b74; border-color: #2a3740; }}
QPushButton#primary {{ background: {GREEN}; border-color: {GREEN}; color: white; }}
QPushButton#primary:hover {{ border-color: white; }}
QPushButton#danger {{ background: #5a1f1c; border-color: #7a2a25; }}
QPushButton#chip {{ background: transparent; border: 2px solid {DEEP_ICE}; border-radius: 18px;
                    font-size: 17px; padding: 6px 14px; color: #dff3ff; }}
QPushButton#chip:checked {{ background: {DEEP_ICE}; color: white; }}
QPushButton#close {{ background: transparent; border: none; font-size: 26px; color: #a5b4bd; padding: 4px 10px; }}
QLineEdit {{ background: #22303a; color: white; font-size: 21px; border: 2px solid #344652;
             border-radius: 12px; padding: 12px 16px; }}
QLineEdit:focus {{ border-color: {ICE}; }}
QProgressBar {{ background: #1a242b; border: none; border-radius: 6px; }}
QProgressBar::chunk {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {DEEP_ICE}, stop:1 {ICE});
                       border-radius: 6px; }}
QScrollBar:vertical {{ background: transparent; width: 10px; }}
QScrollBar::handle:vertical {{ background: #344652; border-radius: 5px; min-height: 40px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
"""

LLM_PILLS = {
    "ready": ("● Qwen2.5-7B on Ara240: ready", GREEN, "white"),
    "loading": ("◌ Loading Qwen2.5-7B onto the Ara240…", "#f5b301", "#121a20"),
    "absent": ("◌ Loading Qwen2.5-7B onto the Ara240…", "#f5b301", "#121a20"),
    "down": ("● AI model offline (connector not answering)", "#7a2a25", "white"),
    "missing": ("● AI model not downloaded", "#7a2a25", "white"),
}
REGION_BUTTONS = [("world", "World"), ("north_america", "North America"), ("europe", "Europe"),
                  ("asia", "Asia"), ("southern", "Southern Hem.")]
PERIOD_BUTTONS = [("last_24h", "Last 24 h"), ("next_48h", "Next 48 h")]
QUESTIONS = ["Best powder right now?", "Best snow in Europe?",
             "Where will it snow next?", "Conditions at Whistler?"]


def _label(text, name=None, wrap=True, rich=False):
    lab = QLabel(text)
    if name:
        lab.setObjectName(name)
    lab.setWordWrap(wrap)
    lab.setTextFormat(Qt.MarkdownText if rich else Qt.PlainText)
    lab.setOpenExternalLinks(False)
    return lab


def _button(text, slot, name=None):
    b = QPushButton(text)
    if name:
        b.setObjectName(name)
    b.setCursor(Qt.PointingHandCursor)
    b.clicked.connect(slot)
    return b


def _logo(w, h):
    box = QFrame()
    box.setObjectName("logo")
    lay = QHBoxLayout(box)
    lay.setContentsMargins(12, 8, 12, 8)
    logo = QSvgWidget(LOGO)
    logo.setFixedSize(w, h)
    lay.addWidget(logo)
    return box


def _elev(u, x):
    return f"{u.height(x['base'])}–{u.height(x['top'])}" if x["top"] > x["base"] else u.height(x["base"])


class Bridge(QObject):
    """Signals from worker threads to the GUI thread."""
    event = Signal(object, str, object)      # turn, kind, data
    scanned = Signal(str)                    # "" or the error
    llm = Signal(str, object)                # model state, tokens/s


# ------------------------------------------------------------------------------------ chat
class Turn(QWidget):
    """One message: a bubble (user or agent), and for the agent the cards and a status hint."""

    def __init__(self, user, text=""):
        super().__init__()
        self.raw = ""
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 4, 0, 4)
        v.setSpacing(8)
        row = QHBoxLayout()
        self.bubble = QFrame()
        self.bubble.setObjectName("user" if user else "bot")
        b = QVBoxLayout(self.bubble)
        b.setContentsMargins(18, 12, 18, 12)
        self.label = _label("", rich=not user)
        b.addWidget(self.label)
        self.bubble.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        if user:
            row.addStretch(1)
        row.addWidget(self.bubble)
        if not user:
            row.addStretch(1)
        v.addLayout(row)
        self.cards = QVBoxLayout()
        self.cards.setSpacing(8)
        v.addLayout(self.cards)
        self.hint = _label("", "hint")
        self.hint.hide()
        v.addWidget(self.hint)
        if text:
            self.add_text(text)
        else:
            self.bubble.hide()

    def add_text(self, text):
        self.raw += text
        if self.raw.strip():
            self.bubble.show()
            self.label.setText(self.raw.strip())
            # a wrapped label asks for little width: give it what its longest line needs
            fm = self.label.fontMetrics()
            longest = max(fm.horizontalAdvance(line) for line in self.raw.strip().splitlines() or [""])
            self.label.setMinimumWidth(min(longest + 30, 480))   # wraps beyond that (narrow fonts or windows)

    def set_text(self, text):
        self.raw = ""
        self.add_text(text)

    def set_hint(self, text):
        self.hint.setText(text)
        self.hint.setVisible(bool(text))


OPEN_GREEN, CLOSED_RED, GREY = "#5fd38d", "#ff8a80", "#a5b4bd"


def lift_badge(lifts, long=False):
    """Rich text: is the resort open? From the live lift report, or the seasonal estimate."""
    lifts = lifts or {}
    state = lifts.get("state")
    if state == "open":
        n = (f" · {lifts['open']}/{lifts['total']} lifts" if lifts.get("total")
             else f" · {lifts['open']} lifts" if lifts.get("open") else "")
        return f"<span style='color:{OPEN_GREEN}; font-weight:800'>● Open</span><span style='color:{GREY}'>{n}</span>"
    if state == "closed":
        return f"<span style='color:{CLOSED_RED}; font-weight:800'>● Closed</span>"
    if not long:
        return ""
    usual = "usually open" if lifts.get("usually_open") else "usually closed"
    return f"<span style='color:{GREY}; font-weight:800'>● No live lift report</span><span style='color:{GREY}'> · {usual} now</span>"


class QrCode(QWidget):
    """A QR code (qr.py), drawn with whole pixels per module so phones scan it easily; dark on
    white with a quiet zone. on_click: called when it is tapped."""

    def __init__(self, text, size, quiet=2, on_click=None):
        super().__init__()
        self.modules = qr.encode(text)
        self.quiet, self.on_click = quiet, on_click
        n = len(self.modules) + 2 * quiet
        self.px = max(2, size // n)
        self.setFixedSize(n * self.px, n * self.px)
        self.setToolTip(text)
        if on_click:
            self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, event):  # noqa: N802 - Qt's name
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("white"))
        black = QColor("black")
        for y, row in enumerate(self.modules):
            for x, dark in enumerate(row):
                if dark:
                    p.fillRect((x + self.quiet) * self.px, (y + self.quiet) * self.px, self.px, self.px, black)
        p.end()

    def mousePressEvent(self, event):  # noqa: N802 - Qt's name
        if self.on_click:
            self.on_click()


class QrOverlay(QFrame):
    """The web page's QR code, large, over the whole window (tap anywhere to close)."""

    def __init__(self, parent, url):
        super().__init__(parent)
        self.setObjectName("overlay")
        self.setStyleSheet("#overlay { background: rgba(8, 14, 18, 235); }")
        v = QVBoxLayout(self)
        v.setSpacing(18)
        v.addStretch(1)
        title = _label("📱 Snow Finder on your phone", "title", wrap=False)
        title.setAlignment(Qt.AlignCenter)
        v.addWidget(title)
        box = QHBoxLayout()
        box.addStretch(1)
        box.addWidget(QrCode(url, 560, quiet=4, on_click=self.hide))
        box.addStretch(1)
        v.addLayout(box)
        for text, kind in ((url, "cardtitle"), ("Scan with your phone's camera, on the same network as this board. "
                                                 "Tap anywhere to close.", "subtitle")):
            lab = _label(text, kind, wrap=False)
            lab.setAlignment(Qt.AlignCenter)
            v.addWidget(lab)
        v.addStretch(1)
        self.hide()

    def open(self):
        self.setGeometry(self.parentWidget().rect())
        self.raise_()
        self.show()

    def mousePressEvent(self, event):  # noqa: N802 - Qt's name
        self.hide()


class Card(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self.v = QVBoxLayout(self)
        self.v.setContentsMargins(16, 12, 16, 12)
        self.v.setSpacing(8)


# ------------------------------------------------------------------------------------ leaderboard
class RankRow(QFrame):
    """One resort of the top 5: rank, name, where, a bar, the snow amount and the weather now."""

    def __init__(self, rank, on_report):
        super().__init__()
        self.setObjectName("first" if rank == 1 else "tile")
        self.on_report = on_report
        self.resort = None
        lay = QHBoxLayout(self)
        lay.setContentsMargins(18, 10, 18, 10)
        lay.setSpacing(18)
        r = _label(str(rank), "rank", wrap=False)
        r.setFixedWidth(42)
        r.setAlignment(Qt.AlignCenter)
        lay.addWidget(r)
        mid = QVBoxLayout()
        mid.setSpacing(4)
        self.name = _label("", "cardtitle", wrap=False)
        self.badge = QLabel("")
        self.badge.setTextFormat(Qt.RichText)
        self.badge.setStyleSheet("font-size:16px")
        head = QHBoxLayout()
        head.setSpacing(14)
        head.addWidget(self.name)
        head.addWidget(self.badge)
        head.addStretch(1)
        self.where = _label("", "small", wrap=False)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(12)
        mid.addLayout(head)
        for w in (self.where, self.bar):
            mid.addWidget(w)
        lay.addLayout(mid, 1)
        right = QVBoxLayout()
        right.setSpacing(0)
        self.amount = _label("", "amount", wrap=False)
        self.amount.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.now = _label("", "small", wrap=False)
        self.now.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        right.addWidget(self.amount)
        right.addWidget(self.now)
        rbox = QWidget()          # fixed width, so the five bars share one scale
        rbox.setLayout(right)
        rbox.setFixedWidth(340)
        lay.addWidget(rbox)
        self.btn = _button("Report", lambda: self.on_report(self.resort))
        lay.addWidget(self.btn)

    def show_row(self, r, value, best, u):
        self.resort = r["name"]
        self.name.setText(r["name"])
        self.badge.setText(lift_badge(r.get("lifts")))
        self.where.setText(f"{r['country']} · {r['area']} · {_elev(u, r)}" if r.get("area")
                           else f"{r['country']} · {_elev(u, r)}")
        self.bar.setValue(int(1000 * (value or 0) / best) if best > 0 else 0)
        self.amount.setText(u.snow(value))
        self.now.setText(f"{r['icon']} {u.temp(r['temp'])} {r['text']} · depth {u.depth(r['depth'])}")
        self.show()


class Leaderboard(QFrame):
    def __init__(self, snow, on_report, on_refresh):
        super().__init__()
        self.setObjectName("panel")
        self.snow = snow
        self.region, self.period = "world", "last_24h"
        self.error = ""
        v = QVBoxLayout(self)
        v.setContentsMargins(20, 18, 20, 18)
        v.setSpacing(12)
        top = QHBoxLayout()
        self.title = _label("Top 5 for fresh snow", "paneltitle", wrap=False)
        top.addWidget(self.title, 1)
        self.period_group = QButtonGroup(self)
        for key, text in PERIOD_BUTTONS:
            b = _button(text, lambda _=False, k=key: self.set_view(period=k), "chip")
            b.setCheckable(True)
            b.setChecked(key == self.period)
            b.setProperty("key", key)
            self.period_group.addButton(b)
            top.addWidget(b)
        v.addLayout(top)
        self.sub = _label("", "small")
        v.addWidget(self.sub)
        chips = QHBoxLayout()
        chips.setSpacing(8)
        self.region_group = QButtonGroup(self)
        for key, text in REGION_BUTTONS:
            b = _button(text, lambda _=False, k=key: self.set_view(region=k), "chip")
            b.setCheckable(True)
            b.setChecked(key == self.region)
            b.setProperty("key", key)
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            self.region_group.addButton(b)
            chips.addWidget(b, 1)
        v.addLayout(chips)
        self.rows = [RankRow(i + 1, on_report) for i in range(5)]
        for r in self.rows:
            v.addWidget(r, 1)
            r.hide()
        self.empty = _label("Checking the snow at ski resorts around the world…", "cardtitle")
        self.empty.setAlignment(Qt.AlignCenter)
        v.addWidget(self.empty, 1)
        foot = QHBoxLayout()
        self.status = _label("", "small")
        foot.addWidget(self.status, 1)
        self.refresh_btn = _button("Refresh", on_refresh)
        foot.addWidget(self.refresh_btn)
        v.addLayout(foot)

    def set_view(self, region=None, period=None):
        self.region = region if region in REGIONS else self.region
        self.period = period if period in PERIODS else self.period
        for group, val in ((self.region_group, self.region), (self.period_group, self.period)):
            for b in group.buttons():
                b.setChecked(b.property("key") == val)
        self.render()

    def render(self):
        u = self.snow.units
        what = "Most new snow in the last 24 hours" if self.period == "last_24h" else \
            "Most snow forecast for the next 48 hours"
        self.title.setText("Top 5 for fresh snow" if self.period == "last_24h" else "Top 5 for snow on the way")
        self.sub.setText(f"{what} in {REGIONS[self.region]}, at resorts in their ski season.")
        rows = self.snow.top(self.region, self.period, 5) if self.snow.rows else []
        best = max([r[self.period] or 0 for r in rows] + [0])
        for i, w in enumerate(self.rows):
            if i < len(rows):
                w.show_row(rows[i], rows[i][self.period], best, u)
            else:
                w.hide()
        if not self.snow.rows:
            self.empty.setText(f"Couldn't get the snow data: {self.error}" if self.error
                               else "Checking the snow at ski resorts around the world…")
            self.empty.show()
        elif not rows:
            self.empty.setText(f"No resort in {REGIONS[self.region]} is in its ski season right now.")
            self.empty.show()
        else:
            self.empty.hide()
        if best < 0.5 and rows:
            self.sub.setText(self.sub.text() + " No real new snow anywhere here: sorted by snow depth.")
        if self.snow.updated:
            n = sum(1 for r in self.snow.rows if r["in_season"])
            when = time.strftime("%H:%M", time.localtime(self.snow.updated))
            note = f" · last refresh failed: {self.error}" if self.error else ""
            lift_src = " and ".join(x for x, on in (("LiftRadar.eu (CC BY 4.0)", self.snow.lifts.use_liftradar),
                                                    ("status.live", self.snow.lifts.use_statuslive)) if on)
            self.status.setText(f"Updated {when} · {n} resorts in season checked · Weather-model data from "
                                f"Open-Meteo.com" + (f" · lift status: {lift_src}" if lift_src else "") + note)


# ------------------------------------------------------------------------------------ window
class SnowWindow(QWidget):
    def __init__(self, agent, snow, connector, windowed=False):
        super().__init__()
        self.agent, self.snow, self.conn = agent, snow, connector
        self.busy = False
        self.scanning = False
        self.llm_state = "down"
        self.llm_since = time.monotonic()
        self.told_down = self.told_missing = False
        self.bridge = Bridge()
        self.bridge.event.connect(self._on_event)
        self.bridge.scanned.connect(self._on_scanned)
        self.bridge.llm.connect(self._on_llm)
        agent.llm_ready = lambda: self.llm_state == "ready"
        # the same snow board and ski guide in a web browser, for phones and computers (web.py)
        self.web_url = None
        if web.ENABLED:
            self.web = web.WebServer(snow, connector, lambda: self.llm_state)
            self.web_url = self.web.start()

        self.setObjectName("root")
        self.setWindowTitle("Snow Finder")
        self.setStyleSheet(STYLE)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(14)
        root.addWidget(self._header())
        body = QHBoxLayout()
        body.setSpacing(14)
        self.board = Leaderboard(snow, self.report, self.refresh)
        body.addWidget(self.board, 11)
        body.addWidget(self._chat(), 9)
        root.addLayout(body, 1)

        QShortcut(QKeySequence("Ctrl+Q"), self, self.close)
        QShortcut(QKeySequence("Escape"), self, self._escape)
        self.welcome()
        threading.Thread(target=self._watch_llm, daemon=True).start()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(int(REFRESH_S * 1000))
        self.refresh()
        if windowed:
            self.resize(1600, 900)
            self.show()
        else:
            self.showFullScreen()
        print("[snow] ready: window shown", flush=True)

    def _escape(self):
        overlay = getattr(self, "qr_overlay", None)
        if overlay and overlay.isVisible():
            overlay.hide()
        else:
            self.close()

    # -- layout ---------------------------------------------------------------------------
    def _header(self):
        h = QFrame()
        h.setObjectName("header")
        lay = QHBoxLayout(h)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(18)
        if os.path.exists(LOGO):
            lay.addWidget(_logo(186, 65))   # the SVG is 266 x 93
        titles = QVBoxLayout()
        titles.setSpacing(2)
        titles.addWidget(_label("❄ Snow Finder", "title"))
        titles.addWidget(_label(f"Where's the best fresh snow? Live conditions at {len(self.snow.resorts)} ski "
                                "resorts, and an AI ski guide running right here on the NXP Ara240.", "subtitle"))
        lay.addLayout(titles, 1)
        right = QVBoxLayout()
        right.setSpacing(4)
        pills = QHBoxLayout()
        pills.setSpacing(18)
        self.pill = _label("", "pill", wrap=False)
        pills.addWidget(self.pill, 0, Qt.AlignVCenter)
        self.rate = _label("", "small", wrap=False)
        pills.addWidget(self.rate, 0, Qt.AlignVCenter)
        right.addLayout(pills)
        if self.web_url:   # where to open the same page on a phone or computer
            web_lab = QLabel(f"📱 On your phone: <b style='color:{ICE}'>{self.web_url}</b> · scan the code →")
            web_lab.setTextFormat(Qt.RichText)
            web_lab.setObjectName("small")
            right.addWidget(web_lab)
        lay.addLayout(right)
        if self.web_url:
            try:
                code = QrCode(self.web_url, 100, on_click=lambda: self.qr_overlay.open())
            except ValueError as e:      # far too long an address for a QR code
                print(f"[gui] no QR code: {e}", flush=True)
            else:
                code.setToolTip("Tap to make it bigger")
                lay.addWidget(code, 0, Qt.AlignVCenter)
                lay.setContentsMargins(16, 4, 16, 4)      # room for the code without a taller header
                self.qr_overlay = QrOverlay(self, self.web_url)
        lay.addWidget(_button("✕", self.close, "close"), 0, Qt.AlignTop)
        self._on_llm("down", None)
        return h

    def _chat(self):
        w = QFrame()
        w.setObjectName("panel")
        v = QVBoxLayout(w)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)
        v.addWidget(_label("Ask the ski guide", "paneltitle"))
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
        for i in range(0, len(QUESTIONS), 2):
            chips = QHBoxLayout()
            chips.setSpacing(10)
            for q in QUESTIONS[i:i + 2]:
                b = _button(q, lambda _=False, q=q: self.send(q), "chip")
                b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
                chips.addWidget(b, 1)
            v.addLayout(chips)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.input = QLineEdit()
        self.input.setPlaceholderText("Ask about any ski resort…")
        self.input.returnPressed.connect(lambda: self.send(self.input.text()))
        row.addWidget(self.input, 1)
        self.send_btn = _button("Send", self._send_clicked, "primary")
        self.send_btn.setMinimumWidth(120)
        row.addWidget(self.send_btn)
        v.addLayout(row)
        return w

    # -- snow data ------------------------------------------------------------------------
    def refresh(self):
        if self.scanning:
            return
        self.scanning = True
        self.board.refresh_btn.setEnabled(False)
        self.board.refresh_btn.setText("Checking…")

        def work():
            try:
                self.snow.scan()
                err = self.snow.errors[0] if self.snow.errors else ""
            except SnowError as e:
                err = str(e)
            except Exception as e:  # noqa: BLE001
                err = f"{e}"
            try:
                self.bridge.scanned.emit(err)
            except RuntimeError:     # the app is quitting
                pass
        threading.Thread(target=work, daemon=True).start()

    def _on_scanned(self, err):
        self.scanning = False
        self.board.refresh_btn.setEnabled(True)
        self.board.refresh_btn.setText("Refresh")
        self.board.error = err
        if err:
            print(f"[snow] scan: {err}", flush=True)
        self.board.render()

    # -- conversation ---------------------------------------------------------------------
    def _add(self, widget):
        self.msgs.insertWidget(self.msgs.count() - 1, widget)
        self._scroll_down()

    def _scroll_down(self):
        QTimer.singleShot(30, lambda: self.scroll.verticalScrollBar().setValue(
            self.scroll.verticalScrollBar().maximum()))

    def welcome(self):
        self._add(Turn(False, "Hi! I'm **Snow Finder**, a ski guide running as Qwen2.5-7B-Instruct on the **NXP "
                              "Ara240**, with no cloud. The board on the left shows where the most fresh snow fell. "
                              "Ask me about any ski resort, e.g. *how's Zermatt?*, *Whistler or Vail?* or *best "
                              "snow in Japan?*"))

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

    def report(self, resort):
        if resort:
            self.send(f"How are conditions at {resort}?")

    def send(self, text):
        text = text.strip()
        if self.busy or not text:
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

    def _on_event(self, turn, kind, data):
        if kind == "text":
            turn.add_text(data)
            turn.set_hint("")
        elif kind == "status":
            turn.set_hint(data)
        elif kind == "card":
            w = self._card(data)
            if w:
                turn.cards.addWidget(w)
            if data.get("type") == "top":   # show the same ranking on the board
                self.board.set_view(data["region"], data["period"])
        elif kind == "done":
            turn.set_hint("")
            if data:   # the final reply (cleaned, a cut-off sentence trimmed)
                turn.set_text(data)
            self.set_busy(False)
        self._scroll_down()

    # -- cards ----------------------------------------------------------------------------
    def _card(self, c):
        kind = c.get("type")
        card = Card()
        if kind == "report":
            self._report_card(card.v, c)
        elif kind == "top":
            self._top_card(card.v, c)
        elif kind == "error":
            card.v.addWidget(_label("⚠ " + c.get("message", "error")))
        else:
            return None
        return card

    def _top_card(self, v, c):
        u = self.snow.units
        v.addWidget(_label(f"Most new snow {PERIODS[c['period']]}: {REGIONS[c['region']]}"
                           + (", open resorts" if c.get("open_only") else ""), "cardtitle"))
        for i, r in enumerate(c["rows"], 1):
            row = QHBoxLayout()
            badge = lift_badge(r.get("lifts"))
            lab = QLabel(f"<b>{i}. {r['name']}</b> <span style='color:#a5b4bd'>{r['country']}</span>"
                         + (f"&nbsp;&nbsp;{badge}" if badge else ""))
            lab.setTextFormat(Qt.RichText)
            row.addWidget(lab, 1)
            amt = _label(u.snow(r[c["period"]]), wrap=False)
            amt.setStyleSheet(f"color:{ICE}; font-weight:800;")
            row.addWidget(amt)
            v.addLayout(row)

    def _report_card(self, v, c):
        u = self.snow.units
        n = c["now"]
        v.addWidget(_label(c["name"], "cardtitle"))
        where = ", ".join(p for p in (c.get("area"), c.get("country")) if p)
        v.addWidget(_label(f"{where} · {_elev(u, c)} · local time {c['local_time'][-5:]}", "small"))
        if c.get("geocoded"):
            v.addWidget(_label("Not in my list of ski resorts: this is the weather at the place of that name "
                               f"({c['lat']:.2f}, {c['lon']:.2f}). Check it's the right one.", "hint"))
        lifts = c.get("lifts")
        if lifts:
            status = QLabel(f"<span style='font-size:20px'>{lift_badge(lifts, long=True)}</span>")
            status.setTextFormat(Qt.RichText)
            v.addWidget(status)
            if not lifts.get("estimate"):
                when = _local_hm(lifts.get("as_of"))
                v.addWidget(_label((f"Lift report from {when} · " if when else "") + lifts.get("credit", ""), "hint"))
            if lifts.get("summer"):
                v.addWidget(_label("Outside the ski season: these may be summer lifts.", "hint"))
        elif not c.get("in_season"):
            v.addWidget(_label("Usually closed at this time of year.", "hint"))
        stats = QHBoxLayout()
        stats.setSpacing(8)
        for label, value in (("New snow 24 h", u.snow(c["last_24h"])), ("72 h", u.snow(c["last_72h"])),
                             ("7 days", u.snow(c["last_7d"])), ("Snow depth", u.depth(c["depth"]))):
            box = QFrame()
            box.setObjectName("tile")
            b = QVBoxLayout(box)
            b.setContentsMargins(10, 8, 10, 8)
            b.setSpacing(0)
            b.addWidget(_label(value, "statvalue", wrap=False))
            b.addWidget(_label(label, "statlabel", wrap=False))
            stats.addWidget(box, 1)
        v.addLayout(stats)
        temps = (f"{u.temp(n['temp_top'])} summit / {u.temp(n['temp_base'])} base" if c["top"] > c["base"]
                 else u.temp(n["temp"]))
        now = QLabel(f"<span style='font-size:30px'>{n['icon']}</span>&nbsp; <b>{n['text'].capitalize()}</b>, "
                     f"{temps} · wind {u.wind(n['wind'])} (gusts {u.wind(n['gusts'])}) · freezing level "
                     f"{u.height(c['freezing_level'])}")
        now.setTextFormat(Qt.RichText)
        now.setWordWrap(True)
        v.addWidget(now)
        days = QHBoxLayout()
        days.setSpacing(8)
        for d in c["days"]:
            box = QFrame()
            box.setObjectName("tile")
            b = QVBoxLayout(box)
            b.setContentsMargins(8, 6, 8, 6)
            lab = QLabel(f"<b>{d['label']}</b><br><span style='font-size:28px'>{d['icon']}</span><br>"
                         f"<span style='color:{ICE}; font-weight:800'>❄ {u.snow(d['snow'])}</span><br>"
                         f"<span style='color:#a5b4bd; font-size:15px'>{u.temp(d['low'])} / {u.temp(d['high'])}</span>")
            lab.setTextFormat(Qt.RichText)
            lab.setAlignment(Qt.AlignCenter)
            b.addWidget(lab)
            days.addWidget(box, 1)
        v.addLayout(days)
        v.addWidget(_label("Snow and weather: weather-model data from Open-Meteo.com at the resort's elevation, not "
                           "the resort's own report. Check lifts and grooming with the resort before you go.", "hint"))

    # -- the AI model's state -------------------------------------------------------------
    def _watch_llm(self):
        """Keep the model loaded in the connector, and report its state (thread)."""
        asked = 0.0
        while True:
            if not self.conn.model_downloaded():
                state = "missing"
            elif self.busy and self.llm_state == "ready":
                state = "ready"     # we are using it right now; a status request would only wait
            else:
                state = self.conn.model_state()
                if state == "busy":  # generating for someone else (e.g. the Demo Agent): keep what we knew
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
                self.say("The AI model is loaded on the Ara240. Ask me anything about the snow.")
        text, bg, fg = LLM_PILLS.get(state, LLM_PILLS["down"])
        self.pill.setText(text)
        self.pill.setStyleSheet(f"background:{bg}; color:{fg};")
        self.rate.setText(f"{rate:.1f} tok/s" if rate and state == "ready" else "")
        if state == "missing" and not self.told_missing:
            self.told_missing = True
            self.say(f"The AI model isn't on this board yet ({LLM_DIR}). The snow board and resort reports still "
                     f"work. To chat with me, download it once (about 10.5 GB): `ara2-fetch-models --repo-id "
                     f"{MODEL_REPO}`, or from the Demo Agent.")
        if state == "down" and not self.told_down and time.monotonic() - self.llm_since > 90:
            self.told_down = True
            self.say("The eIQ AAF Connector, which runs the AI model on the Ara240, isn't answering. If it isn't "
                     "installed yet, run `/usr/share/eiq/aaf-connector/install.sh` once; otherwise check "
                     "`systemctl status eiq-aaf-connector`. Resort reports still work in the meantime.")


def run(agent, snow, connector, windowed=False, screenshot=None, shot_after=10.0):
    if os.environ.get("SNOW_VIRTUAL_KEYBOARD", "0") != "1":
        # No on-screen keyboard (see the Demo Agent): an input method name that doesn't exist
        # gives Qt no input method, so Weston's keyboard doesn't pop up over a real keyboard.
        os.environ["QT_IM_MODULE"] = "none"
    app = QApplication.instance() or QApplication([])
    app.setApplicationName("future-snow-finder")
    f = app.font()
    f.setPixelSize(20)
    app.setFont(f)
    w = SnowWindow(agent, snow, connector, windowed=windowed)
    if screenshot:
        def shot():
            w.grab().save(screenshot)
            print(f"[gui] screenshot saved to {screenshot}", flush=True)
            app.quit()
        QTimer.singleShot(int(shot_after * 1000), shot)
    return app.exec()


def _local_hm(iso):
    """'14:05' (or 'Tue 14:05' if not today) in this board's time, from an ISO time."""
    if not iso:
        return ""
    try:
        t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ""
    today = dt.datetime.now().astimezone().date()
    return t.strftime("%H:%M") if t.date() == today else t.strftime("%a %H:%M")
