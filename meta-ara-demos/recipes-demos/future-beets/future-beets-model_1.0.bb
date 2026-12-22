SUMMARY = "Future Beets the Weeds: YOLO11s-pose model compiled for the NXP Ara240"
DESCRIPTION = "YOLO11s-pose (1024x576 int8, interleaved-RGB input, compiled with the Ara SDK r3.0) \
and its quantisation parameters, for the future-beets demo: ara576hwc_u8 takes the camera's uint8 \
pixels as they are, ara576hwc needs them converted to int8 on the CPU first."
HOMEPAGE = "https://www.futureelectronics.com"
SECTION = "demos"
# PR is raised by scripts/publish-feed.py when the contents change
PR = "r1"

# weights trained with Ultralytics YOLO11 (AGPL-3.0) on PhenoBench (CC BY-SA 4.0)
LICENSE = "AGPL-3.0-only & CC-BY-SA-4.0"
LIC_FILES_CHKSUM = " \
    file://${COMMON_LICENSE_DIR}/AGPL-3.0-only;md5=73f1eb20517c55bf9493b7dd6e480788 \
    file://${COMMON_LICENSE_DIR}/CC-BY-SA-4.0;md5=4084714af41157e38872e798eb3fe1b1 \
"

# Its own recipe (it was a sub-package of future-beets), so an app update doesn't download it again.
SRC_URI = "file://model file://model_u8"
S = "${UNPACKDIR}"

inherit allarch

APPDIR = "/opt/ara-demos/future-beets"

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    # Ara240 models (compiled by dvrun) and their quantisation parameters. ara576hwc (int8 input)
    # stays for comparison, and for future-beets versions before 1.0-r3, which need it
    for m in model:ara576hwc model_u8:ara576hwc_u8; do
        src=${S}/${m%%:*}
        dst=${D}${APPDIR}/${m##*:}
        install -d $dst/model
        install -m 0644 $src/ioparams.json $dst/
        for f in $src/*; do
            [ "$(basename $f)" = "ioparams.json" ] || install -m 0644 $f $dst/model/
        done
    done
}

FILES:${PN} = "${APPDIR}/ara576hwc ${APPDIR}/ara576hwc_u8"
