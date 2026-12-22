#!/bin/sh
# Weed / sugar beet Ara240 demo on the main (Weston) display. Stop with: pkill -f "python3 [w]eed_demo"
# Default: 1024x576 fine-tuned model with an interleaved uint8 RGB (HWC) input (10.8 ms on the NPU), 1024x576 / 60 fps clips.
# Same model with an int8 input (converted on the CPU): MODEL=ara576hwc ./run_demo.sh
# Same model with a planar (CHW) input: MODEL=ara576ft ./run_demo.sh
# First 1024x576 build (not fine-tuned): MODEL=ara576 ./run_demo.sh
# Previous 1024x1024 model:  MODEL=ara_test VIDEOS=videos ./run_demo.sh
cd "$(dirname "$(readlink -f "$0")")"  # the folder this script is installed in
export XDG_RUNTIME_DIR=/run/user/0 WAYLAND_DISPLAY=wayland-0
MODEL=${MODEL:-ara576hwc_u8}
VIDEOS=${VIDEOS:-videos576}
exec python3 weed_demo.py --model $MODEL/model/model.dvm --ioparams $MODEL/ioparams.json --loop "$@" $VIDEOS/*.mp4
