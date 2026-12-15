SUMMARY = "Future Depth: DINOv3 ViT-B/16 + DPT depth head compiled for the NXP Ara240"
DESCRIPTION = "Meta DINOv3 ViT-B/16 (frozen) with a DPT depth head trained on NYU Depth v2, \
compiled together with the Ara SDK r3.0 (512x288 int8, interleaved-RGB input), for the future-depth demo."
HOMEPAGE = "https://ai.meta.com/dinov3/"
SECTION = "demos"
# PR is raised by scripts/publish-feed.py when the contents change
PR = "r1"

# DINOv3 weights: Meta's DINOv3 License (not an SPDX licence, so it is named here and its terms are
# summarised in LICENSE.txt). Read it before shipping this package.
LICENSE = "DINOv3-License"
NO_GENERIC_LICENSE[DINOv3-License] = "LICENSE.txt"
LIC_FILES_CHKSUM = "file://LICENSE.txt;md5=0088e667ca6a289b03c984cd65fd2c1f"

# Its own recipe, so an app update doesn't download it again.
# model/: ioparams.json, model.dvm (all the runtime needs) and depth_lut.json (int8 output level ->
# metres, fitted against the float model; optional). model.dvm is 140 MB, over GitHub's 100 MB file
# limit, so it is stored as model.dvm.00, model.dvm.01 (split -b 90M -d model.dvm model.dvm.) and
# joined here.
SRC_URI = "file://model file://LICENSE.txt"
S = "${UNPACKDIR}"

inherit allarch

APPDIR = "/opt/ara-demos/future-depth"

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    install -d ${D}${APPDIR}/model512hwc/model
    install -m 0644 ${S}/model/ioparams.json ${D}${APPDIR}/model512hwc/
    [ ! -f ${S}/model/depth_lut.json ] || install -m 0644 ${S}/model/depth_lut.json ${D}${APPDIR}/model512hwc/
    cat ${S}/model/model.dvm.[0-9][0-9] > ${D}${APPDIR}/model512hwc/model/model.dvm
    chmod 0644 ${D}${APPDIR}/model512hwc/model/model.dvm
}

FILES:${PN} = "${APPDIR}/model512hwc"
