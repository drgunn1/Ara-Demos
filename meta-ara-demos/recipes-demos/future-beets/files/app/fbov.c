/* fbov.c: draw the detection boxes, aim-point crosshairs and labels for gdkpixbufoverlay in C.
 *
 * weed_demo.py hands each new set of boxes to fbov_submit() (a copy, microseconds); a C thread
 * (one per overlay element) draws them and gives the image to the element. Neither step runs
 * Python or needs the GIL:
 *  - drawing with pycairo made a few hundred Python calls per update, and each one had to win the
 *    GIL back from the thread that decodes results: that added 20-40 ms to every aim point;
 *  - setting the element's image waits while the element blends the current frame (several ms),
 *    so it must not happen on the decode thread either.
 *
 *
 * The element is either a gdkpixbufoverlay, which blends the image into every frame on the CPU,
 * or any other element (an identity) in front of "imxvideoconvert_g2d composition-meta-enable=true":
 * then a pad probe on its src pad attaches the image to every frame as overlay composition meta
 * and the G2D blends it. Blending 2 videos at 60 fps cost about half a core on the A55s.
 *
 * Build: gcc -O2 -shared -fPIC -o libfbov.so fbov.c \
 *   $(pkg-config --cflags --libs cairo gobject-2.0 gdk-pixbuf-2.0 gstreamer-1.0 gstreamer-video-1.0)
 */
#include <cairo.h>
#include <glib-object.h>
#include <gst/gst.h>
#include <gst/video/video.h>
#include <math.h>
#include <stdio.h>
#include <string.h>

/* the one GdkPixbuf call used, declared here so only the runtime library is needed */
typedef struct _GdkPixbuf GdkPixbuf;
typedef void (*GdkPixbufDestroyNotify)(guchar *pixels, gpointer data);
#define GDK_COLORSPACE_RGB 0
GdkPixbuf *gdk_pixbuf_new_from_data(const guchar *data, int colorspace, gboolean has_alpha,
                                    int bits_per_sample, int width, int height, int rowstride,
                                    GdkPixbufDestroyNotify destroy_fn, gpointer destroy_fn_data);

#define NF 8 /* floats per detection: x1 y1 x2 y2 score class kx ky (frame pixels) */

static double crosshair_r(const float *d)
{
    double r = 0.25 * fmin(d[2] - d[0], d[3] - d[1]);
    return r > 6 ? r : 6;
}

/* ---- overlay composition meta (G2D blending): per element, the image to attach to its frames ---- */
typedef struct {
    GMutex mu;
    GstVideoOverlayComposition *comp; /* NULL: nothing to draw */
} MetaState;

static GQuark meta_quark(void)
{
    static GQuark q;
    if (!q)
        q = g_quark_from_static_string("fbov-meta");
    return q;
}

static void meta_state_free(gpointer p)
{
    MetaState *st = p;
    if (st->comp)
        gst_video_overlay_composition_unref(st->comp);
    g_mutex_clear(&st->mu);
    g_free(st);
}

/* every frame leaving the element: attach the current image (replacing an older one, e.g. on a
 * paused frame that is sent again). The frame is shared with the inference branch: making it
 * writable copies only the GstBuffer, not its pixels. */
static GstPadProbeReturn meta_probe(GstPad *pad, GstPadProbeInfo *info, gpointer data)
{
    MetaState *st = data;
    (void)pad;
    g_mutex_lock(&st->mu);
    GstVideoOverlayComposition *comp = st->comp ? gst_video_overlay_composition_ref(st->comp) : NULL;
    g_mutex_unlock(&st->mu);
    GstBuffer *buf = GST_PAD_PROBE_INFO_BUFFER(info);
    if (!comp && !gst_buffer_get_video_overlay_composition_meta(buf))
        return GST_PAD_PROBE_OK;
    buf = gst_buffer_make_writable(buf);
    GstVideoOverlayCompositionMeta *old;
    while ((old = gst_buffer_get_video_overlay_composition_meta(buf)))
        gst_buffer_remove_video_overlay_composition_meta(buf, old);
    if (comp) {
        gst_buffer_add_video_overlay_composition_meta(buf, comp);
        gst_video_overlay_composition_unref(comp);
    }
    GST_PAD_PROBE_INFO_DATA(info) = buf;
    return GST_PAD_PROBE_OK;
}

/* the element's state, set up (probe on its src pad) on first use; NULL for a gdkpixbufoverlay */
static MetaState *meta_state(void *element)
{
    if (!strcmp(G_OBJECT_TYPE_NAME(element), "GstGdkPixbufOverlay"))
        return NULL;
    static GMutex setup;
    g_mutex_lock(&setup);
    MetaState *st = g_object_get_qdata(element, meta_quark());
    if (!st) {
        st = g_new0(MetaState, 1);
        g_mutex_init(&st->mu);
        g_object_set_qdata_full(element, meta_quark(), st, meta_state_free);
        GstPad *pad = gst_element_get_static_pad(element, "src");
        if (pad) {
            gst_pad_add_probe(pad, GST_PAD_PROBE_TYPE_BUFFER, meta_probe, st, NULL);
            gst_object_unref(pad);
        }
    }
    g_mutex_unlock(&setup);
    return st;
}

static void meta_set(MetaState *st, GstVideoOverlayComposition *comp)
{
    g_mutex_lock(&st->mu);
    GstVideoOverlayComposition *old = st->comp;
    st->comp = comp;
    g_mutex_unlock(&st->mu);
    if (old)
        gst_video_overlay_composition_unref(old);
}

/* straight-alpha R,G,B,A bytes -> a composition with one rectangle at x, y (the overlay format is
 * straight-alpha B,G,R,A bytes on little-endian) */
static GstVideoOverlayComposition *meta_image(const guchar *rgba, int w, int h, int stride, int x, int y)
{
    GstBuffer *buf = gst_buffer_new_allocate(NULL, (gsize)w * h * 4, NULL);
    GstMapInfo m;
    gst_buffer_map(buf, &m, GST_MAP_WRITE);
    for (int r = 0; r < h; r++) {
        const guchar *s = rgba + (gsize)r * stride;
        guchar *d = m.data + (gsize)r * w * 4;
        for (int c = 0; c < w; c++, s += 4, d += 4) {
            d[0] = s[2]; d[1] = s[1]; d[2] = s[0]; d[3] = s[3];
        }
    }
    gst_buffer_unmap(buf, &m);
    gst_buffer_add_video_meta(buf, GST_VIDEO_FRAME_FLAG_NONE, GST_VIDEO_OVERLAY_COMPOSITION_FORMAT_RGB, w, h);
    GstVideoOverlayRectangle *rect = gst_video_overlay_rectangle_new_raw(buf, x, y, w, h,
                                                                         GST_VIDEO_OVERLAY_FORMAT_FLAG_NONE);
    gst_buffer_unref(buf);
    GstVideoOverlayComposition *comp = gst_video_overlay_composition_new(rect);
    gst_video_overlay_rectangle_unref(rect);
    return comp;
}

/* hand the image (straight R,G,B,A; this takes ownership of rgba, a g_malloc'd block) to the element */
static void set_image(void *element, guchar *rgba, int w, int h, int stride, int x, int y)
{
    MetaState *st = meta_state(element);
    if (st) {
        meta_set(st, meta_image(rgba, w, h, stride, x, y));
        g_free(rgba);
        return;
    }
    GdkPixbuf *pb = gdk_pixbuf_new_from_data(rgba, GDK_COLORSPACE_RGB, TRUE, 8, w, h, stride,
                                             (GdkPixbufDestroyNotify)g_free, NULL);
    /* image and position in one call, so a frame almost never sees a new image at the old place */
    g_object_set(element, "pixbuf", pb, "offset-x", x, "offset-y", y,
                 "overlay-width", 0, "overlay-height", 0, NULL);
    g_object_unref(pb); /* the element keeps its own reference */
}

static void set_empty(void *element)
{
    MetaState *st = meta_state(element);
    if (st)
        meta_set(st, NULL);
    else
        set_image(element, g_malloc0(4), 1, 1, 4, 0, 0);
}

/* For images drawn elsewhere (weed_demo.py's pycairo HUD / crop outline) on an element that isn't
 * a gdkpixbufoverlay: straight R,G,B,A, copied. w or h < 2 with a transparent image: nothing. */
void fbov_set_image(void *element, const guchar *rgba, int w, int h, int stride, int x, int y)
{
    MetaState *st = meta_state(element);
    if (!st)
        return;
    if (w * h <= 1 && rgba[3] == 0) {
        meta_set(st, NULL);
        return;
    }
    meta_set(st, meta_image(rgba, w, h, stride, x, y));
}

/* 1: images on this element are blended by the G2D (overlay meta), 0: it is a gdkpixbufoverlay */
int fbov_is_meta(void *element)
{
    return meta_state(element) != NULL;
}

/* Draw n detections (frame coordinates, frame W x H) into an image cropped to the area that has
 * ink, scaled by sc to the overlay's video size, and hand it to the gdkpixbufoverlay element.
 * labels: draw "weed 0.87" / "beet 0.91" above each box. Returns the image's pixel count. */
static int fbov_draw(void *element, const float *dets, int n, int W, int H, double sc, int labels)
{
    if (n <= 0) {
        set_empty(element);
        return 0;
    }
    double lw = fmax(1.5, W / 450.0), fs = fmax(10.0, W / 70.0);

    /* area with ink, in frame pixels: boxes, crosshairs and labels, plus line width */
    double x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9, m = lw * 1.4 + 2;
    for (int i = 0; i < n; i++) {
        const float *d = dets + i * NF;
        x0 = fmin(x0, d[0] - m); y0 = fmin(y0, d[1] - m);
        x1 = fmax(x1, d[2] + m); y1 = fmax(y1, d[3] + m);
        if (d[5] == 1) {
            double r = 1.6 * crosshair_r(d) + lw + 2;
            x0 = fmin(x0, d[6] - r); y0 = fmin(y0, d[7] - r);
            x1 = fmax(x1, d[6] + r); y1 = fmax(y1, d[7] + r);
        }
        if (labels) {
            double ty = fmax(d[1] - 3, 12);
            y0 = fmin(y0, ty - fs);
            x1 = fmax(x1, d[0] + 2 + fs * 5.5);
            y1 = fmax(y1, ty + fs * 0.4);
        }
    }
    x0 = fmax(0, floor(x0)); y0 = fmax(0, floor(y0));
    x1 = fmin(W, ceil(x1)); y1 = fmin(H, ceil(y1));
    if (x1 <= x0 || y1 <= y0) {
        set_empty(element);
        return 0;
    }
    int ox = (int)lround(x0 * sc), oy = (int)lround(y0 * sc);
    int iw = (int)ceil((x1 - x0) * sc), ih = (int)ceil((y1 - y0) * sc);
    if (iw < 1) iw = 1;
    if (ih < 1) ih = 1;

    int stride = cairo_format_stride_for_width(CAIRO_FORMAT_ARGB32, iw);
    guchar *px = g_malloc0((gsize)stride * ih);
    cairo_surface_t *s = cairo_image_surface_create_for_data(px, CAIRO_FORMAT_ARGB32, iw, ih, stride);
    cairo_t *cr = cairo_create(s);
    cairo_scale(cr, sc, sc);
    cairo_translate(cr, -x0, -y0);

    /* sugar beets: thin green boxes */
    cairo_set_source_rgba(cr, 0.2, 1, 0.3, 0.85);
    cairo_set_line_width(cr, lw);
    for (int i = 0; i < n; i++) {
        const float *d = dets + i * NF;
        if (d[5] != 1)
            cairo_rectangle(cr, d[0], d[1], d[2] - d[0], d[3] - d[1]);
    }
    cairo_stroke(cr);
    /* weeds: red boxes */
    cairo_set_source_rgba(cr, 1, 0.15, 0.1, 0.95);
    cairo_set_line_width(cr, lw * 1.4);
    for (int i = 0; i < n; i++) {
        const float *d = dets + i * NF;
        if (d[5] == 1)
            cairo_rectangle(cr, d[0], d[1], d[2] - d[0], d[3] - d[1]);
    }
    cairo_stroke(cr);
    /* laser crosshairs on the weeds' aim points */
    cairo_set_source_rgba(cr, 1, 1, 0, 1);
    cairo_set_line_width(cr, lw);
    for (int i = 0; i < n; i++) {
        const float *d = dets + i * NF;
        if (d[5] != 1)
            continue;
        double r = crosshair_r(d), kx = d[6], ky = d[7];
        cairo_new_sub_path(cr);
        cairo_arc(cr, kx, ky, r, 0, 2 * M_PI);
        cairo_move_to(cr, kx - 1.6 * r, ky);
        cairo_line_to(cr, kx + 1.6 * r, ky);
        cairo_move_to(cr, kx, ky - 1.6 * r);
        cairo_line_to(cr, kx, ky + 1.6 * r);
    }
    cairo_stroke(cr);
    if (labels) {
        char t[32];
        cairo_select_font_face(cr, "Sans", CAIRO_FONT_SLANT_NORMAL, CAIRO_FONT_WEIGHT_BOLD);
        cairo_set_font_size(cr, fs);
        for (int i = 0; i < n; i++) {
            const float *d = dets + i * NF;
            int weed = d[5] == 1;
            if (weed)
                cairo_set_source_rgba(cr, 1, 0.15, 0.1, 1);
            else
                cairo_set_source_rgba(cr, 0.2, 1, 0.3, 0.85);
            snprintf(t, sizeof t, "%s %.2f", weed ? "weed" : "beet", d[4]);
            cairo_move_to(cr, d[0] + 2, fmax(d[1] - 3, 12));
            cairo_show_text(cr, t);
        }
    }
    cairo_destroy(cr);
    cairo_surface_flush(s);
    cairo_surface_destroy(s);

    /* cairo: premultiplied B,G,R,A words (little-endian); GdkPixbuf: straight R,G,B,A bytes */
    for (int y = 0; y < ih; y++) {
        guint32 *row = (guint32 *)(px + (gsize)y * stride);
        for (int x = 0; x < iw; x++) {
            guint32 v = row[x];
            guint a = v >> 24;
            if (!a)
                continue;
            guint r = (v >> 16) & 255, g = (v >> 8) & 255, b = v & 255;
            if (a < 255) {
                r = (r * 255 + a / 2) / a;
                g = (g * 255 + a / 2) / a;
                b = (b * 255 + a / 2) / a;
            }
            guchar *p = (guchar *)&row[x];
            p[0] = r; p[1] = g; p[2] = b; p[3] = a;
        }
    }
    set_image(element, px, iw, ih, stride, ox, oy); /* the pixbuf frees px */
    return iw * ih;
}

/* ---- drawing threads: one per overlay element (up to MAXEL videos at once, e.g. the 2x2 mosaic).
 * Each draws the newest boxes submitted for its element; older ones are dropped. Separate threads,
 * because setting an element's image waits while that element blends a frame: one shared thread
 * would hold every other video's boxes back meanwhile. ---- */
#define MAXEL 8
typedef struct {
    void *el;          /* the element (a reference is held); NULL: slot free */
    float *job;        /* boxes of the waiting job */
    int n, cap, W, H, labels, waiting, busy;
    double sc;
    GCond cond;
    GThread *thread;
} Slot;

static GMutex mu;
static GCond done;
static Slot slots[MAXEL];

static gpointer worker(gpointer arg)
{
    Slot *s = arg;
    float *d = NULL;
    int cap = 0;
    for (;;) {
        g_mutex_lock(&mu);
        while (!s->waiting)
            g_cond_wait(&s->cond, &mu);
        s->waiting = 0;
        s->busy = 1;
        void *el = s->el ? g_object_ref(s->el) : NULL;
        int n = s->n, W = s->W, H = s->H, labels = s->labels;
        double sc = s->sc;
        if (n > cap) {
            cap = n;
            d = g_realloc(d, sizeof(float) * NF * cap);
        }
        if (n > 0)
            memcpy(d, s->job, sizeof(float) * NF * n);
        g_mutex_unlock(&mu);
        if (el) {
            fbov_draw(el, d, n, W, H, sc, labels);
            g_object_unref(el);
        }
        g_mutex_lock(&mu);
        s->busy = 0;
        g_cond_broadcast(&done);
        g_mutex_unlock(&mu);
    }
    return NULL;
}

/* the element's slot, or a free one for it (call with mu held); NULL when all are taken */
static Slot *slot_for(void *element)
{
    Slot *free_slot = NULL;
    for (int i = 0; i < MAXEL; i++) {
        if (slots[i].el == element)
            return &slots[i];
        if (!slots[i].el && !free_slot)
            free_slot = &slots[i];
    }
    if (free_slot) {
        free_slot->el = g_object_ref(element);
        if (!free_slot->thread) {
            g_cond_init(&free_slot->cond);
            free_slot->thread = g_thread_new("fbov", worker, free_slot);
        }
    }
    return free_slot;
}

/* Queue boxes for the element (see fbov_draw for the arguments); returns at once. */
void fbov_submit(void *element, const float *dets, int n, int W, int H, double sc, int labels)
{
    g_mutex_lock(&mu);
    Slot *s = slot_for(element);
    if (s) {
        if (n > s->cap) {
            s->cap = n;
            s->job = g_realloc(s->job, sizeof(float) * NF * s->cap);
        }
        if (n > 0)
            memcpy(s->job, dets, sizeof(float) * NF * n);
        s->n = n; s->W = W; s->H = H; s->sc = sc; s->labels = labels;
        s->waiting = 1;
        g_cond_signal(&s->cond);
    }
    g_mutex_unlock(&mu);
}

/* Wait until the boxes submitted so far are on their elements (a paused frame is about to be redrawn). */
void fbov_wait(void)
{
    g_mutex_lock(&mu);
    for (;;) {
        int pending = 0;
        for (int i = 0; i < MAXEL; i++)
            pending |= slots[i].waiting || slots[i].busy;
        if (!pending)
            break;
        g_cond_wait(&done, &mu);
    }
    g_mutex_unlock(&mu);
}

/* Forget an element (its pipeline is being shut down), or all of them when element is NULL: drop
 * the reference and any waiting job. A job being drawn holds its own reference until it is done. */
void fbov_release(void *element)
{
    g_mutex_lock(&mu);
    for (int i = 0; i < MAXEL; i++) {
        Slot *s = &slots[i];
        if (s->el && (!element || s->el == element)) {
            g_object_unref(s->el);
            s->el = NULL;
            s->waiting = 0;
        }
    }
    g_cond_broadcast(&done);
    g_mutex_unlock(&mu);
}
