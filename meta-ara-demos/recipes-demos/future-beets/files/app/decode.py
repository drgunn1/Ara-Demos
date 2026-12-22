"""Host-side (i.MX95) decode for the raw YOLO11-pose head outputs.

Pure NumPy + OpenCV NMS so it runs on the Cortex-A55 without PyTorch.

decode(outs, conf, iou, max_det, qparams)
    outs    = [box0, box1, box2, cls0, cls1, cls2, kpt0, kpt1, kpt2], each [1, C, H, W]
              float32 (ONNX) or raw int8 straight from the Ara240 (pass qparams)
    conf    = scalar or per-class thresholds (sugar_beet, weed)
    qparams = [(scale, offset)] * 9 in the same order; x = (q - offset) * scale
-> list of (x1, y1, x2, y2, score, cls, aim_x, aim_y, aim_vis) in input-pixel coords

With int8 input nothing is dequantised up front: class thresholds are converted into
the int8 domain, and only cells that pass are dequantised and decoded.

Thresholds (Ara240, 300 PhenoBench val images): weed 0.55 -> P 0.84 / R 0.64,
weed 0.40 -> max F1 (P 0.74 / R 0.74); sugar beet 0.55 -> max F1 (P 0.94 / R 0.81).
Class scores saturate near 0.89-0.95 after INT8, so keep thresholds <= 0.85.

Self-test against Ultralytics:
  python decode.py --onnx model/sugarbeet_weed_pose_raw.onnx --weights runs/sugarbeet_weed_pose/weights/best.pt --image <png>
"""
import argparse
import ctypes as C
import os

import cv2
import numpy as np

STRIDES = (8, 16, 32)
REG_MAX = 16
NC = 2
NAMES = ("sugar_beet", "weed")
DEFAULT_CONF = (0.55, 0.55)
_BINS = np.arange(REG_MAX, dtype=np.float32)[None, :, None]
_BINS1 = _BINS.reshape(-1)
_cache = {}


def _load_c():
    """libfbdecode.so (fbdecode.c): decode() for 8-bit outputs in C. None: not there, Python does it."""
    if os.environ.get("FB_PY_DECODE") == "1":
        return None
    try:  # PyDLL: called with the GIL held, a call is far shorter than a wait to get the GIL back
        lib = C.PyDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), "libfbdecode.so"))
        lib.fbdec_new.restype = C.c_void_p
        lib.fbdec_new.argtypes = [C.c_int, C.c_int, C.c_void_p, C.c_void_p, C.c_void_p, C.c_void_p, C.c_float, C.c_int]
        lib.fbdec_run.argtypes = [C.c_void_p, C.c_void_p, C.c_void_p]
        lib.fbpre_flip.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t, C.c_size_t, C.c_int]
        lib.fbpre_flip.restype = None
        return lib
    except (OSError, AttributeError):
        return None


_clib = _load_c()


def flip_into(src, dst):
    """dst = src ^ 0x80 for (rows, columns, 3) uint8 arrays (fbpre.c). False: no C library, dst untouched."""
    if _clib is None:
        return False
    s, d = src.__array_interface__["data"][0], dst.__array_interface__["data"][0]
    _clib.fbpre_flip(s, src.strides[0], d, dst.strides[0], src.shape[1] * src.shape[2], src.shape[0])
    return True


_cctx = {}


def _decode_c(outs, conf, qparams, iou, max_det, nhwc):
    """_decode_int8() in C (same detections, see fbdecode.c); None if it can't take these arrays."""
    dtype = outs[0].dtype
    ck = conf if isinstance(conf, (tuple, float)) else tuple(np.ravel(conf).tolist())
    key = (ck, id(qparams), outs[0].shape, dtype, nhwc, iou, max_det)
    ctx = _cctx.get(key)
    if ctx is None:
        n = len(STRIDES)
        cf = np.broadcast_to(np.asarray(conf, np.float32), (NC,)).copy()
        (thr,) = _consts(cf, qparams, tuple(o.shape for o in outs))
        hw = np.array([o.shape[1:3] if nhwc else o.shape[2:4] for o in outs[n: 2 * n]], np.int32)
        qp, th = np.array(qparams, np.float64), np.array(thr, np.int32)
        ptr = _clib.fbdec_new(int(dtype == np.uint8), int(nhwc), hw.ctypes.data, qp.ctypes.data, th.ctypes.data,
                              cf.ctypes.data, iou, max_det)
        if not ptr:
            return None
        ctx = _cctx[key] = (ptr, qparams)  # qparams: kept, so its id() stays its own
    if not all(o.flags.c_contiguous for o in outs):
        return None
    rows = np.empty((max_det, 9), np.float32)
    k = _clib.fbdec_run(ctx[0], (C.c_void_p * 9)(*[o.__array_interface__["data"][0] for o in outs]), rows.ctypes.data)
    if k < 0:
        return None
    rows = rows[:k].tolist()
    for r in rows:
        r[5] = int(r[5])
    return [tuple(r) for r in rows]


def _sigmoid(x):
    return 1.0 / (1.0 + np.exp(-x))


def _deq(a, qp):
    return a.astype(np.float32) if qp is None else (a.astype(np.float32) - qp[1]) * qp[0]


def decode(outs, conf=DEFAULT_CONF, iou=0.7, max_det=300, qparams=None):
    if qparams is not None and all(o.dtype == np.int8 for o in outs):
        if _clib is not None:
            r = _decode_c(outs, conf, qparams, iou, max_det, False)
            if r is not None:
                return r
        return _decode_int8(outs, conf, qparams, iou, max_det)
    n = len(STRIDES)
    conf = np.broadcast_to(np.asarray(conf, np.float32), (NC,))
    logit = np.log(conf / (1 - conf))
    qp = qparams if qparams is not None else [None] * (3 * n)
    boxes, scores, classes, kpts = [], [], [], []
    for i, s in enumerate(STRIDES):
        bx, cl, kp = outs[i][0], outs[n + i][0], outs[2 * n + i][0]
        qb, qc, qk = qp[i], qp[n + i], qp[2 * n + i]
        h, w = cl.shape[1:]
        cl = cl.reshape(NC, -1)
        # threshold each class in its native domain (int8 or float)
        if qc is None:
            keep = (cl > logit[:, None]).any(0)
        else:  # integer q > t  <=>  q > floor(t): compare in int8, no float upcast
            thr = np.clip(np.floor(logit / qc[0] + qc[1]), -128, 127).astype(cl.dtype)
            keep = (cl[0] > thr[0]) | (cl[1] > thr[1]) if NC == 2 else (cl > thr[:, None]).any(0)
        if not keep.any():
            continue
        idx = np.flatnonzero(keep)
        p = _sigmoid(_deq(cl[:, idx], qc))
        c = p.argmax(0)
        sc = p[c, np.arange(len(idx))]
        ok = sc > conf[c]
        idx, c, sc = idx[ok], c[ok], sc[ok]
        if not len(idx):
            continue
        gy, gx = np.divmod(idx, w)
        dfl = _deq(bx.reshape(4, REG_MAX, -1)[:, :, idx], qb)
        dfl = np.exp(dfl - dfl.max(1, keepdims=True))
        dist = (dfl / dfl.sum(1, keepdims=True) * _BINS).sum(1)  # [4, n] l,t,r,b
        ax, ay = gx + 0.5, gy + 0.5
        boxes.append(np.stack([ax - dist[0], ay - dist[1], ax + dist[2], ay + dist[3]], 1) * s)
        scores.append(sc)
        classes.append(c)
        k = _deq(kp.reshape(3, -1)[:, idx], qk)
        kpts.append(np.stack([(k[0] * 2.0 + gx) * s, (k[1] * 2.0 + gy) * s, _sigmoid(k[2])], 1))
    if not boxes:
        return []
    boxes, scores, classes, kpts = map(np.concatenate, (boxes, scores, classes, kpts))
    # class-aware NMS (offset boxes per class, like Ultralytics)
    off = boxes + classes[:, None] * 4096.0
    xywh = np.c_[off[:, :2], off[:, 2:] - off[:, :2]]
    keep = np.array(cv2.dnn.NMSBoxes(xywh.tolist(), scores.tolist(), float(conf.min()), iou, top_k=max_det)).reshape(-1)
    return [(*boxes[i], scores[i], int(classes[i]), *kpts[i]) for i in keep]


def _consts(conf, qparams, shapes):
    """int8 class thresholds per scale, worked out once per conf / qparams."""
    key = (tuple(conf), id(qparams), shapes)
    c = _cache.get(key)
    if c is None:
        n = len(STRIDES)
        logit = np.log(conf / (1 - conf))
        thr = [np.clip(np.floor(logit / qparams[n + i][0] + qparams[n + i][1]), -128, 127).astype(np.int8)
               for i in range(n)]
        c = _cache[key] = (thr,)
    return c


def _decode_int8(outs, conf, qparams, iou=0.7, max_det=300):
    """decode() for raw int8 NPU outputs, in about 2/3 of the CPU time: candidates of all three
    scales are gathered first (int8) and dequantised / decoded in one set of array operations
    instead of one set per scale. Same detections as the per-scale code (checked on 200 frames:
    identical lists, coordinates within 1e-4 px). Fewer NumPy calls also means fewer GIL
    hand-overs, which is what made post-processing queue up on busy scenes."""
    n = len(STRIDES)
    conf = np.broadcast_to(np.asarray(conf, np.float32), (NC,))
    shapes = tuple(o.shape for o in outs)
    (thr,) = _consts(conf, qparams, shapes)
    parts = []
    for i, s in enumerate(STRIDES):
        cl = outs[n + i][0]
        w = cl.shape[2]
        cl = cl.reshape(NC, -1)
        idx = np.flatnonzero((cl[0] > thr[i][0]) | (cl[1] > thr[i][1]))
        if len(idx):
            parts.append((i, s, w, idx))
    if not parts:
        return []
    # gather all candidates (still int8), then dequantise / decode them together
    m = sum(len(p[3]) for p in parts)
    cls = np.empty((NC, m), np.float32)
    dfl = np.empty((4, REG_MAX, m), np.float32)
    kpt = np.empty((3, m), np.float32)
    gxy = np.empty((2, m), np.float32)
    strd = np.empty(m, np.float32)
    j = 0
    for i, s, w, idx in parts:
        k = len(idx)
        qc, qb, qk = qparams[n + i], qparams[i], qparams[2 * n + i]
        sl = slice(j, j + k)
        np.multiply(outs[n + i][0].reshape(NC, -1)[:, idx].astype(np.float32) - qc[1], qc[0], out=cls[:, sl])
        np.multiply(outs[i][0].reshape(4, REG_MAX, -1)[:, :, idx].astype(np.float32) - qb[1], qb[0], out=dfl[:, :, sl])
        np.multiply(outs[2 * n + i][0].reshape(3, -1)[:, idx].astype(np.float32) - qk[1], qk[0], out=kpt[:, sl])
        gy, gx = np.divmod(idx, w)
        gxy[0, sl], gxy[1, sl] = gx, gy
        strd[sl] = s
        j += k
    p = 1.0 / (1.0 + np.exp(-cls))
    c = p.argmax(0)
    sc = np.take_along_axis(p, c[None], 0)[0]
    ok = sc > conf[c]
    if not ok.all():
        c, sc, dfl, kpt, gxy, strd = c[ok], sc[ok], dfl[:, :, ok], kpt[:, ok], gxy[:, ok], strd[ok]
    if not len(c):
        return []
    dfl = np.exp(dfl - dfl.max(1, keepdims=True))
    dist = np.einsum("abn,b->an", dfl, _BINS1) / dfl.sum(1)  # [4, m] l,t,r,b
    a = gxy + 0.5
    out = np.empty((len(c), 9), np.float32)
    out[:, 0] = (a[0] - dist[0]) * strd
    out[:, 1] = (a[1] - dist[1]) * strd
    out[:, 2] = (a[0] + dist[2]) * strd
    out[:, 3] = (a[1] + dist[3]) * strd
    out[:, 4] = sc
    out[:, 5] = c
    out[:, 6] = (kpt[0] * 2.0 + gxy[0]) * strd
    out[:, 7] = (kpt[1] * 2.0 + gxy[1]) * strd
    out[:, 8] = 1.0 / (1.0 + np.exp(-kpt[2]))
    # class-aware NMS (offset boxes per class, like Ultralytics)
    xywh = out[:, :4].copy()
    xywh[:, :2] += out[:, 5:6] * 4096.0
    xywh[:, 2:] -= out[:, :2]
    keep = np.array(cv2.dnn.NMSBoxes(xywh.tolist(), sc.tolist(), float(conf.min()), iou, top_k=max_det)).reshape(-1)
    rows = out[keep].tolist()
    for r in rows:
        r[5] = int(r[5])
    return [tuple(r) for r in rows]


def fit_region(W, H, scale=None, cx=0.5, cy=0.5, imgsz=1024, align=16):
    """Where a W x H video frame goes in the model input (imgsz = N for N x N, or (w, h)).

    scale = model px per video px (None = fit the whole frame). Training plants are ~145 px
    (sugar beet, median) and ~36 px (weed) across, so pick scale to bring the video's plants
    to that size. If scale * frame > imgsz, a crop at relative position (cx, cy) is used;
    if smaller, the frame is centred and padded. Output sizes are multiples of `align` (G2D).
    Returns crop (x0, y0, cw, ch) in video px, out (w, h), pad (x, y), and per-axis scale.
    Model -> video: xv = (x - pad_x) / sx + x0.
    """
    iw, ih = (imgsz, imgsz) if isinstance(imgsz, int) else imgsz
    scale = min(iw / W, ih / H) if scale is None else scale
    out_w = max(align, min(iw, int(round(min(W, iw / scale) * scale / align)) * align))
    out_h = max(align, min(ih, int(round(min(H, ih / scale) * scale / align)) * align))
    # use the whole axis when it fits (alignment rounding then nudges the scale slightly)
    cw = W if W * scale <= iw else min(W, int(round(out_w / scale)))
    ch = H if H * scale <= ih else min(H, int(round(out_h / scale)))
    x0, y0 = int(round((W - cw) * cx)), int(round((H - ch) * cy))
    return (x0, y0, cw, ch), (out_w, out_h), ((iw - out_w) // 2, (ih - out_h) // 2), (out_w / cw, out_h / ch)


def qparams_from_ioparams(path):
    """[(scale, offset)] in decode() output order, from the compiled model's ioparams.json."""
    import json

    m = {o["name"]: o for o in json.load(open(path))["outputs"]["output_list"]}
    return [(m[f"{b}{i}"]["outputScale"], m[f"{b}{i}"]["offset"]) for b in ("box", "cls", "kpt") for i in range(len(STRIDES))]


def tflite_io(path):
    """For a quantised TFLite model (the i.MX95 Neutron build): output qparams in decode() order,
    input (scale, zero_point), input shape and whether the input is uint8 (else int8). x = (q - zero_point) * scale, as for the Ara240."""
    try:
        from tflite_runtime.interpreter import Interpreter
    except ImportError:
        from ai_edge_litert.interpreter import Interpreter
    it = Interpreter(model_path=path)  # tensor details only: nothing is allocated or run
    m = {o["name"]: o["quantization"] for o in it.get_output_details()}
    names = [f"{b}{i}" for b in ("box", "cls", "kpt") for i in range(len(STRIDES))]
    inp = it.get_input_details()[0]
    return [tuple(m[n]) for n in names], tuple(inp["quantization"]), [int(v) for v in inp["shape"]], inp["dtype"] is np.uint8


def preprocess(path, imgsz=1024):
    bgr = cv2.imread(path)
    bgr = cv2.resize(bgr, (imgsz, imgsz)) if bgr.shape[:2] != (imgsz, imgsz) else bgr
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB).astype(np.float32).transpose(2, 0, 1)[None] / 255.0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--onnx", required=True)
    ap.add_argument("--weights", required=True)
    ap.add_argument("--image", required=True)
    a = ap.parse_args()

    import onnxruntime as ort
    from ultralytics import YOLO

    sess = ort.InferenceSession(a.onnx, providers=["CPUExecutionProvider"])
    outs = sess.run(None, {"images": preprocess(a.image)})
    ours = sorted(decode(outs, conf=0.25), key=lambda d: -d[4])

    ref = YOLO(a.weights).predict(a.image, imgsz=1024, conf=0.25, iou=0.7, verbose=False)[0]
    rb = ref.boxes.xyxy.cpu().numpy()
    rk = ref.keypoints.xy.cpu().numpy()[:, 0]
    print(f"ours: {len(ours)} detections   ultralytics: {len(rb)} detections")
    if ours and len(rb):
        ob = np.array([d[:4] for d in ours])
        ok = np.array([d[6:8] for d in ours])
        oc, rc = (ob[:, :2] + ob[:, 2:]) / 2, (rb[:, :2] + rb[:, 2:]) / 2
        j = np.linalg.norm(oc[:, None] - rc[None], axis=2).argmin(1)
        print(f"max box corner diff: {np.abs(ob - rb[j]).max():.3f}px   max aim-point diff: {np.abs(ok - rk[j]).max():.3f}px")
        for d in ours[:5]:
            print(f"  {NAMES[d[5]]:<10} {d[4]:.2f}  box=({d[0]:.0f},{d[1]:.0f},{d[2]:.0f},{d[3]:.0f})  aim=({d[6]:.1f},{d[7]:.1f})")
