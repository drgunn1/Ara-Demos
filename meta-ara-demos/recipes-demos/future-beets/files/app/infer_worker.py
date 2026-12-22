#!/usr/bin/env python3
"""Inference for one video of the Qt app's 2x2 mosaic, in a process of its own.

Four inference engines inside the app shared one Python interpreter lock: frame preparation and
result decoding of four videos (plus Qt) needed more than the one core's worth of Python that the
lock allows, so each video got ~12 inferences/s, ~200 ms behind, although the Ara240 could do more.
Here each video's inference has its own process and its own lock:

  app (weed_demo_qt.py): VPU decode -> G2D -> tee -> display (overlay, waylandsink)
                                                 '-> G2D RGB (model fit) -> unixfdsink  (DMA buffers, no copies)
  this process:          unixfdsrc -> int8 (weed_demo.Demo.on_frame) -> tensor_filter(ara2) -> decode
                         -> stdout:  R <json detections>            one line per result
                                     S <json statistics>            every 0.5 s
  stdin (from the app):  src <socket> <W> <H> <video name>   (re)connect: the app has (re)built its pipeline
                         quit

The NPU pipeline (and the model on the Ara240) stays loaded for the life of the process; only the
unixfdsrc side is rebuilt when the app moves to the next clip.
"""
import argparse
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cv2  # noqa: E402

import weed_demo  # noqa: E402
from weed_demo import GLib, Gst, gstfast  # noqa: E402


class Worker(weed_demo.Demo):
    def __init__(self, a):
        super().__init__(a)
        self.streams = a.streams  # frames in flight (the app decides: weed_demo_qt.auto_frames, or the panel)
        self.lazy_pre = True  # prepare a frame only when the NPU can take it
        self.out_lock = threading.Lock()
        self.src_pipe = None
        self.src_key = None
        self.sent = -1
        shape = (self.in_h, self.in_w, 3) if self.hwc else (3, self.in_h, self.in_w)
        self.ring = gstfast.Ring(self.streams + 3, shape, fill=self.lut[114])
        # Ara240: the tensor_filter chains; Neutron: interpreter threads, and this idle pipeline only
        # gives the clock for the timing stamps
        p = Gst.parse_launch(self.npu_desc() or "appsrc name=clock is-live=true ! fakesink")
        self.wire_npu(p)
        p.set_state(Gst.State.PLAYING)
        self.pipe = p  # clock for the timing stamps (now_rt)
        GLib.timeout_add(500, self.send_stats)

    def emit(self, kind, obj):
        line = f"{kind} {json.dumps(obj, separators=(',', ':'))}\n"
        try:
            with self.out_lock:
                sys.stdout.write(line)
                sys.stdout.flush()
        except (BrokenPipeError, ValueError):  # the app has gone
            os._exit(0)

    # ---- the app's frames ----
    def source(self, sock, W, H, name):
        """(Re)connect to the app's unixfdsink for a W x H video."""
        if self.src_pipe is not None:
            self.src_pipe.set_state(Gst.State.NULL)
            self.src_pipe = None
        self.fit(name, W, H)
        self.frame_wh = (W, H)
        for f in self.ring.frames:  # letterbox for this frame size (grey 114)
            f[:] = self.lut[114]
        with self.lock:
            self.pending = self.pending_raw = None
            self.dets, self.stamps, self.lags, self.lag = [], {}, [], None
        self.src_key = key = (sock, W, H, name)
        p = Gst.parse_launch(f'unixfdsrc socket-path="{sock}" ! '
                             "appsink name=pre emit-signals=true sync=false async=false max-buffers=1 drop=true")
        p.get_by_name("pre").connect("new-sample", self.on_frame)
        bus = p.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.on_src_msg, key)
        self.src_pipe = p
        p.set_state(Gst.State.PLAYING)
        return False

    def on_src_msg(self, bus, msg, key):
        # the app rebuilt its pipeline (next clip, headless...) or isn't ready yet: try again shortly,
        # unless it has told us about a newer one meanwhile
        if msg.type in (Gst.MessageType.EOS, Gst.MessageType.ERROR) and key == self.src_key:
            if self.src_pipe is not None:
                self.src_pipe.set_state(Gst.State.NULL)
                self.src_pipe = None
            GLib.timeout_add(300, lambda: key == self.src_key and self.source(*key))

    # ---- results ----
    def result(self, seq, decode_outputs):  # every NPU result (Ara240 or Neutron) comes through here
        super().result(seq, decode_outputs)
        with self.lock:
            if self.last_seq == self.sent:
                return
            self.sent, dets = self.last_seq, list(self.dets)
        self.emit("R", [[round(v, 1) if i != 4 else round(v, 3) for i, v in enumerate(d[:8])] for d in dets])

    def build_overlay(self):  # no display here: the app draws the boxes
        pass

    def send_stats(self):
        with self.lock:
            t = list(self.inf_times)
            lag = self.lag
        fps = (len(t) - 1) / (t[-1] - t[0]) if len(t) > 2 and time.perf_counter() - t[-1] < 1.0 else 0.0
        self.emit("S", {"fps": round(fps, 2), "inf_ms": round(self.inf_ms, 2), "pre_ms": round(self.pre_ms, 2),
                        "dec_ms": round(self.dec_ms, 2), "lag": lag, "skipped": self.skipped,
                        "total": self.total_inf})
        return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--ioparams", help="Ara240 model's ioparams.json (not needed for a Neutron .tflite model)")
    ap.add_argument("--weed-conf", type=float, default=0.55)
    ap.add_argument("--beet-conf", type=float, default=0.55)
    ap.add_argument("--scales", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "video_scales.json"))
    ap.add_argument("--cv-threads", type=int, default=1, help="OpenCV threads for the int8 conversion")
    ap.add_argument("--streams", type=int, default=1, help="frames in flight to the NPU")
    a = ap.parse_args()
    a.videos, a.loop, a.out_dir, a.headless = [], True, None, True
    Gst.init(None)
    cv2.setNumThreads(a.cv_threads)
    w = Worker(a)

    def commands():
        for line in sys.stdin:
            parts = line.split(" ", 4)
            if parts[0] == "src" and len(parts) == 5:
                GLib.idle_add(w.source, parts[1], int(parts[2]), int(parts[3]), parts[4].rstrip("\n"))
            elif parts[0].strip() == "quit":
                break
        GLib.idle_add(w.loop.quit)  # quit, or the app has gone (stdin closed)

    threading.Thread(target=commands, daemon=True).start()
    try:
        w.loop.run()
    except KeyboardInterrupt:
        pass
    if w.src_pipe is not None:
        w.src_pipe.set_state(Gst.State.NULL)
    w.pipe.set_state(Gst.State.NULL)


if __name__ == "__main__":
    main()
