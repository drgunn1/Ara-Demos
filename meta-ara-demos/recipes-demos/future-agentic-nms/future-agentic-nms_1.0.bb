SUMMARY = "Future/NXP Agentic AI Network Monitoring System: BACnet security demo on i.MX95 + NXP Ara240"
DESCRIPTION = "Finds anomalies in BACnet network captures (Wireshark pcap/pcapng files, or live \
captures with dumpcap), stores them in SQLite and serves a web dashboard (port 8080) with an AI \
agent. The agent (Google ADK) runs Qwen2.5-7B-Instruct on the Ara240 through the eIQ AAF \
Connector and reads the anomalies through an MCP server (port 8081). Based on NXP's \
dm-agentic-ai-network-management demo, extended by Future Electronics."
HOMEPAGE = "https://github.com/nxp-appcodehub/dm-agentic-ai-network-management"
SECTION = "demos"
# PR is raised by scripts/publish-feed.py when the contents change
PR = "r1"

LICENSE = "BSD-3-Clause"
LIC_FILES_CHKSUM = "file://app/LICENSE.txt;md5=04a5ce3ba80247b203d10c1cc15ee4e5"

# files/app is commit 4041350 of branch bacnet-demo-improvements in
# github.com/drgunn1/dm-agentic-ai-network-management (git archive, without tests/ and the
# README screenshot). Refresh it from a newer commit the same way.
SRC_URI = " \
    file://app \
    file://bacnet-demo-setup \
    file://bacnet-demo-setup.service \
    file://10-bacnet-demo-setup.conf \
"
S = "${UNPACKDIR}"

inherit systemd

# The demo's scripts and units use this path, as in NXP's instructions
APPDIR = "${datadir}/dm-agentic-ai-network-management"

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    install -d ${D}${APPDIR}/bacnet ${D}${APPDIR}/mcp ${D}${APPDIR}/web/config ${D}${APPDIR}/web/static
    # analyzed captures go here (live captures from bacnet-capture.service too)
    install -d ${D}${APPDIR}/pcap_files

    install -m 0644 ${S}/app/bacnet/*.py ${D}${APPDIR}/bacnet/
    install -m 0644 ${S}/app/mcp/*.py ${D}${APPDIR}/mcp/
    install -m 0644 ${S}/app/web/*.py ${D}${APPDIR}/web/
    install -m 0644 ${S}/app/web/config/agent.yaml ${D}${APPDIR}/web/config/
    install -m 0644 ${S}/app/web/static/* ${D}${APPDIR}/web/static/
    # pyproject.toml + uv.lock: bacnet-demo-setup creates .venv from them
    install -m 0644 ${S}/app/pyproject.toml ${S}/app/uv.lock ${S}/app/README.md ${S}/app/LICENSE.txt \
        ${D}${APPDIR}/
    install -m 0755 ${S}/app/start-demo.sh ${S}/app/bacnet-capture.sh ${D}${APPDIR}/

    install -d ${D}${bindir}
    install -m 0755 ${S}/bacnet-demo-setup ${D}${bindir}/

    install -d ${D}${systemd_system_unitdir}
    install -m 0644 ${S}/app/systemd/bacnet-mcp.service ${S}/app/systemd/bacnet-backend.service \
        ${S}/app/systemd/bacnet-capture.service ${S}/bacnet-demo-setup.service \
        ${D}${systemd_system_unitdir}/
    # the MCP server (and so the backend) first runs bacnet-demo-setup if .venv is missing
    install -d ${D}${systemd_system_unitdir}/bacnet-mcp.service.d
    install -m 0644 ${S}/10-bacnet-demo-setup.conf ${D}${systemd_system_unitdir}/bacnet-mcp.service.d/

    install -d ${D}${sysconfdir}/default
    install -m 0644 ${S}/app/systemd/bacnet-capture.default ${D}${sysconfdir}/default/bacnet-capture
}

PACKAGES =+ "${PN}-capture"

FILES:${PN} = " \
    ${APPDIR} \
    ${bindir}/bacnet-demo-setup \
    ${systemd_system_unitdir}/bacnet-mcp.service \
    ${systemd_system_unitdir}/bacnet-mcp.service.d \
    ${systemd_system_unitdir}/bacnet-backend.service \
    ${systemd_system_unitdir}/bacnet-demo-setup.service \
"
FILES:${PN}-capture = " \
    ${APPDIR}/bacnet-capture.sh \
    ${systemd_system_unitdir}/bacnet-capture.service \
    ${sysconfdir}/default/bacnet-capture \
"
CONFFILES:${PN}-capture = "${sysconfdir}/default/bacnet-capture"

# Installed but not started at boot, as for the other demos in this layer. After
# bacnet-demo-setup has run once:  systemctl enable --now bacnet-backend
# To start the demo at every boot in the image, add to local.conf:
#   SYSTEMD_AUTO_ENABLE:future-agentic-nms = "enable"
SYSTEMD_PACKAGES = "${PN} ${PN}-capture"
SYSTEMD_SERVICE:${PN} = "bacnet-mcp.service bacnet-backend.service"
SYSTEMD_AUTO_ENABLE:${PN} ?= "disable"
# Live capture is always opt-in:  systemctl enable --now bacnet-capture
SYSTEMD_SERVICE:${PN}-capture = "bacnet-capture.service"
SYSTEMD_AUTO_ENABLE:${PN}-capture = "disable"

# The Python packages (google-adk, litellm, fastmcp, scapy and their ~170 dependencies,
# pinned in uv.lock, on uv's own CPython 3.13.9) are not built here: bacnet-demo-setup
# installs them on the board with uv, like NXP's eiq-aaf-connector install.sh does for
# the connector. So the image needs no python3 packages for this demo.
# e2fsprogs-resize2fs and the util-linux tools: bacnet-demo-setup grows the root partition
RDEPENDS:${PN} = " \
    bash \
    curl \
    eiq-aaf-connector \
    imx-nxp-ara2 \
    e2fsprogs-resize2fs \
    util-linux-findmnt \
    util-linux-mountpoint \
    util-linux-partx \
    util-linux-resizepart \
    util-linux-sfdisk \
"
RDEPENDS:${PN}-capture = "${PN} wireshark"
RRECOMMENDS:${PN} = "${PN}-capture"
