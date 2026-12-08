SUMMARY = "Updates for the Ara240 demos from the meta-ara-demos package feed"
DESCRIPTION = "apt source and signing key for the demos' package feed (GitHub release 'apt-feed' of \
drgunn1/ara-demos), plus ara_demos_update: the Python module the demo apps use to check for and \
install newer demo packages, and the ara-demos-update command that does the same from a shell."
HOMEPAGE = "https://github.com/drgunn1/ara-demos"
SECTION = "demos"
LICENSE = "MIT"
LIC_FILES_CHKSUM = "file://${COMMON_LICENSE_DIR}/MIT;md5=0835ade698e0bcf8506ecda2f7b4f302"

SRC_URI = " \
    file://ara_demos_update.py \
    file://ara-demos-update \
    file://ara-demos.sources \
    file://ara-demos-feed.gpg \
"
S = "${UNPACKDIR}"

inherit python3-dir allarch

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    install -d ${D}${PYTHON_SITEPACKAGES_DIR} ${D}${bindir} ${D}${sysconfdir}/apt/sources.list.d \
        ${D}${datadir}/keyrings
    install -m 0644 ${S}/ara_demos_update.py ${D}${PYTHON_SITEPACKAGES_DIR}/
    install -m 0755 ${S}/ara-demos-update ${D}${bindir}/
    install -m 0644 ${S}/ara-demos.sources ${D}${sysconfdir}/apt/sources.list.d/
    install -m 0644 ${S}/ara-demos-feed.gpg ${D}${datadir}/keyrings/
}

FILES:${PN} = " \
    ${PYTHON_SITEPACKAGES_DIR}/ara_demos_update.py \
    ${bindir}/ara-demos-update \
    ${sysconfdir}/apt/sources.list.d/ara-demos.sources \
    ${datadir}/keyrings/ara-demos-feed.gpg \
"
CONFFILES:${PN} = "${sysconfdir}/apt/sources.list.d/ara-demos.sources"

# gnupg: apt needs gpgv to check the feed's signature; ca-certificates: the feed is on HTTPS
RDEPENDS:${PN} = " \
    apt \
    dpkg \
    gnupg \
    ca-certificates \
    python3-core \
    python3-json \
    python3-shell \
    python3-netclient \
"
