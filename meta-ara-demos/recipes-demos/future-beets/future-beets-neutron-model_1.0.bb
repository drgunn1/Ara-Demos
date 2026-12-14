SUMMARY = "Future Beets the Weeds: YOLO11s-pose model compiled for the i.MX95's eIQ Neutron NPU"
DESCRIPTION = "The future-beets model (YOLO11s-pose, 1024x576, interleaved-RGB input) quantised to int8 \
(softmax kept in float) and compiled for the i.MX95 with the eIQ Neutron SDK 3.2.3, for \
'future-beets --neutron'. Run by TensorFlow Lite with NXP's Neutron delegate; the attention \
block's softmax and matrix products stay on the A55 cores."
HOMEPAGE = "https://www.futureelectronics.com"
SECTION = "demos"

# weights trained with Ultralytics YOLO11 (AGPL-3.0) on PhenoBench (CC BY-SA 4.0)
LICENSE = "AGPL-3.0-only & CC-BY-SA-4.0"
LIC_FILES_CHKSUM = " \
    file://${COMMON_LICENSE_DIR}/AGPL-3.0-only;md5=73f1eb20517c55bf9493b7dd6e480788 \
    file://${COMMON_LICENSE_DIR}/CC-BY-SA-4.0;md5=4084714af41157e38872e798eb3fe1b1 \
"

# Made from the ONNX model with the SDK's flow: onnx2tflite -> tflite-profiler (100 calibration
# frames) -> tflite-quantizer --quantize-operator-types-except SOFTMAX -> neutron-compiler --target imx95.
# The BSP's Neutron runtime is 3.2.1; a 3.2.3 model runs with a "Microcode version mismatch" warning
# (3.3.x models hang). Recompile with the matching SDK when the BSP's runtime changes.
SRC_URI = "file://neutron/model.tflite"
S = "${UNPACKDIR}"

inherit allarch

APPDIR = "/opt/ara-demos/future-beets"

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    install -d ${D}${APPDIR}/neutron576
    install -m 0644 ${S}/neutron/model.tflite ${D}${APPDIR}/neutron576/
}

FILES:${PN} = "${APPDIR}/neutron576"

# the Neutron delegate; it pulls in TensorFlow Lite (with the Python tflite_runtime module) and
# the Neutron driver and firmware (package "neutron")
RDEPENDS:${PN} = "future-beets tensorflow-lite-neutron-delegate"
