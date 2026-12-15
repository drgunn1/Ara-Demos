#!/usr/bin/env python3
"""Future Depth: Qt front end for the DINOv3 monocular-depth demo on i.MX95 + NXP Ara240.

The engine is depth_engine.DepthEngine. The camera picture and the coloured depth map are drawn
by two waylandsinks straight into two native child surfaces of this Qt window (no video frame
passes through Qt), as in Future Beets. Qt draws the header, the colour scale, statistics,
buttons and the info page.

Source: a live camera (USB UVC or MIPI, found automatically and on hot-plug), the clips given
on the command line, or "Browse..." for any video file.
Controls: buttons, or keys Space/P (pause), R (range), C (colours), H (headless), I (info), Esc/Q (close).
Updates: with the ara-demos-update package, as Future Beets (ARA_DEMOS_UPDATE_CHECK=0 turns it off).

  python3 future_depth_qt.py --model model/model.dvm --ioparams ioparams.json --loop [clips...]
"""
import argparse
import html
import os
import signal
import subprocess
import sys
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "wayland")
os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/0")
os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")

import ctypes  # noqa: E402

import shiboken6  # noqa: E402
from PySide6.QtCore import QByteArray, QPoint, QPointF, QRectF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QColor, QCursor, QFont, QKeySequence, QLinearGradient, QPainter, QPen, QPixmap, QPolygonF, QShortcut,
)
from PySide6.QtSvgWidgets import QSvgWidget  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QSizePolicy, QTextBrowser, QVBoxLayout, QWidget,
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import depth_engine  # noqa: E402
import sources  # noqa: E402
from depth_engine import GLib, Gst  # noqa: E402

try:
    import ara_demos_update as updater  # noqa: E402
except ImportError:
    updater = None

HERE = os.path.dirname(os.path.abspath(__file__))
LOGO = os.path.join(HERE, "assets", "future_electronics_logo.svg")
PKG = "future-depth"
TITLE = "Future Depth"
GREEN, DARK_GREEN = "#00ab67", "#008348"

INFO_HTML = f"""
<h2 style="color:{DARK_GREEN}">{TITLE}</h2>
<p>One ordinary camera, no stereo, no laser, no time-of-flight sensor: a neural network on the
<b>NXP Ara240 DNPU</b>, attached to an <b>NXP i.MX95</b> over PCIe, estimates how far away
every part of the picture is, from a single image.</p>

<h3>What you see</h3>
<ul>
<li><b>Left</b>: the camera (or video), cut to 16:9 exactly as the network sees it.</li>
<li><b>Right</b>: the estimated depth. Near is bright, far is dark; the scale under it gives the
distances in metres. <b>Range</b> switches between <i>Auto</i> (fits the scene) and fixed ranges.</li>
<li><b>Centre distance</b> in the panel: the estimated distance at the middle of the picture.</li>
</ul>

<h3>The model</h3>
<ul>
<li><b>Meta DINOv3 ViT-B/16</b>, a vision foundation model pretrained without labels on 1.7 billion
images, used as it is (frozen). Its features already know the shape of the scene.</li>
<li>A small <b>DPT depth head</b> (Ranftl et al.) on four of its layers, trained by Future Electronics
on <b>NYU Depth v2</b> (indoor rooms, Kinect depth). Distances are in metres, for indoor scenes
up to about 10 m.</li>
<li>Backbone and head compiled together with the Ara SDK to <b>int8</b>: 512&times;288 input,
576 image tokens through 12 transformer layers, every frame.</li>
</ul>

<h3>The pipeline on the i.MX95</h3>
<p>Camera or H.264 decode on the VPU &rarr; scale and colour convert on the G2D &rarr; int8 quantise
(Cortex-A55, one table lookup) &rarr; <b>Ara240</b> &rarr; colour the depth map (one table lookup)
&rarr; this window.</p>

<h3>Limits</h3>
<p>Monocular depth is learned, not measured: the network judges distance from what things look like.
It was trained on indoor rooms with one camera (Kinect), so it is best indoors at 0.5&ndash;10 m;
outdoor scenes, close-ups and unusual lenses give only relative depth (which parts are nearer).</p>

<h3>Statistics panel</h3>
<ul>
<li><b>Inference rate</b>: frames per second through the Ara240; <b>Inference time</b>: one call,
including the PCIe transfers.</li>
<li><b>NPU utilisation / temperature</b>: from NXP's ara2-metrics tool.</li>
<li><b>Pre-process / Post-process</b>: A55 time to prepare a frame / colour its depth map.</li>
<li><b>Capture &rarr; depth</b>: from the camera capturing a frame to its depth map being ready
(for video files, <b>Frame &rarr; depth</b>, from the decoded frame).</li>
</ul>

<h3>Controls</h3>
<p><b>Pause</b> (Space or P) &middot; <b>Range</b> (R) &middot; <b>Colours</b> (C) &middot;
<b>Headless</b> (H) &middot; <b>Info</b> (I) &middot; <b>Close</b> (Esc or Q)</p>

<h3>Licences</h3>
<p>DINOv3 is released by Meta under the DINOv3 License. NYU Depth v2: Silberman et al., ECCV 2012.</p>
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
QLabel#centre {{ color: #ffd60a; font-size: 52px; font-weight: 800; }}
QLabel[class="countkey"] {{ color: #a9b3b8; font-size: 18px; }}
QLabel[class="viewtitle"] {{ color: #d0d6d9; font-size: 19px; font-weight: 700; }}
QLabel#clip {{ color: #d0d6d9; font-size: 15px; }}
QPushButton {{ background: #2b3236; color: white; font-size: 22px; font-weight: 600;
               border: 2px solid #3a4348; border-radius: 10px; padding: 14px 20px; min-width: 150px; }}
QPushButton:hover {{ border-color: {GREEN}; }}
QPushButton:pressed {{ background: {DARK_GREEN}; }}
QPushButton:checked {{ background: {DARK_GREEN}; border-color: {GREEN}; }}
QPushButton#close {{ background: #5a1f1c; border-color: #7a2a25; }}
QPushButton#close:hover {{ border-color: #ff4d42; }}
QPushButton#update {{ background: {GREEN}; border-color: {DARK_GREEN}; font-size: 17px; padding: 8px 10px;
                      min-width: 0px; }}
"""


class WaylandEmbed:
    """wl_display / wl_surface of Qt windows (Qt's Wayland plugin), handed to waylandsink."""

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

    def attach(self, sink, widget):
        ctx = self.ctx_new(self.display)
        self.set_ctx(self.capsule(sink.__gpointer__, None), ctx)
        self.unref(ctx)
        # the top-level window's surface: waylandsink makes its own sub-surfaces under it, placed at
        # the view's rectangle. (Native child widgets for the views worked too, but Qt paints those as
        # small shared-memory sub-surfaces, and Weston's G2D renderer on this image crashed in a
        # memcpy on them now and then: at start-up and when headless was switched.)
        wh = widget.window().windowHandle()
        key = QByteArray(b"surface")
        surf = self.res_win(self.ni, shiboken6.getCppPointer(key)[0], shiboken6.getCppPointer(wh)[0]) if wh else None
        if not surf:
            raise RuntimeError("window has no Wayland surface yet")
        sink.set_window_handle(surf)
        widget.place()


class VideoHost(QWidget):
    """The place in the window where one waylandsink draws (on the window's own surface)."""

    def __init__(self, demo, which, message):
        super().__init__()
        self.demo, self.which, self.message = demo, which, message
        self.setFixedSize(640, 360)  # Window.size_views() sets the real 16:9 size from the window width
        self.setStyleSheet("background:#0c0e0f;")
        self.setAttribute(Qt.WA_StyledBackground)

    def place(self):
        """Put the video at this widget's position in the window."""
        sink = getattr(self.demo, self.which)
        if sink is not None:
            pos = self.mapTo(self.window(), QPoint(0, 0))
            sink.set_render_rectangle(pos.x(), pos.y(), self.width(), self.height())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.place()

    def moveEvent(self, e):
        super().moveEvent(e)
        self.place()

    def paintEvent(self, e):
        super().paintEvent(e)
        if not self.demo.headless:
            return
        p = QPainter(self)
        f = QFont()
        f.setPixelSize(30)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor(GREEN))
        p.drawText(self.rect(), Qt.AlignCenter, self.message)
        p.end()


class ColourScale(QWidget):
    """Colour bar under the depth view: the current colour table with its range in metres."""

    def __init__(self, demo):
        super().__init__()
        self.demo = demo
        self.setFixedHeight(54)

    def paintEvent(self, e):
        d = self.demo
        table = getattr(d, "table", None)
        if table is None or d.lo is None:
            return
        p = QPainter(self)
        r = QRectF(0, 4, self.width(), 18)
        # the table maps q -> colour; draw it by distance: lo (left, near) .. hi (right, far)
        grad = QLinearGradient(r.topLeft(), r.topRight())
        lo, hi = d.lo, d.hi
        q_m = d.q_to_m
        for k in range(17):
            m = lo + (hi - lo) * k / 16
            i = int(abs(q_m - m).argmin())
            b, g, rr = (int(v) for v in table[i])
            grad.setColorAt(k / 16, QColor(rr, g, b))
        p.fillRect(r, grad)
        f = QFont()
        f.setPixelSize(16)
        p.setFont(f)
        p.setPen(QColor("#d0d6d9"))
        for k in range(6):
            m = lo + (hi - lo) * k / 5
            x = self.width() * k / 5
            al = Qt.AlignLeft if k == 0 else Qt.AlignRight if k == 5 else Qt.AlignHCenter
            p.drawText(QRectF(x - (0 if k == 0 else 120 if k == 5 else 60), 26, 120, 24), al, f"{m:.1f} m")
        p.end()


class QtDepth(depth_engine.DepthEngine):
    def __init__(self, a, app):
        super().__init__(a)
        self.app = app
        self.loop = app
        self.wl = WaylandEmbed()
        self.cam_view = VideoHost(self, "cam_sink", "HEADLESS: camera view off")
        self.depth_view = VideoHost(self, "depth_sink", "HEADLESS: depth view off")

    def display_tails(self):
        return ("imxvideoconvert_g2d ! waylandsink name=ws_cam sync=true",
                "waylandsink name=ws_depth sync=false")

    def build(self, path):
        p = super().build(path)
        for sink, view in ((self.cam_sink, self.cam_view), (self.depth_sink, self.depth_view)):
            if sink is not None:
                self.wl.attach(sink, view)
        return p

    def toggle_headless(self, *_):
        super().toggle_headless()
        self.cam_view.update()
        self.depth_view.update()
        self.ui_sync()
        return False

    def toggle_pause(self, *_):
        super().toggle_pause()
        self.ui_sync()
        return False

    def next_range(self, *_):
        super().next_range()
        self.ui_sync()
        return False

    def next_cmap(self, *_):
        super().next_cmap()
        self.ui_sync()
        return False

    def close_now(self, *_):
        print("closing", flush=True)
        self.stop()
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
            self.btn_range.setText(f"↔  Range: {self.range_text()}")
            self.btn_cmap.setText(f"◐  {depth_engine.COLORMAPS[self.cmap][0]}")
            self.btn_headless.setChecked(self.headless)
            self.btn_headless.setText("▣  Headless on" if self.headless else "▣  Headless off")
            self.paused_label.setVisible(self.paused)

    def run(self):
        self.start_metrics()
        for sig in (signal.SIGINT, signal.SIGTERM):
            _signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: self.close_now() or False)
        QTimer.singleShot(300, self.first)
        self.app.exec()
        print(f"total inferences: {self.total_inf}", flush=True)


def edge_safe_cursor():
    """An arrow pointer whose hotspot is its tip, the image's top-left pixel (as in Future Beets). With
    Qt's themed cursor (hotspot inside the image) on this Weston 15 image, the pointer on the right or
    bottom edge of the screen made Weston and Qt trade wl_surface enter/leave events for the cursor
    surface without end: Weston at 100% CPU and the app frozen. With the hotspot at (0, 0) that does
    not happen at any edge."""
    pm = QPixmap(24, 24)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor("black"), 1.2))
    p.setBrush(QColor("white"))
    p.drawPolygon(QPolygonF([QPointF(*xy) for xy in
                             ((0.6, 0.6), (0.6, 17), (4.6, 13.2), (7.6, 20), (10.4, 18.8), (7.6, 12.2), (13, 12.2))]))
    p.end()
    return QCursor(pm, 0, 0)


def _signal_add(prio, sig, fn):  # GLib.unix_signal_add is deprecated in newer PyGObject
    try:
        from gi.repository import GLibUnix

        return GLibUnix.signal_add(prio, sig, fn)
    except ImportError:
        return GLib.unix_signal_add(prio, sig, fn)


def installed_version(pkg=PKG):
    r = subprocess.run(["dpkg-query", "-W", "-f", "${Version}", pkg], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def size_text(n):
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{max(1, round(n / 1e3))} kB"


def under_service():
    try:
        with open("/proc/self/cgroup") as f:
            return f"{PKG}.service" in f.read()
    except OSError:
        return False


class Window(QWidget):
    def __init__(self, demo):
        super().__init__()
        self.demo = demo
        self.setObjectName("root")
        self.setWindowTitle(TITLE)
        self.setStyleSheet(STYLE)

        header = QFrame(objectName="header")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(24, 10, 24, 10)
        logo = QSvgWidget(LOGO) if os.path.exists(LOGO) else QLabel("FUTURE ELECTRONICS")
        logo.setFixedSize(266 * 90 // 93, 90)
        hl.addWidget(logo)
        tb = QVBoxLayout()
        tb.addWidget(QLabel(TITLE, objectName="title", alignment=Qt.AlignCenter))
        tb.addWidget(QLabel("Depth from a single camera with Meta DINOv3  ·  NXP i.MX95 + NXP Ara240 DNPU",
                            objectName="subtitle", alignment=Qt.AlignCenter))
        hl.addLayout(tb, 1)
        right = QWidget()
        right.setFixedWidth(logo.width())
        rl = QHBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        self.upd_btn = QPushButton("⬆  Update available", objectName="update")
        self.upd_btn.clicked.connect(lambda: self.show_update())
        self.upd_btn.hide()
        rl.addWidget(self.upd_btn)
        hl.addWidget(right)

        # statistics panel
        panel = QFrame(objectName="panel")
        panel.setFixedWidth(360)
        g = QGridLayout(panel)
        g.setContentsMargins(22, 14, 22, 18)
        g.setVerticalSpacing(6)
        self.vals, self.keys = {}, {}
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
            self.vals[key], self.keys[key] = v, k
            row += 1

        section("DEPTH")
        self.vals["centre"] = QLabel("--", objectName="centre", alignment=Qt.AlignCenter)
        g.addWidget(self.vals["centre"], row, 0, 1, 2)
        row += 1
        lab = QLabel("centre distance", alignment=Qt.AlignCenter)
        lab.setProperty("class", "countkey")
        g.addWidget(lab, row, 0, 1, 2)
        row += 1
        stat("near", "Nearest")
        section("KINARA ARA240 DNPU")
        stat("fps", "Inference rate")
        stat("infer", "Inference time")
        stat("npu", "NPU utilisation")
        stat("temp", "NPU temperature")
        section("NXP i.MX95 HOST")
        stat("pre", "Pre-process")
        stat("post", "Post-process")
        stat("disp", "Display rate")
        stat("lag", "Capture → depth")
        section("VIDEO")
        stat("type", "Source")
        stat("res", "Resolution")
        stat("usb", "USB link")
        stat("model", "Model input")
        self.clip = QLabel("", objectName="clip", wordWrap=True)
        g.addWidget(self.clip, row, 0, 1, 2)
        row += 1
        g.setRowStretch(row, 1)

        # the two views, side by side, each 16:9 with a title; the colour scale under the depth view
        views = QGridLayout()
        views.setSpacing(12)
        for col, (text, view) in enumerate((("Camera", demo.cam_view),
                                            ("Depth  ·  DINOv3 ViT-B/16 on the Ara240", demo.depth_view))):
            t = QLabel(text)
            t.setProperty("class", "viewtitle")
            views.addWidget(t, 0, col)
            views.addWidget(view, 1, col)
        self.scale = ColourScale(demo)
        views.addWidget(self.scale, 2, 1)
        views.setRowStretch(3, 1)

        mid = QHBoxLayout()
        mid.setContentsMargins(16, 16, 16, 8)
        mid.setSpacing(16)
        mid.addLayout(views, 1)
        mid.addWidget(panel)

        bl = QHBoxLayout()
        bl.setContentsMargins(16, 8, 16, 16)
        bl.setSpacing(14)
        demo.btn_pause = QPushButton(clicked=demo.toggle_pause)
        demo.btn_range = QPushButton(clicked=demo.next_range)
        demo.btn_cmap = QPushButton(clicked=demo.next_cmap)
        demo.btn_headless = QPushButton(clicked=demo.toggle_headless, checkable=True)
        info = QPushButton("ℹ  Info", clicked=self.show_info)
        close = QPushButton("✕  Close", clicked=demo.close_now, objectName="close")
        for b in (demo.btn_pause, demo.btn_range, demo.btn_cmap, demo.btn_headless, info):
            bl.addWidget(b)
        demo.paused_label = QLabel("PAUSED")
        demo.paused_label.setStyleSheet("color:#ffd60a; font-size:28px; font-weight:800; padding-left:12px;")
        sp = demo.paused_label.sizePolicy()
        sp.setRetainSizeWhenHidden(True)  # a fullscreen window must never grow (Weston disconnects it)
        demo.paused_label.setSizePolicy(sp)
        bl.addWidget(demo.paused_label)
        bl.addStretch(1)
        src_lab = QLabel("Source")
        src_lab.setStyleSheet("color:#a9b3b8; font-size:20px; font-weight:600;")
        bl.addWidget(src_lab)
        self.src = QComboBox()
        self.src.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.src.setMinimumContentsLength(12)
        self.src.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.src.setStyleSheet(
            "QComboBox{background:#2b3236; color:white; font-size:19px; border:2px solid #3a4348; border-radius:10px;"
            " padding:12px 16px;} QComboBox:hover{border-color:%s;}"
            " QComboBox QAbstractItemView{background:#2b3236; color:white; font-size:19px;"
            " selection-background-color:%s;}" % (GREEN, DARK_GREEN))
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

        for keys, fn in ((("Space", "P"), demo.toggle_pause), (("R",), demo.next_range), (("C",), demo.next_cmap),
                         (("H",), demo.toggle_headless), (("I",), self.show_info), (("Escape", "Q"), demo.close_now)):
            for k in keys:
                QShortcut(QKeySequence(k), self, activated=fn)

        self.timer = QTimer(self, interval=250, timeout=self.update_stats)
        self.timer.start()

        self.upd = None
        self.upd_announced = None
        self.upd_manual = self.upd_checking = False
        if updater is not None and os.environ.get("ARA_DEMOS_UPDATE_CHECK", "1") != "0":
            QTimer.singleShot(30_000, self.check_updates)
            self.upd_timer = QTimer(self, interval=6 * 3600_000, timeout=self.check_updates)
            self.upd_timer.start()

        self.files = sorted(demo.files)
        self.extra_files, self.cameras = [], []
        self.src.activated.connect(self.on_source)
        self.watch_cameras()
        self.fill_sources()
        # start with a camera when there is one (the point of the demo), else the clips: the one
        # named by --camera, else an uncompressed one (no CPU JPEG decode), else the first
        want = (demo.a.camera or "").lower()
        cams = sorted(self.cameras, key=lambda c: (want not in sources.describe(c).lower() if want else False,
                                                   sources.parse_camera(c)["kind"] == "jpeg"))
        first = ("camera", cams[0]) if cams else ("all",) if self.files else None
        demo.first = (lambda: self.play(first)) if first else (lambda: None)

    PANEL_W, MARGINS = 360, 16 * 3 + 12  # stats panel; outer margins + spacing between views and panel

    def size_views(self):
        """Both views 16:9, as wide as the window allows (fixed sizes: a fullscreen Wayland window
        must never ask to grow)."""
        w = max(320, (self.width() - self.PANEL_W - self.MARGINS - 12) // 2) // 16 * 16
        h = w * 9 // 16
        if (w, h) != (self.demo.cam_view.width(), self.demo.cam_view.height()):
            for v in (self.demo.cam_view, self.demo.depth_view):
                v.setFixedSize(w, h)
            self.scale.setFixedWidth(w)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.size_views()
        QTimer.singleShot(0, self.place_views)  # after the layout has moved them

    def place_views(self):
        for v in (self.demo.cam_view, self.demo.depth_view):
            v.place()

    # ---------------- video source ----------------
    def fill_sources(self, select=None):
        cur = select or self.src.currentData()
        self.cameras = sources.list_cameras(self.monitor)
        self.src.blockSignals(True)
        self.src.clear()
        if self.cameras:
            for c in self.cameras:
                self.src.addItem(f"\U0001F4F7  {sources.describe(c)}", ("camera", c))
        else:
            self.src.addItem("\U0001F4F7  No camera found (plug one in)", ("none",))
        if self.files:
            self.src.insertSeparator(self.src.count())
            self.src.addItem(f"▶  All clips ({len(self.files)}), in turn", ("all",))
        for f in self.files + self.extra_files:
            self.src.addItem(f"     {sources.describe(f)}", ("file", f))
        self.src.insertSeparator(self.src.count())
        self.src.addItem("\U0001F4C2  Browse for a video file…", ("browse",))
        self.src.addItem("↻  Rescan cameras", ("rescan",))
        i = self.index_of(cur) if cur else -1
        if i < 0 and cur and cur[0] == "camera":
            i = next((k for k in range(self.src.count()) if (self.src.itemData(k) or ("",))[0] == "camera"), -1)
        self.src.setCurrentIndex(max(i, 0))
        self.current = self.src.currentData()
        self.src.blockSignals(False)

    def index_of(self, data):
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
            start = os.path.dirname(self.files[0]) if self.files else os.path.expanduser("~")
            path, _ = QFileDialog.getOpenFileName(
                self, "Choose a video", start,
                "Video files (*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.h264);;All files (*)",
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
            d.play_sources(self.files)
        else:
            d.play_sources([data[1]])
        print(f"source: {d.name}", flush=True)
        d.ui_sync()

    def watch_cameras(self):
        self.monitor = sources.camera_monitor()
        self.rescan = QTimer(self, singleShot=True, interval=1500,
                             timeout=lambda: self.fill_sources(select=self.current))
        bus = self.monitor.get_bus()

        def on_msg(_bus, msg):
            if msg.type in (Gst.MessageType.DEVICE_ADDED, Gst.MessageType.DEVICE_REMOVED) and self.ready:
                self.rescan.start()
            return True

        self.ready = False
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

    # ---------------- updates (ara_demos_update), as Future Beets ----------------
    def check_updates(self, manual=False):
        if updater is None or self.upd_checking or updater.running():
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
        if res.get("error"):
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
        if manual or key != self.upd_announced:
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
                if under_service():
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
        print("restarting after update", flush=True)
        self.demo.stop()
        self.demo.stop_metrics()
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    # ---------------- statistics ----------------
    def show_usb(self, link):
        v = self.vals["usb"]
        if not link:
            v.setText("--")
            v.setStyleSheet("")
            v.setToolTip("")
            return
        text, ok = sources.usb_text(link)
        v.setText(text if ok else f"⚠ {text}")
        v.setStyleSheet("" if ok else "color:#ffb000;")
        v.setToolTip("" if ok else
                     f"This USB {link[1]:g} camera is running at USB 2 speed, so uncompressed video is limited "
                     "(e.g. 15 fps instead of 30). Use a USB 3 cable and port; at the board's USB-C port, try "
                     "the plug the other way round. Then pick the camera again (Rescan).")
        if not ok:
            self.clip.setText(f"{self.clip.text()}\n⚠ Camera on USB 2: use a USB 3 cable, or flip the USB-C plug at the board")

    def update_stats(self):
        d = self.demo
        live = sources.is_camera(getattr(d, "source", ""))
        self.vals["centre"].setText("--" if d.centre_m is None else f"{d.centre_m:.2f} m")
        self.vals["near"].setText("--" if d.near_m is None else f"{d.near_m:.2f} m")
        self.vals["fps"].setText(f"{d.fps():.1f} FPS")
        self.vals["infer"].setText(f"{d.inf_ms:.1f} ms")
        self.vals["npu"].setText("--" if d.npu_util is None else f"{d.npu_util:.0f} %")
        self.vals["temp"].setText("--" if d.npu_temp is None else f"{d.npu_temp:.0f} °C")
        self.vals["pre"].setText(f"{d.pre_ms:.1f} ms")
        self.vals["post"].setText(f"{d.post_ms:.1f} ms")
        dfps = d.display_fps()
        self.vals["disp"].setText("off (headless)" if d.headless else "--" if dfps is None else f"{dfps:.0f} fps")
        self.keys["lag"].setText("Capture → depth" if live else "Frame → depth")
        lag = d.lag["mean"] if d.lag and not d.paused else None
        self.vals["lag"].setText(f"{(lag[5] if live else lag[5] - lag[0]):.0f} ms" if lag else "--")
        self.vals["model"].setText(f"{d.in_w}×{d.in_h} int8")
        self.clip.setText(getattr(d, "name", ""))
        src = getattr(d, "source", "")
        if sources.is_camera(src):
            c = sources.parse_camera(src)
            ow, oh = sources.output_size(c)
            self.vals["type"].setText("Live camera")
            self.vals["res"].setText(f"{ow}×{oh}" + ("" if c["kind"] == "libcamera" else f" @ {c['fps']}"))
            self.show_usb(getattr(d, "usb", None))
        else:
            self.show_usb(None)
            self.vals["type"].setText("Video file" if src else "--")
            self.vals["res"].setText(f"{d.frame_wh[0]}×{d.frame_wh[1]}" if d.frame_wh else "--")
        self.scale.update()


def main():
    ap = argparse.ArgumentParser()
    depth_engine.add_args(ap)
    ap.add_argument("--windowed", action="store_true", help="don't go full screen")
    ap.add_argument("--camera", default=os.environ.get("FUTURE_DEPTH_CAMERA", "BRIO"),
                    help="start with the camera whose name contains this (default BRIO; else an uncompressed one)")
    ap.add_argument("--screenshot", help="save the Qt part of the window to this PNG after --shot-after s")
    ap.add_argument("--shot-after", type=float, default=10.0)
    a = ap.parse_args()
    Gst.init(None)
    # only the two video views get their own wl_surface: native siblings (Qt's default) make several
    # small shm sub-surfaces, and Weston's G2D renderer on this image segfaults on one of them
    QApplication.setAttribute(Qt.AA_DontCreateNativeWidgetSiblings)
    app = QApplication(sys.argv[:1])
    app.setOverrideCursor(edge_safe_cursor())  # every window, dialog and drop-down list
    demo = QtDepth(a, app)
    win = Window(demo)
    if a.windowed:
        win.resize(1600, 900)
        win.show()
    else:
        win.showFullScreen()
    if a.screenshot:
        QTimer.singleShot(int(a.shot_after * 1000), lambda: print("screenshot", win.grab().save(a.screenshot), flush=True))
    if a.report_every:
        QTimer(app, interval=int(a.report_every * 1000), timeout=demo.report).start()
    demo.run()


if __name__ == "__main__":
    main()
