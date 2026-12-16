SUMMARY = "Updates for the Ara240 demos from the meta-ara-demos package feed"
DESCRIPTION = "apt source and signing key for the demos' package feed (GitHub release 'apt-feed' of \
drgunn1/ara-demos), plus ara_demos_update: the Python module the demo apps use to check for and \
install newer demo packages, and the ara-demos-update command that does the same from a shell. \
Also ara-clock-set.service, which sets the clock from internet time at boot before the eIQ AAF \
Connector loads the AI model (a clock step during the load makes it fail), and skips this at once \
when there is no network."
HOMEPAGE = "https://github.com/drgunn1/ara-demos"
SECTION = "demos"
# PR is raised by scripts/publish-feed.py when the contents change
PR = "r2"
LICENSE = "MIT"
LIC_FILES_CHKSUM = "file://${COMMON_LICENSE_DIR}/MIT;md5=0835ade698e0bcf8506ecda2f7b4f302"

SRC_URI = " \
    file://ara_demos_update.py \
    file://ara-demos-update \
    file://ara-demos.sources \
    file://ara-demos-feed.gpg \
    file://ara-clock-set \
    file://ara-clock-set.service \
"
S = "${UNPACKDIR}"

inherit python3-dir allarch systemd

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    install -d ${D}${PYTHON_SITEPACKAGES_DIR} ${D}${bindir} ${D}${sysconfdir}/apt/sources.list.d \
        ${D}${datadir}/keyrings
    install -m 0644 ${S}/ara_demos_update.py ${D}${PYTHON_SITEPACKAGES_DIR}/
    install -m 0755 ${S}/ara-demos-update ${D}${bindir}/
    install -m 0644 ${S}/ara-demos.sources ${D}${sysconfdir}/apt/sources.list.d/
    install -m 0644 ${S}/ara-demos-feed.gpg ${D}${datadir}/keyrings/
    install -d ${D}${sbindir} ${D}${systemd_system_unitdir}
    install -m 0755 ${S}/ara-clock-set ${D}${sbindir}/
    install -m 0644 ${S}/ara-clock-set.service ${D}${systemd_system_unitdir}/
}

SYSTEMD_SERVICE:${PN} = "ara-clock-set.service"
SYSTEMD_AUTO_ENABLE:${PN} = "enable"

FILES:${PN} = " \
    ${PYTHON_SITEPACKAGES_DIR}/ara_demos_update.py \
    ${bindir}/ara-demos-update \
    ${sysconfdir}/apt/sources.list.d/ara-demos.sources \
    ${datadir}/keyrings/ara-demos-feed.gpg \
    ${sbindir}/ara-clock-set \
    ${systemd_system_unitdir}/ara-clock-set.service \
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
# (ara-clock-set is Python too: python3-core is all it needs)
