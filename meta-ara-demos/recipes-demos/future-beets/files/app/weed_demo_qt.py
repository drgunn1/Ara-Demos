#!/usr/bin/env python3
"""Future Beets the Weeds: Qt front end for the i.MX95 + Ara240 weed / sugar beet demo.

The GStreamer / Ara240 engine is weed_demo.Demo (VPU decode -> G2D -> int8 -> 2x tensor_filter(ara2)
-> decode on the A55). The video and its detection boxes (gdkpixbufoverlay) are drawn by waylandsink
straight into a native child surface of this Qt window, so no video frame passes through Python
or Qt (PySide6 holds the GIL while Qt paints, which starved the inference threads when Qt drew the
frames). Qt draws everything else: title, logo, statistics, buttons and the info page.

Source: the drop-down picks all clips, one clip, a live camera (V4L2: USB UVC or MIPI; best mode
near 1024x576 at >= 25 fps, found automatically and on hot-plug) or "Browse..." for any video file.
Controls: buttons, or keys Space/P (play/pause), W (boxes), H (headless), I (info), Esc/Q (close).
Updates: with the ara-demos-update package, the app checks the demos' package feed (30 s after start,
then every 6 hours; ARA_DEMOS_UPDATE_CHECK=0 turns that off), shows "Update available" in the header
and asks before installing. Info > Check for updates checks at once.
Remote:  pkill -USR1 -f "python3 [w]eed_demo_qt"  (pause)    pkill -USR2 -f "python3 [w]eed_demo_qt"  (boxes)

  python3 weed_demo_qt.py --model ara576hwc/model/model.dvm --ioparams ara576hwc/ioparams.json --loop videos576/*.mp4
"""
import argparse
import html
import os
import signal
import subprocess
import sys
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "wayland")
os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/0")
os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")

import ctypes  # noqa: E402

import shiboken6  # noqa: E402
from PySide6.QtCore import QByteArray, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QShortcut  # noqa: E402
from PySide6.QtSvgWidgets import QSvgWidget  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QSizePolicy, QTextBrowser, QVBoxLayout, QWidget,
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sources  # noqa: E402
import weed_demo  # noqa: E402
from weed_demo import GLib, Gst  # noqa: E402

try:  # the ara-demos-update package (apt feed + this module); without it there are no update checks
    import ara_demos_update as updater  # noqa: E402
except ImportError:
    updater = None

HERE = os.path.dirname(os.path.abspath(__file__))
LOGO = os.path.join(HERE, "assets", "future_electronics_logo.svg")
TITLE = "Future Beets the Weeds"
GREEN, DARK_GREEN = "#00ab67", "#008348"

INFO_HTML = f"""
<h2 style="color:{DARK_GREEN}">{TITLE}</h2>
<p>A camera on a tractor boom looks straight down at a sugar beet field. Every frame goes through
a neural network on the <b>Kinara Ara240 DNPU</b>, attached to an <b>NXP i.MX95</b> over PCIe.
The network finds each plant, says whether it is a <b>sugar beet</b> (the crop) or a <b>weed</b>,
and gives an <b>aim point</b> on every weed for a laser to kill it, with no herbicide.</p>

<h3>What you see</h3>
<ul>
<li><span style="color:#2ecc40"><b>Green box</b></span>: sugar beet. Leave it alone.</li>
<li><span style="color:#ff3b30"><b>Red box</b></span> with a <span style="color:#d4b000"><b>yellow crosshair</b></span>:
weed. The crosshair is where the laser would fire (the centre of the plant's mass).</li>
<li>The number on each box is the network's confidence (shown above 0.55).</li>
</ul>

<h3>The model</h3>
<ul>
<li>YOLO11s-pose with one key point per plant (the aim point), 2 classes, trained on the
PhenoBench sugar beet dataset (University of Bonn, CC BY-SA 4.0), then fine-tuned for a
1024&times;576 (16:9) camera.</li>
<li>Compiled with the Ara SDK to int8: about <b>11 ms per frame</b> on the Ara240.
Two frames are in flight at once, so one frame's PCIe transfer overlaps the next one's compute.</li>
<li>Accuracy on held-out images (on the chip): sugar beet F1 0.92, weed F1 0.68.</li>
</ul>

<h3>The pipeline on the i.MX95</h3>
<p>H.264 decode on the VPU &rarr; scale and colour convert on the G2D &rarr; int8 quantise (Cortex-A55,
NEON) &rarr; <b>Ara240</b> &rarr; box decode and NMS on the A55 &rarr; this Qt window.</p>

<h3>The videos</h3>
<p>The <i>sim-boom-camera</i> clips are real top-down drone photos from PhenoBench's validation set,
which the model never trained on, stitched back together and panned like a moving boom camera.
Clips filmed at an angle, or with a different camera, are outside what the model was trained for.</p>

<h3>Statistics panel</h3>
<ul>
<li><b>Inference rate</b>: frames per second through the Ara240; <b>Inference time</b>: one call,
including the PCIe transfers.</li>
<li><b>NPU utilisation / temperature</b>: from NXP's ara2-metrics tool (short samples, so it jumps).</li>
<li><b>Pre-process / Post-process</b>: A55 time to prepare a frame / decode the results.</li>
<li><b>Capture &rarr; aim</b>: from the camera capturing a frame to its aim points being ready
(for video files, <b>Frame &rarr; aim</b>: from the decoded frame).</li>
</ul>

<h3>Headless mode</h3>
<p><b>Headless</b> (H) turns the video display off: inference and all the statistics keep running,
but no video or boxes are drawn, as on a machine with no screen. The A55 and G2D then do no
display work, so the numbers show what the vision pipeline costs on its own.</p>

<h3>Video source</h3>
<p>Use the <b>Source</b> list to play all clips in turn, a single clip, any video file on the board
(<i>Browse</i>), or a <b>live camera</b> plugged into the board (USB webcam or MIPI camera). Cameras are
found automatically when they are plugged in; the mode nearest the model's 1024&times;576 input at
25 fps or more is used. The model was trained on top-down field images, so point the camera
straight down at plants from about 1 m for meaningful results.</p>

<h3>Controls</h3>
<p><b>Play/Pause</b> (Space or P) &middot; <b>Boxes on/off</b> (W) &middot; <b>Headless</b> (H) &middot; <b>Info</b> (I) &middot; <b>Close</b> (Esc or Q)</p>
"""

STYLE = f"""
QWidget#root {{ background: #15181a; }}
QFrame#header {{ background: white; border-bottom: 4px solid {GREEN}; }}
QLabel#title {{ color: {DARK_GREEN}; font-size: 44px; font-weight: 800; }}
QLabel#subtitle {{ color: #555; font-size: 18px; }}
QFrame#panel {{ background: #1f2427; border-radius: 10px; }}
QLabel[class="section"] {{ color: {GREEN}; font-size: 17px; font-weight: 700; padding-top: 8px; }}
QLabel[class="key"] {{ color: #a9b3b8; font-size: 18px; }}
QLabel[class="val"] {{ color: white; font-size: 22px; font-weight: 600; }}
QLabel#weeds {{ color: #ff4d42; font-size: 52px; font-weight: 800; }}
QLabel#beets {{ color: #3ddc67; font-size: 52px; font-weight: 800; }}
QLabel[class="countkey"] {{ color: #a9b3b8; font-size: 18px; }}
QLabel#clip {{ color: #d0d6d9; font-size: 15px; }}
QPushButton {{ background: #2b3236; color: white; font-size: 22px; font-weight: 600;
               border: 2px solid #3a4348; border-radius: 10px; padding: 14px 24px; min-width: 190px; }}
QPushButton:hover {{ border-color: {GREEN}; }}
QPushButton:pressed {{ background: {DARK_GREEN}; }}
QPushButton:checked {{ background: {DARK_GREEN}; border-color: {GREEN}; }}
QPushButton:disabled {{ background: #22282b; color: #5f696e; border-color: #2f363a; }}
QPushButton#close {{ background: #5a1f1c; border-color: #7a2a25; }}
QPushButton#close:hover {{ border-color: #ff4d42; }}
QPushButton#update {{ background: {GREEN}; border-color: {DARK_GREEN}; font-size: 17px; padding: 8px 10px;
                      min-width: 0px; }}
QPushButton#update:hover {{ border-color: #15181a; }}
"""


class WaylandEmbed:
    """wl_display / wl_surface of Qt windows (Qt's Wayland plugin), and handing them to waylandsink."""

    def __init__(self):
        gui = ctypes.CDLL("libQt6Gui.so.6")
        wlc = ctypes.CDLL("libQt6WaylandClient.so.6")
        pni = gui._ZN15QGuiApplication23platformNativeInterfaceEv
        pni.restype = ctypes.c_void_p
        self.ni = pni()
        self.res_win = wlc._ZN15QtWaylandClient23QWaylandNativeInterface23nativeResourceForWindowERK10QByteArrayP7QWindow
        self.res_win.restype, self.res_win.argtypes = ctypes.c_void_p, [ctypes.c_void_p] * 3
        res_int = wlc._ZN15QtWaylandClient23QWaylandNativeInterface28nativeResourceForIntegrationERK10QByteArray
        res_int.restype, res_int.argtypes = ctypes.c_void_p, [ctypes.c_void_p] * 2
        key = QByteArray(b"wl_display")
        self.display = res_int(self.ni, shiboken6.getCppPointer(key)[0])
        gstwl = ctypes.CDLL("libgstwayland-1.0.so.0")
        self.ctx_new = gstwl.gst_wl_display_handle_context_new
        self.ctx_new.restype, self.ctx_new.argtypes = ctypes.c_void_p, [ctypes.c_void_p]
        gst = ctypes.CDLL("libgstreamer-1.0.so.0")
        self.set_ctx = gst.gst_element_set_context
        self.set_ctx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.unref = gst.gst_context_unref
        self.unref.argtypes = [ctypes.c_void_p]
        self.capsule = ctypes.pythonapi.PyCapsule_GetPointer
        self.capsule.restype, self.capsule.argtypes = ctypes.c_void_p, [ctypes.py_object, ctypes.c_char_p]

    def surface(self, qwindow):
        key = QByteArray(b"surface")
        return self.res_win(self.ni, shiboken6.getCppPointer(key)[0], shiboken6.getCppPointer(qwindow)[0])

    def attach(self, sink, widget):
        """Make waylandsink use Qt's Wayland connection and draw into widget's surface."""
        ctx = self.ctx_new(self.display)
        self.set_ctx(self.capsule(sink.__gpointer__, None), ctx)
        self.unref(ctx)
        wh = widget.windowHandle()
        surf = self.surface(wh) if wh is not None else None
        if os.environ.get("WEED_QT_DEBUG"):
            print(f"wl_display {self.display:#x} window {wh} surface {surf and hex(surf)} size {widget.size()}", flush=True)
        if not surf:
            raise RuntimeError("video panel has no Wayland surface yet")
        sink.set_window_handle(surf)
        sink.set_render_rectangle(0, 0, widget.width(), widget.height())


class VideoHost(QWidget):
    """Native child window (its own wl_surface) that waylandsink draws the video into."""

    def __init__(self, demo):
        super().__init__()
        self.demo = demo
        self.setAttribute(Qt.WA_NativeWindow)
        self.setAttribute(Qt.WA_DontCreateNativeAncestors)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setStyleSheet("background:#0c0e0f;")
        self.setAttribute(Qt.WA_StyledBackground)

    def resizeEvent(self, e):
        sink = self.demo.sink
        if sink is not None:
            sink.set_render_rectangle(0, 0, self.width(), self.height())
        super().resizeEvent(e)

    def paintEvent(self, e):
        super().paintEvent(e)
        if not self.demo.headless:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        f = QFont()
        f.setPixelSize(44)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor(GREEN))
        r = self.rect()
        p.drawText(r.adjusted(0, 0, 0, -60), Qt.AlignCenter, "HEADLESS MODE")
        f.setPixelSize(22)
        f.setBold(False)
        p.setFont(f)
        p.setPen(QColor("#a9b3b8"))
        p.drawText(r.adjusted(0, 70, 0, 0), Qt.AlignCenter,
                   "Inference and statistics are running; video display is off.\n"
                   "Press Headless (H) to show the video.")
        p.end()


class QtDemo(weed_demo.Demo):
    def __init__(self, a, app):
        super().__init__(a)
        self.app = app
        self.loop = app  # Demo calls self.loop.quit()
        self.hud = False  # stats and buttons are in the Qt window; the video only gets the boxes
        self.sink = None
        self.video = VideoHost(self)
        self.wl = WaylandEmbed()

    def build(self, path):
        p = super().build(path)  # display tail ends in "waylandsink name=ws" (see main())
        self.sink = p.get_by_name("ws")  # None when headless
        if self.sink is not None:
            self.wl.attach(self.sink, self.video)
        return p

    def toggle_headless(self, *_):
        super().toggle_headless()  # rebuilds the pipeline with / without the display
        self.video.update()  # waylandsink's surface is gone: repaint the panel (message or background)
        self.ui_sync()
        return False

    # ---- controls ----
    def toggle_pause(self, *_):
        pipe = getattr(self, "pipe", None)
        if pipe is None:
            return False
        self.paused = not self.paused
        self.apply_pause(pipe)  # files: PAUSED / PLAYING; live camera: freeze the picture
        print("paused" if self.paused else "resumed", flush=True)
        self.ui_sync()
        return False

    def toggle_boxes(self, *_):
        super().toggle_boxes()  # redraws the paused frame (seek to the same position)
        self.ui_sync()
        return False

    def close_now(self, *_):
        """Stop the pipeline while Qt's event loop still runs (waylandsink shares Qt's Wayland
        connection; tearing it down after the loop has ended hung on exit), then quit."""
        print("closing", flush=True)
        if getattr(self, "pipe", None) is not None:
            self.pipe.set_state(Gst.State.NULL)
            self.pipe = None
        self.stop_metrics()
        self.app.quit()
        return False

    def start_next(self):
        r = super().start_next()
        self.ui_sync()
        return r

    def ui_sync(self):
        if hasattr(self, "btn_pause"):
            self.btn_pause.setText("▶  Play" if self.paused else "❚❚  Pause")
            self.btn_boxes.setChecked(self.show_boxes)
            self.btn_boxes.setText("▢  Boxes on" if self.show_boxes else "▢  Boxes off")
            self.btn_boxes.setEnabled(not self.headless)
            self.btn_headless.setChecked(self.headless)
            self.btn_headless.setText("▣  Headless on" if self.headless else "▣  Headless off")
            self.paused_label.setVisible(self.paused)

    def run(self):
        self.start_metrics()
        _signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, lambda: self.toggle_pause() or True)
        _signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, lambda: self.toggle_boxes() or True)
        # GLib's signal source can't take real-time signals: a Python handler hands it to the main loop
        signal.signal(signal.SIGRTMIN, lambda *_: GLib.idle_add(self.toggle_headless))
        for sig in (signal.SIGINT, signal.SIGTERM):
            _signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: self.close_now() or False)
        QTimer.singleShot(300, self.start_next)  # after the window has its final size
        self.app.exec()
        print(f"total inferences: {self.total_inf}", flush=True)


def installed_version(pkg="future-beets"):
    r = subprocess.run(["dpkg-query", "-W", "-f", "${Version}", pkg], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def size_text(n):
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{max(1, round(n / 1e3))} kB"


def under_service():
    """True when started by future-beets.service (an update restarts the service itself)."""
    try:
        with open("/proc/self/cgroup") as f:
            return "future-beets.service" in f.read()
    except OSError:
        return False


def _signal_add(prio, sig, fn):  # GLib.unix_signal_add is deprecated in newer PyGObject
    try:
        from gi.repository import GLibUnix

        return GLibUnix.signal_add(prio, sig, fn)
    except ImportError:
        return GLib.unix_signal_add(prio, sig, fn)


class Window(QWidget):
    def __init__(self, demo):
        super().__init__()
        self.demo = demo
        self.setObjectName("root")
        self.setWindowTitle(TITLE)
        self.setStyleSheet(STYLE)

        # header: logo + title
        header = QFrame(objectName="header")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(24, 10, 24, 10)
        logo = QSvgWidget(LOGO) if os.path.exists(LOGO) else QLabel("FUTURE ELECTRONICS")
        logo.setFixedSize(266 * 90 // 93, 90)
        hl.addWidget(logo)
        tb = QVBoxLayout()
        title = QLabel(TITLE, objectName="title", alignment=Qt.AlignCenter)
        sub = QLabel("Laser weeding vision  ·  NXP i.MX95 + Kinara Ara240 DNPU", objectName="subtitle",
                     alignment=Qt.AlignCenter)
        tb.addWidget(title)
        tb.addWidget(sub)
        hl.addLayout(tb, 1)
        # same width as the logo, so the title stays centred on the screen; holds "Update available"
        right = QWidget()
        right.setFixedWidth(logo.width())
        rl = QHBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        self.upd_btn = QPushButton("⬆  Update available", objectName="update")
        self.upd_btn.clicked.connect(lambda: self.show_update())
        self.upd_btn.hide()
        rl.addWidget(self.upd_btn)
        hl.addWidget(right)

        # stats panel
        panel = QFrame(objectName="panel")
        panel.setFixedWidth(400)
        g = QGridLayout(panel)
        g.setContentsMargins(22, 14, 22, 18)
        g.setVerticalSpacing(6)
        self.vals = {}
        self.keys = {}
        row = 0

        def section(text):
            nonlocal row
            lab = QLabel(text)
            lab.setProperty("class", "section")
            g.addWidget(lab, row, 0, 1, 2)
            row += 1

        def stat(key, name):
            nonlocal row
            k, v = QLabel(name), QLabel("--")
            k.setProperty("class", "key")
            v.setProperty("class", "val")
            v.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            g.addWidget(k, row, 0)
            g.addWidget(v, row, 1)
            self.vals[key] = v
            self.keys[key] = k
            row += 1

        section("DETECTIONS")
        cw = QHBoxLayout()
        for key, name in (("weeds", "weeds"), ("beets", "sugar beets")):
            box = QVBoxLayout()
            n = QLabel("0", objectName=key, alignment=Qt.AlignCenter)
            t = QLabel(name, alignment=Qt.AlignCenter)
            t.setProperty("class", "countkey")
            box.addWidget(n)
            box.addWidget(t)
            cw.addLayout(box)
            self.vals[key] = n
        g.addLayout(cw, row, 0, 1, 2)
        row += 1
        section("KINARA ARA240 DNPU")
        stat("fps", "Inference rate")
        stat("infer", "Inference time")
        stat("npu", "NPU utilisation")
        stat("temp", "NPU temperature")
        section("NXP i.MX95 HOST")
        stat("pre", "Pre-process")
        stat("post", "Post-process")
        stat("disp", "Display rate")
        stat("lag", "Capture → aim")
        section("VIDEO")
        stat("type", "Source")
        stat("res", "Resolution")
        stat("zoom", "Zoom")
        stat("model", "Model input")
        self.clip = QLabel("", objectName="clip", wordWrap=True)
        g.addWidget(self.clip, row, 0, 1, 2)
        row += 1
        g.setRowStretch(row, 1)

        mid = QHBoxLayout()
        mid.setContentsMargins(16, 16, 16, 8)
        mid.setSpacing(16)
        mid.addWidget(demo.video, 1)
        mid.addWidget(panel)

        # buttons
        bl = QHBoxLayout()
        bl.setContentsMargins(16, 8, 16, 16)
        bl.setSpacing(16)
        demo.btn_pause = QPushButton(clicked=demo.toggle_pause)
        demo.btn_boxes = QPushButton(clicked=demo.toggle_boxes, checkable=True)
        demo.btn_headless = QPushButton(clicked=demo.toggle_headless, checkable=True)
        info = QPushButton("ℹ  Info", clicked=self.show_info)
        close = QPushButton("✕  Close", clicked=demo.close_now, objectName="close")
        for b in (demo.btn_pause, demo.btn_boxes, demo.btn_headless, info):
            bl.addWidget(b)
        demo.paused_label = QLabel("PAUSED")
        demo.paused_label.setStyleSheet(f"color:#ffd60a; font-size:28px; font-weight:800; padding-left:12px;")
        # keep its space while hidden: showing it must not widen the row, because a fullscreen
        # Wayland window that asks to grow past the screen is disconnected by Weston (crash on pause)
        sp = demo.paused_label.sizePolicy()
        sp.setRetainSizeWhenHidden(True)
        demo.paused_label.setSizePolicy(sp)
        bl.addWidget(demo.paused_label)
        bl.addStretch(1)
        src_lab = QLabel("Source")
        src_lab.setStyleSheet("color:#a9b3b8; font-size:20px; font-weight:600;")
        bl.addWidget(src_lab)
        self.src = QComboBox()
        # sized by the layout, not by the longest entry (long clip or camera names must not
        # push the window past the screen width)
        self.src.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.src.setMinimumContentsLength(12)  # row minimum ~1840 px of the 1920 px screen
        self.src.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.src.setStyleSheet(
            "QComboBox{background:#2b3236; color:white; font-size:19px; border:2px solid #3a4348; border-radius:10px;"
            " padding:12px 16px;} QComboBox:hover{border-color:%s;}"
            " QComboBox QAbstractItemView{background:#2b3236; color:white; font-size:19px;"
            " selection-background-color:%s;}" % (GREEN, DARK_GREEN))
        self.src.setToolTip("Space / P play-pause    W boxes    H headless    I info    Esc / Q close")
        bl.addWidget(self.src)
        bl.addStretch(1)
        bl.addWidget(close)
        demo.ui_sync()

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(header)
        root.addLayout(mid, 1)
        root.addLayout(bl)

        for keys, fn in ((("Space", "P"), demo.toggle_pause), (("W",), demo.toggle_boxes),
                         (("H",), demo.toggle_headless), (("I",), self.show_info),
                         (("Escape", "Q"), demo.close_now)):
            for k in keys:
                QShortcut(QKeySequence(k), self, activated=fn)

        self.timer = QTimer(self, interval=250, timeout=self.update_stats)
        self.timer.start()

        self.upd = None  # result of the last update check (see check_updates)
        self.upd_announced = None  # versions already offered in a pop-up
        self.upd_manual = self.upd_checking = False
        if updater is not None and os.environ.get("ARA_DEMOS_UPDATE_CHECK", "1") != "0":
            QTimer.singleShot(30_000, self.check_updates)
            self.upd_timer = QTimer(self, interval=6 * 3600_000, timeout=self.check_updates)
            self.upd_timer.start()

        self.files = sorted(demo.files)
        self.extra_files = []
        self.cameras = []
        self.src.activated.connect(self.on_source)
        self.watch_cameras()  # before the first listing: it is the one libcamera camera manager
        self.fill_sources(select=("all",))

    # ---------------- video source ----------------
    def fill_sources(self, select=None):
        """(Re)build the source list; keep the current choice selected if it still exists."""
        cur = select or self.src.currentData()
        self.cameras = sources.list_cameras(self.monitor)
        self.src.blockSignals(True)
        self.src.clear()
        self.src.addItem(f"\u25B6  All clips ({len(self.files)}), in turn", ("all",))
        for f in self.files + self.extra_files:
            self.src.addItem(f"     {sources.describe(f)}", ("file", f))
        self.src.insertSeparator(self.src.count())
        if self.cameras:
            for c in self.cameras:
                self.src.addItem(f"\U0001F4F7  {sources.describe(c)}", ("camera", c))
        else:
            self.src.addItem("\U0001F4F7  No camera found (plug one in)", ("none",))
        self.src.insertSeparator(self.src.count())
        self.src.addItem("\U0001F4C2  Browse for a video file\u2026", ("browse",))
        self.src.addItem("\u21BB  Rescan cameras", ("rescan",))
        i = self.index_of(cur) if cur else -1
        if i < 0 and cur and cur[0] == "camera":  # same device, maybe re-plugged
            i = next((k for k in range(self.src.count()) if (self.src.itemData(k) or ("",))[0] == "camera"), -1)
        self.src.setCurrentIndex(max(i, 0))
        self.current = self.src.currentData()
        self.src.blockSignals(False)

    def index_of(self, data):
        """Row holding this source (Qt returns stored tuples as lists, so findData never matches)."""
        if not data:
            return -1
        want = tuple(data)
        return next((i for i in range(self.src.count()) if tuple(self.src.itemData(i) or ()) == want), -1)

    def on_source(self, index):
        data = self.src.itemData(index)
        kind = data[0] if data else None
        if kind == "rescan":
            self.fill_sources(select=self.current)
            return
        if kind == "none":
            self.src.setCurrentIndex(max(self.index_of(self.current), 0))
            return
        if kind == "browse":
            start = os.path.dirname(self.files[0]) if self.files else HERE
            path, _ = QFileDialog.getOpenFileName(
                self, "Choose a video", start, "Video files (*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.h264);;All files (*)",
                options=QFileDialog.DontUseNativeDialog)
            if not path:
                self.src.setCurrentIndex(max(self.index_of(self.current), 0))
                return
            if path not in self.files + self.extra_files:
                self.extra_files.append(path)
            data = ("file", path)
            self.fill_sources(select=data)
        self.play(data)

    def play(self, data):
        self.current = data
        i = self.index_of(data)
        if i >= 0 and i != self.src.currentIndex():
            self.src.blockSignals(True)
            self.src.setCurrentIndex(i)
            self.src.blockSignals(False)
        d = self.demo
        if data[0] == "all":
            print("source: all clips", flush=True)
            d.play_sources(self.files)
        else:
            print(f"source: {sources.describe(data[1])}", flush=True)
            d.play_sources([data[1]])  # one clip loops (--loop); a camera runs until changed
        d.ui_sync()

    def watch_cameras(self):
        """One device monitor for the app: lists cameras and refreshes the list on hot-plug.
        A camera (or the ISI / ISP) brings many device nodes, so wait until they stop arriving."""
        self.monitor = sources.camera_monitor()
        self.rescan = QTimer(self, singleShot=True, interval=1500,
                             timeout=lambda: self.fill_sources(select=self.current))
        bus = self.monitor.get_bus()

        def on_msg(_bus, msg):
            if msg.type in (Gst.MessageType.DEVICE_ADDED, Gst.MessageType.DEVICE_REMOVED) and self.ready:
                self.rescan.start()  # restarts the countdown
            return True

        self.ready = False  # ignore the burst of "added" for devices already present at start
        bus.add_watch(GLib.PRIORITY_DEFAULT, on_msg)
        self.monitor.start()
        QTimer.singleShot(3000, lambda: setattr(self, "ready", True))

    def show_info(self):
        d = self.demo
        was_playing = not d.paused
        if was_playing:
            d.toggle_pause()
        dlg = QDialog(self)
        dlg.setWindowTitle(f"About {TITLE}")
        dlg.setStyleSheet("QDialog{background:white;} QTextBrowser{border:none; font-size:17px; color:#222;}"
                          "QPushButton{font-size:20px; padding:10px 30px;}")
        v = QVBoxLayout(dlg)
        tb = QTextBrowser()
        tb.setHtml(INFO_HTML)
        v.addWidget(tb)
        ver = installed_version()
        foot = QHBoxLayout()
        foot.addWidget(QLabel(f"Version {ver}" if ver else "Version: not installed as a package",
                              styleSheet="color:#555; font-size:16px;"))
        foot.addStretch(1)
        if updater is not None:
            chk = QPushButton("Check for updates")
            chk.clicked.connect(lambda: (dlg.accept(), self.check_updates(manual=True)))
            foot.addWidget(chk)
        bb = QDialogButtonBox(QDialogButtonBox.Close, rejected=dlg.reject)
        bb.button(QDialogButtonBox.Close).clicked.connect(dlg.reject)
        foot.addWidget(bb)
        v.addLayout(foot)
        dlg.resize(int(self.width() * 0.6), int(self.height() * 0.8))
        dlg.exec()
        if was_playing and d.paused:
            d.toggle_pause()

    # ---------------- updates (ara_demos_update) ----------------
    def check_updates(self, manual=False):
        """Ask the package feed for newer demo packages, on a thread (apt-get update can take a
        while); poll_updates picks up the answer."""
        if updater is None or self.upd_checking:
            return
        if updater.running():  # an install is under way (e.g. started from a shell)
            return
        self.upd_checking, self.upd_manual = True, self.upd_manual or manual
        self.upd_result = None

        def work():
            try:
                res = updater.check()
                if res["updates"]:
                    res["notes"] = updater.notes()
            except Exception as e:  # noqa: BLE001
                res = {"updates": [], "error": str(e)}
            self.upd_result = res

        threading.Thread(target=work, daemon=True).start()
        QTimer.singleShot(500, self.poll_updates)

    def poll_updates(self):
        res = self.upd_result
        if res is None:
            QTimer.singleShot(500, self.poll_updates)
            return
        self.upd_checking = False
        manual, self.upd_manual = self.upd_manual, False
        if res["error"]:
            print(f"update check: {res['error']}", flush=True)
            if manual:
                self.message("Check for updates", "Couldn't check for updates:<br><br>" + html.escape(res["error"]))
            return
        self.upd = res if res["updates"] else None
        self.upd_btn.setVisible(self.upd is not None)
        if self.upd is None:
            if manual:
                self.message("Check for updates", "The demo is up to date.")
            return
        key = tuple((u["package"], u["candidate"]) for u in res["updates"])
        print("update available: " + ", ".join(f"{p} {v}" for p, v in key), flush=True)
        if manual or key != self.upd_announced:  # pop up once per new version; the button stays
            self.upd_announced = key
            self.show_update()

    def message(self, title, text):
        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        dlg.setStyleSheet("QDialog{background:white;} QLabel{font-size:19px; color:#222;}"
                          "QPushButton{font-size:20px; padding:10px 30px;}")
        v = QVBoxLayout(dlg)
        v.addWidget(QLabel(text, wordWrap=True))
        v.addWidget(QDialogButtonBox(QDialogButtonBox.Ok, accepted=dlg.accept))
        dlg.resize(560, 220)
        dlg.exec()

    def show_update(self):
        """What's new and Install now / Later; then the install's progress and a restart."""
        if self.upd is None:
            return
        ups = self.upd["updates"]
        dlg = QDialog(self)
        dlg.setWindowTitle("Update available")
        dlg.setStyleSheet("QDialog{background:white;} QTextBrowser{border:none; font-size:17px; color:#222;}"
                          "QPushButton{font-size:20px; padding:10px 30px;}")
        v = QVBoxLayout(dlg)
        tb = QTextBrowser()
        rows = "".join(
            f"<tr><td>{html.escape(u['package'])}&nbsp;&nbsp;</td><td>{html.escape(u['installed'])} &rarr; "
            f"<b>{html.escape(u['candidate'])}</b>&nbsp;&nbsp;</td><td>{size_text(u['size'])}</td></tr>" for u in ups)
        notes = self.upd.get("notes")
        tb.setHtml(f"<h2 style='color:{DARK_GREEN}'>An update is available</h2><table>{rows}</table>"
                   f"<p>Download: {size_text(sum(u['size'] for u in ups))}. "
                   "The demo restarts once the update is installed.</p>"
                   + (f"<h3>What's new</h3><pre style='white-space:pre-wrap'>{html.escape(notes[:6000])}</pre>"
                      if notes else ""))
        v.addWidget(tb)
        bb = QDialogButtonBox()
        install = bb.addButton("Install now", QDialogButtonBox.AcceptRole)
        later = bb.addButton("Later", QDialogButtonBox.RejectRole)
        later.clicked.connect(dlg.reject)
        v.addWidget(bb)

        def finish(text, restart):
            tb.append("\n" + text)
            later.setText("Later" if restart else "Close")
            later.setEnabled(True)
            if restart:
                install.setText("Restart demo")
                install.setEnabled(True)
                install.clicked.disconnect()
                install.clicked.connect(self.restart)

        def follow():
            st = updater.status() or {}
            tb.setPlainText("\n".join(st.get("lines", [])[-40:]))
            tb.verticalScrollBar().setValue(tb.verticalScrollBar().maximum())
            state = st.get("state")
            if state == "running":
                QTimer.singleShot(500, follow)
            elif state == "done":
                self.upd = None
                self.upd_btn.hide()
                if under_service():  # the update unit restarts the service, and this process with it
                    tb.append("\nUpdate installed. The demo is restarting...")
                else:
                    finish("Update installed.", True)
            else:
                finish(st.get("message") or "The update failed.", False)

        def go():
            install.setEnabled(False)
            later.setEnabled(False)
            tb.setPlainText("Starting the update...")
            try:
                updater.start_install([u["package"] for u in ups])
            except Exception as e:  # noqa: BLE001
                tb.setPlainText(f"Couldn't start the update: {e}")
                later.setText("Close")
                later.setEnabled(True)
                return
            QTimer.singleShot(500, follow)

        install.clicked.connect(go)
        dlg.resize(int(self.width() * 0.5), int(self.height() * 0.6))
        dlg.exec()

    def restart(self):
        """Start the demo again in this process with the same arguments (new code, model, videos)."""
        print("restarting after update", flush=True)
        d = self.demo
        if getattr(d, "pipe", None) is not None:
            d.pipe.set_state(Gst.State.NULL)
            d.pipe = None
        d.stop_metrics()
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    def update_stats(self):
        d = self.demo
        with d.lock:
            dets, times = list(d.dets), list(d.inf_times)
        fps = (len(times) - 1) / (times[-1] - times[0]) if len(times) > 2 and not d.paused else 0.0
        dfps = d.display_fps() or 0.0  # the display sink's own count of rendered frames
        nw = sum(x[5] == 1 for x in dets)
        self.vals["weeds"].setText(str(nw))
        self.vals["beets"].setText(str(len(dets) - nw))
        self.vals["fps"].setText(f"{fps:.1f} FPS")
        self.vals["infer"].setText(f"{d.inf_ms:.1f} ms")
        self.vals["npu"].setText("--" if d.npu_util is None else f"{d.npu_util:.0f} %")
        self.vals["temp"].setText("--" if d.npu_temp is None else f"{d.npu_temp:.0f} °C")
        self.vals["pre"].setText(f"{d.pre_ms:.1f} ms")
        self.vals["post"].setText(f"{d.dec_ms:.1f} ms")
        self.vals["disp"].setText("off (headless)" if d.headless else f"{dfps:.0f} fps")
        # camera: capture timestamp -> aim point ready; file: frame decoded -> aim point ready
        live = sources.is_camera(getattr(d, "source", ""))
        self.keys["lag"].setText("Capture → aim" if live else "Frame → aim")
        L = d.lag
        if L and not d.paused:
            m = L["mean"]
            self.vals["lag"].setText(f"{m[5]:.0f} ms" if live else f"{m[5] - m[0]:.0f} ms")
        else:
            self.vals["lag"].setText("--")
        self.vals["zoom"].setText("fit" if getattr(d, "zoom", None) is None else f"{d.zoom:g}×")
        self.vals["model"].setText(f"{d.in_w}×{d.in_h} int8")
        self.clip.setText(getattr(d, "name", ""))
        src = getattr(d, "source", "")
        if sources.is_camera(src):
            c = sources.parse_camera(src)
            self.vals["type"].setText("Live camera")
            rate = "" if c["kind"] == "libcamera" else f" @ {c['fps']}"  # ISP rate isn't reported
            ow, oh = sources.output_size(c)  # MIPI: 1080p from the ISP, scaled on the G2D
            frm = "" if (ow, oh) == (c["width"], c["height"]) else f" (from {c['width']}\u00d7{c['height']})"
            self.vals["res"].setText(f"{ow}\u00d7{oh}{rate}{frm}")
        else:
            self.vals["type"].setText("Video file" if src else "--")
            self.vals["res"].setText(f"{d.frame_wh[0]}\u00d7{d.frame_wh[1]}" if d.frame_wh else "--")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--model", required=True)
    ap.add_argument("--ioparams", required=True)
    ap.add_argument("--weed-conf", type=float, default=0.55)
    ap.add_argument("--beet-conf", type=float, default=0.55)
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--streams", type=int, default=2)
    ap.add_argument("--scales", default=os.path.join(HERE, "video_scales.json"))
    ap.add_argument("--windowed", action="store_true", help="don't go full screen")
    ap.add_argument("--screenshot", help="save the window to this PNG after --shot-after seconds (remote checks)")
    ap.add_argument("--shot-after", type=float, default=10.0)
    ap.add_argument("--report-every", type=float, default=0, help="print stats + capture->aim timing every N seconds")
    ap.add_argument("--headless", action="store_true", help="start with the video display off (Headless button)")
    a = ap.parse_args()
    a.out_dir = None
    a.display_sink = "imxvideoconvert_g2d ! waylandsink name=ws sync=true"
    Gst.init(None)
    # only the video panel may get its own wl_surface: native siblings (Qt's default) produced 8 small
    # shm sub-surfaces, and Weston's G2D renderer on this image segfaults on one of them
    QApplication.setAttribute(Qt.AA_DontCreateNativeWidgetSiblings)
    app = QApplication(sys.argv[:1])
    demo = QtDemo(a, app)
    win = Window(demo)
    if a.windowed:
        win.resize(1600, 900)
        win.show()
    else:
        win.showFullScreen()
    if a.screenshot:
        def shot():  # Qt part only: the video surface belongs to waylandsink
            print("screenshot", win.grab().save(a.screenshot), flush=True)

        QTimer.singleShot(int(a.shot_after * 1000), shot)
    if a.report_every:
        rep = QTimer(app, interval=int(a.report_every * 1000), timeout=demo.report)
        rep.start()
    demo.run()


if __name__ == "__main__":
    main()
