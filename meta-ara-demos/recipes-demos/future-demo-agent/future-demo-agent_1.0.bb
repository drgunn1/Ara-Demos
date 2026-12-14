SUMMARY = "Future Electronics Ara240 Demo Agent: AI front end for the i.MX95 + Kinara Ara240 demos"
DESCRIPTION = "Qt (PySide6) app for the Weston display: an AI agent, Qwen2.5-7B-Instruct running on the \
Ara240 through the eIQ AAF Connector, that says which demos of this layer are on the board, checks the \
update feed (ara-demos-update) to see whether they are up to date, and starts and stops them. The demos \
it knows are JSON manifests in /usr/share/ara-demos/demos.d (add one per new demo)."
HOMEPAGE = "https://www.futureelectronics.com"
SECTION = "demos"
# PR is raised by scripts/publish-feed.py when the contents change
PR = "r0"

LICENSE = "Proprietary"
LIC_FILES_CHKSUM = "file://LICENSE.txt;md5=04fc7f09d63aef92b24a3f8da913ce3f"

SRC_URI = " \
    file://app \
    file://demos.d \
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
    for f in demo_agent.py agent.py gui.py registry.py llm_client.py; do
        install -m 0644 ${S}/app/$f ${D}${APPDIR}/
    done
    install -m 0644 ${S}/app/assets/future_electronics_logo.svg ${D}${APPDIR}/assets/

    # the demos the agent knows about (one manifest per demo; see registry.py)
    install -d ${D}${datadir}/ara-demos/demos.d ${D}${sysconfdir}/ara-demos/demos.d
    install -m 0644 ${S}/demos.d/*.json ${D}${datadir}/ara-demos/demos.d/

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
    ${bindir}/future-demo-agent \
    ${systemd_system_unitdir}/future-demo-agent.service \
    ${sysconfdir}/default/future-demo-agent \
"
CONFFILES:${PN} = "${sysconfdir}/default/future-demo-agent"

# Installed but not started at boot, as for the other demos in this layer:
#   systemctl enable --now future-demo-agent
# To make it the board's front end at every boot, add to local.conf:
#   SYSTEMD_AUTO_ENABLE:future-demo-agent = "enable"
SYSTEMD_SERVICE:${PN} = "future-demo-agent.service"
SYSTEMD_AUTO_ENABLE:${PN} ?= "disable"

# Only the Python standard library and PySide6 from the image: no pip/uv download on the board.
# The model (about 10.5 GB) is downloaded once, by bacnet-demo-setup or from the agent's window.
RDEPENDS:${PN} = " \
    ara-demos-update \
    eiq-aaf-connector \
    imx-nxp-ara2 \
    python3-modules \
    python3-pyside6 \
    qtbase \
    qtbase-plugins \
    qtsvg \
    qtsvg-plugins \
"
