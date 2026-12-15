"""Video sources for the weed demo: files and live cameras.

Cameras:
  * V4L2 (v4l2src): USB UVC webcams, and MIPI sensors that output YUV themselves (via the ISI)
  * libcamera (libcamerasrc): raw-Bayer MIPI sensors that need the i.MX95 ISP, e.g. NXP's OS08A20
    module (boot with imx95-19x19-frdm-pro-os08a20-isp.dtb). Used only for cameras with no
    usable V4L2 mode; UVC cameras also appear in libcamera and are taken from V4L2 instead.

A source is a string, so it can sit in the demo's play list next to file paths:
    /path/clip.mp4                                                  a file
    camera:<device or libcamera id>|<jpeg|raw|libcamera>|<fmt>|<w>|<h>|<fps>|<name>

source_head(src) is the GStreamer front of the pipeline, ending in BGRx frames:
    files:      H.264 MP4 -> VPU decoder (v4l2h264dec); anything else -> decodebin3
    MJPEG:      v4l2src -> jpegdec (software; the hardware decoder scrambles UVC MJPEG)
    raw:        v4l2src (YUY2 / NV12 ...)
    libcamera:  libcamerasrc (ISP output, NV12 / YUY2 ...)
    then imxvideoconvert_g2d -> BGRx

WEED_LIBCAMERA_ALL=1 also lists UVC cameras through libcamera (to test that path without MIPI).
"""
import os
import re

# NXP's libcamera matches raw MIPI sensors (OS08A20) with its plain "imx8-isi" handler first, which has
# no ISP and offers only Bayer. Put the Neo ISP handler first (must be set before libcamera starts).
os.environ.setdefault("LIBCAMERA_PIPELINES_MATCH_LIST", "nxp/neo,uvcvideo,imx8-isi")

from gi.repository import Gst  # noqa: E402

CAMERA = "camera:"
# what to aim for when picking a camera mode: the model input is 1024x576 (16:9)
TARGET_W, TARGET_H, MIN_FPS = 1024, 576, 25


def is_camera(src):
    return src.startswith(CAMERA)


def parse_camera(src):
    dev, kind, fmt, w, h, fps, name = src[len(CAMERA):].split("|", 6)
    return dict(device=dev, kind=kind, format=fmt, width=int(w), height=int(h), fps=int(fps), name=name)


def usb_link(dev):
    """USB link of a V4L2 camera, e.g. /dev/video61: (link speed in Mbit/s, USB version the camera
    supports as a float, e.g. 3.1), or None when it isn't a USB camera."""
    try:
        node = os.path.realpath(f"/sys/class/video4linux/{os.path.basename(dev)}/device")
        usb = os.path.dirname(node)  # the interface's parent is the USB device
        with open(os.path.join(usb, "speed")) as f:
            speed = float(f.read())
        with open(os.path.join(usb, "version")) as f:
            version = float(f.read())
        return speed, version
    except (OSError, ValueError):
        return None


def usb_text(link):
    """('5 Gbit/s (USB 3)', ok) for a usb_link() result; ok is False for a USB 3 camera on a slower link."""
    speed, version = link
    name = {1.5: "1.5 Mbit/s (USB 1)", 12: "12 Mbit/s (USB 1)", 480: "480 Mbit/s (USB 2)"}.get(
        speed, f"{speed / 1000:g} Gbit/s (USB 3)")
    return name, not (version >= 3 and speed < 5000)


def camera_source(dev, kind, fmt, w, h, fps, name):
    return f"{CAMERA}{dev}|{kind}|{fmt}|{w}|{h}|{fps}|{name}"


def output_size(c):
    """(W, H) of the frames the app gets from a camera (parse_camera dict). The i.MX95 ISP
    (NXP neo libcamera handler) only outputs the sensor's own modes (OS08A20: 1920x1080 or
    3840x2160), so a larger frame is scaled down to the model's width on the G2D, in the same
    pass that converts it to BGRx: inference pre-processing and the display then work on a
    1024x576 frame, as with the clips, instead of 2.25x the pixels."""
    w, h = c["width"], c["height"]
    if c["kind"] != "libcamera" or "usb" in c["device"] or w <= TARGET_W:
        return w, h
    return TARGET_W, round(h * TARGET_W / w / 8) * 8


def describe(src):
    """Short human label."""
    if is_camera(src):
        c = parse_camera(src)
        if c["kind"] == "libcamera":  # the ISP sets the rate (libcamera doesn't report it)
            ow, oh = output_size(c)
            scaled = "" if (ow, oh) == (c["width"], c["height"]) else f" -> {ow}×{oh}"
            return f"Camera: {c['name']}  ({c['width']}×{c['height']} {c['format']} via ISP{scaled})"
        fmt = "MJPEG" if c["kind"] == "jpeg" else c["format"]
        return f"Camera: {c['name']}  ({c['width']}×{c['height']} {fmt} {c['fps']} fps)"
    return os.path.basename(src)


def size_of(src):
    """(W, H) for a camera source; None for files (ask the Discoverer)."""
    if is_camera(src):
        return output_size(parse_camera(src))
    return None


def source_head(src):
    if is_camera(src):
        c = parse_camera(src)
        dev, w, h, fps = c["device"], c["width"], c["height"], c["fps"]
        if c["kind"] == "libcamera":  # ISP pipeline picks the frame rate; ask only for size + format
            # MIPI (ISI / ISP) frames are contiguous DMA buffers the G2D can blit; a USB camera seen
            # through libcamera hands over ordinary memory ("Can't get physical address"): CPU convert
            conv = "videoconvert" if "usb" in dev else "imxvideoconvert_g2d"
            ow, oh = output_size(c)
            size = "" if (ow, oh) == (w, h) else f",width={ow},height={oh}"  # G2D scales (output_size)
            return (f'libcamerasrc camera-name="{dev}" ! video/x-raw,format={c["format"]},width={w},height={h} ! '
                    f"{conv} ! video/x-raw,format=BGRx{size} ! tee name=t ")
        # UVC webcams stretch exposure (dropping to ~10 fps) in dim light unless told not to;
        # v4l2src's extra-controls didn't stick on the C270, so set it with v4l2-ctl
        _set_ctrl(dev, "exposure_dynamic_framerate", 0)
        if c["kind"] == "jpeg":
            # software JPEG decode: the i.MX95 hardware decoder (v4l2jpegdec) scrambles the C270's MJPEG
            # (non-standard padding bytes that libjpeg skips); jpegdec keeps 30 fps at 1024x576.
            # Colour conversion on the G2D: CPU videoconvert took ~24 ms/frame and queued frames
            # (capture -> app 65 ms vs 47 ms with the G2D)
            return (f"v4l2src device={dev} io-mode=mmap ! image/jpeg,width={w},height={h},framerate={fps}/1 ! "
                    "queue max-size-buffers=2 ! jpegdec ! imxvideoconvert_g2d ! video/x-raw,format=BGRx ! tee name=t ")
        return (f"v4l2src device={dev} ! video/x-raw,format={c['format']},width={w},height={h},framerate={fps}/1 ! "
                "imxvideoconvert_g2d ! video/x-raw,format=BGRx ! tee name=t ")
    if src.lower().endswith((".mp4", ".m4v", ".mov")):
        try:
            if _is_h264(src):
                return (f'filesrc location="{src}" ! qtdemux ! h264parse ! v4l2h264dec ! imxvideoconvert_g2d ! '
                        "video/x-raw,format=BGRx ! tee name=t ")
        except Exception:
            pass
    return f'filesrc location="{src}" ! decodebin3 ! imxvideoconvert_g2d ! video/x-raw,format=BGRx ! tee name=t '


def _set_ctrl(dev, name, value):
    """Set a V4L2 control if the device has it (quietly does nothing otherwise)."""
    import subprocess

    try:
        out = subprocess.run(["v4l2-ctl", "-d", dev, "--list-ctrls"], capture_output=True, text=True, timeout=3).stdout
        if re.search(r"\b" + re.escape(name) + r"\b", out):
            subprocess.run(["v4l2-ctl", "-d", dev, f"--set-ctrl={name}={value}"], capture_output=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        pass


def _is_h264(path):
    from gi.repository import GstPbutils

    info = GstPbutils.Discoverer.new(5 * Gst.SECOND).discover_uri(Gst.filename_to_uri(os.path.abspath(path)))
    v = info.get_video_streams()
    return bool(v) and v[0].get_caps().get_structure(0).get_name() == "video/x-h264"


# ---------------- camera discovery ----------------
_INT = r"\(int\)(?:\{([^}]*)\}|(\d+))"
_FPS = r"framerate=\(fraction\)(?:\{([^}]*)\}|\[([^\]]*)\]|(\d+/\d+))"


def _ints(m):
    return [int(v) for v in (m.group(1) or m.group(2)).replace(" ", "").split(",") if v]


def _fps(s):
    m = re.search(_FPS, s)
    if not m:
        return []
    vals = re.findall(r"(\d+)/(\d+)", m.group(1) or m.group(2) or m.group(3))
    return [int(a) / int(b) for a, b in vals]


def modes(caps):
    """All (kind, format, w, h, fps) a device offers, from its caps string."""
    out = []
    for i in range(caps.get_size()):
        s = caps.get_structure(i).to_string()
        name = s.split(",", 1)[0]
        if name == "image/jpeg":
            kind, fmt = "jpeg", "MJPEG"
        elif name == "video/x-raw":
            f = re.search(r"format=\(string\)(\w+)", s)
            if not f or f.group(1) in ("DMA_DRM", "ENCODED"):
                continue
            kind, fmt = "raw", f.group(1)
        else:
            continue
        mw, mh = re.search(r"width=" + _INT, s), re.search(r"height=" + _INT, s)
        if not (mw and mh):
            continue
        for w in _ints(mw):
            for h in _ints(mh):
                for fps in _fps(s) or [30.0]:
                    out.append((kind, fmt, w, h, fps))
    return out


def best_mode(ms):
    """Pick the mode nearest the model input at >= 25 fps; prefer 16:9, then raw over MJPEG."""
    def score(m):
        kind, fmt, w, h, fps = m
        fast = fps >= MIN_FPS
        area = abs(w * h - TARGET_W * TARGET_H) / (TARGET_W * TARGET_H)
        wide = abs(w / h - 16 / 9) < 0.02
        pref = {"NV12": 0, "YUY2": 1}.get(fmt, 2)  # formats the G2D path is tested with
        return (not fast, round(area, 2), not wide, kind == "jpeg", -fps, w > 1920, pref)

    usable = [m for m in ms if m[2] >= 320 and m[2] <= 1920 and m[2] % 2 == 0 and m[3] % 2 == 0]
    return min(usable, key=score) if usable else None


def _libcamera_info(props):
    """(camera id, pipeline handler, model) for a libcamera device, else None."""
    if props is None or props.get_name() != "camera-properties":
        return None
    handler = props.get_string("api.libcamera.PipelineHandler") if props.has_field("api.libcamera.PipelineHandler") else ""
    model = props.get_string("api.libcamera.Model") if props.has_field("api.libcamera.Model") else ""
    return handler, model


def camera_monitor():
    """A device monitor for cameras. libcamera allows one camera manager per process, so an app
    should keep one monitor running and pass it to list_cameras() (a second one finds no cameras)."""
    mon = Gst.DeviceMonitor()
    mon.add_filter("Video/Source", None)
    mon.add_filter("Source/Video", None)
    return mon


def list_cameras(mon=None):
    """Camera sources (best mode each): V4L2 capture devices first, then libcamera-only cameras."""
    own = mon is None
    if own:
        mon = camera_monitor()
        mon.start()
    cams, seen, libcams = [], set(), []
    try:
        for d in mon.get_devices():
            props = d.get_properties()
            lc = _libcamera_info(props)
            if lc is not None:
                libcams.append((d, *lc))
                continue
            if props is None or not props.has_field("device.path"):
                continue  # pipewire duplicates of the same camera
            if props.has_field("device.api") and props.get_string("device.api") != "v4l2":
                continue
            dev = props.get_string("device.path")
            if dev in seen:
                continue
            m = best_mode(modes(d.get_caps()))
            if m is None:
                continue  # e.g. a raw-Bayer MIPI sensor on the ISI: needs the ISP (libcamera)
            seen.add(dev)
            kind, fmt, w, h, fps = m
            cams.append(camera_source(dev, kind, fmt, w, h, int(fps), d.get_display_name()))
        everything = os.environ.get("WEED_LIBCAMERA_ALL") == "1"
        for d, handler, model in libcams:
            if handler == "uvcvideo" and not everything:
                continue  # already listed through V4L2
            m = best_mode([m for m in modes(d.get_caps()) if m[0] == "raw"])
            if m is None:
                continue
            _, fmt, w, h, fps = m
            cid = d.get_display_name()  # libcamera camera id, e.g. /base/soc/.../os08a20@36
            name = model or cid.rsplit("/", 1)[-1]
            cams.append(camera_source(cid, "libcamera", fmt, w, h, int(fps), f"{name} (libcamera)"))
    finally:
        if own:
            mon.stop()
    return cams
