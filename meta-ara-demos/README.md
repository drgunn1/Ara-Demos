# meta-ara-demos

Demo applications for the Kinara Ara240 DNPU on NXP i.MX95 boards (tested on the FRDM-IMX95-PRO,
BSP imx-yocto-bsp 6.18.37-2.1.0, Yocto "wrynose", DISTRO fsl-imx-xwayland).

## Recipes

| Recipe | Packages | What it installs |
|---|---|---|
| `future-beets` | `future-beets`, `future-beets-model`, `future-beets-videos` | "Future Beets the weeds": Qt demo that finds sugar beets and weeds and aims a laser at each weed |
| `future-agentic-nms` | `future-agentic-nms`, `future-agentic-nms-capture` | "Future/NXP Agentic AI Network Monitoring System": BACnet anomaly detection with a web dashboard and an AI agent (Qwen2.5-7B on the Ara240) |

`future-beets` installs to `/opt/ara-demos/future-beets/`, plus `/usr/bin/future-beets` and a
systemd unit `future-beets.service` (installed, not enabled).

## Adding the layer

```sh
cd ~/imx-yocto-bsp-6.18.37_2.1.0
source setup-environment bld-xwayland-imx95
bitbake-layers add-layer ../sources/meta-ara-demos
```

Then in `conf/local.conf`:

```
IMAGE_INSTALL:append = " future-beets"
IMAGE_INSTALL:append = " future-agentic-nms"
```

and build the image as usual (or just the package: `bitbake future-beets`).

The layer needs these layers already in the i.MX BSP build: meta-qt6 (python3-pyside6),
meta-imx/meta-imx-ml (imx-nxp-ara2, nnstreamer-ara2), meta-freescale-ml (nnstreamer),
meta-imx/meta-imx-bsp + meta-freescale (imx-gst1.0-plugin, libcamera).

## Running

```sh
future-beets                         # full screen on the Weston display
future-beets --windowed              # in a window
future-beets --headless              # inference and statistics only, no video on screen
systemctl enable --now future-beets  # start now and at every boot
```

Controls: Play/Pause (Space/P), Boxes (W), Headless (H), Info (I), Close (Esc/Q), and a Source
list with all clips, single clips, any video file (Browse) and live cameras.

**Headless** turns the video display off while inference and all the statistics keep running:
the display branch ends in a `fakesink` instead of colour conversion, box drawing, G2D scaling
and Wayland output. A clip carries on from the same position. From a shell:
`pkill -RTMIN -f "^python3 [w]eed_demo_qt"` toggles it.

### Future Beets: model and timing

The model (`future-beets-model`, `ara576hwc/`) is YOLO11s-pose fine-tuned at 1024x576 and compiled
for the Ara240 with an interleaved-RGB (HWC) input: its first layer transposes on the NPU, so the
host only quantises the G2D's RGB rows to int8 (one table lookup, about 1.5 ms). Its outputs are
bit-identical to the planar (CHW) build of the same model. `gstfast.py` maps GStreamer buffers
for NumPy without copies (this image's PyGObject has no gst-python overrides, so `map()` copies).

The stats panel shows **Capture → aim**: camera timestamp to aim point ready (on video files,
**Frame → aim**). For a per-stage breakdown printed every N seconds:

```sh
/opt/ara-demos/future-beets/run_demo_qt.sh --windowed --report-every 10
```

Measured on the FRDM-IMX95-PRO: OS08A20 at 60 fps, about 45–58 ms capture → aim with the video
shown and about 40 ms headless; Logitech C270 (USB MJPEG, 30 fps), about 78 ms either way, of
which about 34 ms is the frame crossing USB.

## Future/NXP Agentic AI Network Monitoring System

`future-agentic-nms` installs NXP's dm-agentic-ai-network-management demo, extended by Future
Electronics, to `/usr/share/dm-agentic-ai-network-management/` (the path the demo's scripts use).
It analyzes BACnet captures (`*.pcap`, `*.pcapng`, `*.cap`) placed in its `pcap_files/` folder,
shows anomalies on a dashboard at `http://<board>:8080`, and has an AI agent that answers
questions about them, running Qwen2.5-7B-Instruct on the Ara240 through the eIQ AAF Connector.

Two things are downloaded on the board the first time the demo starts, so that start needs
internet access:

* the LLM, Qwen2.5-7B-Instruct for the Ara240 (about 10.5 GB, so 12 GB free), with NXP's
  `ara2-fetch-models --repo-id nxp/Qwen2.5-7B-Instruct-Ara240` into
  `/usr/share/llm/Qwen2.5-7B-Instruct`;
* the demo's Python packages (google-adk, litellm, fastmcp, scapy and about 170 dependencies,
  pinned in `uv.lock`), with `uv`, as NXP's connector does for its own environment.

First start on a new image:

```sh
/usr/share/eiq/aaf-connector/install.sh   # the connector, its service and uv (NXP, once)
bacnet-demo-setup                         # the LLM and the Python environment (once, or automatic)
systemctl enable --now bacnet-backend     # start the demo now and at every boot
```

The connector's `server_config.json` stays as NXP ships it, with every model disabled: when the
demo starts, `start-demo.sh` asks the connector to load Qwen2.5-7B-Instruct through its API
(`POST /v1/models`) and waits until it is ready (1 to 3 minutes). `bacnet-backend.service` does
this before starting the dashboard, and starts `bacnet-mcp.service` first, which runs
`bacnet-demo-setup` if the LLM or the Python environment is missing. `bacnet-demo-setup` skips
what is already there; `bacnet-demo-setup --force` recreates the Python environment.
To see the debug messages, run the demo from a console instead:
`/usr/share/dm-agentic-ai-network-management/start-demo.sh`.

Services (all installed, none enabled):

* `bacnet-mcp`: MCP server for the agent (port 8081).
* `bacnet-backend`: dashboard and agent (port 8080).
* `bacnet-capture` (package `future-agentic-nms-capture`): live capture into `pcap_files/` with
  Wireshark's dumpcap, a new file every 5 minutes. Settings are in `/etc/default/bacnet-capture`.
  The AI agent can start and stop it too ("Start the packet capture", "Is capture running?",
  "Stop capturing").

To have the image start the demo at boot, add `SYSTEMD_AUTO_ENABLE:future-agentic-nms = "enable"`
to `conf/local.conf` (the setup above is still needed once).

The application files in `recipes-demos/future-agentic-nms/files/app` are commit `70c2b24` of
github.com/drgunn1/dm-agentic-ai-network-management (branch `bacnet-demo-improvements`). To update
them, replace that folder with `git archive` of a newer commit (without `tests/`). On Windows,
run it as `git -c core.autocrlf=false archive ...`, or the files get CRLF line endings and the
scripts fail on the board. If `LICENSE.txt` changes, update `LIC_FILES_CHKSUM`, and run
`bitbake -c cleansstate future-agentic-nms` before building so the new files are used.

## Cameras

* USB UVC webcams work as they are (MJPEG is decoded in software: the i.MX95 hardware JPEG
  decoder scrambles UVC MJPEG from some webcams).
* MIPI OS08A20: boot with `imx95-19x19-frdm-pro-os08a20-isp.dtb` (U-Boot `fdtfile`). The app sets
  `LIBCAMERA_PIPELINES_MATCH_LIST=nxp/neo,uvcvideo,imx8-isi` so libcamera uses the Neo ISP; the ISP
  delivers 1920x1080 at 60 fps and the G2D scales it to the model's 1024x576.

## Licences

* Application: Proprietary (see `recipes-demos/future-beets/files/LICENSE.txt`).
* Model (`future-beets-model`): trained with Ultralytics YOLO11 (**AGPL-3.0**) on PhenoBench
  (CC BY-SA 4.0). Check the Ultralytics licence before shipping it in a product.
* Videos (`future-beets-videos`): derived from PhenoBench (CC BY-SA 4.0).
* `future-agentic-nms`: BSD-3-Clause (NXP), see `recipes-demos/future-agentic-nms/files/app/LICENSE.txt`.
  The Python packages it downloads on the board have their own licences.
* The Future Electronics logo is a trademark of Future Electronics. The NXP logo is a trademark of NXP.
