SUMMARY = "Future Beets the Weeds: video clips"
DESCRIPTION = "Simulated boom-camera clips made from PhenoBench validation images, for the future-beets demo."
HOMEPAGE = "https://www.phenobench.org"
SECTION = "demos"

LICENSE = "CC-BY-SA-4.0"
LIC_FILES_CHKSUM = "file://${COMMON_LICENSE_DIR}/CC-BY-SA-4.0;md5=4084714af41157e38872e798eb3fe1b1"

# Its own recipe (it was a sub-package of future-beets), so an app update doesn't download it again.
SRC_URI = "file://videos"
S = "${UNPACKDIR}"

inherit allarch

APPDIR = "/opt/ara-demos/future-beets"

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    install -d ${D}${APPDIR}/videos576
    install -m 0644 ${S}/videos/*.mp4 ${D}${APPDIR}/videos576/
}

FILES:${PN} = "${APPDIR}/videos576"
