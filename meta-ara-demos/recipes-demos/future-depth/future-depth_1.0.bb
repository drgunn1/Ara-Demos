SUMMARY = "Future Depth: monocular depth demo with Meta DINOv3 on i.MX95 + NXP Ara240"
DESCRIPTION = "Qt (PySide6) demo: DINOv3 ViT-B/16 with a DPT depth head (512x288 int8, interleaved-RGB \
input, compiled with the Ara SDK r3.0) estimates the distance of every part of a single camera's \
picture. Camera and depth map are shown side by side. Video comes from live cameras (USB UVC via \
V4L2, MIPI such as the OS08A20 via libcamera + the i.MX95 ISP) or video files; decode on the VPU, \
scaling on the G2D, inference on the Ara240 through NNStreamer, display through waylandsink \
embedded in the Qt window."
HOMEPAGE = "https://www.futureelectronics.com"
SECTION = "demos"
# PR is raised by scripts/publish-feed.py when the contents change
PR = "r2"

# The application (see LICENSE.txt). The model is its own recipe (future-depth-model),
# so a code update doesn't download it again.
LICENSE = "Proprietary"
LIC_FILES_CHKSUM = "file://LICENSE.txt;md5=0088e667ca6a289b03c984cd65fd2c1f"

SRC_URI = " \
    file://app \
    file://future-depth \
    file://future-depth.service \
    file://LICENSE.txt \
"
S = "${UNPACKDIR}"

inherit systemd allarch

APPDIR = "/opt/ara-demos/future-depth"

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    install -d ${D}${APPDIR}/assets
    for f in future_depth_qt.py depth_engine.py sources.py gstfast.py; do
        install -m 0644 ${S}/app/$f ${D}${APPDIR}/
    done
    install -m 0755 ${S}/app/run_demo_qt.sh ${D}${APPDIR}/
    install -m 0644 ${S}/app/assets/future_electronics_logo.svg ${D}${APPDIR}/assets/

    install -d ${D}${bindir}
    install -m 0755 ${S}/future-depth ${D}${bindir}/future-depth

    install -d ${D}${systemd_system_unitdir}
    install -m 0644 ${S}/future-depth.service ${D}${systemd_system_unitdir}/
}

FILES:${PN} = " \
    ${APPDIR}/*.py \
    ${APPDIR}/*.sh \
    ${APPDIR}/assets \
    ${bindir}/future-depth \
    ${systemd_system_unitdir}/future-depth.service \
"

# installed but not started at boot: systemctl enable --now future-depth
SYSTEMD_SERVICE:${PN} = "future-depth.service"
SYSTEMD_AUTO_ENABLE:${PN} = "disable"

RDEPENDS:${PN} = " \
    future-depth-model \
    ara-demos-update \
    bash \
    python3-modules \
    python3-numpy \
    python3-opencv \
    python3-pygobject \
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
    gstreamer1.0-plugins-good-isomp4 \
    gstreamer1.0-plugins-good-jpeg \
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
