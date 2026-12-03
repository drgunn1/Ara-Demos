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
