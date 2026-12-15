#!/bin/sh
# "Future Depth" Qt app on the main (Weston) display: camera and DINOv3 depth side by side.
# Stop from a shell with: pkill -f "python3 [f]uture_depth_qt"
# Options are passed through, e.g. --windowed, --report-every 10, or video files to play.
cd "$(dirname "$(readlink -f "$0")")"  # the folder this script is installed in
export XDG_RUNTIME_DIR=/run/user/0 WAYLAND_DISPLAY=wayland-0 QT_QPA_PLATFORM=wayland
MODEL=${MODEL:-model512hwc}
export LIBCAMERA_PIPELINES_MATCH_LIST="${LIBCAMERA_PIPELINES_MATCH_LIST:-nxp/neo,uvcvideo,imx8-isi}"
set -- --model $MODEL/model/model.dvm --ioparams $MODEL/ioparams.json --loop "$@"
[ -d videos ] && set -- "$@" videos/*.mp4
exec python3 future_depth_qt.py "$@"
