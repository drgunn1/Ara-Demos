SUMMARY = "Future Beets the Weeds: sugar beet / weed laser-aiming demo on i.MX95 + NXP Ara240"
DESCRIPTION = "Qt (PySide6) demo: YOLO11s-pose (1024x576 int8, interleaved uint8 RGB input, compiled with the Ara SDK r3.0) finds \
sugar beets and weeds and gives a laser aim point on each weed. Video comes from files or live \
cameras (USB UVC via V4L2, MIPI such as the OS08A20 via libcamera + the i.MX95 ISP); decode on the \
VPU, scaling on the G2D, inference on the Ara240 through NNStreamer, display through waylandsink \
embedded in the Qt window. With future-beets-neutron-model, --neutron runs it on the i.MX95's eIQ \
Neutron NPU instead."
HOMEPAGE = "https://www.futureelectronics.com"
SECTION = "demos"
# PR is raised by scripts/publish-feed.py when the contents change
PR = "r4"

# The application (see LICENSE.txt). The model and the video clips are their own recipes
# (future-beets-model, future-beets-videos), so a code update doesn't download them again.
LICENSE = "Proprietary"
LIC_FILES_CHKSUM = "file://LICENSE.txt;md5=ad032a0ca55ab695e9d8741cb996d949"

SRC_URI = " \
    file://app \
    file://future-beets \
    file://future-beets.service \
    file://LICENSE.txt \
"
S = "${UNPACKDIR}"

inherit systemd pkgconfig

# libfbov.so (app/fbov.c): draws the detection boxes on a C thread, for gdkpixbufoverlay or as
# overlay composition meta that the G2D blends
# libfbdecode.so (app/fbdecode.c): decodes the NPU outputs, for decode.py (which does it in Python without it),
# and converts pixels to int8 for models without a uint8 input (app/fbpre.c)
DEPENDS = "cairo glib-2.0 gdk-pixbuf gstreamer1.0 gstreamer1.0-plugins-base"

# where everything lives on the target; run_demo_qt.sh works relative to its own folder
APPDIR = "/opt/ara-demos/future-beets"

do_configure[noexec] = "1"

do_compile() {
    ${CC} ${CFLAGS} ${LDFLAGS} -shared -fPIC -o ${B}/libfbov.so ${S}/app/fbov.c \
        $(pkg-config --cflags --libs cairo gobject-2.0 gdk-pixbuf-2.0 gstreamer-1.0 gstreamer-video-1.0)
    ${CC} ${CFLAGS} -O3 ${LDFLAGS} -shared -fPIC -o ${B}/libfbdecode.so ${S}/app/fbdecode.c ${S}/app/fbpre.c -lm
}

do_install() {
    install -d ${D}${APPDIR}/assets

    for f in weed_demo_qt.py weed_demo.py infer_worker.py decode.py sources.py gstfast.py video_scales.json; do
        install -m 0644 ${S}/app/$f ${D}${APPDIR}/
    done
    install -m 0755 ${S}/app/run_demo_qt.sh ${S}/app/run_demo.sh ${D}${APPDIR}/
    install -m 0755 ${B}/libfbov.so ${B}/libfbdecode.so ${D}${APPDIR}/
    install -m 0644 ${S}/app/assets/future_electronics_logo.svg ${D}${APPDIR}/assets/

    install -d ${D}${bindir}
    install -m 0755 ${S}/future-beets ${D}${bindir}/future-beets

    install -d ${D}${systemd_system_unitdir}
    install -m 0644 ${S}/future-beets.service ${D}${systemd_system_unitdir}/
}

FILES:${PN} = " \
    ${APPDIR}/*.py \
    ${APPDIR}/*.sh \
    ${APPDIR}/*.json \
    ${APPDIR}/libfbov.so \
    ${APPDIR}/libfbdecode.so \
    ${APPDIR}/assets \
    ${bindir}/future-beets \
    ${systemd_system_unitdir}/future-beets.service \
"

# installed but not started at boot: systemctl enable --now future-beets
SYSTEMD_SERVICE:${PN} = "future-beets.service"
SYSTEMD_AUTO_ENABLE:${PN} = "disable"

RDEPENDS:${PN} = " \
    future-beets-model (>= 1.0-r1) \
    ara-demos-update \
    bash \
    python3-modules \
    python3-numpy \
    python3-opencv \
    python3-pygobject \
    python3-pycairo \
    python3-pyside6 \
    qtbase \
    qtbase-plugins \
    qtsvg \
    qtsvg-plugins \
    gstreamer1.0 \
    gstreamer1.0-plugins-base \
    gstreamer1.0-plugins-base-app \
    gstreamer1.0-plugins-base-playback \
    gstreamer1.0-plugins-base-videoconvertscale \
    gstreamer1.0-plugins-good-gdkpixbuf \
    gstreamer1.0-plugins-good-isomp4 \
    gstreamer1.0-plugins-good-jpeg \
    gstreamer1.0-plugins-good-multifile \
    gstreamer1.0-plugins-good-video4linux2 \
    gstreamer1.0-plugins-good-videocrop \
    gstreamer1.0-plugins-bad-unixfd \
    gstreamer1.0-plugins-bad-videoparsersbad \
    gstreamer1.0-plugins-bad-waylandsink \
    imx-gst1.0-plugin \
    libcamera-gst \
    nnstreamer \
    nnstreamer-ara2 \
    imx-nxp-ara2 \
    v4l-utils \
"
# future-beets-neutron-model: the same demo on the i.MX95's own NPU (future-beets --neutron)
RRECOMMENDS:${PN} = "future-beets-videos future-beets-neutron-model"
