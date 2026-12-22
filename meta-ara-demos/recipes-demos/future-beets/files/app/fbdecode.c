/* Decode of the raw YOLO11-pose head outputs (8-bit, as they leave the NPU) for decode.py.
 *
 * The same steps and results as decode._decode_int8() in Python: class thresholds in the integer
 * domain, DFL box decode and aim point for the cells that pass, class-aware NMS as in OpenCV's
 * NMSBoxes. The inputs are 8-bit, so every sigmoid / exp comes from a 256-entry table.
 * Called with the GIL held (ctypes.PyDLL): it is much shorter than a wait to get the GIL back.
 *
 *   cc -O3 -shared -fPIC -o libfbdecode.so fbdecode.c -lm
 */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>

#define NL 3   /* scales: strides 8, 16, 32 */
#define NC 2   /* classes */
#define REG 16 /* DFL bins per box side */

typedef struct {
    int is_u8, nhwc, max_det;
    int h[NL], w[NL];
    float conf[NC], conf_min, iou;
    int thr[NL][NC];
    float sig[NL][256];     /* class score by raw byte */
    float ex[NL][256];      /* exp(-k * box scale), k = steps below the largest bin */
    float kp[NL][256];      /* key point value by raw byte */
} Ctx;

typedef struct { float v[9]; int order; } Det; /* x1 y1 x2 y2 score class aim_x aim_y aim_vis */

/* hw: h, w per scale; qp: scale, offset for box0-2, cls0-2, kpt0-2; thr: class thresholds per scale */
void *fbdec_new(int is_u8, int nhwc, const int *hw, const double *qp, const int *thr,
                const float *conf, float iou, int max_det)
{
    Ctx *c = malloc(sizeof *c);
    if (!c)
        return NULL;
    c->is_u8 = is_u8; c->nhwc = nhwc; c->iou = iou; c->max_det = max_det;
    c->conf[0] = conf[0]; c->conf[1] = conf[1];
    c->conf_min = conf[0] < conf[1] ? conf[0] : conf[1];
    for (int i = 0; i < NL; i++) {
        c->h[i] = hw[2 * i]; c->w[i] = hw[2 * i + 1];
        for (int k = 0; k < NC; k++)
            c->thr[i][k] = thr[NC * i + k];
        const double *qb = qp + 2 * i, *qc = qp + 2 * (NL + i), *qk = qp + 2 * (2 * NL + i);
        for (int b = 0; b < 256; b++) {
            int q = is_u8 ? b : (int8_t)b;
            c->sig[i][b] = (float)(1.0 / (1.0 + exp(-(q - qc[1]) * qc[0])));
            c->kp[i][b] = (float)((q - qk[1]) * qk[0]);
            c->ex[i][b] = (float)exp(-b * qb[0]);
        }
    }
    return c;
}

void fbdec_free(void *p) { free(p); }

#define BLK 32

/* 1 if one of BLK cells is above its class threshold (loops the compiler turns into NEON) */
static int any_above(const uint8_t *cl, int nhwc, int hw, int flip, int t0, int t1)
{
    const uint8_t f = (uint8_t)flip;
    uint8_t a = 0, b = 0;
    if (nhwc) {
        for (int j = 0; j < BLK; j++) {
            const uint8_t x = cl[2 * j] ^ f, y = cl[2 * j + 1] ^ f;
            a = x > a ? x : a;
            b = y > b ? y : b;
        }
    } else {
        for (int j = 0; j < BLK; j++) {
            const uint8_t x = cl[j] ^ f, y = cl[hw + j] ^ f;
            a = x > a ? x : a;
            b = y > b ? y : b;
        }
    }
    return a > t0 || b > t1;
}

static int by_score(const void *a, const void *b)
{
    const Det *x = a, *y = b;
    if (x->v[4] != y->v[4])
        return x->v[4] > y->v[4] ? -1 : 1;
    return x->order - y->order; /* stable, like NMSBoxes */
}

/* outs: box0-2, cls0-2, kpt0-2; rows: room for max_det rows of 9. Returns the number of rows, -1: no memory */
int fbdec_run(const void *ctx, const uint8_t *const *outs, float *rows)
{
    const Ctx *c = ctx;
    const int flip = c->is_u8 ? 0 : 0x80; /* int8 byte ^ 0x80 orders like uint8 */
    Det *d = NULL;
    int n = 0, cap = 0;

    for (int i = 0; i < NL; i++) {
        const int hw = c->h[i] * c->w[i], w = c->w[i];
        const float s = (float)(8 << i);
        const uint8_t *cl = outs[NL + i], *bx = outs[i], *kp = outs[2 * NL + i];
        const int cs = c->nhwc ? 1 : hw, step = c->nhwc ? NC : 1; /* channel stride, cell stride */
        const int t0 = c->thr[i][0] + flip, t1 = c->thr[i][1] + flip;
        for (int j = 0; j < hw; j++) {
            if (j % BLK == 0 && j + BLK <= hw && !any_above(cl + j * step, c->nhwc, hw, flip, t0, t1)) {
                j += BLK - 1; /* nearly all of the image is soil */
                continue;
            }
            const uint8_t a = cl[j * step], b = cl[j * step + cs];
            if ((a ^ flip) <= t0 && (b ^ flip) <= t1)
                continue;
            const float pa = c->sig[i][a], pb = c->sig[i][b];
            const int k = pb > pa;
            const float sc = k ? pb : pa;
            if (!(sc > c->conf[k]))
                continue;
            if (n == cap) {
                Det *m = realloc(d, (cap = cap ? 2 * cap : 256) * sizeof *d);
                if (!m) {
                    free(d);
                    return -1;
                }
                d = m;
            }
            const float gx = (float)(j % w), gy = (float)(j / w);
            const uint8_t *pb_ = c->nhwc ? bx + (size_t)j * 4 * REG : bx + j;
            float dist[4];
            for (int e = 0; e < 4; e++, pb_ += REG * cs) {
                int mx = 0;
                for (int r = 0; r < REG; r++) {
                    const int q = pb_[r * cs] ^ flip;
                    if (q > mx)
                        mx = q;
                }
                float sum = 0, acc = 0;
                for (int r = 0; r < REG; r++) {
                    const float x = c->ex[i][mx - (pb_[r * cs] ^ flip)];
                    sum += x;
                    acc += x * r;
                }
                dist[e] = acc / sum;
            }
            const uint8_t *k_ = c->nhwc ? kp + (size_t)j * 3 : kp + j;
            float *v = d[n].v;
            v[0] = (gx + 0.5f - dist[0]) * s;
            v[1] = (gy + 0.5f - dist[1]) * s;
            v[2] = (gx + 0.5f + dist[2]) * s;
            v[3] = (gy + 0.5f + dist[3]) * s;
            v[4] = sc;
            v[5] = (float)k;
            v[6] = (c->kp[i][k_[0]] * 2.0f + gx) * s;
            v[7] = (c->kp[i][k_[cs]] * 2.0f + gy) * s;
            v[8] = 1.0f / (1.0f + expf(-c->kp[i][k_[2 * cs]]));
            d[n].order = n;
            n++;
        }
    }
    if (n > 1)
        qsort(d, n, sizeof *d, by_score);
    if (n > c->max_det)
        n = c->max_det;
    int m = 0;
    for (int j = 0; j < n; j++) { /* greedy NMS, each class on its own */
        const float *a = d[j].v;
        const double aw = a[2] - a[0], ah = a[3] - a[1];
        int keep = a[4] > c->conf_min;
        for (int k = 0; k < m && keep; k++) {
            const float *b = rows + 9 * k;
            if (b[5] != a[5])
                continue;
            const double x1 = a[0] > b[0] ? a[0] : b[0], y1 = a[1] > b[1] ? a[1] : b[1];
            const double x2 = a[2] < b[2] ? a[2] : b[2], y2 = a[3] < b[3] ? a[3] : b[3];
            if (x2 <= x1 || y2 <= y1)
                continue;
            const double in = (x2 - x1) * (y2 - y1);
            const double un = aw * ah + (double)(b[2] - b[0]) * (b[3] - b[1]) - in;
            keep = (float)(in / un) <= c->iou;
        }
        if (keep) {
            for (int k = 0; k < 9; k++)
                rows[9 * m + k] = a[k];
            m++;
        }
    }
    free(d);
    return m;
}
