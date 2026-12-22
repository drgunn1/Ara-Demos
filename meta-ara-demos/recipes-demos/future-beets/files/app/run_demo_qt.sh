#!/bin/sh
# "Future Beets the Weeds" Qt app on the main (Weston) display: video + boxes in the window,
# statistics panel, Play/Pause, Boxes, Info and Close buttons (keys: Space/P, W, I, Esc/Q).
# Stop from a shell with: pkill -f "python3 [w]eed_demo_qt"
# Previous overlay-only demo: ./run_demo.sh
# Model that needs the RGB pixels converted to int8 on the CPU: MODEL=ara576hwc ./run_demo_qt.sh
# Model with a planar (CHW) input, host splits RGB: MODEL=ara576ft ./run_demo_qt.sh
# A dialog at start-up asks which NPU runs the model: the NXP Ara240 or the i.MX95's eIQ Neutron.
# Without it: --npu ara240, --npu neutron (= --neutron) or --npu auto (the Ara240 if there is one).
# Neutron model: --neutron-model fast (default) or accurate,
# or NEUTRON_MODEL=<file>.tflite
cd "$(dirname "$(readlink -f "$0")")"  # the folder this script is installed in
export XDG_RUNTIME_DIR=/run/user/0 WAYLAND_DISPLAY=wayland-0 QT_QPA_PLATFORM=wayland
MODEL=${MODEL:-ara576hwc_u8}
VIDEOS=${VIDEOS:-videos576}
export LIBCAMERA_PIPELINES_MATCH_LIST="${LIBCAMERA_PIPELINES_MATCH_LIST:-nxp/neo,uvcvideo,imx8-isi}"  # ISP handler for MIPI sensors
# --streams 2 for both NPUs: on the Ara240 one frame's PCIe transfer overlaps another's compute; on
# Neutron one frame is prepared and decoded while the NPU runs the other
exec python3 weed_demo_qt.py --model $MODEL/model/model.dvm --ioparams $MODEL/ioparams.json \
    --neutron-model "${NEUTRON_MODEL:-fast}" --streams 2 --loop "$@" $VIDEOS/*.mp4
