SUMMARY = "Future Beets the Weeds: sugar beet / weed laser-aiming demo on i.MX95 + Kinara Ara240"
DESCRIPTION = "Qt (PySide6) demo: YOLO11s-pose (1024x576 int8, interleaved-RGB input, compiled with the Ara SDK r3.0) finds \
sugar beets and weeds and gives a laser aim point on each weed. Video comes from files or live \
cameras (USB UVC via V4L2, MIPI such as the OS08A20 via libcamera + the i.MX95 ISP); decode on the \
VPU, scaling on the G2D, inference on the Ara240 through NNStreamer, display through waylandsink \
embedded in the Qt window."
HOMEPAGE = "https://www.futureelectronics.com"
SECTION = "demos"

# ${PN}: the application (Proprietary, see LICENSE.txt)
# ${PN}-model: weights trained with Ultralytics YOLO11 (AGPL-3.0) on PhenoBench (CC BY-SA 4.0)
# ${PN}-videos: clips made from PhenoBench validation images (CC BY-SA 4.0)
LICENSE = "Proprietary & AGPL-3.0-only & CC-BY-SA-4.0"
LICENSE:${PN} = "Proprietary"
LICENSE:${PN}-model = "AGPL-3.0-only & CC-BY-SA-4.0"
LICENSE:${PN}-videos = "CC-BY-SA-4.0"
LIC_FILES_CHKSUM = " \
    file://LICENSE.txt;md5=b464a800dff6eef8e582d3be6e604f4d \
    file://${COMMON_LICENSE_DIR}/AGPL-3.0-only;md5=73f1eb20517c55bf9493b7dd6e480788 \
    file://${COMMON_LICENSE_DIR}/CC-BY-SA-4.0;md5=4084714af41157e38872e798eb3fe1b1 \
"

SRC_URI = " \
    file://app \
    file://model \
    file://videos \
    file://future-beets \
    file://future-beets.service \
    file://LICENSE.txt \
"
S = "${UNPACKDIR}"

inherit systemd pkgconfig

# libfbov.so (app/fbov.c): draws the detection boxes on a C thread for gdkpixbufoverlay
DEPENDS = "cairo glib-2.0 gdk-pixbuf"

# where everything lives on the target; run_demo_qt.sh works relative to its own folder
APPDIR = "/opt/ara-demos/future-beets"

do_configure[noexec] = "1"

do_compile() {
    ${CC} ${CFLAGS} ${LDFLAGS} -shared -fPIC -o ${B}/libfbov.so ${S}/app/fbov.c \
        $(pkg-config --cflags --libs cairo gobject-2.0 gdk-pixbuf-2.0)
}

do_install() {
    install -d ${D}${APPDIR}/assets ${D}${APPDIR}/ara576hwc/model ${D}${APPDIR}/videos576

    for f in weed_demo_qt.py weed_demo.py decode.py sources.py gstfast.py video_scales.json; do
        install -m 0644 ${S}/app/$f ${D}${APPDIR}/
    done
    install -m 0755 ${S}/app/run_demo_qt.sh ${S}/app/run_demo.sh ${D}${APPDIR}/
    install -m 0755 ${B}/libfbov.so ${D}${APPDIR}/
    install -m 0644 ${S}/app/assets/future_electronics_logo.svg ${D}${APPDIR}/assets/

    # Ara240 model (compiled by dvrun) and its quantisation parameters
    install -m 0644 ${S}/model/ioparams.json ${D}${APPDIR}/ara576hwc/
    for f in ${S}/model/*; do
        [ "$(basename $f)" = "ioparams.json" ] || install -m 0644 $f ${D}${APPDIR}/ara576hwc/model/
    done

    install -m 0644 ${S}/videos/*.mp4 ${D}${APPDIR}/videos576/

    install -d ${D}${bindir}
    install -m 0755 ${S}/future-beets ${D}${bindir}/future-beets

    install -d ${D}${systemd_system_unitdir}
    install -m 0644 ${S}/future-beets.service ${D}${systemd_system_unitdir}/
}

PACKAGES =+ "${PN}-model ${PN}-videos"

FILES:${PN} = " \
    ${APPDIR}/*.py \
    ${APPDIR}/*.sh \
    ${APPDIR}/*.json     ${APPDIR}/libfbov.so \
    ${APPDIR}/assets \
    ${bindir}/future-beets \
    ${systemd_system_unitdir}/future-beets.service \
"
FILES:${PN}-model = "${APPDIR}/ara576hwc"
FILES:${PN}-videos = "${APPDIR}/videos576"

# installed but not started at boot: systemctl enable --now future-beets
SYSTEMD_SERVICE:${PN} = "future-beets.service"
SYSTEMD_AUTO_ENABLE:${PN} = "disable"

RDEPENDS:${PN} = " \
    ${PN}-model \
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
    gstreamer1.0-plugins-bad-videoparsersbad \
    gstreamer1.0-plugins-bad-waylandsink \
    imx-gst1.0-plugin \
    libcamera-gst \
    nnstreamer \
    nnstreamer-ara2 \
    imx-nxp-ara2 \
    v4l-utils \
"
RRECOMMENDS:${PN} = "${PN}-videos"
