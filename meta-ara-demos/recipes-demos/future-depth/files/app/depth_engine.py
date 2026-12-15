#!/usr/bin/env python3
"""Future Depth engine: monocular depth with Meta's DINOv3 (ViT-B/16) on the NXP Ara240.

  file (VPU decode) / camera -> BGRx -> [centre crop to 16:9] -> tee
     |- inference: G2D -> 512x288 RGB -> int8 (one table lookup) -> tensor_filter(ara2) x2 -> appsink
     |             -> int8 depth 256x144 -> colour table (range auto / fixed) -> appsrc -> depth view
     '- camera view: G2D -> waylandsink

The int8 depth map is coloured with one 256-entry table (q -> BGR), rebuilt when the range
changes, so post-processing is a lookup plus a 2x resize (about 1 ms on the A55).

  python3 depth_engine.py --model model/model.dvm --ioparams ioparams.json --loop clip.mp4
"""
import argparse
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
from gi.repository import GLib, Gst, GstVideo  # noqa: E402,F401  (GstVideo: waylandsink's VideoOverlay methods)

import cv2  # noqa: E402
import numpy as np  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gstfast  # noqa: E402
import sources  # noqa: E402

# Depth runs at ~14 FPS on the Ara240, so a 15 fps camera mode is fast enough: this lets uncompressed
# modes win over MJPEG (e.g. Logitech BRIO on USB 2.0: 1024x576 YUYV at 15 fps; MJPEG is decoded on the CPU)
sources.MIN_FPS = 15

HW_METRICS = "/usr/libexec/ara2/scripts/hw_metrics.out"  # what ara2-metrics runs
ASPECT = 16 / 9
DEPTH_SHOW_W, DEPTH_SHOW_H = 512, 288  # coloured depth image handed to the depth view
FIXED_RANGES = (2.0, 5.0, 10.0)  # metres, for "Range" (after Auto)
COLORMAPS = (("Inferno", cv2.COLORMAP_INFERNO), ("Turbo", cv2.COLORMAP_TURBO), ("Grey", None))


def _die_with_parent():
    import ctypes

    ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


class DepthEngine:
    def __init__(self, a):
        self.a = a
        self.streams = a.streams
        io = json.load(open(a.ioparams))
        inp = io["inputs"]["input_list"][0]
        out = io["outputs"]["output_list"][0]
        # model input: 1 x H x W x 3 int8 (interleaved RGB as the G2D writes it), float domain 0..255
        size = inp["size"]
        self.in_h, self.in_w = size[1], size[2]
        x = np.arange(256, dtype=np.float64) * a.input_scale
        self.lut_in = np.clip(np.round(x / inp["inputQn"]) + inp["inputOffset"], -128, 127).astype(np.int8).view(np.uint8)
        # model output: 1 x 1 x h x w int8 depth, metres = Qn * (q - offset)
        self.out_qn, self.out_off = out["outputQn"], out["offset"]
        self.out_h, self.out_w = out["size"][-2], out["size"][-1]
        q = np.arange(-128, 128, dtype=np.float64)
        self.q_to_m = (self.out_qn * (q - self.out_off)).astype(np.float32)  # index: q + 128
        # optional correction measured against the float model (depth_lut.json beside ioparams.json:
        # 256 metres values, index q + 128): int8 DINOv3 reads consistently too far without it
        lut = os.path.join(os.path.dirname(os.path.abspath(a.ioparams)), "depth_lut.json")
        if os.path.exists(lut):
            t = np.asarray(json.load(open(lut)), np.float32)
            if t.shape == (256,):
                self.q_to_m = t
                print(f"depth table: {lut}", flush=True)
        self.lock = threading.Lock()
        self.loop = GLib.MainLoop()
        self.files, self.idx = list(a.videos), 0
        self.pipe = None
        self.paused = False
        self.headless = bool(getattr(a, "headless", False))
        self.range_mode = 0  # 0 = auto, else FIXED_RANGES[mode - 1]
        self.cmap = 0
        self.lo = self.hi = None  # displayed range, metres (auto: smoothed 2nd / 98th percentile)
        self.centre_m = self.near_m = None
        self.inf_times, self.inf_ms, self.pre_ms, self.post_ms = [], 0.0, 0.0, 0.0
        self.total_inf = 0
        self.npu_util = self.npu_temp = None
        self.lags, self.lag = [], None
        self.stamps = {}
        self.frame_wh = None
        self.name = self.source = ""
        self.disp, self.disp_sink, self.depth_sink, self.cam_sink = [], None, None, None
        self.lat_n = 0
        self.dsrc = None
        self.dring = gstfast.Ring(4, (DEPTH_SHOW_H, DEPTH_SHOW_W, 4))
        self.last_q = None  # newest int8 depth map (for redraws while paused)

    # ---------------- pipeline ----------------
    def video_size(self, path):
        from gi.repository import GstPbutils

        info = GstPbutils.Discoverer.new(5 * Gst.SECOND).discover_uri(Gst.filename_to_uri(os.path.abspath(path)))
        v = info.get_video_streams()[0]
        return v.get_width(), v.get_height()

    def crop(self, W, H):
        """Centre crop to the model's 16:9, so the camera view shows exactly what the model sees."""
        if abs(W / H - ASPECT) < 0.01:
            return "", (W, H)
        if W / H > ASPECT:
            cw, ch = round(H * ASPECT) // 2 * 2, H
        else:
            cw, ch = W, round(W / ASPECT) // 2 * 2
        x0, y0 = (W - cw) // 2, (H - ch) // 2
        return f"videocrop left={x0} top={y0} right={W - x0 - cw} bottom={H - y0 - ch} ! ", (cw, ch)

    def npu_desc(self):
        caps = f"other/tensors,num_tensors=1,format=static,dimensions=3:{self.in_w}:{self.in_h}:1,types=int8,framerate=0/1"
        return "".join(
            f'appsrc name=src{i} is-live=true format=time caps="{caps}" ! '
            f"tensor_filter name=nn{i} framework=ara2 model={self.a.model} latency=1 ! "
            f"queue max-size-buffers=1 leaky=downstream ! "
            f"appsink name=inf{i} emit-signals=true sync=false async=false max-buffers=1 drop=true "
            for i in range(self.streams))

    def display_tails(self):
        """GStreamer tails of the camera and depth views (the Qt app names its sinks)."""
        return (self.a.cam_sink, self.a.depth_sink)

    def build(self, path):
        W, H = sources.size_of(path) or self.video_size(path)
        crop, (cw, ch) = self.crop(W, H)
        self.frame_wh = (W, H)
        self.crop_wh = (cw, ch)
        cam_tail, depth_tail = self.display_tails()
        if self.headless:
            cam = "t. ! queue name=dq max-size-buffers=2 leaky=downstream ! fakesink name=hs sync=true "
            # no depth branch: an appsrc nobody pushes to keeps its sink from prerolling, the pipeline
            # never reaches PLAYING, and the camera branch's sync=true fakesink stalls everything
            depth = ""
        else:
            cam = f"t. ! queue name=dq max-size-buffers=2 leaky=downstream ! {crop}{cam_tail} "
            dcaps = f"video/x-raw,format=BGRx,width={DEPTH_SHOW_W},height={DEPTH_SHOW_H},framerate=0/1"
            depth = f'appsrc name=dsrc is-live=true format=time caps="{dcaps}" ! queue max-size-buffers=1 leaky=downstream ! {depth_tail} '
        desc = (
            sources.source_head(path)
            + f"t. ! queue max-size-buffers=1 leaky=downstream ! {crop}imxvideoconvert_g2d ! "
            f"video/x-raw,format=RGB,width={self.in_w},height={self.in_h} ! "
            "appsink name=pre emit-signals=true sync=false async=false max-buffers=1 drop=true "
            + self.npu_desc() + cam + depth)
        p = Gst.parse_launch(desc)
        self.appsrcs = [p.get_by_name(f"src{i}") for i in range(self.streams)]
        self.nns = [p.get_by_name(f"nn{i}") for i in range(self.streams)]
        self.busy = [False] * self.streams
        self.pending = None
        self.seq, self.last_seq, self.newest_done = 0, -1, -1
        self.ring = gstfast.Ring(self.streams + 3, (self.in_h, self.in_w, 3))
        for i, nn in enumerate(self.nns):
            nn.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self.on_invoke_done, i)
            p.get_by_name(f"inf{i}").connect("new-sample", self.on_tensor)
        p.get_by_name("pre").connect("new-sample", self.on_frame)
        self.dsrc = p.get_by_name("dsrc")

        def on_event(pad, info):  # appsrcs never end by themselves: pass the file's EOS on
            if info.get_event().type == Gst.EventType.EOS:
                with self.lock:
                    self.pending = None
                for src in self.appsrcs + [self.dsrc]:
                    if src is not None:
                        src.emit("end-of-stream")
            return Gst.PadProbeReturn.OK

        p.get_by_name("t").get_static_pad("sink").add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, on_event)
        self.cam_sink = p.get_by_name("ws_cam")
        self.depth_sink = p.get_by_name("ws_depth")
        self.disp_sink = p.get_by_name("hs") or self.cam_sink or self.find_sink(p)
        bus = p.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.on_msg)
        return p

    @staticmethod
    def find_sink(p):
        it = p.iterate_sinks()
        while True:
            res, el = it.next()
            if res != Gst.IteratorResult.OK:
                return None
            if el.get_factory().get_name() in ("waylandsink", "fakesink", "multifilesink"):
                return el

    def start_next(self):
        if self.idx >= len(self.files):
            if not self.a.loop:
                self.loop.quit()
                return False
            self.idx = 0
        path = self.files[self.idx]
        self.idx += 1
        self.name, self.source = sources.describe(path), path
        print(f"playing {self.name}", flush=True)
        self.usb = None  # (Mbit/s, camera's USB version) for a USB camera
        if sources.is_camera(path):
            c = sources.parse_camera(path)
            self.usb = sources.usb_link(c["device"]) if c["kind"] != "libcamera" else None
            if self.usb:
                text, ok = sources.usb_text(self.usb)
                print(f"  USB link {text}" + ("" if ok else
                      f": this is a USB {self.usb[1]:g} camera, so it is limited to slower modes. Use a USB 3 "
                      "cable and port, and at the board's USB-C port try the plug the other way round"), flush=True)
        with self.lock:
            self.lags, self.lag, self.stamps = [], None, {}
            self.lo = self.hi = None
        self.paused = False
        self.pipe = self.build(path)
        self.pipe.set_state(Gst.State.PLAYING)
        return False

    def play_sources(self, srcs):
        self.stop()
        self.files, self.idx = list(srcs), 0
        self.start_next()

    def stop(self):
        if self.pipe is not None:
            self.pipe.set_state(Gst.State.NULL)
            self.pipe = None
        self.cam_sink = self.depth_sink = self.disp_sink = self.dsrc = None
        with self.lock:
            self.inf_times, self.lag = [], None

    def restart_current(self):
        pos = None
        if self.pipe is not None:
            ok, p = self.pipe.query_position(Gst.Format.TIME)
            pos = p if ok and p > 0 else None
            self.stop()
        self.idx = max(self.idx - 1, 0)
        self.start_next()
        if pos and not sources.is_camera(self.source) and self.pipe is not None:
            self.pipe.get_state(3 * Gst.SECOND)
            self.pipe.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT, pos)

    def on_msg(self, bus, msg):
        if msg.type == Gst.MessageType.EOS:
            self.report()
            self.stop()
            GLib.idle_add(self.start_next)
        elif msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            print(f"ERROR {err.message}\n{dbg}", flush=True)
            self.stop()
            GLib.timeout_add(500, self.start_next)

    # ---------------- controls ----------------
    def toggle_pause(self, *_):
        if self.pipe is None:
            return False
        self.paused = not self.paused
        if sources.is_camera(self.source):  # a live camera can't pause: hold the picture instead
            self.set_hold(self.paused)
        else:
            self.pipe.set_state(Gst.State.PAUSED if self.paused else Gst.State.PLAYING)
        print("paused" if self.paused else "resumed", flush=True)
        return False

    def set_hold(self, on):
        pad = self.pipe.get_by_name("t").get_static_pad("sink")
        if on:
            self.hold = pad.add_probe(Gst.PadProbeType.BUFFER, lambda *_: Gst.PadProbeReturn.DROP)
        elif getattr(self, "hold", None):
            pad.remove_probe(self.hold)
            self.hold = None

    def toggle_headless(self, *_):
        self.headless = not self.headless
        print(f"headless {'on' if self.headless else 'off'}", flush=True)
        self.restart_current()
        return False

    def next_range(self, *_):
        self.range_mode = (self.range_mode + 1) % (len(FIXED_RANGES) + 1)
        with self.lock:
            self.lo = self.hi = None
        self.redraw()
        return False

    def next_cmap(self, *_):
        self.cmap = (self.cmap + 1) % len(COLORMAPS)
        self.redraw()
        return False

    def range_text(self):
        return "Auto" if self.range_mode == 0 else f"0–{FIXED_RANGES[self.range_mode - 1]:g} m"

    def redraw(self):
        """Colour the last depth map again (range / colours changed while paused)."""
        if self.paused and self.last_q is not None:
            self.show_depth(self.last_q, self.seq)

    # ---------------- pre-processing ----------------
    def now_rt(self):
        p = self.pipe
        clk = p.get_clock() if p else None
        return clk.get_time() - p.get_base_time() if clk else Gst.CLOCK_TIME_NONE

    def on_frame(self, sink):
        s = sink.emit("pull-sample")
        buf = s.get_buffer()
        st = {"cap": buf.pts, "inp": self.now_rt()}
        t0 = time.perf_counter()
        h, w = self.in_h, self.in_w
        stride = (w * 3 + 3) & ~3
        frame = self.ring.next()
        with gstfast.mapped(buf) as x:  # G2D output in place, int8 by table lookup into the NPU frame
            cv2.LUT(x[: h * stride].reshape(h, stride)[:, : w * 3].reshape(h, w, 3), self.lut_in, dst=frame)
        self.pre_ms = 0.9 * self.pre_ms + 0.1 * (time.perf_counter() - t0) * 1000
        st["pre"] = self.now_rt()
        with self.lock:
            free = [i for i, b in enumerate(self.busy) if not b]
            if free:
                self._push(free[0], (frame, st))
            else:
                self.pending = (frame, st)
        return Gst.FlowReturn.OK

    def _push(self, i, item):  # with self.lock held
        frame, st = item
        st["push"] = self.now_rt()
        self.stamps[self.seq] = st
        self.stamps.pop(self.seq - 64, None)
        self.busy[i] = True
        gstfast.Ring.push(self.appsrcs[i], frame, self.seq * Gst.MSECOND)
        self.seq += 1

    def on_invoke_done(self, pad, info, i):
        t = self.now_rt()
        with self.lock:
            seq = info.get_buffer().pts // Gst.MSECOND
            self.newest_done = max(self.newest_done, seq)
            if seq in self.stamps:
                self.stamps[seq]["npu"] = t
            if self.pending is not None:
                item, self.pending = self.pending, None
                self._push(i, item)
            else:
                self.busy[i] = False
        return Gst.PadProbeReturn.OK

    # ---------------- results ----------------
    def on_tensor(self, sink):
        s = sink.emit("pull-sample")
        buf = s.get_buffer()
        seq = buf.pts // Gst.MSECOND
        with self.lock:
            self.inf_times = (self.inf_times + [time.perf_counter()])[-60:]
            self.total_inf += 1
            if seq <= self.last_seq:  # an older frame finished after a newer one
                self.stamps.pop(seq, None)
                return Gst.FlowReturn.OK
            self.last_seq = seq
        with gstfast.mapped_memories(buf) as mems:
            q = mems[0].reshape(self.out_h, self.out_w).view(np.uint8).copy()  # int8 bits; + 128 below
        self.show_depth(q, seq)
        self.lat_n += 1
        if self.lat_n % 10 == 1:  # tensor_filter's average invoke time (us)
            lat = [v for v in (nn.get_property("latency") for nn in self.nns) if v > 0]
            if lat:
                self.inf_ms = sum(lat) / len(lat) / 1000.0
        with self.lock:
            st = self.stamps.pop(seq, None)
            if st is not None and "npu" in st and st["cap"] != Gst.CLOCK_TIME_NONE and seq >= 15:
                st["out"] = self.now_rt()
                self._lag_done(st)
        return Gst.FlowReturn.OK

    def show_depth(self, q, seq):
        """int8 depth (as uint8 bits) -> metres statistics -> colour image -> depth view."""
        t0 = time.perf_counter()
        self.last_q = q
        idx = q ^ 0x80  # int8 bits -> 0..255 table index (q + 128)
        hist = np.bincount(idx.ravel(), minlength=256)
        cdf = np.cumsum(hist) / idx.size
        p02, p98 = self.q_to_m[np.searchsorted(cdf, 0.02)], self.q_to_m[np.searchsorted(cdf, 0.98)]
        h, w = idx.shape
        c = idx[h // 2 - 4: h // 2 + 4, w // 2 - 4: w // 2 + 4]
        self.centre_m = float(np.median(self.q_to_m[c]))
        self.near_m = float(p02)
        with self.lock:
            if self.range_mode:
                lo, hi = 0.0, FIXED_RANGES[self.range_mode - 1]
            elif self.lo is None:
                lo, hi = float(p02), float(p98)
            else:  # smoothed, so the colours don't flicker
                lo, hi = 0.85 * self.lo + 0.15 * float(p02), 0.85 * self.hi + 0.15 * float(p98)
            hi = max(hi, lo + 0.3)
            self.lo, self.hi = lo, hi
        # near = bright: 255 at lo, 0 at hi
        g = np.clip((hi - self.q_to_m) / (hi - lo) * 255.0, 0, 255).astype(np.uint8)
        cmap = COLORMAPS[self.cmap][1]
        if cmap is None:
            table = np.repeat(g[:, None], 3, 1)
        else:
            table = cv2.applyColorMap(np.arange(256, dtype=np.uint8)[:, None], cmap)[g, 0]  # 256 x 3 BGR
        self.table = table
        if self.dsrc is not None and not self.headless:
            frame = self.dring.next()
            bgr = table[idx]  # h x w x 3
            big = cv2.resize(bgr, (DEPTH_SHOW_W, DEPTH_SHOW_H), interpolation=cv2.INTER_LINEAR)
            cv2.cvtColor(big, cv2.COLOR_BGR2BGRA, dst=frame)
            gstfast.Ring.push(self.dsrc, frame, max(self.now_rt(), 0))
        self.post_ms = 0.9 * self.post_ms + 0.1 * (time.perf_counter() - t0) * 1000

    def _lag_done(self, st):
        ms = lambda a, b: (st[b] - st[a]) / 1e6
        self.lags = (self.lags + [(ms("cap", "inp"), ms("inp", "pre"), ms("pre", "push"),
                                   ms("push", "npu"), ms("npu", "out"), ms("cap", "out"))])[-300:]
        if len(self.lags) >= 10:
            a = np.array(self.lags)
            self.lag = {"mean": a.mean(0).round(1).tolist(), "p95": float(np.percentile(a[:, 5], 95))}

    # ---------------- statistics ----------------
    def fps(self):
        with self.lock:
            t = list(self.inf_times)
        return (len(t) - 1) / (t[-1] - t[0]) if len(t) > 2 and not self.paused else 0.0

    def display_fps(self):
        sink = self.disp_sink
        n = gstfast.frames_rendered(sink) if sink is not None else None
        if n is None:
            return None
        now = time.perf_counter()
        self.disp = [x for x in self.disp if now - x[0] < 2.0] + [(now, n)]
        t0, n0 = self.disp[0]
        return (n - n0) / (now - t0) if now - t0 > 0.4 and not self.paused else None

    def report(self):
        L = self.lag["mean"] if self.lag else None
        lag = f", frame->depth {L[5] - (0 if sources.is_camera(self.source) else L[0]):.0f} ms" if L else ""
        shown = ""
        for tag, sink in (("camera", self.cam_sink), ("depth", self.depth_sink)):
            n = gstfast.frames_rendered(sink) if sink is not None else None
            if n is not None:
                last = getattr(self, f"_shown_{tag}", None)
                now = time.perf_counter()
                if last:
                    shown += f", {tag} view {(n - last[1]) / (now - last[0]):.0f} fps"
                setattr(self, f"_shown_{tag}", (now, n))
        print(f"  {self.name}: inference {self.fps():.1f} FPS{shown}, {self.inf_ms:.1f} ms/frame, NPU {self.npu_util}%, "
              f"pre {self.pre_ms:.1f} ms, post {self.post_ms:.1f} ms{lag}, centre {self.centre_m} m", flush=True)

    def start_metrics(self):
        if not os.path.exists(HW_METRICS):
            return
        import pty

        mfd, sfd = pty.openpty()
        try:
            self.metrics = subprocess.Popen([HW_METRICS], stdin=subprocess.PIPE, stdout=sfd, stderr=sfd, text=True,
                                            preexec_fn=_die_with_parent)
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
            except Exception:  # noqa: BLE001
                m.kill()

    def run(self):
        """Without Qt (tests, benchmarks): both views fullscreen sinks or fakesinks."""
        self.start_metrics()
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: self.loop.quit() or False)
        GLib.idle_add(self.start_next)
        if self.a.report_every:
            GLib.timeout_add(int(self.a.report_every * 1000), lambda: self.report() or True)
        if self.a.save_depth:
            def save():
                if self.last_q is not None:
                    np.save(self.a.save_depth, self.q_to_m[self.last_q ^ 0x80])
                    print(f"saved {self.a.save_depth}", flush=True)
                return True
            GLib.timeout_add(3000, save)
        try:
            self.loop.run()
        except KeyboardInterrupt:
            pass
        self.stop()
        self.stop_metrics()
        print(f"total inferences: {self.total_inf}", flush=True)


def add_args(ap):
    ap.add_argument("videos", nargs="*")
    ap.add_argument("--model", required=True)
    ap.add_argument("--ioparams", required=True)
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--streams", type=int, default=1, help="parallel tensor_filter instances (2: ~5%% more FPS, twice the latency)")
    ap.add_argument("--input-scale", type=float, default=1.0, help="model input = pixel value x this")
    ap.add_argument("--report-every", type=float, default=0)
    ap.add_argument("--headless", action="store_true")


def main():
    ap = argparse.ArgumentParser()
    add_args(ap)
    ap.add_argument("--cam-sink", default="imxvideoconvert_g2d ! waylandsink name=ws_cam sync=true")
    ap.add_argument("--depth-sink", default="fakesink name=ws_depth sync=false")
    ap.add_argument("--save-depth", help="every 3 s save the newest depth map (metres, .npy)")
    a = ap.parse_args()
    os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/0")
    os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")
    Gst.init(None)
    DepthEngine(a).run()


if __name__ == "__main__":
    main()
