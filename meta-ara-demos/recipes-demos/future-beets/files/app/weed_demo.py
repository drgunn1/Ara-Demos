#!/usr/bin/env python3
"""Live weed / sugar beet demo on i.MX95 + Ara240, shown on the Weston display.

  H.264 file -> v4l2h264dec (VPU) -> BGRx -> tee
     |- inference: [per-video zoom/crop] letterbox -> RGB -> int8 quantise (-> CHW for planar models) -> tensor_filter(ara2) -> appsink
     |             -> decode.py (int8, per-class thresholds) -> latest detections
     '- display:   gdkpixbufoverlay (boxes + aim-point crosshairs drawn in C by libfbov.so; HUD by pycairo) -> waylandsink fullscreen

The inference branch is leaky (always the newest frame), so playback runs at video rate and
overlays are from the most recent completed inference (typically 1-2 frames behind).

--streams N runs N appsrc -> tensor_filter(ara2) chains and hands each new frame to an idle one,
so one frame's PCIe transfer / host work overlaps another's NPU compute (one tensor_filter call
is synchronous: ~26 ms compute inside ~40 ms). Decode runs after a queue, off the filter thread.

Run on the board:
  python3 weed_demo.py --model ara_test/model/model.dvm --ioparams ara_test/ioparams.json videos/*.mp4 --loop
Play / pause: left-click / tap anywhere, or press Space / P on the board's keyboard.
Boxes on / off: right-click, or press W. Close: middle-click twice (within 3 s), or Esc / Q.
(Buttons bottom-left show the state.) The i.MX waylandsink has no GstNavigation, so the demo reads the
mouse / keyboard / touchscreen straight from /dev/input (Weston still gets them too).
Remotely:  pkill -USR1 -f "python3 [w]eed_demo"  (pause)   pkill -USR2 -f "python3 [w]eed_demo"  (boxes)
           pkill -RTMIN -f "^python3 [w]eed_demo"  (headless on / off: inference + stats, no video)
Verify overlays without a screen:
  python3 weed_demo.py ... --out-dir /tmp/frames videos/01_*.mp4
"""
import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
gi.require_version("GstPbutils", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstVideo  # noqa: E402

import cairo  # noqa: E402
import cv2  # noqa: E402
import numpy as np  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from decode import NAMES, decode, fit_region, flip_into, qparams_from_ioparams, tflite_io  # noqa: E402
import gstfast  # noqa: E402
import sources  # noqa: E402

HW_METRICS = "/usr/libexec/ara2/scripts/hw_metrics.out"  # what ara2-metrics runs
# i.MX95 Neutron NPU: an int8 .tflite model compiled with the eIQ Neutron SDK, run by NNStreamer's
# TFLite filter with NXP's delegate; layers Neutron can't run stay on the A55 (NEUTRON_THREADS)
NEUTRON_DELEGATE = "/usr/lib/libneutron_delegate.so"
NEUTRON_THREADS = 2

SLOT = {64: 0, 2: 1, 3: 2}  # channels -> box / cls / kpt
DISPLAY_MAX_W = 1280  # wider frames are scaled down on the display branch before the overlay
CV_THREADS = cv2.getNumThreads()  # OpenCV's default: one worker per core


def rgba(cr, r, g, b, a):
    """cairo colour for the overlay image: cairo's ARGB32 is B,G,R,A in memory and GdkPixbuf
    reads R,G,B,A, so red and blue are swapped here instead of converting every image."""
    cr.set_source_rgba(b, g, r, a)


def _die_with_parent():
    """Child gets SIGTERM if the demo dies (kill, timeout), so no orphaned metrics readers."""
    import ctypes
    import signal

    ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


class Demo:
    def __init__(self, a):
        self.a = a
        self.streams = a.streams  # tensor_filter instances (the Qt mosaic uses 1 per video)
        self.display_max_w = DISPLAY_MAX_W  # the Qt mosaic shows smaller tiles: scales down further
        # prepare a frame for the NPU only when a stream can take it (the Qt mosaic: four videos at
        # 60 fps would otherwise prepare ~240 frames/s for ~90 inferences/s)
        self.lazy_pre = False
        self.pending_raw = None  # lazy_pre: newest G2D frame (GstSample) waiting for a free stream
        self.remote_sock = None  # set: inference runs in infer_worker.py, fed through this unixfd socket
        self.neutron = []  # NeutronStream per stream (Neutron backend), kept across pipelines
        self.gen = 0  # pipeline generation (wire_npu)
        self.appsrcs, self.nns, self.busy = [], [], []
        # NPU: NXP Ara240 (model.dvm + ioparams.json) or the i.MX95's eIQ Neutron (int8 .tflite)
        self.backend = "neutron" if a.model.endswith(".tflite") else "ara2"
        if self.backend == "neutron":
            self.qp, in_q, in_shape, in_u8 = tflite_io(a.model)
        else:
            self.qp = qparams_from_ioparams(a.ioparams)
        self.conf = (a.beet_conf, a.weed_conf)
        self.lock = threading.Lock()
        self.dets = []
        self.frame_wh = None
        self.hud = True  # draw stats + buttons on the video (False when an app shows them, e.g. Qt)
        # headless: inference and stats only; the display branch ends in a fakesink (no colour
        # conversion, overlay drawing, G2D scaling or Wayland output)
        self.headless = bool(getattr(a, "headless", False))
        self.disp = []  # (time, frames rendered by the display sink): display-rate readout
        self.ov = self.disp_sink = None
        # paused live camera: frames are dropped at the tee and the paused one is kept, so it can
        # be sent again to redraw it (boxes on / off); see freeze()
        self.freeze_lock = threading.Lock()
        self.freeze_probe = None
        self.frozen = None  # GstBuffer* (ctypes) of the paused frame
        self.redraw_frozen = False
        self.ov_wh = None  # frame size at the overlay (display branch)
        # the overlay image is drawn on its own thread (overlay_loop), not on the thread that
        # decodes results: drawing there delayed every aim point (~70 ms on busy scenes)
        self.ov_lock = threading.Lock()
        self.ov_event = threading.Event()
        threading.Thread(target=self.overlay_loop, daemon=True, name="overlay").start()
        self.skipped = 0  # NPU results not decoded because newer ones were already done (stale)
        GLib.timeout_add(500, lambda: self.display_fps() is not None or True)
        self.shapes = None
        self.inf_times = []
        self.dec_ms = 0.0
        self.inf_ms = 0.0
        self.files = list(a.videos)
        self.idx = 0
        self.loop = GLib.MainLoop()
        self.total_inf = 0
        self.pre_ms = 0.0
        self.paused = False
        self.show_boxes = True
        self.close_armed = 0.0  # time of the first middle-click (close needs a second one)
        self.npu_util = self.npu_temp = None
        # capture -> aim point timing, per frame, in pipeline running time (ns):
        # cap = buffer PTS (camera: driver / sensor capture time), inp = reaches on_frame,
        # pre = preprocessed, push = handed to a tensor_filter, npu = invoke returned, aim = decoded
        self.stamps = {}  # seq -> dict of the above
        self.lags = []  # last 300 finished frames: (cap->inp, pre, wait, npu, post, total) in ms
        self.lag = None  # summary for the UI / report
        self.scales = {}
        if a.scales and os.path.exists(a.scales):
            self.scales = {k: v for k, v in json.load(open(a.scales)).items() if not k.startswith("_")}
        # input quantisation as a LUT: Ara240 from ioparams.json, q = trunc(x/255/inputQn) + inputOffset;
        # Neutron from the model, q = round(x/255/scale) + zero_point
        x = np.arange(256, dtype=np.float64) / 255.0
        if self.backend == "neutron":
            lut = np.round(x / in_q[0]) + in_q[1]
            size = in_shape
        else:
            inp = json.load(open(a.ioparams))["inputs"]["input_list"][0]
            lut = np.round(x / inp["inputQn"]) + inp["inputOffset"]
            size = inp["size"]
        # a model compiled for uint8 input takes the G2D's pixels as they are (no table)
        self.raw_in = in_u8 if self.backend == "neutron" else not inp["isSigned"]
        if self.raw_in and self.backend == "neutron":
            if not (lut == np.arange(256)).all():
                raise SystemExit(f"{a.model}: uint8 input needs scale 1/255 and zero point 0")
            self.lut = np.arange(256, dtype=np.uint8)
        elif self.raw_in:
            if (inp["inputQn"], inp["inputOffset"]) != (1.0, 0):
                raise SystemExit(f"{a.ioparams}: unsigned input needs scale 1 and offset 0")
            self.lut = np.arange(256, dtype=np.uint8)
        else:
            self.lut = np.clip(lut, -128, 127).astype(np.int8).view(np.uint8)
        # the usual int8 input, q = x - 128: only the top bit changes, no table needed (flip_into)
        self.flip = bool((self.lut == (np.arange(256) ^ 0x80)).all())
        # model input: [1, 3, H, W] (planar, the host splits RGB) or [1, H, W, 3] (interleaved: the
        # model's first layer transposes on the NPU, so the host only quantises the G2D's RGB rows)
        self.hwc = size[-1] == 3 and size[1] != 3
        self.in_h, self.in_w = (size[1], size[2]) if self.hwc else (size[2], size[3])
        self.level = {self.in_h // 8: 0, self.in_h // 16: 1, self.in_h // 32: 2}  # grid height -> stride level
        self.ring = None  # preallocated int8 frames (HWC or CHW, as the model wants) pushed to the NPU without copying (build())
        self.lat_n = 0

    # ---------------- pipeline ----------------
    def video_size(self, path):
        from gi.repository import GstPbutils

        info = GstPbutils.Discoverer.new(5 * Gst.SECOND).discover_uri(Gst.filename_to_uri(os.path.abspath(path)))
        v = info.get_video_streams()[0]
        return v.get_width(), v.get_height()

    def fit(self, name, W, H):
        """Where a W x H frame of video `name` goes in the model input (self.crop, fit_w / fit_h,
        pad, lb_scale); returns the videocrop step for the inference branch ('' if none)."""
        # per-video zoom so plants are about training size (video_scales.json, by filename prefix);
        # output sizes are multiples of 16 so G2D doesn't pad rows (578 -> 580 broke the reshape)
        cfg = next((v for k, v in self.scales.items() if os.path.basename(name).startswith(k)), {})
        self.zoom = cfg.get("scale")
        self.crop, (self.fit_w, self.fit_h), (self.pad_x, self.pad_y), self.lb_scale = fit_region(
            W, H, self.zoom, cfg.get("cx", 0.5), cfg.get("cy", 0.5), (self.in_w, self.in_h)
        )
        x0, y0, cw, ch = self.crop
        self.cropped = (cw, ch) != (W, H)
        return f"videocrop left={x0} top={y0} right={W - x0 - cw} bottom={H - y0 - ch} ! " if self.cropped else ""

    def npu_desc(self):
        """appsrc -> tensor_filter(ara2) -> appsink chains, one per stream. None for Neutron: there
        each stream is a TFLite interpreter on a thread of its own (NeutronStream), because NNStreamer's
        TFLite filter takes one delegate, and without XNNPACK the layers left on the CPU (attention
        softmax, matrix products) took 115 ms a frame instead of ~70."""
        if self.backend == "neutron":
            return ""
        nn = f"framework=ara2 model={self.a.model}"
        dims = f"3:{self.in_w}:{self.in_h}:1" if self.hwc else f"{self.in_w}:{self.in_h}:3:1"  # innermost first
        tensor_caps = f"other/tensors,num_tensors=1,format=static,dimensions={dims},types={'uint8' if self.raw_in else 'int8'},framerate=0/1"
        return "".join(
            f'appsrc name=src{i} is-live=true format=time caps="{tensor_caps}" ! '
            f"tensor_filter name=nn{i} {nn} latency=1 ! "
            f"queue max-size-buffers=1 leaky=downstream ! "  # decode in its own thread; keep only the newest
            f"appsink name=inf{i} emit-signals=true sync=false async=false max-buffers=1 drop=true "
            for i in range(self.streams)
        )

    def wire_npu(self, p):
        """Hook up the chains of npu_desc() in pipeline p and reset the frame bookkeeping."""
        n = self.streams
        self.gen += 1  # results of an earlier pipeline (Neutron threads) are dropped
        if self.backend == "neutron":
            self.appsrcs, self.nns = [], []
            while len(self.neutron) < n:  # interpreters load the model once and stay
                self.neutron.append(NeutronStream(self, len(self.neutron)))
        else:
            self.appsrcs = [p.get_by_name(f"src{i}") for i in range(n)]
            self.nns = [p.get_by_name(f"nn{i}") for i in range(n)]
        self.busy = [False] * n  # stream i has a frame queued or in the NPU
        self.pending = None  # newest preprocessed frame waiting for a free stream
        self.pending_raw = None
        self.seq = 0
        self.last_seq = -1
        self.newest_done = -1  # newest frame number the NPU has finished (on_invoke_done)
        if self.backend == "neutron":
            return
        for i, nn in enumerate(self.nns):  # free the stream the moment its invoke returns
            nn.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self.on_invoke_done, i)
        for i in range(n):
            p.get_by_name(f"inf{i}").connect("new-sample", self.on_tensor)

    def build(self, path):
        W, H = sources.size_of(path) or self.video_size(path)
        crop = self.fit(path, W, H)
        # fresh frames each video: the letterbox (Ultralytics grey 114) depends on the frame size.
        # streams + 3 frames: one per stream in the NPU, the waiting one, the one being written, spare
        shape = (self.in_h, self.in_w, 3) if self.hwc else (3, self.in_h, self.in_w)
        self.ring = gstfast.Ring(self.streams + 3, shape, fill=self.lut[114])
        self.frame_wh = (W, H)
        mw = self.display_max_w
        self.ov_wh = (W, H) if W <= mw else (mw, round(H * mw / W / 16) * 16)
        headless = self.headless and not self.a.out_dir
        # OpenCV splits pre-processing (cv2.LUT, 4 ms) over every core and waits for the slowest
        # part. With video on, the display branch keeps a core or two busy (blending the boxes),
        # and those waits grew pre/post-processing until frame->aim reached ~70 ms on busy clips.
        # One thread: ~10 ms, but steady. Headless leaves the cores free, so it uses them all.
        cv2.setNumThreads(CV_THREADS if headless else 1)
        if self.a.out_dir:
            os.makedirs(self.a.out_dir, exist_ok=True)
            sink = f"videoconvert ! jpegenc quality=85 ! multifilesink location={self.a.out_dir}/{self.idx:02d}_frame_%05d.jpg"
        else:
            sink = self.a.display_sink
        if headless:
            # sync=true keeps files at their own frame rate, as the screen did
            display = "t. ! queue name=dq max-size-buffers=2 leaky=downstream ! fakesink name=hs sync=true"
        else:
            # The overlay is an image Python draws when detections change (build_overlay); the
            # element blends it in C, so no Python runs per displayed frame (see build_overlay).
            # Large camera frames are scaled down first on the G2D (about the size shown anyway):
            # the G2D writes a new buffer, so the overlay doesn't copy the frame (shared with the
            # inference branch) before drawing, and blends 2.25x fewer pixels than at 1920x1080.
            dw, dh = self.ov_wh
            scale = "" if (dw, dh) == (W, H) else f"imxvideoconvert_g2d ! video/x-raw,format=BGRx,width={dw},height={dh} ! "
            if gstfast.HAVE_FBOV and sink.startswith("imxvideoconvert_g2d") and not os.environ.get("FB_CPU_OVERLAY"):
                # The sink's G2D blends the image (libfbov attaches it to every frame as overlay
                # composition meta on the identity's src pad): gdkpixbufoverlay's CPU blend took
                # about a quarter core per 60 fps video. FB_CPU_OVERLAY=1 goes back to it.
                # RGBx out: with the same caps on both sides the G2D runs in passthrough and blends
                # into the frame in place, and that frame is shared with the inference branch (the
                # model would see the boxes). A format change makes it write a new buffer.
                sink = sink.replace("imxvideoconvert_g2d",
                                    "imxvideoconvert_g2d composition-meta-enable=true ! video/x-raw,format=RGBx", 1)
                # Not leaky: the sink showed the source G2D's own buffers before, and their small
                # pool held decoding to the display's pace. The blending G2D copies them, so files
                # would decode as fast as they can: the sink then waited on frames seconds ahead
                # and showed ~1 fps. A full queue now holds the decoder back instead.
                display = f"t. ! queue name=dq max-size-buffers=2 ! {scale}identity name=ov ! {sink}"
            else:
                display = (f"t. ! queue name=dq max-size-buffers=2 leaky=downstream ! {scale}videoconvert ! "
                           f"video/x-raw,format=BGRx ! gdkpixbufoverlay name=ov ! {sink}")
        self.disp = []
        # inference input: G2D scales to the aspect-correct size; letterbox + int8 (+ CHW) in on_frame()
        g2d = (f"t. ! queue max-size-buffers=1 leaky=downstream ! {crop}imxvideoconvert_g2d ! "
               f"video/x-raw,format=RGB,width={self.fit_w},height={self.fit_h} ! ")
        if self.remote_sock:
            # inference in another process (infer_worker.py, the Qt mosaic): the G2D frames go to it
            # as DMA buffers (file descriptors, no copies); it sends the detections back
            infer = g2d + f'unixfdsink socket-path="{self.remote_sock}" sync=false async=false '
        else:
            infer = g2d + "appsink name=pre emit-signals=true sync=false async=false max-buffers=1 drop=true " + self.npu_desc()
        desc = (
            # file (VPU decode) or live camera -> BGRx via G2D -> tee (sources.py)
            sources.source_head(path)
            + infer
            # display (leaky: a slow screen drops frames instead of stalling decode + inference)
            + display
        )
        p = Gst.parse_launch(desc)
        if not self.remote_sock:
            self.wire_npu(p)

            # appsrc never ends by itself: forward the file's EOS so the pipeline can finish
            def on_event(pad, info):
                if info.get_event().type == Gst.EventType.EOS:
                    with self.lock:
                        self.pending = self.pending_raw = None
                    for src in self.appsrcs:
                        src.emit("end-of-stream")
                return Gst.PadProbeReturn.OK

            p.get_by_name("t").get_static_pad("sink").add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, on_event)
            p.get_by_name("pre").connect("new-sample", self.on_frame)
        self.disp_sink = self.find_display_sink(p)
        ov = self.ov = p.get_by_name("ov")
        if ov is not None:
            gstfast.set_overlay_image(ov, bytes(4), 1, 1, 4)  # empty (one transparent pixel)
            # No Python on the display thread (pad probes, caps-notify, Python-wrapped pixbufs):
            # it would wait for the GIL every frame (late frames are dropped), and waiting for it
            # while holding the element's lock deadlocks. Input comes from /dev/input instead
            # (the i.MX waylandsink sends no navigation events).
        bus = p.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.on_msg)
        return p

    def start_next(self):
        if self.idx >= len(self.files):
            if not self.a.loop:
                self.loop.quit()
                return False
            self.idx = 0
        path = self.files[self.idx]
        self.idx += 1
        self.name = sources.describe(path)
        self.source = path
        print(f"playing {self.name}", flush=True)
        with self.lock:
            self.dets, self.frame_wh = [], None
            self.stamps, self.lags, self.lag = {}, [], None
        old, self.ov, self.disp_sink = self.ov, None, None
        if old is not None:
            gstfast.release_boxes(old)  # only this video's overlay (others may be running)
        self.unfreeze()
        self.paused = False
        self.pipe = self.build(path)
        self.pipe.set_state(Gst.State.PLAYING)
        return False

    # ---------------- play / pause ----------------
    def start_input(self):
        """Watch /dev/input/event* for a left click, touch or Space / P key press."""
        import glob
        import select
        import struct

        fmt = "llHHi"  # struct input_event: timeval, type, code, value
        size = struct.calcsize(fmt)
        EV_KEY, KEY_SPACE, KEY_P, KEY_W, KEY_ESC, KEY_Q = 1, 57, 25, 17, 1, 16
        BTN_LEFT, BTN_RIGHT, BTN_MIDDLE, BTN_TOUCH = 0x110, 0x111, 0x112, 0x14A
        actions = {BTN_LEFT: self.toggle_pause, BTN_TOUCH: self.toggle_pause, KEY_SPACE: self.toggle_pause,
                   KEY_P: self.toggle_pause, BTN_RIGHT: self.toggle_boxes, KEY_W: self.toggle_boxes,
                   BTN_MIDDLE: self.request_close, KEY_ESC: self.close_now, KEY_Q: self.close_now}
        fds = []
        for path in sorted(glob.glob("/dev/input/event*")):
            try:
                fds.append(os.open(path, os.O_RDONLY | os.O_NONBLOCK))
            except OSError:
                pass
        if not fds:
            print("no /dev/input devices readable: use pkill -USR1 to pause", flush=True)
            return

        def reader():
            last = {}
            while True:
                ready, _, _ = select.select(fds, [], [])
                for fd in ready:
                    try:
                        data = os.read(fd, size * 64)
                    except OSError:
                        continue
                    for off in range(0, len(data) - size + 1, size):
                        _, _, typ, code, value = struct.unpack_from(fmt, data, off)
                        if typ == EV_KEY and value == 1 and code in actions:
                            fn, now = actions[code], time.monotonic()
                            if now - last.get(fn, 0.0) > 0.25:  # debounce (touch + click from one tap)
                                last[fn] = now
                                GLib.idle_add(fn)

        threading.Thread(target=reader, daemon=True).start()
        print(f"play/pause, boxes, close: watching {len(fds)} input devices", flush=True)

    def restart_current(self):
        """Rebuild the pipeline for the current source (e.g. after switching headless mode);
        a file carries on from the same position."""
        pos = None
        pipe = getattr(self, "pipe", None)
        if pipe is not None:
            ok, p = pipe.query_position(Gst.Format.TIME)
            pos = p if ok and p > 0 else None
            pipe.set_state(Gst.State.NULL)
            self.pipe = None
        self.idx = max(self.idx - 1, 0)
        self.start_next()
        if pos and not sources.is_camera(self.source) and self.pipe is not None:
            print(f"  continuing at {pos / Gst.SECOND:.1f} s", flush=True)
            self.pipe.get_state(3 * Gst.SECOND)
            # flushing seek sent upstream from the display branch (as redraw_paused does)
            self.pipe.get_by_name("dq").get_static_pad("src").send_event(Gst.Event.new_seek(
                1.0, Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                Gst.SeekType.SET, pos, Gst.SeekType.NONE, -1))

    def toggle_headless(self, *_):
        self.headless = not self.headless
        print(f"headless {'on' if self.headless else 'off'}", flush=True)
        self.restart_current()
        return False

    def toggle_boxes(self, *_):
        self.show_boxes = not self.show_boxes
        print(f"boxes {'on' if self.show_boxes else 'off'}", flush=True)
        self.redraw_paused()
        return False

    def redraw_paused(self):
        self.build_overlay()  # boxes / buttons / PAUSED changed
        gstfast.wait_boxes()  # drawn on libfbov's thread: be sure it's set before the frame is re-sent
        if self.paused and self.freeze_probe is not None:  # live camera: send the kept frame again
            self.redraw_frozen = True
            return
        if self.paused and getattr(self, "pipe", None) is not None:
            # a paused pipeline draws nothing new: re-show the same frame (flushing, accurate seek
            # to the current position, sent upstream from the overlay) so it is redrawn
            ok, pos = self.pipe.query_position(Gst.Format.TIME)
            ov = self.pipe.get_by_name("ov")
            if ok and ov is not None:
                ov.send_event(Gst.Event.new_seek(1.0, Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                                                 Gst.SeekType.SET, pos, Gst.SeekType.NONE, -1))

    def request_close(self, *_):
        now = time.monotonic()
        if now - self.close_armed < 3.0:
            return self.close_now()
        self.close_armed = now  # first middle-click: ask for a second one
        print("close requested: middle-click again within 3 s", flush=True)
        self.redraw_paused()

        def disarm():
            if time.monotonic() - self.close_armed >= 2.9:
                self.close_armed = 0.0
                self.redraw_paused()
            return False

        GLib.timeout_add(3000, disarm)
        return False

    def close_now(self, *_):
        print("closing", flush=True)
        self.loop.quit()
        return False

    def toggle_pause(self, *_):
        pipe = getattr(self, "pipe", None)
        if pipe is None:
            return False
        if self.paused:
            self.paused = False
            self.apply_pause(pipe)
            print("resumed", flush=True)
        else:
            # let the frame being drawn now carry the PAUSED marker, then freeze on it
            self.paused = True
            self.build_overlay()
            GLib.timeout_add(40, lambda: self.apply_pause(pipe) and False)
            print("paused", flush=True)
        return False  # also a GLib source callback

    def apply_pause(self, pipe):
        """Files: pipeline PAUSED / PLAYING (a paused frame is redrawn by seeking to it). A live
        camera can't seek, so it keeps running and freeze() holds the picture instead."""
        if pipe is not self.pipe:
            return
        if sources.is_camera(getattr(self, "source", "")):
            self.freeze() if self.paused else self.unfreeze()
        else:
            pipe.set_state(Gst.State.PAUSED if self.paused else Gst.State.PLAYING)

    def freeze(self):
        if self.freeze_probe is None:
            pad = self.pipe.get_by_name("t").get_static_pad("sink")
            self.redraw_frozen = False
            self.freeze_probe = (pad, pad.add_probe(Gst.PadProbeType.BUFFER, self.on_frozen))

    def unfreeze(self):
        if self.freeze_probe is not None:
            pad, pid = self.freeze_probe
            pad.remove_probe(pid)
            self.freeze_probe = None
        with self.freeze_lock:
            if self.frozen:
                gstfast.unref(self.frozen)
            self.frozen, self.redraw_frozen = None, False

    def on_frozen(self, pad, info):
        """Tee input while a camera is paused: keep the first frame, drop the rest, and send the
        kept one again (with a current timestamp) when the overlay changes. Inference sees the
        same frame, so its boxes stay on it. (Python per frame only while paused.)"""
        with self.freeze_lock:
            if not self.paused or self.freeze_probe is None:
                return Gst.PadProbeReturn.OK
            if self.frozen is None:
                self.frozen = gstfast.copy_buffer_deep(gstfast.probe_buffer_ptr(info))
                return Gst.PadProbeReturn.OK  # this one is shown: it is the paused picture
            if self.redraw_frozen:
                self.redraw_frozen = False
                gstfast.replace_probe_buffer(info, self.frozen)
                return Gst.PadProbeReturn.OK
        return Gst.PadProbeReturn.DROP

    def play_sources(self, srcs):
        """Switch to a new play list (files and/or cameras) right away."""
        if getattr(self, "pipe", None) is not None:
            self.pipe.set_state(Gst.State.NULL)
            self.pipe = None
        self.files, self.idx = list(srcs), 0
        self.start_next()

    def on_msg(self, bus, msg):
        if msg.type == Gst.MessageType.EOS:
            self.report()
            self.pipe.set_state(Gst.State.NULL)
            GLib.idle_add(self.start_next)
        elif msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            print(f"ERROR {err.message}\n{dbg}", flush=True)
            self.pipe.set_state(Gst.State.NULL)
            GLib.idle_add(self.start_next)

    def report(self):
        if not hasattr(self, "name"):  # nothing played yet (a panel of the mosaic still starting)
            return
        t = self.inf_times
        fps = (len(t) - 1) / (t[-1] - t[0]) if len(t) > 2 else 0
        dfps = self.display_fps()
        disp = "off (headless)" if self.headless else "--" if dfps is None else f"{dfps:.0f} fps"
        print(f"  {self.name}: zoom {self.zoom or 'fit'}, streams {'worker process' if self.remote_sock else self.streams}, inference {fps:.1f} FPS, {self.inf_ms:.1f} ms/frame,{'' if self.npu_util is None else f' NPU {self.npu_util}%,'} pre {self.pre_ms:.1f} ms, post {self.dec_ms:.1f} ms, stale skipped {self.skipped}, display {disp}, last frame {self.counts()}", flush=True)
        if self.lag:
            L = self.lag
            m = L["mean"]
            if sources.is_camera(getattr(self, "source", "")):
                print(f"  capture->aim {m[5]:.1f} ms mean (p50 {L['p50']:.1f}, p95 {L['p95']:.1f}, min {L['min']:.1f}, max {L['max']:.1f}, n {L['n']}): "
                      f"capture->app {m[0]:.1f}, pre {m[1]:.1f}, wait {m[2]:.1f}, NPU {m[3]:.1f}, post {m[4]:.1f} ms", flush=True)
            else:  # a file's PTS is not a capture time: from the frame reaching the app
                print(f"  frame->aim {m[5] - m[0]:.1f} ms mean: pre {m[1]:.1f}, wait {m[2]:.1f}, NPU {m[3]:.1f}, post {m[4]:.1f} ms", flush=True)

    # ---------------- capture -> aim timing ----------------
    def now_rt(self):
        """Pipeline running time now (same clock / base as live-source buffer PTS)."""
        p = getattr(self, "pipe", None)
        clk = p.get_clock() if p else None
        return clk.get_time() - p.get_base_time() if clk else Gst.CLOCK_TIME_NONE

    def _lag_done(self, st):
        ms = lambda a, b: (st[b] - st[a]) / 1e6
        self.lags = (self.lags + [(ms("cap", "inp"), ms("inp", "pre"), ms("pre", "push"),
                                   ms("push", "npu"), ms("npu", "aim"), ms("cap", "aim"))])[-300:]
        if len(self.lags) >= 10:
            a = np.array(self.lags)
            self.lag = {
                "mean": a.mean(0).round(1).tolist(),  # per stage + total
                "p50": float(np.percentile(a[:, 5], 50)),
                "p95": float(np.percentile(a[:, 5], 95)),
                "min": float(a[:, 5].min()),
                "max": float(a[:, 5].max()),
                "n": len(a),
            }

    # ---------------- preprocessing (NEON via OpenCV) ----------------
    def on_frame(self, sink):
        s = sink.emit("pull-sample")
        st = {"cap": s.get_buffer().pts, "inp": self.now_rt()}
        if self.lazy_pre:
            # every stream busy: keep the newest frame as it is and prepare it only when a stream
            # frees (on_invoke_done), instead of preparing every frame and throwing most away
            with self.lock:
                if all(self.busy):
                    self.pending_raw = (s, st)
                    return Gst.FlowReturn.OK
        item = self._prepare(s, st)
        with self.lock:
            free = [i for i, b in enumerate(self.busy) if not b]
            if free:
                self._push(free[0], item)
            else:
                self.pending = item  # replaces any older waiting frame
        return Gst.FlowReturn.OK

    def _prepare(self, s, st):
        """Letterbox + int8 (+ CHW) a G2D frame (GstSample) into the next ring frame."""
        buf = s.get_buffer()
        t0 = time.perf_counter()
        h, w = self.fit_h, self.fit_w
        stride = (w * 3 + 3) & ~3  # GStreamer RGB rows are 4-byte aligned
        if self.raw_in and self.hwc and (w, h) == (self.in_w, self.in_h) and stride == w * 3:
            # the frame is already what the model wants: hand the G2D's buffer on (the sample keeps
            # it alive while it waits); reading it on the CPU costs ~10 ms, it is a DMA buffer
            self.pre_ms = 0.9 * self.pre_ms + 0.1 * (time.perf_counter() - t0) * 1000
            st["pre"] = self.now_rt()
            return s, st
        frame = self.ring.next()
        # read the G2D output in place (no copy), quantise with a 256-entry table (exact int8 as
        # uint8 bits) straight into the frame that goes to the NPU (planar models: split HWC -> CHW)
        full = (w, h) == (self.in_w, self.in_h)
        with gstfast.mapped(buf) as x:
            rgb = x[: h * stride].reshape(h, stride)[:, : w * 3].reshape(h, w, 3)
            if self.hwc and self.raw_in:  # uint8 model, letterboxed: the pixels as they are
                frame[self.pad_y : self.pad_y + h, self.pad_x : self.pad_x + w] = rgb
                q = None
            elif self.hwc and self.flip and flip_into(rgb, frame[self.pad_y : self.pad_y + h, self.pad_x : self.pad_x + w]):
                q = None  # done, letterboxed or not
            elif self.hwc and full:  # one pass: quantise straight into the NPU frame
                cv2.LUT(rgb, self.lut, dst=frame)
            else:
                q = cv2.LUT(rgb, self.lut)
        if self.hwc:
            if not full and q is not None:
                frame[self.pad_y : self.pad_y + h, self.pad_x : self.pad_x + w] = q
        elif full:
            cv2.split(q, [frame[0], frame[1], frame[2]])
        else:  # letterboxed: planes go into the middle of the grey frame
            for c, plane in enumerate(cv2.split(q)):
                frame[c, self.pad_y : self.pad_y + h, self.pad_x : self.pad_x + w] = plane
        self.pre_ms = 0.9 * self.pre_ms + 0.1 * (time.perf_counter() - t0) * 1000
        st["pre"] = self.now_rt()
        return frame, st

    def _push(self, i, item):  # call with self.lock held
        frame, st = item
        st["push"] = self.now_rt()
        self.stamps[self.seq] = st
        self.stamps.pop(self.seq - 64, None)  # forget frames whose result never came
        self.busy[i] = True
        if self.backend == "neutron":
            self.neutron[i].push(frame, self.seq, self.gen)
        else:
            # PTS = frame number, to drop out-of-order results; wraps the ring frame without copying
            if isinstance(frame, np.ndarray):
                gstfast.Ring.push(self.appsrcs[i], frame, self.seq * Gst.MSECOND)
            else:  # a G2D sample (raw_in)
                gstfast.push_shared(self.appsrcs[i], frame.get_buffer(), self.seq * Gst.MSECOND)
        self.seq += 1

    def on_invoke_done(self, pad, info, i):
        self.invoke_done(i, info.get_buffer().pts // Gst.MSECOND)
        return Gst.PadProbeReturn.OK

    def invoke_done(self, i, seq):
        """Stream i's NPU call for frame seq has returned: free it, or give it the waiting frame."""
        t = self.now_rt()
        with self.lock:
            self.newest_done = max(self.newest_done, seq)
            st = self.stamps.get(seq)
            if st is not None:
                st["npu"] = t
            raw = None
            if self.pending is not None:
                item, self.pending = self.pending, None
                self._push(i, item)
            elif self.pending_raw is not None:  # lazy_pre: prepare the waiting frame now
                raw, self.pending_raw = self.pending_raw, None  # stream i stays reserved (busy)
            else:
                self.busy[i] = False
        if raw is not None:
            try:
                item = self._prepare(*raw)
            except Exception:
                with self.lock:
                    self.busy[i] = False
                raise
            with self.lock:
                self._push(i, item)

    # ---------------- inference results ----------------
    def on_tensor(self, sink):
        s = sink.emit("pull-sample")
        if self.shapes is None:
            dims = s.get_caps().get_structure(0).get_value("dimensions").split(",")
            self.shapes = [tuple(int(x) for x in reversed(d.split(":"))) for d in dims]  # NNS dims are innermost-first
            self.slots = [3 * SLOT[sh[1]] + self.level[sh[2]] for sh in self.shapes]
        buf = s.get_buffer()
        seq = buf.pts // Gst.MSECOND

        def outputs():
            outs = [None] * 9
            with gstfast.mapped_memories(buf) as mems:  # NPU outputs in place, no copies
                for i, m in enumerate(mems):
                    outs[self.slots[i]] = m.reshape(self.shapes[i])
                return decode(outs, conf=self.conf, qparams=self.qp)

        self.lat_n += 1
        if self.lat_n % 10 == 1:  # avg invoke time, us (tensor_filter keeps the last 10)
            lat = [v for v in (nn.get_property("latency") for nn in self.nns) if v > 0]
            if lat:
                self.inf_ms = sum(lat) / len(lat) / 1000.0
        self.result(seq, outputs)
        return Gst.FlowReturn.OK

    def result(self, seq, decode_outputs):
        """NPU result for frame seq: decode_outputs() decodes it (unless it is stale)."""
        # Skip a result when at least one newer result per stream has already left the NPU: on
        # busy scenes (more candidates, more Python, more GIL waiting) decoding every result
        # can fall behind, and results then queued for up to ~70 ms before their aim points
        # were ready. The NPU still ran it, so it counts as an inference.
        with self.lock:
            stale = seq <= self.newest_done - self.streams
            if stale:
                self.stamps.pop(seq, None)
                self.skipped += 1
                self.inf_times = (self.inf_times + [time.perf_counter()])[-60:]
                self.total_inf += 1
        if stale:
            return
        t0 = time.perf_counter()
        dets = decode_outputs()
        self.dec_ms = 0.9 * self.dec_ms + 0.1 * (time.perf_counter() - t0) * 1000
        now = time.perf_counter()
        t_aim = self.now_rt()
        with self.lock:
            if seq > self.last_seq:  # streams can finish out of order: keep the newest frame
                self.dets, self.last_seq = dets, seq
            st = self.stamps.pop(seq, None)
            # skip the first frames of a (re)start: the pipeline is still warming up (first ~1 s)
            if st is not None and "npu" in st and st["cap"] != Gst.CLOCK_TIME_NONE and seq >= 15:
                st["aim"] = t_aim
                self._lag_done(st)
            self.inf_times = (self.inf_times + [now])[-60:]
        if gstfast.HAVE_FBOV and not self.hud and not self.cropped:
            self.build_overlay()  # boxes only: handed to libfbov's C thread, returns at once
        else:
            self.ov_event.set()  # HUD / crop outline: pycairo on the overlay thread (overlay_loop)
        self.total_inf += 1

    # ---------------- overlay ----------------
    @staticmethod
    def find_display_sink(p):
        it = p.iterate_sinks()
        while True:
            res, el = it.next()
            if res != Gst.IteratorResult.OK:
                return None
            if el.get_factory().get_name() in ("waylandsink", "fakesink", "multifilesink", "glimagesink", "autovideosink"):
                return el

    def display_fps(self):
        """Frames per second the display sink actually rendered (its own counter: no per-frame
        Python). Sampled every 0.5 s, rate over the last ~2 s; None until known."""
        sink = self.disp_sink
        if sink is None:
            return None
        n = gstfast.frames_rendered(sink)
        if n is None:
            return None
        now = time.perf_counter()
        self.disp = [x for x in self.disp if now - x[0] < 2.0] + [(now, n)]
        t0, n0 = self.disp[0]
        return (n - n0) / (now - t0) if now - t0 > 0.4 and not self.paused else None

    def counts(self):
        with self.lock:
            d = list(self.dets)
        return {n: sum(x[5] == c for x in d) for c, n in enumerate(NAMES)}

    def overlay_loop(self):
        """Overlay thread: redraws the overlay image after new detections. Requests that arrive
        while it is drawing are merged into one redraw with the newest detections."""
        while True:
            self.ov_event.wait()
            self.ov_event.clear()
            try:
                self.build_overlay()
            except Exception as e:  # keep the thread alive
                print(f"overlay: {e!r}", flush=True)

    def build_overlay(self):
        with self.ov_lock:  # also called on the main thread (pause / buttons)
            self._build_overlay()

    def _build_overlay(self):
        """Draw the boxes / crosshairs / HUD into an image and hand it to gdkpixbufoverlay.

        They used to be drawn in a cairooverlay "draw" callback for every displayed frame. That
        took ~14 ms on the A55 although the drawing itself is ~1.5 ms: each pycairo call gives the
        GIL away and must win it back from the pre/post-processing and Qt threads, so frames
        reached waylandsink late and ~1 in 3 was dropped (40 of 60 fps shown: jerky video).
        Now the image is drawn when the detections change (on the overlay thread) or a button
        changes it, and the element blends it in C: the display thread runs no Python.
        Boxes alone (the Qt app) are drawn and set by a C thread in libfbov.so (fbov.c): pycairo's
        few hundred calls per update each had to win the GIL back from the decode thread, and
        setting the image waits for the element's blend; together they added 20-40 ms to every aim
        point. The HUD and crop outline still use pycairo below, on the overlay thread."""
        ov = self.ov
        if ov is None:
            return
        wh, ovwh = self.frame_wh, self.ov_wh
        if not wh or not ovwh:
            return
        with self.lock:
            dets, times = list(self.dets), list(self.inf_times)
        if not (dets and self.show_boxes) and not self.cropped and not self.hud:
            gstfast.set_overlay_image(ov, bytes(4), 1, 1, 4)
            return
        W, H = wh
        if not self.hud and not self.cropped:  # the usual case (Qt app): boxes only, drawn in C
            px, py = self.pad_x, self.pad_y
            sx, sy = self.lb_scale
            cx0, cy0 = self.crop[:2]
            boxes = [((x1 - px) / sx + cx0, (y1 - py) / sy + cy0, (x2 - px) / sx + cx0, (y2 - py) / sy + cy0,
                      sc, c, (kx - px) / sx + cx0, (ky - py) / sy + cy0)
                     for x1, y1, x2, y2, sc, c, kx, ky, kv in (dets if self.show_boxes else ())]
            if gstfast.draw_boxes(ov, np.array(boxes, np.float32), W, H, ovwh[0] / W):
                return
        # record the drawing, then rasterise only the part that has ink: the element blends every
        # pixel of its image into every frame (a full 1024x576 image cost ~7.5 ms a frame)
        rec = cairo.RecordingSurface(cairo.CONTENT_COLOR_ALPHA, None)
        self.render(cairo.Context(rec), wh, dets, times)
        ex, ey, ew, eh = rec.ink_extents()
        x0, y0 = max(0, int(ex) - 2), max(0, int(ey) - 2)
        x1, y1 = min(W, int(ex + ew) + 3), min(H, int(ey + eh) + 3)
        if ew <= 0 or eh <= 0 or x1 <= x0 or y1 <= y0:
            gstfast.set_overlay_image(ov, bytes(4), 1, 1, 4)
            return
        # drawn in source-frame coordinates; the display branch may be scaled down (ov_wh)
        sc = ovwh[0] / W
        ox, oy = round(x0 * sc), round(y0 * sc)
        iw, ih = max(1, min(ovwh[0] - ox, round((x1 - x0) * sc))), max(1, min(ovwh[1] - oy, round((y1 - y0) * sc)))
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, iw, ih)
        cr = cairo.Context(surf)
        cr.scale(sc, sc)
        cr.set_source_surface(rec, -x0, -y0)
        cr.paint()
        surf.flush()
        # through ctypes, not PyGObject: see gstfast.set_overlay_image (deadlock otherwise)
        gstfast.set_overlay_image(ov, surf.get_data(), iw, ih, surf.get_stride(), ox, oy)

    def render(self, cr, wh, dets, times):
        W, H = wh
        px, py = self.pad_x, self.pad_y
        sx, sy = self.lb_scale
        cx0, cy0, cw, ch = self.crop
        lw = max(1.5, W / 450)
        cr.select_font_face("Sans", 0, 1)
        weeds, beets = [], []
        for x1, y1, x2, y2, sc, c, kx, ky, kv in dets if self.show_boxes else ():
            x1, x2, kx = (x1 - px) / sx + cx0, (x2 - px) / sx + cx0, (kx - px) / sx + cx0
            y1, y2, ky = (y1 - py) / sy + cy0, (y2 - py) / sy + cy0, (ky - py) / sy + cy0
            (weeds if c == 1 else beets).append((x1, y1, x2, y2, sc, kx, ky))
        if beets:  # sugar beets: thin green boxes
            rgba(cr, 0.2, 1, 0.3, 0.85)
            cr.set_line_width(lw)
            for x1, y1, x2, y2, *_ in beets:
                cr.rectangle(x1, y1, x2 - x1, y2 - y1)
            cr.stroke()
        if weeds:  # weeds: red boxes + laser crosshairs
            rgba(cr, 1, 0.15, 0.1, 0.95)
            cr.set_line_width(lw * 1.4)
            for x1, y1, x2, y2, *_ in weeds:
                cr.rectangle(x1, y1, x2 - x1, y2 - y1)
            cr.stroke()
            rgba(cr, 1, 1, 0, 1)
            cr.set_line_width(lw)
            cr.save()  # circles are the costly part: coarser curves, faster anti-aliasing (~2x)
            cr.set_tolerance(0.5)
            cr.set_antialias(cairo.ANTIALIAS_FAST)
            for x1, y1, x2, y2, sc, kx, ky in weeds:
                r = max(6, 0.25 * min(x2 - x1, y2 - y1))
                cr.new_sub_path()
                cr.arc(kx, ky, r, 0, 6.2832)
                cr.move_to(kx - 1.6 * r, ky)
                cr.line_to(kx + 1.6 * r, ky)
                cr.move_to(kx, ky - 1.6 * r)
                cr.line_to(kx, ky + 1.6 * r)
            cr.stroke()
            cr.restore()
        cr.set_font_size(max(10, W / 70))
        for boxes, name, col in ((beets, "beet", (0.2, 1, 0.3, 0.85)), (weeds, "weed", (1, 0.15, 0.1, 1))):
            if boxes:  # show_text: ~10x cheaper than text_path + fill
                rgba(cr, *col)
                for x1, y1, x2, y2, sc, *_ in boxes:
                    cr.move_to(x1 + 2, max(y1 - 3, 12))
                    cr.show_text(f"{name} {sc:.2f}")
        if self.cropped:  # region the model sees
            rgba(cr, 1, 1, 1, 0.7)
            cr.set_line_width(max(1, W / 600))
            cr.set_dash([8, 6])
            cr.rectangle(cx0, cy0, cw, ch)
            cr.stroke()
            cr.set_dash([])
        if not self.hud:
            return
        # HUD
        fps = (len(times) - 1) / (times[-1] - times[0]) if len(times) > 2 else 0
        nw = sum(d[5] == 1 for d in dets)
        nb = len(dets) - nw
        util = "--" if self.npu_util is None else f"{self.npu_util:3.0f}%"
        temp = "" if self.npu_temp is None else f"  {self.npu_temp:.0f}\u00b0C"
        zoom = "fit" if self.zoom is None else f"{self.zoom:g}x"
        lines = (
            f"{'Neutron' if self.backend == 'neutron' else 'Ara240'} {fps:4.1f} FPS  infer {self.inf_ms:4.1f} ms  NPU {util}{temp}  |  pre {self.pre_ms:3.1f} ms  post {self.dec_ms:3.1f} ms",
            f"weeds {nw}  beets {nb}  |  zoom {zoom}  |  {self.name}",
        )
        fs = max(12, W / 60)
        cr.set_font_size(fs)
        rgba(cr, 0, 0, 0, 0.6)
        cr.rectangle(0, 0, W, fs * 2.7)
        cr.fill()
        rgba(cr, 1, 1, 1, 1)
        for i, line in enumerate(lines):
            cr.move_to(fs * 0.4, fs * (1.15 + 1.25 * i))
            cr.show_text(line)
        self.draw_buttons(cr, W, H, fs)

    def draw_buttons(self, cr, W, H, fs):
        r = max(14, W / 40)
        cy = H - r * 1.9
        lab = fs * 0.75
        armed = time.monotonic() - self.close_armed < 3.0
        keys = ("Space / L-click", "W / R-click", "Esc / M-click x2")
        cr.set_font_size(lab)
        widths = [cr.text_extents(k).width for k in keys]
        gap = max(2.6 * r, max(widths) + lab)  # centre-to-centre, so key hints never overlap
        x0 = max(1.6 * r, widths[0] / 2 + 8)
        for i, key in enumerate(keys):
            cx = x0 + gap * i
            rgba(cr, 0, 0, 0, 0.55)
            cr.arc(cx, cy, r, 0, 6.2832)
            cr.fill()
            rgba(cr, 1, 1, 1, 0.95)
            if i == 0 and self.paused:  # play triangle
                cr.move_to(cx - r * 0.35, cy - r * 0.5)
                cr.line_to(cx + r * 0.55, cy)
                cr.line_to(cx - r * 0.35, cy + r * 0.5)
                cr.close_path()
                cr.fill()
            elif i == 0:  # pause bars
                bw, bh = r * 0.22, r * 0.9
                cr.rectangle(cx - r * 0.4, cy - bh / 2, bw, bh)
                cr.rectangle(cx + r * 0.18, cy - bh / 2, bw, bh)
                cr.fill()
            elif i == 2:  # close: an X, red disc while waiting for the confirming click
                if armed:
                    rgba(cr, 0.85, 0.1, 0.1, 0.95)
                    cr.arc(cx, cy, r, 0, 6.2832)
                    cr.fill()
                    rgba(cr, 1, 1, 1, 1)
                cr.set_line_width(max(2, r / 6))
                d = r * 0.4
                cr.move_to(cx - d, cy - d)
                cr.line_to(cx + d, cy + d)
                cr.move_to(cx + d, cy - d)
                cr.line_to(cx - d, cy + d)
                cr.stroke()
            else:  # boxes: a box with an aim point, struck through when off
                cr.set_line_width(max(1.5, r / 9))
                if self.show_boxes:
                    rgba(cr, 1, 0.3, 0.25, 1)
                cr.rectangle(cx - r * 0.5, cy - r * 0.4, r, r * 0.8)
                cr.stroke()
                cr.arc(cx, cy, r * 0.12, 0, 6.2832)
                cr.fill()
                if not self.show_boxes:
                    rgba(cr, 1, 1, 1, 0.95)
                    cr.move_to(cx - r * 0.65, cy + r * 0.65)
                    cr.line_to(cx + r * 0.65, cy - r * 0.65)
                    cr.stroke()
            rgba(cr, 0, 0, 0, 0.6)  # key hint under the button
            cr.set_font_size(lab)
            ext = cr.text_extents(key)
            cr.rectangle(cx - ext.width / 2 - 3, cy + r + 2, ext.width + 6, lab * 1.3)
            cr.fill()
            rgba(cr, 1, 1, 1, 0.95)
            cr.move_to(cx - ext.width / 2, cy + r + 2 + lab)
            cr.show_text(key)
        x = x0 + gap * 2 + r * 1.6
        cr.set_font_size(fs * 1.3)
        msgs = (["PAUSED"] if self.paused else []) + ([] if self.show_boxes else ["boxes off"])
        msgs += ["middle-click again to close"] if armed else []
        if msgs:
            rgba(cr, 1, 1, 1, 0.95)
            cr.move_to(x, cy + fs * 0.45)
            cr.show_text("   ".join(msgs))

    # ---------------- NPU utilisation / temperature (ara2-metrics option 6) ----------------
    def start_metrics(self):
        if self.backend != "ara2" or not os.path.exists(HW_METRICS):
            return
        import pty

        mfd, sfd = pty.openpty()  # a tty, so the tool line-buffers its output
        try:
            self.metrics = subprocess.Popen(
                [HW_METRICS], stdin=subprocess.PIPE, stdout=sfd, stderr=sfd, text=True, preexec_fn=_die_with_parent
            )
        except OSError as e:
            print(f"NPU metrics unavailable: {e}", flush=True)
            return
        os.close(sfd)
        self.metrics.stdin.write("6\n")
        self.metrics.stdin.flush()

        def reader():
            buf = b""
            while True:
                try:
                    chunk = os.read(mfd, 4096)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                *done, buf = buf.split(b"\n")
                for line in done:
                    if m := re.search(rb"Utilization\s*:\s*([\d.]+)", line):
                        self.npu_util = float(m.group(1))
                    elif m := re.search(rb"Temperature\s*:\s*([\d.]+)", line):
                        self.npu_temp = float(m.group(1))

        threading.Thread(target=reader, daemon=True).start()

    def stop_metrics(self):
        m = getattr(self, "metrics", None)
        if m and m.poll() is None:
            try:
                m.stdin.write("0\n")
                m.stdin.flush()
                m.wait(2)
            except Exception:
                m.kill()

    def run(self):
        self.start_metrics()
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, lambda: self.toggle_pause() or True)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, lambda: self.toggle_boxes() or True)
        # GLib's signal source can't take real-time signals: a Python handler hands it to the main loop
        signal.signal(signal.SIGRTMIN, lambda *_: GLib.idle_add(self.toggle_headless))
        for sig in (signal.SIGINT, signal.SIGTERM):  # GLib's loop otherwise swallows Ctrl+C
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: self.loop.quit() or False)
        if not self.a.out_dir:
            self.start_input()
        GLib.idle_add(self.start_next)
        if getattr(self.a, "report_every", 0):
            GLib.timeout_add(int(self.a.report_every * 1000), lambda: self.report() or True)
        try:
            self.loop.run()
        except KeyboardInterrupt:
            pass
        if getattr(self, "pipe", None):
            self.pipe.set_state(Gst.State.NULL)
        self.stop_metrics()
        print(f"total inferences: {self.total_inf}", flush=True)


class NeutronStream:
    """One stream on the i.MX95's eIQ Neutron NPU: a TFLite interpreter with NXP's Neutron delegate
    (the layers Neutron can't run go to XNNPACK on the A55) and a thread that runs it. invoke()
    releases the interpreter lock, so decoding and drawing go on meanwhile. Results go through the
    same Demo.invoke_done / Demo.result steps as the Ara240's tensor_filter results."""

    def __init__(self, demo, i):
        try:
            from tflite_runtime.interpreter import Interpreter, load_delegate
        except ImportError:
            from ai_edge_litert.interpreter import Interpreter, load_delegate
        self.demo, self.i = demo, i
        # Loading needs the Neutron driver's lock for itself, inference shares it: with several videos'
        # processes keeping the NPU busy, the last one could wait for ever to load. So a stream holds
        # this gate (a lock on the model file) while it loads, and the others pause before their next run
        self.gate = open(demo.a.model, "rb")
        fcntl.flock(self.gate, fcntl.LOCK_EX)
        self.it = Interpreter(model_path=demo.a.model, experimental_delegates=[load_delegate(NEUTRON_DELEGATE)],
                              num_threads=NEUTRON_THREADS)
        self.it.allocate_tensors()
        self.inp = self.it.get_input_details()[0]["index"]
        idx = {o["name"]: o["index"] for o in self.it.get_output_details()}
        self.outs = [idx[f"{b}{k}"] for b in ("box", "cls", "kpt") for k in range(3)]  # decode() order
        self.it.invoke()  # the first run belongs to the loading too
        fcntl.flock(self.gate, fcntl.LOCK_UN)
        self.job = None
        self.cv = threading.Condition()
        threading.Thread(target=self.run, daemon=True, name=f"neutron{i}").start()

    def push(self, frame, seq, gen):
        """Run frame as frame number seq: a ring frame (uint8 view of the input) or, for a
        uint8-input model, the G2D's sample itself (raw_in)."""
        with self.cv:
            self.job = (frame, seq, gen)
            self.cv.notify()

    def run(self):
        d = self.demo
        while True:
            with self.cv:
                while self.job is None:
                    self.cv.wait()
                (frame, seq, gen), self.job = self.job, None
            if not isinstance(frame, np.ndarray):  # the G2D's pixels as they are
                with gstfast.mapped(frame.get_buffer()) as x:
                    self.it.set_tensor(self.inp, x[: d.in_h * d.in_w * 3].reshape(1, d.in_h, d.in_w, 3))
                frame = None  # copied: the G2D may have its buffer back
            else:  # copies: the ring frame is free again
                self.it.set_tensor(self.inp, (frame if d.raw_in else frame.view(np.int8))[None])
            fcntl.flock(self.gate, fcntl.LOCK_SH)  # waits while another stream loads
            fcntl.flock(self.gate, fcntl.LOCK_UN)
            t0 = time.perf_counter()
            self.it.invoke()
            d.inf_ms = 0.9 * d.inf_ms + 0.1 * (time.perf_counter() - t0) * 1000
            if gen != d.gen:  # the pipeline was rebuilt meanwhile (next clip, headless...)
                continue
            outs = [self.it.get_tensor(k) for k in self.outs]  # copies, before the next frame runs
            d.invoke_done(self.i, seq)  # may hand this stream the next frame at once
            d.result(seq, lambda: decode(outs, conf=d.conf, qparams=d.qp))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--model", required=True)
    ap.add_argument("--ioparams", help="Ara240 model's ioparams.json (not needed for a Neutron .tflite model)")
    ap.add_argument("--weed-conf", type=float, default=0.55)
    ap.add_argument("--beet-conf", type=float, default=0.55)
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--display-sink", default="imxvideoconvert_g2d ! waylandsink fullscreen=true sync=true",
                    help="GStreamer tail for the display branch (e.g. 'fakesink sync=true' to benchmark without a screen)")
    ap.add_argument("--streams", type=int, default=2, help="parallel tensor_filter instances (overlap transfer and compute)")
    ap.add_argument("--scales", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "video_scales.json"),
                    help="per-video zoom table (filename prefix -> scale, cx, cy); missing = fit whole frame")
    ap.add_argument("--out-dir", help="write annotated JPEG frames instead of displaying")
    ap.add_argument("--report-every", type=float, default=0, help="print stats + capture->aim timing every N seconds")
    ap.add_argument("--headless", action="store_true", help="inference and stats only, nothing on the screen")
    a = ap.parse_args()
    os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/0")
    os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")
    Gst.init(None)
    Demo(a).run()


if __name__ == "__main__":
    main()
