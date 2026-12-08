SUMMARY = "Future Beets the Weeds: YOLO11s-pose model compiled for the Kinara Ara240"
DESCRIPTION = "YOLO11s-pose (1024x576 int8, interleaved-RGB input, compiled with the Ara SDK r3.0) \
and its quantisation parameters, for the future-beets demo."
HOMEPAGE = "https://www.futureelectronics.com"
SECTION = "demos"

# weights trained with Ultralytics YOLO11 (AGPL-3.0) on PhenoBench (CC BY-SA 4.0)
LICENSE = "AGPL-3.0-only & CC-BY-SA-4.0"
LIC_FILES_CHKSUM = " \
    file://${COMMON_LICENSE_DIR}/AGPL-3.0-only;md5=73f1eb20517c55bf9493b7dd6e480788 \
    file://${COMMON_LICENSE_DIR}/CC-BY-SA-4.0;md5=4084714af41157e38872e798eb3fe1b1 \
"

# Its own recipe (it was a sub-package of future-beets), so an app update doesn't download it again.
SRC_URI = "file://model"
S = "${UNPACKDIR}"

inherit allarch

APPDIR = "/opt/ara-demos/future-beets"

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    # Ara240 model (compiled by dvrun) and its quantisation parameters
    install -d ${D}${APPDIR}/ara576hwc/model
    install -m 0644 ${S}/model/ioparams.json ${D}${APPDIR}/ara576hwc/
    for f in ${S}/model/*; do
        [ "$(basename $f)" = "ioparams.json" ] || install -m 0644 $f ${D}${APPDIR}/ara576hwc/model/
    done
}

FILES:${PN} = "${APPDIR}/ara576hwc"
