SUMMARY = "Snow Finder: AI ski guide demo with Qwen2.5-7B-Instruct on i.MX95 + NXP Ara240"
DESCRIPTION = "Qt (PySide6) app for the Weston display. It ranks the five ski resorts with the most \
fresh snow in the last 24 hours (or forecast for the next 48), worldwide or by region, from live \
Open-Meteo weather-model data for about 155 resorts, and has an AI agent, Qwen2.5-7B-Instruct running \
on the Ara240 through the eIQ AAF Connector, that reports on any ski hill and gives a short verdict. \
Also listed in the Demo Agent (/usr/share/ara-demos/demos.d), which can start it."
HOMEPAGE = "https://www.futureelectronics.com"
SECTION = "demos"
# PR is raised by scripts/publish-feed.py when the contents change
PR = "r4"

LICENSE = "Proprietary"
LIC_FILES_CHKSUM = "file://LICENSE.txt;md5=578ef6865ae9a49a070dd7036cde8a52"

SRC_URI = " \
    file://app \
    file://demos.d \
    file://future-snow-finder \
    file://future-snow-finder.service \
    file://future-snow-finder.default \
    file://LICENSE.txt \
"
S = "${UNPACKDIR}"

inherit allarch systemd

APPDIR = "/opt/ara-demos/future-snow-finder"

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    install -d ${D}${APPDIR}/assets ${D}${APPDIR}/web
    for f in snow_finder.py agent.py gui.py web.py qr.py snow.py lifts.py llm_client.py resorts.json; do
        install -m 0644 ${S}/app/$f ${D}${APPDIR}/
    done
    install -m 0644 ${S}/app/assets/future_electronics_logo.svg ${D}${APPDIR}/assets/
    install -m 0644 ${S}/app/web/index.html ${D}${APPDIR}/web/

    # the Demo Agent's manifest for it (the agent lists and starts the demos it finds there)
    install -d ${D}${datadir}/ara-demos/demos.d
    install -m 0644 ${S}/demos.d/future-snow-finder.json ${D}${datadir}/ara-demos/demos.d/

    install -d ${D}${bindir}
    install -m 0755 ${S}/future-snow-finder ${D}${bindir}/

    install -d ${D}${systemd_system_unitdir} ${D}${sysconfdir}/default ${D}${sysconfdir}/future-snow-finder
    install -m 0644 ${S}/future-snow-finder.service ${D}${systemd_system_unitdir}/
    install -m 0644 ${S}/future-snow-finder.default ${D}${sysconfdir}/default/future-snow-finder
}

FILES:${PN} = " \
    ${APPDIR} \
    ${datadir}/ara-demos/demos.d/future-snow-finder.json \
    ${bindir}/future-snow-finder \
    ${systemd_system_unitdir}/future-snow-finder.service \
    ${sysconfdir}/default/future-snow-finder \
    ${sysconfdir}/future-snow-finder \
"
CONFFILES:${PN} = "${sysconfdir}/default/future-snow-finder"

# Installed but not started at boot (the Demo Agent starts it, or: systemctl start future-snow-finder).
# To start it at every boot instead of the Demo Agent, add to local.conf:
#   SYSTEMD_AUTO_ENABLE:future-snow-finder = "enable"
SYSTEMD_SERVICE:${PN} = "future-snow-finder.service"
SYSTEMD_AUTO_ENABLE:${PN} ?= "disable"

# Only the Python standard library and PySide6 from the image: no pip/uv download on the board.
# ttf-noto-emoji-color (meta-oe): the Noto Color Emoji font, for the weather icons.
# The model (about 10.5 GB) is downloaded once, by bacnet-demo-setup, the Demo Agent or
# ara2-fetch-models --repo-id nxp/Qwen2.5-7B-Instruct-Ara240. Snow data needs internet access.
RDEPENDS:${PN} = " \
    ara-demos-update \
    ca-certificates \
    eiq-aaf-connector \
    imx-nxp-ara2 \
    openssl-bin \
    python3-modules \
    python3-pyside6 \
    qtbase \
    qtbase-plugins \
    qtsvg \
    qtsvg-plugins \
    ttf-noto-emoji-color \
"
