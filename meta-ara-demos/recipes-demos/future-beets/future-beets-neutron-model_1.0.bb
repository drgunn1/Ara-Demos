SUMMARY = "Future Beets the Weeds: YOLO11s-pose models compiled for the i.MX95's eIQ Neutron NPU"
DESCRIPTION = "Two YOLO11s-pose models for 'future-beets --neutron', with ReLU and without the attention block, so \
that they run wholly on the i.MX95's Neutron NPU: fast (768x448, about 60 inferences/s) and accurate (1024x576, \
about 34). uint8 RGB input, compiled with the eIQ Neutron SDK 3.2.3, run by TensorFlow Lite with NXP's Neutron \
delegate. Also the earlier int8-input model (model.tflite), which the future-beets-hailo packages use."
HOMEPAGE = "https://www.futureelectronics.com"
SECTION = "demos"

# weights trained with Ultralytics YOLO11 (AGPL-3.0) on PhenoBench (CC BY-SA 4.0)
LICENSE = "AGPL-3.0-only & CC-BY-SA-4.0"
LIC_FILES_CHKSUM = " \
    file://${COMMON_LICENSE_DIR}/AGPL-3.0-only;md5=73f1eb20517c55bf9493b7dd6e480788 \
    file://${COMMON_LICENSE_DIR}/CC-BY-SA-4.0;md5=4084714af41157e38872e798eb3fe1b1 \
"

# Made from the ONNX model with the SDK's flow: onnx2tflite -> tflite-profiler (100 calibration
# frames) -> tflite-quantizer -> a QUANTIZE (uint8 -> int8) put in
# front, which Neutron runs, so the model takes the G2D's pixels as they are -> neutron-compiler --target imx95.
# The BSP's Neutron runtime is 3.2.1; a 3.2.3 model runs with a "Microcode version mismatch" warning
# (3.3.x models hang on it: they need the driver, firmware and delegate of their own SDK). Recompile with the matching SDK when the BSP's runtime changes.
PR = "r1"
SRC_URI = " \
    file://neutron/fast_768x448.tflite \
    file://neutron/accurate_1024x576.tflite \
    file://neutron/model.tflite \
"
S = "${UNPACKDIR}"

inherit allarch

APPDIR = "/opt/ara-demos/future-beets"

do_configure[noexec] = "1"
do_compile[noexec] = "1"

do_install() {
    install -d ${D}${APPDIR}/neutron576
    install -m 0644 ${S}/neutron/*.tflite ${D}${APPDIR}/neutron576/
}

FILES:${PN} = "${APPDIR}/neutron576"

# the Neutron delegate; it pulls in TensorFlow Lite (with the Python tflite_runtime module) and
# the Neutron driver and firmware (package "neutron")
RDEPENDS:${PN} = "future-beets tensorflow-lite-neutron-delegate"
