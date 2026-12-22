SUMMARY = "Future Electronics Ara240 Demo Agent: AI front end for the i.MX95 + NXP Ara240 demos"
DESCRIPTION = "Qt (PySide6) app for the Weston display: an AI agent, Qwen2.5-7B-Instruct running on the \
Ara240 through the eIQ AAF Connector, that says which demos of this layer are on the board, checks the \
update feed (ara-demos-update) to see whether they are up to date, and starts and stops them. It also \
gives the weather (Open-Meteo) and the latest news headlines (BBC News and \
Google News RSS), stock prices (Yahoo Finance), answers questions about Future Electronics from \
/usr/share/ara-demos/knowledge, and brings up Bluetooth (btnxpuart) to pair wireless game controllers \
for the games. The demos it knows are JSON manifests in /usr/share/ara-demos/demos.d \
(add one per new demo)."
HOMEPAGE = "https://www.futureelectronics.com"
SECTION = "demos"
# PR is raised by scripts/publish-feed.py when the contents change
PR = "r15"

LICENSE = "Proprietary"
LIC_FILES_CHKSUM = "file://LICENSE.txt;md5=6f0ed1882082f8ef55c7b8e937abe98e"

SRC_URI = " \
    file://app \
    file://demos.d \
    file://knowledge \
    file://future-demo-agent \
    file://future-demo-agent.service \
    file://future-demo-agent.default \
    file://LICENSE.txt \
"
S = "${UNPACKDIR}"

inherit allarch systemd

APPDIR = "/opt/ara-demos/future-demo-agent"

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    install -d ${D}${APPDIR}/assets
    for f in demo_agent.py agent.py gui.py registry.py ara.py llm_client.py weather.py news.py stocks.py knowledge.py bluetooth.py model_setup.py autoupdate.py ara_metrics.py; do
        install -m 0644 ${S}/app/$f ${D}${APPDIR}/
    done
    install -m 0644 ${S}/app/assets/future_electronics_logo.svg ${D}${APPDIR}/assets/

    # the demos the agent knows about (one manifest per demo; see registry.py)
    install -d ${D}${datadir}/ara-demos/demos.d ${D}${sysconfdir}/ara-demos/demos.d
    install -m 0644 ${S}/demos.d/*.json ${D}${datadir}/ara-demos/demos.d/

    # what it knows about Future Electronics (see knowledge.py); local edits go in /etc
    install -d ${D}${datadir}/ara-demos/knowledge ${D}${sysconfdir}/ara-demos/knowledge
    install -m 0644 ${S}/knowledge/*.md ${D}${datadir}/ara-demos/knowledge/

    install -d ${D}${bindir}
    install -m 0755 ${S}/future-demo-agent ${D}${bindir}/

    install -d ${D}${systemd_system_unitdir} ${D}${sysconfdir}/default
    install -m 0644 ${S}/future-demo-agent.service ${D}${systemd_system_unitdir}/
    install -m 0644 ${S}/future-demo-agent.default ${D}${sysconfdir}/default/future-demo-agent
}

FILES:${PN} = " \
    ${APPDIR} \
    ${datadir}/ara-demos/demos.d \
    ${sysconfdir}/ara-demos/demos.d \
    ${datadir}/ara-demos/knowledge \
    ${sysconfdir}/ara-demos/knowledge \
    ${bindir}/future-demo-agent \
    ${systemd_system_unitdir}/future-demo-agent.service \
    ${sysconfdir}/default/future-demo-agent \
"
CONFFILES:${PN} = "${sysconfdir}/default/future-demo-agent"

# The board's front end: started at every boot (it shows a loading screen until the AI model is
# loaded on the Ara240). To install it without starting it at boot, add to local.conf:
#   SYSTEMD_AUTO_ENABLE:future-demo-agent = "disable"
SYSTEMD_SERVICE:${PN} = "future-demo-agent.service"
SYSTEMD_AUTO_ENABLE:${PN} ?= "enable"

# Only the Python standard library and PySide6 from the image: no pip/uv download on the board.
# ttf-noto-emoji-color (meta-oe): the Noto Color Emoji font, for the weather icons and other emoji.
# The model (about 10.5 GB) is downloaded once, by bacnet-demo-setup or from the agent's window.
# qtbase r1+: this layer's Wayland cursor fixes (see dynamic-layers/qt6-layer); a board flashed
# with an older image gets it from the update feed with the agent
# e2fsprogs-resize2fs and the util-linux tools: the "Download the model" button grows the root
# partition when the model doesn't fit (model_setup.py)
RDEPENDS:${PN} = " \
    qtbase (>= 6.11.2-r1) \
    ara-demos-update \
    eiq-aaf-connector \
    imx-nxp-ara2 \
    e2fsprogs-resize2fs \
    util-linux-findmnt \
    util-linux-mountpoint \
    util-linux-partx \
    util-linux-resizepart \
    util-linux-sfdisk \
    python3-modules \
    python3-pyside6 \
    qtbase \
    qtbase-plugins \
    qtsvg \
    qtsvg-plugins \
    ttf-noto-emoji-color \
"
# bluetoothctl and modprobe, for bringing up Bluetooth and pairing game controllers (bluetooth.py);
# without them the agent works, only the Bluetooth part doesn't
RRECOMMENDS:${PN} += "bluez5 kmod"
