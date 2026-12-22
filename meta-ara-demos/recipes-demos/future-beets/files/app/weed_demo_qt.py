#!/usr/bin/env python3
"""Future Beets the Weeds: Qt front end for the i.MX95 + Ara240 weed / sugar beet demo.

The GStreamer / Ara240 engine is weed_demo.Demo (VPU decode -> G2D -> int8 -> 2x tensor_filter(ara2)
-> decode on the A55). The video and its detection boxes (gdkpixbufoverlay) are drawn by waylandsink
straight into a native child surface of this Qt window, so no video frame passes through Python
or Qt (PySide6 holds the GIL while Qt paints, which starved the inference threads when Qt drew the
frames). Qt draws everything else: title, logo, statistics, buttons and the info page.

Videos at once (stats panel, keys 1 / 2 / 4, --clips): 1, 2 side by side or 4 in a 2x2 mosaic, sharing
the Ara240. Source: the drop-down sets what a video plays (with several: the one picked under
"Source list sets", or Tab): all clips, one clip, a live camera (V4L2: USB UVC, or MIPI through
libcamera and the ISP; best mode near 1024x576 at >= 25 fps, found automatically and on hot-plug)
or "Browse..." for any video file. A camera can be in one video at a time. From the command line:
--clips 2 --video 1=camera --video 2=all  (K=all | a file | camera | cameraN).
Controls: buttons, or keys Space/P (play/pause), W (boxes), H (headless), I (info), Esc/Q (close).
Updates: with the ara-demos-update package, the app checks the demos' package feed (30 s after start,
then every 6 hours; ARA_DEMOS_UPDATE_CHECK=0 turns that off), shows "Update available" in the header
and asks before installing. Info > Check for updates checks at once.
Remote:  pkill -USR1 -f "python3 [w]eed_demo_qt"  (pause)    pkill -USR2 -f "python3 [w]eed_demo_qt"  (boxes)

  python3 weed_demo_qt.py --model ara576hwc_u8/model/model.dvm --ioparams ara576hwc_u8/ioparams.json --loop videos576/*.mp4
"""
import argparse
import glob
import html
import json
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
from PySide6.QtCore import QByteArray, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QColor, QCursor, QFont, QKeySequence, QPainter, QPen, QPixmap, QPolygonF, QShortcut,
)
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
MULTI = (2, 4)  # videos at once the Source list offers (side by side, 2x2 mosaic); 1 = normal
MAX_VIDEOS = max(MULTI)
MULTI_NAMES = {2: "side by side", 4: "2×2 mosaic"}
LAYOUT_NAMES = {1: "1", 2: "2  (side by side)", 4: "4  (2×2)"}
TILE_W = 768  # several videos: each video is scaled to this width on the G2D before the boxes are blended

# the models for the i.MX95's Neutron NPU (package future-beets-neutron-model): file, name, what it does
NEUTRON_MODELS = {
    "fast": ("fast_768x448.tflite", "NXP i.MX95 eIQ Neutron NPU, fast model",
             "about 60 inferences/s, about 30 ms frame to aim point"),
    "accurate": ("accurate_1024x576.tflite", "NXP i.MX95 eIQ Neutron NPU, accurate model",
                 "about 34 inferences/s, about 70 ms frame to aim point, finds more of the weeds"),
}
CHOICES = {"ara240": "Ara240", "fast": "Neutron, fast", "accurate": "Neutron, accurate"}  # the panel's Model list


def neutron_path(name):
    """The file of a Neutron model given by name (NEUTRON_MODELS) or as a path."""
    if name in NEUTRON_MODELS:
        return os.path.join(HERE, "neutron576", NEUTRON_MODELS[name][0])
    return name


def ara240_present():
    """An Ara240 on the PCIe bus (vendor 1e58)."""
    for f in glob.glob("/sys/bus/pci/devices/*/vendor"):
        try:
            with open(f) as v:
                if v.read().strip() == "0x1e58":
                    return True
        except OSError:
            pass
    return False


def available(a):
    """The keys of CHOICES that can run on this board."""
    ok = {k for k in NEUTRON_MODELS if os.path.exists(neutron_path(k))} if os.path.exists(weed_demo.NEUTRON_DELEGATE) else set()
    if a.ara_model and os.path.exists(a.ara_model) and ara240_present():
        ok.add("ara240")
    return ok


NEUTRON_HTML = """
<h3>Running on the i.MX95's own NPU</h3>
<p>This run uses the <b>eIQ Neutron NPU</b> inside the i.MX95 instead of the Ara240. Two models can be picked at
start-up, in the panel's Model list or with --neutron-model:</p>
<ul>
<li><b>fast</b>: 768&times;448 input, about 60 inferences a second, about 30 ms from frame to aim point
(PhenoBench validation images at 0.55: sugar beet P 0.96 / R 0.87, weed P 0.86 / R 0.65).</li>
<li><b>accurate</b>: 1024&times;576 input, about 34 inferences a second, about 70 ms
(sugar beet P 0.96 / R 0.89, weed P 0.83 / R 0.72).</li>
</ul>
<p>Both are YOLO11s-pose with ReLU activations and without the attention block, so the whole network runs on
Neutron. They take the G2D's RGB pixels as they are (uint8), were compiled with the <b>eIQ Neutron SDK</b> and
are run by TensorFlow Lite with NXP's Neutron delegate. The notes below describe the Ara240 build.</p>
"""

INFO_HTML = f"""
<h2 style="color:{DARK_GREEN}">{TITLE}</h2>
<p>A camera on a tractor boom looks straight down at a sugar beet field. Every frame goes through
a neural network on the <b>NXP Ara240 DNPU</b>, attached to an <b>NXP i.MX95</b> over PCIe.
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
With one video, two frames are in flight at once, so one frame's PCIe transfer overlaps the next one's compute.</li>
<li>Accuracy on held-out images (on the chip): sugar beet F1 0.92, weed F1 0.68.</li>
</ul>

<h3>The pipeline on the i.MX95</h3>
<p>H.264 decode on the VPU &rarr; scale and colour convert on the G2D &rarr; <b>Ara240</b>
(the RGB pixels go to it as they are) &rarr; box decode and NMS on the A55 &rarr; this Qt window.</p>

<h3>The videos</h3>
<p>The <i>sim-boom-camera</i> clips are real top-down drone photos from PhenoBench's validation set,
which the model never trained on, stitched back together and panned like a moving boom camera.
Clips filmed at an angle, or with a different camera, are outside what the model was trained for.</p>

<h3>Statistics panel</h3>
<ul>
<li><b>CPU utilisation</b>: all six Cortex-A55 cores together, everything running on the board.</li>
<li><b>Frames in flight</b>: frames per video that the NPU has at once. More keep it busier, but each result
comes later. <i>Auto</i> picks the best number for the videos shown; a change starts the videos again.</li>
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

<h3>Several videos at once</h3>
<p><b>Videos at once</b> (in the panel, or keys 1, 2, 4) shows 1 video, 2 side by side or 4 in a 2&times;2
mosaic. Each video plays its own source: pick the video under <b>Source list sets</b> (or press Tab),
then choose clips, a clip or a camera in the Source list. A camera can be in one video at a time:
choosing it for another video moves it there. Each video is a complete pipeline (H.264 decode on the
VPU or a camera, G2D conversion), and all the videos' frames go through the
<b>one Ara240</b>. Each video's inference runs in a process of its own, fed with the video's frames
as DMA buffers (no copies). Here the i.MX95's CPU is the limit, not the Ara240: the videos play at
about 60 fps (cameras at their own rate); each video's boxes are updated about 30 times a second
with two, about 13&ndash;16 with four. Detections and
the inference rate in the panel are totals for the videos; times are averages.</p>

<h3>Controls</h3>
<p><b>Play/Pause</b> (Space or P) &middot; <b>Boxes on/off</b> (W) &middot; <b>Headless</b> (H) &middot; <b>Info</b> (I) &middot; <b>Close</b> (Esc or Q)
&middot; <b>1, 2, 4</b> videos at once &middot; <b>Tab</b> next video for the Source list</p>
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


MAX_FRAMES = 4  # frames in flight per video the panel offers


def auto_frames(n, backend, single):
    """Frames in flight per video for n videos at once. Measured on the Ara240, display on: with two
    videos a second frame adds 13% inferences/s but frame -> aim goes from 40 to 71 ms; with four both
    get worse (the CPU is the limit)."""
    return single if n == 1 else 1


class CpuMeter:
    """Utilisation of the whole CPU (all cores, every process) from /proc/stat, about once a second."""

    def __init__(self):
        self.t, self.last, self.pct = 0.0, None, None

    def read(self):
        now = time.monotonic()
        if now - self.t >= 1.0:
            with open("/proc/stat") as f:
                v = [int(x) for x in f.readline().split()[1:9]]  # guest time is already in user time
            total, idle = sum(v), v[3] + v[4]
            if self.last and total > self.last[0]:
                self.pct = 100 * (1 - (idle - self.last[1]) / (total - self.last[0]))
            self.t, self.last = now, (total, idle)
        return self.pct


class RemoteInference:
    """A video's inference in its own process (infer_worker.py), for the mosaic: four engines in
    this process would share one interpreter lock (see infer_worker.py). The video's pipeline here
    sends its G2D frames through a unixfdsink; the worker sends back detections and statistics,
    which go into the QtDemo as if it had made them itself."""

    def __init__(self, demo, sock, streams):
        self.demo, self.sock, self.streams = demo, sock, streams
        a = demo.a
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "infer_worker.py"), "--model", a.model]
            + (["--ioparams", a.ioparams] if a.ioparams else [])
            + ["--weed-conf", str(a.weed_conf), "--beet-conf", str(a.beet_conf), "--scales", a.scales,
               "--streams", str(streams)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
            preexec_fn=self.worker_init)
        threading.Thread(target=self.reader, daemon=True, name="remote-inference").start()

    NICE = int(os.environ.get("FB_WORKER_NICE", "10"))

    @staticmethod
    def worker_init():
        weed_demo._die_with_parent()
        # the CPU is the limit with four videos: below the app, so the videos keep playing
        # smoothly and inference gets what is left (the NPU is not the limit)
        os.nice(RemoteInference.NICE)

    def source(self, W, H, name):
        """The video's pipeline has been (re)built: connect to its socket."""
        try:
            self.proc.stdin.write(f"src {self.sock} {W} {H} {name}\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError):
            pass

    def reader(self):
        d = self.demo
        for line in self.proc.stdout:
            kind, _, payload = line.partition(" ")
            try:
                obj = json.loads(payload)
            except ValueError:
                continue
            if kind == "R":
                now = time.perf_counter()
                with d.lock:
                    d.dets = [tuple(r) + (1.0,) for r in obj]  # + aim visibility (not sent)
                    d.inf_times = (d.inf_times + [now])[-60:]
                    d.total_inf += 1
                if d.ov is not None:
                    if weed_demo.gstfast.HAVE_FBOV and not d.hud and not d.cropped:
                        d.build_overlay()  # handed to libfbov's C thread
                    else:
                        d.ov_event.set()
            elif kind == "S":
                d.inf_ms, d.pre_ms, d.dec_ms = obj["inf_ms"], obj["pre_ms"], obj["dec_ms"]
                d.lag, d.skipped = obj["lag"], obj["skipped"]

    def close(self):
        try:
            self.proc.stdin.write("quit\n")
            self.proc.stdin.close()
            self.proc.wait(3)
        except Exception:  # noqa: BLE001  (worker already gone, or slow to quit)
            self.proc.kill()
            try:  # close() failed while flushing: close again so the finaliser has nothing to flush
                self.proc.stdin.close()
            except Exception:  # noqa: BLE001
                pass


class QtDemo(weed_demo.Demo):
    """One video: its pipeline and its panel (VideoHost). The app's main QtDemo also drives the
    other videos shown at once (peers): the buttons act on all of them."""

    def __init__(self, a, app, wl=None):
        super().__init__(a)
        self.app = app
        self.loop = app  # Demo calls self.loop.quit()
        self.hud = False  # stats and buttons are in the Qt window; the video only gets the boxes
        self.sink = None
        self.video = VideoHost(self)
        self.wl = wl or WaylandEmbed()
        self.peers = []  # the other mosaic videos while the mosaic runs (main QtDemo only)
        self.first = None  # what run() starts with (default: the play list)
        self.remote = None  # RemoteInference while in the mosaic

    def build(self, path):
        p = super().build(path)  # display tail ends in "waylandsink name=ws" (see main())
        self.sink = p.get_by_name("ws")  # None when headless
        if self.sink is not None:
            self.wl.attach(self.sink, self.video)
        return p

    def stop(self):
        """Stop this video's pipeline (it can be started again with play_sources)."""
        if getattr(self, "pipe", None) is not None:
            self.pipe.set_state(Gst.State.NULL)
            self.pipe = None
        if self.ov is not None:
            weed_demo.gstfast.release_boxes(self.ov)
        self.ov = self.sink = self.disp_sink = None
        with self.lock:
            self.dets, self.lag = [], None
            self.inf_times = []

    def toggle_headless(self, *_):
        super().toggle_headless()  # rebuilds the pipeline with / without the display
        self.video.update()  # waylandsink's surface is gone: repaint the panel (message or background)
        for p in self.peers:
            if p.headless != self.headless:
                p.headless = self.headless
                p.restart_current()
            p.video.update()
        self.ui_sync()
        return False

    # ---- controls ----
    def toggle_pause(self, *_):
        pipe = getattr(self, "pipe", None)
        if pipe is None:
            return False
        self.paused = not self.paused
        for d in [self] + self.peers:
            d.paused = self.paused
            if getattr(d, "pipe", None) is not None:
                d.apply_pause(d.pipe)  # files: PAUSED / PLAYING; live camera: freeze the picture
        print("paused" if self.paused else "resumed", flush=True)
        self.ui_sync()
        return False

    def toggle_boxes(self, *_):
        super().toggle_boxes()  # redraws the paused frame (seek to the same position)
        for p in self.peers:
            p.show_boxes = self.show_boxes
            p.redraw_paused()
        self.ui_sync()
        return False

    def close_now(self, *_):
        """Stop the pipelines while Qt's event loop still runs (waylandsink shares Qt's Wayland
        connection; tearing it down after the loop has ended hung on exit), then quit."""
        print("closing", flush=True)
        for d in self.peers + [self]:
            d.stop()
            d.set_remote(None)
        self.stop_metrics()
        self.app.quit()
        return False

    def start_next(self):
        r = super().start_next()
        if self.remote is not None and getattr(self, "pipe", None) is not None and self.frame_wh:
            self.remote.source(*self.frame_wh, os.path.basename(self.source))
        self.ui_sync()
        return r

    def set_remote(self, sock, streams=1):
        """Inference in a worker process fed through `sock` (None: back in this process)."""
        if self.remote is not None:
            self.remote.close()
            self.remote = None
        self.remote_sock = sock
        if sock:
            self.remote = RemoteInference(self, sock, streams)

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
        QTimer.singleShot(300, self.first or self.start_next)  # after the window has its final size
        self.app.exec()
        print(f"total inferences: {self.total_inf}", flush=True)


def installed_version(pkg="future-beets"):
    r = subprocess.run(["dpkg-query", "-W", "-f", "${Version}", pkg], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def size_text(n):
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{max(1, round(n / 1e3))} kB"


def run_again(argv):
    """Replace this process by a new run of the app. Nothing open may survive into it: the Neutron
    driver holds a lock on /run/lock/neutron.lock, and the new run would wait for it for ever."""
    for fd in map(int, os.listdir("/proc/self/fd")):
        if fd > 2:
            try:
                os.set_inheritable(fd, False)
            except OSError:  # the listing's own descriptor, closed by now
                pass
    sys.stdout.flush()
    os.execv(sys.executable, [sys.executable] + argv)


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
        npu = "NXP i.MX95 eIQ Neutron NPU" if demo.backend == "neutron" else "NXP i.MX95 + Ara240 DNPU"
        sub = QLabel(f"Laser weeding vision  ·  {npu}", objectName="subtitle",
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
        # its contents must not make the window taller than the screen (Weston disconnects a full-screen
        # window that asks for that): with too many lines they get squeezed instead
        panel.setMinimumHeight(600)
        g = QGridLayout(panel)
        g.setContentsMargins(22, 10, 22, 10)
        g.setVerticalSpacing(3)
        g.setColumnStretch(1, 1)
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
        section("NXP eIQ NEUTRON NPU" if demo.backend == "neutron" else "NXP ARA240 DNPU")
        stat("fps", "Inference rate")
        stat("infer", "Inference time")
        if demo.backend == "ara2":  # Neutron has no utilisation / temperature readout here
            stat("npu", "NPU utilisation")
            stat("temp", "NPU temperature")
        self.mbox = QComboBox()  # which NPU and model: a change restarts the app with it
        section("NXP i.MX95 HOST")
        stat("cpu", "CPU utilisation")
        self.cpu = CpuMeter()
        stat("pre", "Pre-process")
        stat("post", "Post-process")
        stat("disp", "Display rate")
        stat("lag", "Capture → aim")
        section("VIDEO")
        # videos at once (1, 2 side by side, 4 in a 2x2 mosaic) and, with several, which of them the
        # Source list sets (numbered left to right, top to bottom). Here, not in the button row:
        # that row is close to the screen width already (see paused_label)
        combo_css = ("QComboBox{background:#2b3236; color:white; font-size:17px; border:2px solid #3a4348;"
                     " border-radius:8px; padding:4px 10px;} QComboBox:hover{border-color:%s;}"
                     " QComboBox QAbstractItemView{background:#2b3236; color:white; font-size:17px;"
                     " selection-background-color:%s;}" % (GREEN, DARK_GREEN))
        self.nbox, self.pbox, self.fbox = QComboBox(), QComboBox(), QComboBox()
        for n in (1,) + MULTI:
            self.nbox.addItem(LAYOUT_NAMES[n], n)
        self.nbox.activated.connect(lambda i: self.set_layout(self.nbox.itemData(i)))
        self.pbox.activated.connect(self.select_panel)
        # frames in flight to the NPU, per video: more keep it busier, but each result comes later
        self.fbox.addItem("Auto", 0)
        for n in range(1, MAX_FRAMES + 1):
            self.fbox.addItem(str(n), n)
        self.fbox.setCurrentIndex(self.fbox.findData(demo.a.frames))
        self.fbox.activated.connect(lambda i: self.set_frames(self.fbox.itemData(i)))
        can = available(demo.a) | {demo.a.choice}
        for k, name in CHOICES.items():
            if k in can:
                self.mbox.addItem(name, k)
        if demo.a.choice not in CHOICES:  # a model file given on the command line
            self.mbox.addItem(os.path.basename(demo.a.choice), demo.a.choice)
        self.mbox.setCurrentIndex(self.mbox.findData(demo.a.choice))
        self.mbox.activated.connect(lambda i: self.set_model(self.mbox.itemData(i)))
        for key, name, box in (("npumodel", "NPU / model", self.mbox), ("layout", "Videos at once", self.nbox), ("panel", "Source list sets", self.pbox),
                               ("frames", "Frames in flight", self.fbox)):
            k = QLabel(name)
            k.setProperty("class", "key")
            box.setStyleSheet(combo_css)
            g.addWidget(k, row, 0)
            g.addWidget(box, row, 1)
            self.keys[key] = k
            row += 1
        self.keys["panel"].hide()
        self.pbox.hide()
        stat("type", "Source")
        stat("res", "Resolution")
        stat("zoom", "Zoom")
        stat("model", "Model input")
        self.clip = QLabel("", objectName="clip", wordWrap=True)
        g.addWidget(self.clip, row, 0, 1, 2)
        row += 1
        g.setRowStretch(row, 1)

        # video area: one panel, two side by side or a 2x2 mosaic (the main video top left). Each panel is
        # its own native surface that its video's waylandsink draws into.
        self.peers = [QtDemo(demo.a, demo.app, demo.wl) for _ in range(MAX_VIDEOS - 1)]
        grid = self.grid = QWidget()
        gl = QGridLayout(grid)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(6)
        gl.addWidget(demo.video, 0, 0)
        for i, p in enumerate(self.peers, 1):
            gl.addWidget(p.video, i // 2, i % 2)
            p.video.hide()

        mid = QHBoxLayout()
        mid.setContentsMargins(16, 16, 16, 8)
        mid.setSpacing(16)
        # two videos side by side get 16:9 panels, centred (see set_layout); one or four fill the area
        gcol = QVBoxLayout()
        gcol.setContentsMargins(0, 0, 0, 0)
        gcol.addStretch(1)
        gcol.addWidget(grid, 100)
        gcol.addStretch(1)
        mid.addLayout(gcol, 1)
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
        self.src.setMinimumContentsLength(8)  # leaves room for the Videos boxes in the 1920 px row
        self.src.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.src.setStyleSheet(
            "QComboBox{background:#2b3236; color:white; font-size:19px; border:2px solid #3a4348; border-radius:10px;"
            " padding:12px 16px;} QComboBox:hover{border-color:%s;}"
            " QComboBox QAbstractItemView{background:#2b3236; color:white; font-size:19px;"
            " selection-background-color:%s;}" % (GREEN, DARK_GREEN))
        self.src.setToolTip("Space / P play-pause    W boxes    H headless    I info    Esc / Q close\n"
                            "1 / 2 / 4 videos at once    Tab next video (what Source sets)")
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
                         (("Escape", "Q"), demo.close_now),
                         (("1",), lambda: self.set_layout(1)), (("2",), lambda: self.set_layout(2)),
                         (("4",), lambda: self.set_layout(4)),
                         (("Tab",), lambda: self.select_panel((self.panel + 1) % self.n_videos))):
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
        self.n_videos = 1  # videos shown at once
        demo.streams = self.frames_in_flight(1)
        self.frames_now = demo.streams  # what the videos run with
        self.show_frames()
        self.panel = 0  # the video the Source list sets
        self.panel_src = [("all",)] * MAX_VIDEOS  # what each video plays (kept when the layout changes)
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
        """Source list choice: what the selected video (self.panel) plays."""
        data = tuple(data)
        self.current = data
        i = self.index_of(data)
        if i >= 0 and i != self.src.currentIndex():
            self.src.blockSignals(True)
            self.src.setCurrentIndex(i)
            self.src.blockSignals(False)
        if data[0] == "camera":  # a camera opens in one pipeline only: it moves to this video
            for k in range(self.n_videos):
                if k != self.panel and self.panel_src[k] == data:
                    self.panel_src[k] = ("all",)
                    self.start_panel(k)
        self.panel_src[self.panel] = data
        self.start_panel(self.panel)
        self.demo.ui_sync()

    def chans(self):
        """The QtDemos shown now: the main one (video 1) and its peers."""
        return [self.demo] + self.demo.peers

    def start_panel(self, k):
        x, src = self.chans()[k], self.panel_src[k]
        label = f"video {k + 1}: " if self.n_videos > 1 else ""
        if src[0] == "all":
            nf = len(self.files)
            print(f"source: {label}all clips", flush=True)
            # several videos: each goes through the clips from a different one
            x.play_sources(self.files[k % nf:] + self.files[:k % nf] if nf else [])
        else:
            print(f"source: {label}{sources.describe(src[1])}", flush=True)
            x.play_sources([src[1]])  # one clip loops (--loop); a camera runs until changed

    def select_panel(self, k):
        """Which video the Source list sets (shows what that video plays)."""
        self.panel = max(0, min(k, self.n_videos - 1))
        if self.pbox.currentIndex() != self.panel:
            self.pbox.setCurrentIndex(self.panel)
        self.current = self.panel_src[self.panel]
        self.src.blockSignals(True)
        self.src.setCurrentIndex(max(self.index_of(self.current), 0))
        self.src.blockSignals(False)
        self.update_stats()

    def frames_in_flight(self, n):
        """Frames in flight per video with n videos: the panel's choice, or the best one (Auto)."""
        return self.fbox.currentData() or auto_frames(n, self.demo.backend, self.demo.a.streams)

    def show_frames(self):
        self.fbox.setItemText(0, f"Auto ({auto_frames(self.n_videos, self.demo.backend, self.demo.a.streams)})")

    def set_frames(self, k):
        """Frames in flight per video (0: Auto). The videos start again with the new number."""
        before = self.frames_now
        self.fbox.setCurrentIndex(self.fbox.findData(k))
        if self.frames_in_flight(self.n_videos) != before:
            self.set_layout(self.n_videos)

    def set_model(self, key):
        """Run on another NPU / model: the app closes as usual and main() starts it again with the
        choice, the same number of videos, frames in flight and headless setting."""
        a = self.demo.a
        if key == a.choice:
            return
        opts = ["--npu", "ara240"] if key == "ara240" else ["--npu", "neutron", "--neutron-model", key]
        opts += ["--clips", str(self.n_videos), "--frames", str(self.fbox.currentData())]
        if self.demo.headless:
            opts.append("--headless")
        for k, src in enumerate(self.panel_src[: self.n_videos]):  # each video keeps its source
            if src[0] == "file":
                opts += ["--video", f"{k + 1}={src[1]}"]
            elif src[0] == "camera" and src[1] in self.cameras:
                opts += ["--video", f"{k + 1}=camera{self.cameras.index(src[1]) + 1}"]
        print(f"switching to {CHOICES.get(key, key)}", flush=True)
        self.demo.restart_with = opts
        self.demo.close_now()

    def set_layout(self, n):
        """1, 2 (side by side) or 4 (2x2 mosaic) videos at once, each playing its own source
        (panel_src: clips, one clip, a camera). With several videos each has its own pipeline
        (VPU decode or camera, G2D, display with overlay) and its own panel; each video's
        inference (int8, Ara240, decode) runs in a worker process of its own (RemoteInference /
        infer_worker.py), fed with its G2D frames through a unixfdsink, and the Ara240 is shared
        by them. The display branch scales each video down to tile size on the G2D before the
        boxes are blended in. One video: inference in this process, as always."""
        if n not in (1,) + MULTI:
            return
        d = self.demo
        old = self.n_videos
        for x in [d] + self.peers:
            x.stop()
        chans = [d] + self.peers[: n - 1]
        for p in self.peers[n - 1:]:  # not shown now: hide, free their workers
            p.set_remote(None)
            p.video.hide()
        for p in chans[1:]:
            p.video.show()
        d.peers = chans[1:]
        # side by side: 16:9 panels. Taller-than-wide panels (~740x860 here) crashed Weston (its G2D
        # renderer, scaling the video into them); one or four videos fill the area as before
        gw = self.grid.width()
        self.grid.setMaximumHeight(round((gw - 6) / 2 * 9 / 16) if n == 2 and gw > 100 else 16777215)
        # cameras of videos no longer shown are free again; a camera may only be in one video
        for k in range(n, MAX_VIDEOS):
            if self.panel_src[k][0] == "camera":
                self.panel_src[k] = ("all",)
        for k, x in enumerate(chans):
            if n == 1:
                x.set_remote(None)  # back to inference in this process
                x.streams = self.frames_in_flight(1)
                x.display_max_w = weed_demo.DISPLAY_MAX_W
            else:
                # workers load the model once and stay while n > 1, unless they need other streams
                streams = self.frames_in_flight(n)
                if x.remote is None or x.remote.streams != streams:
                    x.set_remote(f"/tmp/future-beets-mosaic-{os.getpid()}-{k}.sock", streams)
                x.display_max_w = TILE_W
            x.headless, x.show_boxes, x.paused = d.headless, d.show_boxes, False
        self.n_videos = n
        if self.frames_now != self.frames_in_flight(n):
            self.frames_now = self.frames_in_flight(n)
            print(f"frames in flight: {self.frames_now} per video", flush=True)
        self.show_frames()
        if self.nbox.currentIndex() != self.nbox.findData(n):
            self.nbox.setCurrentIndex(self.nbox.findData(n))
        self.pbox.clear()
        for k in range(n):
            self.pbox.addItem(f"Video {k + 1}", k)
        self.pbox.setVisible(n > 1)
        self.keys["panel"].setVisible(n > 1)
        if old != n:
            print(f"videos: {n}" + (f" ({MULTI_NAMES[n]})" if n > 1 else ""), flush=True)
        self.select_panel(min(self.panel, n - 1))

        def go():  # after the grid has laid the panels out (waylandsink takes their size)
            for k in range(n):
                self.start_panel(k)
            d.ui_sync()

        QTimer.singleShot(300, go)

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
        tb.setHtml((NEUTRON_HTML if d.backend == "neutron" else "") + INFO_HTML)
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
        for x in d.peers + [d]:
            x.stop()
            x.set_remote(None)
        d.stop_metrics()
        run_again(sys.argv)

    def update_stats(self):
        """Statistics of the video, or of the whole mosaic: detections and inference rate are
        totals, times are averages over the videos, display rate is per video."""
        d = self.demo
        chans = [d] + d.peers
        multi = len(chans) > 1
        nw = nb = 0
        fps, dfps, lags = [], [], []
        # capture -> aim needs the camera's timestamps on this process's clock: one camera video only
        # (a worker process has a clock of its own; there it is frame -> aim, as for files)
        live = not multi and sources.is_camera(getattr(d, "source", ""))
        for x in chans:
            with x.lock:
                dets, times = list(x.dets), list(x.inf_times)
            w = sum(k[5] == 1 for k in dets)
            nw, nb = nw + w, nb + len(dets) - w
            fps.append((len(times) - 1) / (times[-1] - times[0]) if len(times) > 2 and not x.paused else 0.0)
            dfps.append(x.display_fps() or 0.0)  # the display sink's own count of rendered frames
            if x.lag and not x.paused:  # camera: capture -> aim point ready; file: decoded frame -> aim
                m = x.lag["mean"]
                lags.append(m[5] if live else m[5] - m[0])
        mean = lambda v: sum(v) / len(v) if v else 0.0
        self.vals["weeds"].setText(str(nw))
        self.vals["beets"].setText(str(nb))
        self.keys["fps"].setText("Inference rate (all)" if multi else "Inference rate")
        self.vals["fps"].setText(f"{sum(fps):.1f} FPS")
        self.vals["infer"].setText(f"{mean([x.inf_ms for x in chans]):.1f} ms")
        if "npu" in self.vals:
            self.vals["npu"].setText("--" if d.npu_util is None else f"{d.npu_util:.0f} %")
            self.vals["temp"].setText("--" if d.npu_temp is None else f"{d.npu_temp:.0f} °C")
        cpu = self.cpu.read()
        self.vals["cpu"].setText("--" if cpu is None else f"{cpu:.0f} %")
        self.vals["pre"].setText(f"{mean([x.pre_ms for x in chans]):.1f} ms")
        self.vals["post"].setText(f"{mean([x.dec_ms for x in chans]):.1f} ms")
        self.keys["disp"].setText("Display rate (each)" if multi else "Display rate")
        self.vals["disp"].setText("off (headless)" if d.headless else f"{mean(dfps):.0f} fps")
        self.keys["lag"].setText("Capture → aim" if live else "Frame → aim")
        self.vals["lag"].setText(f"{mean(lags):.0f} ms" if lags else "--")
        self.vals["zoom"].setText("fit" if getattr(d, "zoom", None) is None else f"{d.zoom:g}×")
        self.vals["model"].setText(f"{d.in_w}×{d.in_h} {'uint8' if d.raw_in else 'int8'}")
        if multi:
            srcs = [getattr(x, "source", "") for x in chans]
            ncam = sum(map(sources.is_camera, srcs))
            parts = [f"{ncam} camera{'s' * (ncam > 1)}" if ncam else "",
                     f"{len(chans) - ncam} file{'s' * (len(chans) - ncam > 1)}" if ncam < len(chans) else ""]
            self.vals["type"].setText(" + ".join(p for p in parts if p))
            sizes = {x.frame_wh for x in chans if x.frame_wh}
            wh = next(iter(sizes)) if len(sizes) == 1 else None
            self.vals["res"].setText(f"{len(chans)} × {wh[0]}×{wh[1]}" if wh else "mixed" if sizes else "--")
            # one line per video; ▸ marks the one the Source list sets
            self.clip.setText("\n".join(
                f"{'▸' if i == self.panel else '  '} {i + 1}  "
                f"{sources.describe(s) if sources.is_camera(s) else getattr(x, 'name', '')}"
                for i, (x, s) in enumerate(zip(chans, srcs))))
            return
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


def edge_safe_cursor():
    """An arrow pointer whose hotspot is its tip, the image's top-left pixel. With Qt's themed cursor
    (hotspot inside the image) on this Weston 15 image, the pointer on the right or bottom edge of the
    screen made Weston and Qt trade wl_surface enter/leave events for the cursor surface without end
    (Qt re-commits the cursor on each, ~11000 a second): Weston at 100% CPU and the app frozen. With
    the hotspot at (0, 0) that does not happen at any edge."""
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


def choose_npu(app, ok):
    """Start-up dialog: which NPU and model. ok: the ones this board can run (available()).
    Returns a key of CHOICES or None (Quit)."""
    dlg = QDialog()
    dlg.setWindowTitle(f"{TITLE}: choose the NPU")
    dlg.setStyleSheet(
        f"QDialog {{ background: #15181a; }}"
        f"QLabel#t {{ color: white; font-size: 30px; font-weight: 800; }}"
        f"QLabel#s {{ color: #a9b3b8; font-size: 18px; }}"
        f"QPushButton {{ background: #2b3236; color: white; font-size: 18px; text-align: left;"
        f"  border: 2px solid #3a4348; border-radius: 10px; padding: 18px 24px; min-width: 520px; }}"
        f"QPushButton:hover, QPushButton:focus {{ border-color: {GREEN}; }}"
        f"QPushButton:pressed {{ background: {DARK_GREEN}; }}"
        f"QPushButton:disabled {{ color: #5f696e; border-color: #2f363a; }}"
        f"QPushButton#quit {{ background: #5a1f1c; border-color: #7a2a25; min-width: 0px; text-align: center;"
        f"  padding: 10px 30px; }}")
    v = QVBoxLayout(dlg)
    v.setContentsMargins(40, 32, 40, 28)
    v.setSpacing(16)
    v.addWidget(QLabel(TITLE, objectName="t"))
    v.addWidget(QLabel("Which NPU should run the weed / sugar beet model?", objectName="s"))
    choice = []

    def option(key, name, text, on):
        b = QPushButton(f"{name}\n{text}" if on else f"{name}\nnot available on this board")
        b.setEnabled(on)
        b.clicked.connect(lambda: (choice.append(key), dlg.accept()))
        v.addWidget(b)
        return b

    buttons = [option("ara240", "NXP Ara240 DNPU (PCIe)", "about 60 inferences/s, about 25 ms frame to aim point", "ara240" in ok)]
    for k, (_, name, text) in NEUTRON_MODELS.items():
        buttons.append(option(k, name, text, k in ok))
    row = QHBoxLayout()
    row.addStretch(1)
    q = QPushButton("Quit", objectName="quit")
    q.clicked.connect(dlg.reject)
    row.addWidget(q)
    v.addLayout(row)
    next((b for b in buttons if b.isEnabled()), q).setFocus()  # Enter picks the first one that can run
    dlg.exec()
    return choice[0] if choice else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--model", required=True, help="Ara240 model (model.dvm), or a Neutron .tflite model")
    ap.add_argument("--ioparams", help="Ara240 model's ioparams.json (not needed for a Neutron .tflite model)")
    ap.add_argument("--neutron-model", default="fast",
                    help="the model for the i.MX95's eIQ Neutron NPU: 'fast' (default), 'accurate' or a .tflite file")
    ap.add_argument("--npu", choices=("ask", "auto", "ara240", "neutron"), default="ask",
                    help="NPU to run the model on; 'ask' (default): a dialog at start-up; 'auto': the Ara240 "
                         "if the board has one, else Neutron")
    ap.add_argument("--neutron", action="store_const", const="neutron", dest="npu", help="same as --npu neutron")
    ap.add_argument("--weed-conf", type=float, default=0.55)
    ap.add_argument("--beet-conf", type=float, default=0.55)
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--streams", type=int, default=2, help="frames in flight with one video when --frames is 0 (Auto)")
    ap.add_argument("--frames", type=int, choices=range(MAX_FRAMES + 1), default=int(os.environ.get("FB_WORKER_STREAMS", 0)),
                    help="frames in flight per video: 1-4, or 0 (default): the best number for the videos shown; "
                         "also in the panel")
    ap.add_argument("--scales", default=os.path.join(HERE, "video_scales.json"))
    ap.add_argument("--windowed", action="store_true", help="don't go full screen")
    ap.add_argument("--screenshot", help="save the window to this PNG after --shot-after seconds (remote checks)")
    ap.add_argument("--shot-after", type=float, default=10.0)
    ap.add_argument("--report-every", type=float, default=0, help="print stats + capture->aim timing every N seconds")
    ap.add_argument("--headless", action="store_true", help="start with the video display off (Headless button)")
    ap.add_argument("--clips", type=int, choices=(1,) + MULTI, default=1,
                    help="videos at once: 1, 2 (side by side) or 4 (2x2 mosaic); also the Videos button")
    ap.add_argument("--quad", action="store_const", const=4, dest="clips", help="same as --clips 4")
    ap.add_argument("--video", action="append", default=[], metavar="K=SOURCE",
                    help="what video K (1-4, left to right, top to bottom) plays: 'all' (all clips, the "
                         "default), a video file, or 'camera' / 'cameraN' (the first / Nth camera found); "
                         "repeat for each video, e.g. --clips 2 --video 1=camera --video 2=all")
    a = ap.parse_args()
    a.out_dir = None
    a.display_sink = "imxvideoconvert_g2d ! waylandsink name=ws sync=true"
    Gst.init(None)
    # only the video panel may get its own wl_surface: native siblings (Qt's default) produced 8 small
    # shm sub-surfaces, and Weston's G2D renderer on this image segfaults on one of them
    QApplication.setAttribute(Qt.AA_DontCreateNativeWidgetSiblings)
    app = QApplication(sys.argv[:1])
    app.setOverrideCursor(edge_safe_cursor())  # every window, dialog and drop-down list (see there)
    a.ara_model = None if a.model.endswith(".tflite") else a.model
    if a.model.endswith(".tflite"):  # --model given as a Neutron model: no choice to make
        a.npu, a.neutron_model = "neutron", a.model
    elif a.npu == "ask":
        a.npu = choose_npu(app, available(a))
        if a.npu is None:
            return
        if a.npu in NEUTRON_MODELS:
            a.npu, a.neutron_model = "neutron", a.npu
    if a.npu == "auto":
        a.npu = "ara240" if "ara240" in available(a) else "neutron"
    if a.npu == "neutron":
        path = neutron_path(a.neutron_model)
        if not (os.path.exists(path) and os.path.exists(weed_demo.NEUTRON_DELEGATE)):
            sys.exit(f"Neutron NPU: no model ({path}) or no delegate ({weed_demo.NEUTRON_DELEGATE})")
        a.model, a.ioparams = path, None
    a.choice = "ara240" if a.npu == "ara240" else a.neutron_model  # what the panel's Model list shows
    demo = QtDemo(a, app)
    win = Window(demo)
    for spec in a.video:  # --video K=SOURCE
        k, _, s = spec.partition("=")
        if not k.isdigit() or not 1 <= int(k) <= max(a.clips, 1) or not s:
            sys.exit(f"--video {spec}: expected K=SOURCE with K from 1 to {a.clips} (--clips)")
        if s == "all":
            src = ("all",)
        elif s.startswith("camera"):
            n = int(s[6:] or 1)
            if not 1 <= n <= len(win.cameras):
                sys.exit(f"--video {spec}: {len(win.cameras)} camera(s) found")
            src = ("camera", win.cameras[n - 1])
        else:
            src = ("file", os.path.abspath(s))
            if not os.path.exists(src[1]):
                sys.exit(f"--video {spec}: no such file")
            if src[1] not in win.files + win.extra_files:
                win.extra_files.append(src[1])
        if src[0] == "camera" and src in win.panel_src:
            sys.exit(f"--video {spec}: that camera is already in another video")
        win.panel_src[int(k) - 1] = src
    if a.video:
        win.fill_sources(select=win.panel_src[0])
    if a.clips > 1 or a.video:
        demo.first = lambda: win.set_layout(a.clips)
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
        rep = QTimer(app, interval=int(a.report_every * 1000),
                     timeout=lambda: [x.report() for x in [demo] + demo.peers])
        rep.start()
    demo.run()
    if getattr(demo, "restart_with", None):  # Window.set_model
        argv = [v for i, v in enumerate(sys.argv) if v not in ("--headless", "--neutron", "--quad", "--video")
                and not v.startswith("--video=") and (i == 0 or sys.argv[i - 1] != "--video")]
        run_again(argv + demo.restart_with)  # later options win


if __name__ == "__main__":
    main()
