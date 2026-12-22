"""Zero-copy GstBuffer access from Python through ctypes.

This image's PyGObject has no gst-python overrides, so Gst.Buffer.map() hands Python a *copy*
of the data (bytes), and Gst.Buffer.new_wrapped() copies again. For 1.7 MB frames that is
~2.5 ms per frame on the Cortex-A55. Here buffers are mapped in C and seen by NumPy directly:

    with mapped(gst_buffer) as arr:          # read-only uint8 view of the whole buffer
    buf, arr = new_buffer(nbytes)            # writable uint8 view; then push(appsrc, buf, pts)
    with mapped_memories(gst_buffer) as arrs # one int8 view per GstMemory (tensor outputs)

Every ctypes call releases the GIL, unlike the PyGObject copies.
"""
import contextlib
import ctypes as C
import os

import numpy as np

_gst = C.CDLL("libgstreamer-1.0.so.0")
_app = C.CDLL("libgstapp-1.0.so.0")
_capi = C.pythonapi


class MapInfo(C.Structure):
    _fields_ = [
        ("memory", C.c_void_p),
        ("flags", C.c_int),
        ("data", C.c_void_p),
        ("size", C.c_size_t),
        ("maxsize", C.c_size_t),
        ("user_data", C.c_void_p * 4),
        ("_reserved", C.c_void_p * 4),
    ]


MAP_READ, MAP_WRITE = 1, 2
_gst.gst_buffer_map.argtypes = [C.c_void_p, C.POINTER(MapInfo), C.c_int]
_gst.gst_buffer_map.restype = C.c_int
_gst.gst_buffer_unmap.argtypes = [C.c_void_p, C.POINTER(MapInfo)]
_gst.gst_buffer_new_allocate.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p]
_gst.gst_buffer_new_allocate.restype = C.c_void_p
_gst.gst_buffer_get_size.argtypes = [C.c_void_p]
_gst.gst_buffer_get_size.restype = C.c_size_t
_gst.gst_buffer_n_memory.argtypes = [C.c_void_p]
_gst.gst_buffer_n_memory.restype = C.c_uint
_gst.gst_buffer_peek_memory.argtypes = [C.c_void_p, C.c_uint]
_gst.gst_buffer_peek_memory.restype = C.c_void_p
_gst.gst_memory_map.argtypes = [C.c_void_p, C.POINTER(MapInfo), C.c_int]
_gst.gst_memory_map.restype = C.c_int
_gst.gst_memory_unmap.argtypes = [C.c_void_p, C.POINTER(MapInfo)]
_gst.gst_mini_object_unref.argtypes = [C.c_void_p]
_gst.gst_buffer_new_wrapped_full.argtypes = [C.c_int, C.c_void_p, C.c_size_t, C.c_size_t, C.c_size_t, C.c_void_p, C.c_void_p]
_gst.gst_buffer_new_wrapped_full.restype = C.c_void_p
_gst.gst_buffer_copy.argtypes = [C.c_void_p]
_gst.gst_buffer_copy.restype = C.c_void_p
_app.gst_app_src_push_buffer.argtypes = [C.c_void_p, C.c_void_p]  # takes ownership of the buffer
_app.gst_app_src_push_buffer.restype = C.c_int
_capi.PyCapsule_GetPointer.argtypes = [C.py_object, C.c_char_p]
_capi.PyCapsule_GetPointer.restype = C.c_void_p

# GstBuffer = GstMiniObject (64 bytes on 64-bit) + pool pointer, then pts / dts / duration
_PTS_OFFSET = 72
# PyGObject boxed wrapper (PyGBoxed): PyObject_HEAD, then the C pointer
_BOXED_PTR_OFFSET = C.sizeof(C.c_ssize_t) + C.sizeof(C.c_void_p)


def buffer_ptr(buf):
    """GstBuffer* behind a PyGObject Gst.Buffer."""
    return C.c_void_p.from_address(id(buf) + _BOXED_PTR_OFFSET).value


def gobject_ptr(obj):
    """GObject* behind a PyGObject object (e.g. an appsrc element)."""
    return _capi.PyCapsule_GetPointer(obj.__gpointer__, None)


def _view(info, dtype=np.uint8, writable=False):
    arr = np.ctypeslib.as_array(C.cast(info.data, C.POINTER(C.c_uint8)), (info.size,))
    if not writable:
        arr.flags.writeable = False
    return arr.view(dtype)


@contextlib.contextmanager
def mapped(buf, dtype=np.uint8):
    """Read-only NumPy view of a Gst.Buffer's data (valid inside the with block only)."""
    ptr = buffer_ptr(buf)
    info = MapInfo()
    if not _gst.gst_buffer_map(ptr, C.byref(info), MAP_READ):
        raise RuntimeError("gst_buffer_map failed")
    try:
        yield _view(info, dtype)
    finally:
        _gst.gst_buffer_unmap(ptr, C.byref(info))


@contextlib.contextmanager
def mapped_memories(buf, dtype=np.int8):
    """Read-only NumPy views of each GstMemory of a Gst.Buffer (e.g. one per output tensor)."""
    ptr = buffer_ptr(buf)
    maps = []
    try:
        for i in range(_gst.gst_buffer_n_memory(ptr)):
            mem = _gst.gst_buffer_peek_memory(ptr, i)
            info = MapInfo()
            if not _gst.gst_memory_map(mem, C.byref(info), MAP_READ):
                raise RuntimeError("gst_memory_map failed")
            maps.append((mem, info))
        yield [_view(info, dtype) for _, info in maps]
    finally:
        for mem, info in maps:
            _gst.gst_memory_unmap(mem, C.byref(info))


class NewBuffer:
    """A new GstBuffer (raw pointer) with a writable NumPy view; push() hands it to an appsrc."""

    def __init__(self, nbytes):
        self.ptr = _gst.gst_buffer_new_allocate(None, nbytes, None)
        self.info = MapInfo()
        if not self.ptr or not _gst.gst_buffer_map(self.ptr, C.byref(self.info), MAP_WRITE):
            raise RuntimeError("gst_buffer_new_allocate / map failed")
        self.array = _view(self.info, writable=True)

    def unmap(self):
        if self.info is not None:
            self.array = None
            _gst.gst_buffer_unmap(self.ptr, C.byref(self.info))
            self.info = None

    def push(self, appsrc, pts):
        """Unmap, set PTS (ns) and push; appsrc takes ownership."""
        self.unmap()
        C.c_uint64.from_address(self.ptr + _PTS_OFFSET).value = pts
        ret = _app.gst_app_src_push_buffer(gobject_ptr(appsrc), self.ptr)
        self.ptr = None
        return ret

    def __del__(self):  # never pushed: free it
        if self.ptr:
            self.unmap()
            _gst.gst_mini_object_unref(self.ptr)


class Ring:
    """N preallocated frames, reused in turn and pushed without copying (gst_buffer_new_wrapped_full).

    Safe while fewer than N pushed frames are still alive downstream: here at most one per
    tensor_filter stream plus the waiting one, so N = streams + 2 is enough.
    """

    def __init__(self, n, shape, fill=None):
        self.frames = [np.empty(shape, np.uint8) for _ in range(n)]
        if fill is not None:
            for f in self.frames:
                f[:] = fill
        self.i = 0

    def next(self):
        f = self.frames[self.i]
        self.i = (self.i + 1) % len(self.frames)
        return f

    @staticmethod
    def push(appsrc, frame, pts):
        ptr = _gst.gst_buffer_new_wrapped_full(0, frame.ctypes.data, frame.nbytes, 0, frame.nbytes, None, None)
        C.c_uint64.from_address(ptr + _PTS_OFFSET).value = pts
        return _app.gst_app_src_push_buffer(gobject_ptr(appsrc), ptr)


def push_shared(appsrc, buf, pts):
    """Push a Gst.Buffer's memory (shared, not copied) as a new buffer with its own PTS."""
    ptr = _gst.gst_buffer_copy(buffer_ptr(buf))
    C.c_uint64.from_address(ptr + _PTS_OFFSET).value = pts
    return _app.gst_app_src_push_buffer(gobject_ptr(appsrc), ptr)


# ---- overlay image and display-sink stats, through ctypes ----
# Both go through raw pointers and no PyGObject wrapper: a GdkPixbuf with a Python wrapper that
# the display thread releases calls back into Python (PyGObject's toggle reference) while it
# holds gdkpixbufoverlay's lock, and a Python thread that holds the GIL and waits for that lock
# (set_property) deadlocks with it. ctypes calls also release the GIL.
_gobject = C.CDLL("libgobject-2.0.so.0")
_glib = C.CDLL("libglib-2.0.so.0")
_pixbuf = None  # libgdk_pixbuf, loaded on first use
_glib.g_bytes_new.argtypes = [C.c_void_p, C.c_size_t]
_glib.g_bytes_new.restype = C.c_void_p
_glib.g_bytes_unref.argtypes = [C.c_void_p]
_gobject.g_object_unref.argtypes = [C.c_void_p]
_gst.gst_structure_get_uint64.argtypes = [C.c_void_p, C.c_char_p, C.POINTER(C.c_uint64)]
_gst.gst_structure_get_uint64.restype = C.c_int
_gst.gst_structure_free.argtypes = [C.c_void_p]


def set_overlay_image(element, rgba, width, height, stride, x=0, y=0, show_w=0, show_h=0):
    """Hand an RGBA image (bytes-like, straight from memory) to gdkpixbufoverlay, placed at x, y
    and shown show_w x show_h video pixels (0: its own size; larger: scaled up when blended).

    Image, position and size go in one g_object_set call (no GIL, microseconds apart), so a frame
    almost never sees a new image at the old position.

    Any other element (an identity in front of a G2D, see overlay_is_g2d) gets the image through
    libfbov as overlay composition meta; show_w / show_h aren't supported there."""
    if overlay_is_g2d(element):
        arr = np.frombuffer(rgba, np.uint8)
        _fbov.fbov_set_image(gobject_ptr(element), arr.ctypes.data, width, height, stride, x, y)
        return
    global _pixbuf
    if _pixbuf is None:
        _pixbuf = C.CDLL("libgdk_pixbuf-2.0.so.0")
        _pixbuf.gdk_pixbuf_new_from_bytes.argtypes = [C.c_void_p, C.c_int, C.c_int, C.c_int, C.c_int, C.c_int, C.c_int]
        _pixbuf.gdk_pixbuf_new_from_bytes.restype = C.c_void_p
    arr = np.frombuffer(rgba, np.uint8)
    gb = _glib.g_bytes_new(arr.ctypes.data, arr.nbytes)  # copies
    pb = _pixbuf.gdk_pixbuf_new_from_bytes(gb, 0, 1, 8, width, height, stride)  # RGB colourspace, alpha
    _glib.g_bytes_unref(gb)
    # g_object_set is variadic: pointer arguments go in registers as usual on aarch64 / x86-64 Linux
    _gobject.g_object_set(C.c_void_p(gobject_ptr(element)), b"pixbuf", C.c_void_p(pb),
                          b"offset-x", C.c_int(x), b"offset-y", C.c_int(y),
                          b"overlay-width", C.c_int(show_w), b"overlay-height", C.c_int(show_h), C.c_void_p(0))
    _gobject.g_object_unref(pb)  # the element keeps its own reference


# libfbov.so (fbov.c): draws the boxes on a C thread, see draw_boxes. Built next to this file; when
# it is missing the demo draws with pycairo instead (same picture, but it costs aim time).
try:
    _fbov = C.CDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), "libfbov.so"))
    _fbov.fbov_submit.argtypes = [C.c_void_p, C.c_void_p, C.c_int, C.c_int, C.c_int, C.c_double, C.c_int]
    _fbov.fbov_submit.restype = None
    _fbov.fbov_wait.restype = None
    _fbov.fbov_release.argtypes = [C.c_void_p]
    _fbov.fbov_release.restype = None
    _fbov.fbov_set_image.argtypes = [C.c_void_p, C.c_void_p, C.c_int, C.c_int, C.c_int, C.c_int, C.c_int]
    _fbov.fbov_set_image.restype = None
    _fbov.fbov_is_meta.argtypes = [C.c_void_p]
    _fbov.fbov_is_meta.restype = C.c_int
except (OSError, AttributeError):  # AttributeError: a libfbov.so older than this file
    _fbov = None
HAVE_FBOV = _fbov is not None


def overlay_is_g2d(element):
    """True when the overlay element hands its images to the G2D as overlay composition meta (any
    element but a gdkpixbufoverlay; needs libfbov.so), False when it blends them itself."""
    return _fbov is not None and bool(_fbov.fbov_is_meta(gobject_ptr(element)))


def draw_boxes(element, dets, W, H, scale, labels=True):
    """Queue detections (float32 [n, 8]: x1 y1 x2 y2 score class kx ky, in pixels of a W x H
    frame) for gdkpixbufoverlay's image, scaled by `scale`. Returns at once: a C thread (one per
    element, so several videos can have boxes) draws the newest boxes and sets the image. False
    when libfbov.so isn't there."""
    if _fbov is None:
        return False
    d = np.ascontiguousarray(dets, np.float32).reshape(-1, 8)
    _fbov.fbov_submit(gobject_ptr(element), d.ctypes.data, len(d), W, H, scale, int(labels))
    return True


def wait_boxes():
    """Block until the boxes queued so far have been drawn and set (GIL released meanwhile)."""
    if _fbov is not None:
        _fbov.fbov_wait()


def release_boxes(element=None):
    """Before an overlay element goes away: its C thread drops its reference to it (None: all)."""
    if _fbov is not None:
        _fbov.fbov_release(gobject_ptr(element) if element is not None else None)


def frames_rendered(sink):
    """A GstBaseSink's count of rendered buffers (its "stats" property), or None."""
    st = C.c_void_p()
    _gobject.g_object_get(C.c_void_p(gobject_ptr(sink)), b"stats", C.byref(st), C.c_void_p(0))
    if not st.value:
        return None
    n = C.c_uint64()
    ok = _gst.gst_structure_get_uint64(st, b"rendered", C.byref(n))
    _gst.gst_structure_free(st)
    return n.value if ok else None


# ---- holding and re-sending a frame from a pad probe (paused live camera) ----
_gst.gst_buffer_copy_deep.argtypes = [C.c_void_p]
_gst.gst_buffer_copy_deep.restype = C.c_void_p
_gst.gst_mini_object_copy.argtypes = [C.c_void_p]
_gst.gst_mini_object_copy.restype = C.c_void_p
_PROBE_DATA_OFFSET = 16  # GstPadProbeInfo: type (4, padded to 8), id (8), data


def probe_buffer_ptr(info):
    """GstBuffer* a buffer probe is looking at (no Python wrapper, no extra reference)."""
    ip = C.c_void_p.from_address(id(info) + _BOXED_PTR_OFFSET).value
    return C.c_void_p.from_address(ip + _PROBE_DATA_OFFSET).value


def copy_buffer_deep(ptr):
    """A new GstBuffer with its own copy of the data (caller owns it: unref())."""
    return _gst.gst_buffer_copy_deep(ptr)


def unref(ptr):
    _gst.gst_mini_object_unref(ptr)


def replace_probe_buffer(info, src_ptr):
    """In a buffer probe, send a copy of src_ptr (sharing its data) instead of the probed buffer,
    with the probed buffer's timestamps (so a synchronised sink shows it now)."""
    ip = C.c_void_p.from_address(id(info) + _BOXED_PTR_OFFSET).value
    old = C.c_void_p.from_address(ip + _PROBE_DATA_OFFSET).value
    new = _gst.gst_mini_object_copy(src_ptr)  # shallow: new metadata, same memory
    for off in (_PTS_OFFSET, _PTS_OFFSET + 8, _PTS_OFFSET + 16):  # pts, dts, duration
        C.c_uint64.from_address(new + off).value = C.c_uint64.from_address(old + off).value
    C.c_void_p.from_address(ip + _PROBE_DATA_OFFSET).value = new
    _gst.gst_mini_object_unref(old)


def self_test():
    """Check the struct offsets against GStreamer on this platform."""
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import Gst

    Gst.init(None)
    b = Gst.Buffer.new_wrapped(bytes(range(200)))
    b.pts = 123456789
    p = buffer_ptr(b)
    assert _gst.gst_buffer_get_size(p) == 200, "boxed pointer offset"
    assert C.c_uint64.from_address(p + _PTS_OFFSET).value == 123456789, "pts offset"
    with mapped(b) as a:
        assert a[199] == 199
    return True


if __name__ == "__main__":
    print("gstfast self-test:", self_test())
