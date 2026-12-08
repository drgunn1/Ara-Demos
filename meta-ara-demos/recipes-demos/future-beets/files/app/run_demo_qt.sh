#!/bin/sh
# "Future Beets the Weeds" Qt app on the main (Weston) display: video + boxes in the window,
# statistics panel, Play/Pause, Boxes, Info and Close buttons (keys: Space/P, W, I, Esc/Q).
# Stop from a shell with: pkill -f "python3 [w]eed_demo_qt"
# Previous overlay-only demo: ./run_demo.sh
# Model with a planar (CHW) input, host splits RGB: MODEL=ara576ft ./run_demo_qt.sh
cd "$(dirname "$(readlink -f "$0")")"  # the folder this script is installed in
export XDG_RUNTIME_DIR=/run/user/0 WAYLAND_DISPLAY=wayland-0 QT_QPA_PLATFORM=wayland
MODEL=${MODEL:-ara576hwc}
VIDEOS=${VIDEOS:-videos576}
export LIBCAMERA_PIPELINES_MATCH_LIST="${LIBCAMERA_PIPELINES_MATCH_LIST:-nxp/neo,uvcvideo,imx8-isi}"  # ISP handler for MIPI sensors
exec python3 weed_demo_qt.py --model $MODEL/model/model.dvm --ioparams $MODEL/ioparams.json --loop "$@" $VIDEOS/*.mp4
