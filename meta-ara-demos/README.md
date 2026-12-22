# meta-ara-demos

Demo applications for the NXP Ara240 DNPU on i.MX95 boards (tested on the FRDM-IMX95-PRO,
BSP imx-yocto-bsp 6.18.37-2.1.0, Yocto "wrynose", DISTRO fsl-imx-xwayland).

## Recipes

| Recipe | Packages | What it installs |
|---|---|---|
| `future-beets` | `future-beets` | "Future Beets the Weeds": Qt demo that finds sugar beets and weeds and aims a laser at each weed |
| `future-beets-model` | `future-beets-model` | its Ara240 model (17.6 MB) |
| `future-beets-neutron-model` | `future-beets-neutron-model` | two models for the i.MX95's eIQ Neutron NPU, fast and accurate (30 MB with the older one that the Hailo demo uses), for `future-beets --neutron` |
| `future-beets-videos` | `future-beets-videos` | its video clips (58 MB) |
| `future-depth` | `future-depth` | "Future Depth": Qt demo that shows a camera next to a live depth map (Meta DINOv3 on the Ara240) |
| `future-depth-model` | `future-depth-model` | its Ara240 model (140 MB) |
| `future-agentic-nms` | `future-agentic-nms`, `future-agentic-nms-capture` | "Future/NXP Agentic AI Network Monitoring System": BACnet anomaly detection with a web dashboard and an AI agent (Qwen2.5-7B on the Ara240) |
| `future-demo-agent` | `future-demo-agent` | "Ara240 Demo Agent": the AI front end (Qwen2.5-7B on the Ara240) that lists the demos, checks them for updates and runs them; see [Ara240 Demo Agent](#ara240-demo-agent) |
| `future-snow-finder` | `future-snow-finder` | "Snow Finder": AI ski guide (Qwen2.5-7B on the Ara240) with the top 5 resorts for fresh snow worldwide and a report on any ski hill; see [Snow Finder](#snow-finder) |
| `ara-demos-update` | `ara-demos-update` | the boards' update feed (apt source + signing key) and the `ara-demos-update` command; see [Updates](#updates) |

The model and the clips are their own recipes so that an update of the app downloads only the app.

`future-beets` installs to `/opt/ara-demos/future-beets/`, plus `/usr/bin/future-beets` and a
systemd unit `future-beets.service` (installed, not enabled). `future-depth` does the same under
`/opt/ara-demos/future-depth/`, `/usr/bin/future-depth` and `future-depth.service`; the two
services conflict, so starting one stops the other.

## Adding the layer

```sh
cd ~/imx-yocto-bsp-6.18.37_2.1.0
source setup-environment bld-xwayland-imx95
bitbake-layers add-layer ../sources/meta-ara-demos
```

Then in `conf/local.conf`:

```
IMAGE_INSTALL:append = " future-beets"
IMAGE_INSTALL:append = " future-depth"
IMAGE_INSTALL:append = " future-agentic-nms"
IMAGE_INSTALL:append = " future-demo-agent"
IMAGE_INSTALL:append = " future-snow-finder"
```

and build the image as usual (or just the package: `bitbake future-beets`).

The layer needs these layers already in the i.MX BSP build: meta-qt6 (python3-pyside6),
meta-imx/meta-imx-ml (imx-nxp-ara2, nnstreamer-ara2), meta-freescale-ml (nnstreamer),
meta-imx/meta-imx-bsp + meta-freescale (imx-gst1.0-plugin, libcamera).

## Running

```sh
future-beets                         # full screen on the Weston display (asks which NPU first)
future-beets --windowed              # in a window
future-beets --headless              # inference and statistics only, no video on screen
future-beets --clips 2               # two videos side by side (--clips 4: 2x2 mosaic; --quad = --clips 4)
future-beets --clips 2 --video 1=camera --video 2=all   # a camera next to the clips
future-beets --npu ara240            # no NPU question: the Ara240 (--npu neutron or --neutron: Neutron)
future-beets --neutron --neutron-model accurate   # Neutron, accurate model (default: fast)
systemctl enable --now future-beets  # start now and at every boot
```

At start-up a dialog asks which NPU and model to use: the NXP Ara240, or the i.MX95's eIQ Neutron NPU with
the fast or the accurate model (Enter picks the first one the board can run, Esc quits). `--npu ara240`,
`--npu neutron` (`--neutron`) and `--npu auto` (the Ara240 if the board has one, else Neutron) skip it.
The panel's **NPU / model** list changes it while the demo runs: the app restarts with the same videos. `future-beets.service` (start at boot) uses `--npu ara240`, so it does not wait for an
answer; for Neutron at boot, change its `ExecStart` to `--npu neutron`.

The app draws its own arrow pointer, with its hotspot on the tip (the image's top-left pixel).
With Qt's themed cursor, a pointer on the right or bottom edge of the screen made Weston and Qt
trade enter/leave events for the cursor surface without end: Weston at 100% CPU and the app
frozen. With the hotspot at (0, 0) that does not happen at any edge (tested with both NPUs).

Controls: Play/Pause (Space/P), Boxes (W), Headless (H), Info (I), Close (Esc/Q), Videos at once
(1/2/4), Tab (next video for the Source list), and a Source list with all clips, single clips, any
video file (Browse) and live cameras.

**Frames in flight** (in the statistics panel, or `--frames 1`-`4`, `0` = Auto) is how many frames per
video the NPU has at once: more keep it busier, but each result comes later. Auto uses 2 with one
video and 1 with several, the best numbers measured on the Ara240. **CPU utilisation** in the panel is
all six Cortex-A55 cores, everything on the board.

The NPU outputs are decoded in C (`fbdecode.c`, `libfbdecode.so`), about 5 times faster than the
Python version in `decode.py`, with the same detections (checked on 300 PhenoBench validation
frames). `FB_PY_DECODE=1` uses the Python version, to compare.

**Videos at once** (in the statistics panel, keys 1/2/4, or `--clips`) shows 1 video, 2 side by
side or 4 in a 2x2 mosaic, all sharing the Ara240. Each video plays its own source: pick the
video under *Source list sets* (or press Tab), then all clips, a clip, a file or a camera in the
Source list. By default every video plays all the clips, each from a different starting point. A
camera can be in one video at a time; choosing it for another video moves it there. From the
command line, `--video K=SOURCE` sets video K (1-4, left to right, top to bottom): `all`, a video
file, `camera` or `cameraN` (the Nth camera found).

With more than one video, each video's inference (int8 conversion, Ara240, decode) runs in a
process of its own (`infer_worker.py`), fed with the video's G2D frames through a `unixfdsink`
(DMA buffers, no copies): four engines in one Python process shared one interpreter lock and got
about 11 inferences/s each, about 200 ms behind. The workers run at a lower priority (nice 10,
`FB_WORKER_NICE`), so the videos keep playing at about 60 fps (cameras at their own rate) while
inference takes the CPU that is left. On the i.MX95 that is about 30 inferences/s per video with
two videos, and 13-16 per video with four (about 140 ms from frame to aim point); with four the
CPU is the limit, not the Ara240. Two videos side by side get 16:9 panels: taller-than-wide
panels crashed Weston's G2D renderer on this image.

**Headless** turns the video display off while inference and all the statistics keep running:
the display branch ends in a `fakesink` instead of colour conversion, box drawing, G2D scaling
and Wayland output. A clip carries on from the same position. From a shell:
`pkill -RTMIN -f "^python3 [w]eed_demo_qt"` toggles it.

### Future Beets: model and timing

The model (`future-beets-model`, `ara576hwc_u8/`) is YOLO11s-pose fine-tuned at 1024x576 and
compiled for the Ara240 with an interleaved uint8 RGB (HWC) input (`input_type: "images:uint8"` in
the dvrun YAML, 0-255 calibration files): the G2D's RGB buffer goes to the NPU without the CPU
reading it. The package also has the earlier build with an int8 input, `ara576hwc/`, for which the
CPU converts every pixel (4-11 ms per frame); `MODEL=ara576hwc future-beets --npu ara240` runs it.
Accuracy is the same (300 PhenoBench validation frames on the Ara240, F1 at 0.55, uint8 / int8:
sugar beet 0.918 / 0.916, weed 0.681 / 0.677). With one video shown, frame → aim is 28.5 ms
(int8: 43 ms). `gstfast.py` maps GStreamer buffers
for NumPy without copies (this image's PyGObject has no gst-python overrides, so `map()` copies).

The stats panel shows **Capture → aim**: camera timestamp to aim point ready (on video files,
**Frame → aim**). For a per-stage breakdown printed every N seconds:

```sh
/opt/ara-demos/future-beets/run_demo_qt.sh --windowed --report-every 10
```

Measured on the FRDM-IMX95-PRO: OS08A20 at 60 fps, about 45–58 ms capture → aim with the video
shown and about 40 ms headless; Logitech C270 (USB MJPEG, 30 fps), about 78 ms either way, of
which about 34 ms is the frame crossing USB.

### Future Beets on the i.MX95's Neutron NPU (`--neutron`)

`future-beets-neutron-model` holds two models, picked in the start-up dialog, in the panel's **NPU / model**
list or with `--neutron-model fast|accurate`:

| Model | File in `neutron576/` | Input | Inferences/s | Frame → aim | mAP50 | Sugar beet P / R | Weed P / R |
|---|---|---|---|---|---|---|---|
| fast | `fast_768x448.tflite` | 768×448 | 60 | about 30 ms | 0.867 | 0.96 / 0.87 | 0.86 / 0.65 |
| accurate | `accurate_1024x576.tflite` | 1024×576 | 34 | about 70 ms | 0.881 | 0.96 / 0.89 | 0.83 / 0.72 |

Speed: FRDM-IMX95-PRO, one 60 fps video, two frames in flight. Quality: the quantised models on the 772 PhenoBench
validation images (confidence 0.55, IoU 0.5). Several videos share the NPU, inferences/s per video: two videos, fast
30 and accurate 17; four videos, fast 14 and accurate 8.

Both are YOLO11s-pose with ReLU instead of SiLU and C3k2 instead of the attention block, fine-tuned for 40 epochs,
so the whole network runs on Neutron. They are made with the eIQ Neutron SDK 3.2.3: `onnx2tflite`, then
`tflite-profiler` and `tflite-quantizer` with 100 calibration frames, a uint8 -> int8 conversion in front that Neutron
runs (so the CPU doesn't convert the pixels), then `neutron-compiler --target imx95`. Use the SDK version that matches
the BSP's Neutron runtime (`LF_6.18.37_2.1.0`: 3.2.1); 3.2.3 models run with a "Microcode version mismatch" warning,
3.3.x models hang on this runtime (they need their own SDK's driver, firmware and delegate).

`neutron576/model.tflite` is the earlier model (int8 input, SiLU and attention, about 21 inferences/s), kept for
`future-beets-hailo`, which uses it.

Each stream is a TFLite interpreter with NXP's Neutron delegate on a thread of its own (`NeutronStream` in
`weed_demo.py`), not an NNStreamer `tensor_filter`. Loading a model needs the Neutron driver's lock
(`/run/lock/neutron.lock`) for itself, while inference shares it: with four videos' processes keeping the NPU busy
the last one could wait for ever, so a stream that loads makes the others pause (a lock on the model file).

## Future Depth

A Qt (PySide6) app for monocular depth: one ordinary camera, and the distance of everything in
the picture. The camera picture and a colour depth map are shown side by side, with the distance
at the centre of the picture and to the nearest object in the stats panel.

```sh
future-depth                         # full screen on the Weston display
future-depth --windowed              # in a window
future-depth --headless              # inference and statistics only, no video on screen
future-depth --camera C270           # start on the camera whose name contains this (default: BRIO)
systemctl enable --now future-depth  # start now and at every boot
```

Keys: Space or P pause, R depth range (auto, 2 m, 5 m, 10 m), C colours (Inferno, Turbo, grey),
H headless, I information, Esc or Q close. Sources: USB webcams, the MIPI OS08A20 and video files
(`run_demo_qt.sh` adds `videos/*.mp4` when there is one). With no camera named it starts on a
camera that sends uncompressed video, so the CPU does not decode JPEG.

### Future Depth: model and timing

The model (`future-depth-model`, `model512hwc/`) is Meta's DINOv3 ViT-B/16
(`facebook/dinov3-vitb16-pretrain-lvd1689m`, frozen, unchanged weights) with a DPT depth head
(about 3 M parameters) trained for 12 epochs on NYU Depth v2 (indoor scenes, 0-10 m) at 512x288,
then compiled together for the Ara240 with an interleaved-RGB (HWC) input.

Three changes make it compile and quantise well:

* **RoPE as matrix products.** The Ara converter pattern-matches DINOv3's rotary position
  embedding into an operator that leaves a cycle in its graph. `rotate_half` is written as a
  multiplication by a fixed +/-1 matrix (identical results).
* **Constant register tokens.** DINOv3's CLS and four register tokens carry activations of up to
  about 14,000 from block 3 on, while the image tokens stay below about 260. One int8 scale per
  tensor cannot hold both, and the first int8 build gave noise. The extra tokens change very little
  from picture to picture and reach the image tokens only through attention, so their keys and
  values in each layer are replaced by constants (averaged over 256 training images) and only the
  576 image tokens run on the NPU. In float this costs little: abs_rel 0.104 -> 0.106 on NYU.
* **Int8-aware head.** The depth head was then fine-tuned for one more epoch on a simulated int8
  version of the network (every activation fake-quantised to 8 bits per tensor, with ranges
  measured like the Ara quantizer's; `qat.py` in the training project), so it learns to cope with
  the backbone's int8 noise. The backbone itself is unchanged.

`depth_lut.json` beside `ioparams.json` maps each of the 256 int8 output levels to metres, fitted
on NYU images. `model.dvm` is stored as `model.dvm.00` and `model.dvm.01` (it is over GitHub's
100 MB file limit) and joined by the recipe.

Accuracy on 100 NYU Depth v2 validation images (abs_rel: mean relative error; d1: share of pixels
within 25% of the true depth):

| | abs_rel | RMSE | d1 |
|---|---|---|---|
| Float (PyTorch) | 0.105 | 0.39 m | 0.90 |
| Int8 on the Ara240, before the int8-aware head | 0.211 | 0.60 m | 0.69 |
| Int8 on the Ara240, as shipped (with `depth_lut.json`) | 0.13-0.14 | 0.47 m | 0.84-0.86 |

The model was trained on indoor scenes and is most accurate indoors, up to about 10 m.

Measured on the FRDM-IMX95-PRO: about 71 ms per inference (14 depth maps per second, NPU at
about 95%); capture to depth map about 145 ms with a Logitech BRIO at 1024x576 uncompressed, 30 fps.

## Future/NXP Agentic AI Network Monitoring System

`future-agentic-nms` installs NXP's dm-agentic-ai-network-management demo, extended by Future
Electronics, to `/usr/share/dm-agentic-ai-network-management/` (the path the demo's scripts use).
It analyzes BACnet captures (`*.pcap`, `*.pcapng`, `*.cap`) placed in its `pcap_files/` folder,
shows anomalies on a dashboard at `http://<board>:8080`, and has an AI agent that answers
questions about them, running Qwen2.5-7B-Instruct on the Ara240 through the eIQ AAF Connector.

The demo's Python packages (google-adk, litellm, fastmcp, scapy and about 170 dependencies,
pinned in `uv.lock`) are installed on the board with `uv` the first time it starts, as NXP's
connector does for its own environment. So the first start needs internet access.

First start on a new image:

```sh
bacnet-demo-setup                         # grow the root partition, download the LLM (once)
/usr/share/eiq/aaf-connector/install.sh   # the connector, its service and uv (NXP, once)
bacnet-demo-setup                         # the demo's Python environment (once, or automatic)
systemctl enable --now bacnet-backend     # start the demo now and at every boot
```

A freshly flashed image has a root partition only as big as its files. `bacnet-demo-setup`
first grows the root partition and its ext4 filesystem to the end of the SD card or eMMC
(while running; nothing is formatted), so the 10.5 GB model and the Python environments fit.
Run it before the connector's `install.sh`, which needs that space too. On its first run the
Python step stops because uv is not installed yet; that is expected. Set `GROW_ROOT=0` to skip
the resize.

`bacnet-backend.service` waits until the connector has loaded the model (1 to 3 minutes after
boot) and starts `bacnet-mcp.service` first, which runs `bacnet-demo-setup` if it has not run yet.
To see the debug messages, run the demo from a console instead:
`/usr/share/dm-agentic-ai-network-management/start-demo.sh`.

Services (all installed, none enabled):

* `bacnet-mcp`: MCP server for the agent (port 8081).
* `bacnet-backend`: dashboard and agent (port 8080).
* `bacnet-capture` (package `future-agentic-nms-capture`): live capture into `pcap_files/` with
  Wireshark's dumpcap, a new file every 5 minutes. Settings are in `/etc/default/bacnet-capture`.

To have the image start the demo at boot, add `SYSTEMD_AUTO_ENABLE:future-agentic-nms = "enable"`
to `conf/local.conf` (the setup above is still needed once).

The application files in `recipes-demos/future-agentic-nms/files/app` are commit `41b76e1` of
github.com/drgunn1/dm-agentic-ai-network-management (branch `bacnet-demo-improvements`). To update
them, replace that folder with `git archive` of a newer commit (without `tests/`).

## Ara240 Demo Agent

`future-demo-agent` installs the Future Electronics front end for the demos to
`/opt/ara-demos/future-demo-agent/`, plus `/usr/bin/future-demo-agent`, the unit
`future-demo-agent.service` (enabled: it starts at boot), settings in `/etc/default/future-demo-agent`
and the demo manifests in `/usr/share/ara-demos/demos.d/`.

It is a PySide6 window (chat on the left, the demos with Run / Stop on the right) with an agent that
uses Qwen2.5-7B-Instruct through the eIQ AAF Connector (`http://127.0.0.1:8000/v1`). It asks the
connector to load the model if it hasn't (the same request as `start-demo.sh`, so the network
monitoring demo shares the loaded model) and shows the model's state in the header. It needs only
the Python standard library and PySide6 from the image: nothing is downloaded with pip or uv. If
the model isn't on the board yet, the window offers to download it (`ara2-fetch-models`, about
10.5 GB; `bacnet-demo-setup` does the same).

Without an Ara240 on the board (`ara.py` looks for it on PCIe and USB at start-up) the agent first shows a
message that the module is needed for the full demo experience (it closes by itself after 30 s), then runs without
the AI model: the buttons, clear requests, weather, news, stocks and controller pairing work. Demos whose manifest
has `"needs_ara": true` can't be started, and Future Beets runs on the Neutron NPU. `AGENT_ARA=0` in
`/etc/default/future-demo-agent` tries this mode on a board that has the module.

Tools the model can call: `list_demos`, `demo_info`, `check_updates`, `run_demo` (with an option
such as `neutron-fast`, `neutron-accurate`, `windowed`, `quad`, `headless`), `stop_demo` and `install_updates` (it only
offers: the install starts after a tap on **Install now**, through `ara_demos_update`).

The connector allows only about 2047 tokens of prompt for this model, and a 7B model sometimes
picks the wrong tool or writes a tool call as text. So:

* Clear requests (which demos, up to date, run / stop / describe a named demo) are recognised by
  keywords; the agent runs the tool and the model only writes a sentence about the result. This
  also works while the model is loading. `AGENT_ROUTER=0` sends everything to the model instead.
* Tool results are shown on screen exactly as the tools return them (cards); the model comments.
* Tool calls written as text (`<tool_call>`, bare JSON, `run_demo("...")`), invented images and
  invented next turns are removed from what is shown; runaway output is stopped.

Measured on the FRDM-IMX95-PRO: the connector loads the model in about 50 s; the model reads a prompt at
about 100 tokens/s and writes about 4 tokens/s, so the model's reply after a tool is kept to one sentence
(60 tokens, `AGENT_COMMENT_TOKENS`) and answers take about 5 to 10 s (the card with the facts shows at
once). Future Beets and the network monitoring demo both run while the agent has the model loaded; the
answers are then a little slower. While the connector generates it answers nothing else, so the agent
treats a status request that times out as "busy", not as the model being down.

A demo installed by hand rather than from its package (such as a git checkout of the NMS app) is found
through `installed_paths` in its manifest; its version is then shown as `git <commit>`.

GUI demos are started in a transient unit `demo-agent-<id>.service` (so the agent can pass options
and stop them), web/service demos with their own service. A GUI demo opens over the agent's window;
closing it (Esc / Q) brings the agent back.

**Loading screens.** While a demo starts, a screen over the agent's window shows a progress bar and
what the demo is doing (`load_steps` in its manifest). The demos don't report progress, so the bar
follows their usual load time (`load_seconds`: 90 % at that time, then slowly towards 99 %) and jumps
to 100 % when the demo is really up: a line of its log matching `ready_log` or its window taking
the focus (GUI demos), or its `ready_url` answering (web demos). Measured: Future Beets and Future
Depth about 6 s, the network monitor about 45 s. **Cancel** stops the demo; **Keep loading in
background** goes back to the chat. At start-up the same screen shows while the connector loads
Qwen2.5-7B onto the Ara240 (**Use the demos meanwhile** skips it).

**Weather.** `get_weather` asks Open-Meteo (free, no API key; the board needs internet) for the current
weather and a 4-day forecast of a place, shown as a card. Only the place name and its coordinates are
sent. The place used when a question names none is `AGENT_WEATHER_LOCATION` (default Montreal), and
`AGENT_WEATHER_UNITS=imperial` gives °F and mph (both in `/etc/default/future-demo-agent`). The icons
are emoji, drawn with the Noto Color Emoji font (`ttf-noto-emoji-color` from meta-oe, pulled in by the
package).

**News.** `get_news` reads public RSS feeds (free, no API key; the board needs internet) and shows
the latest headlines as a card, with a one-line summary and how long ago each story was published.
World news comes from BBC News by default, and a topic or region ("tech news", "Canadian news",
"news from Europe") uses that BBC News feed. News *about* something ("any news about NXP?") is a
Google News search: only those words are sent. `AGENT_NEWS_FEED` replaces the world-news feed,
`AGENT_NEWS_REGION` picks the Google News edition (default `CA:en`) and `AGENT_NEWS_SEARCH_URL` the
search feed (in `/etc/default/future-demo-agent`). Headlines are kept for 10 minutes.

**Stock prices.** `get_stock_price` asks Yahoo Finance's public chart and search endpoints (free, no
API key; the board needs internet) for the price of up to four companies, tickers or indexes ("NXP
stock", "compare NXP and Nvidia", "what's the Dow at?", "Bitcoin"), or for the S&P 500, Dow Jones and
Nasdaq when no company is named ("how's the market?"; `AGENT_STOCKS_MARKET` changes the list). The
card shows the price, the day's change, a one-month chart, the day and 52-week ranges and whether the
market is open. Prices may be delayed. Only the names asked about are sent. "NXP" means NXPI, and
"Future Electronics" (private) shows its owner, WT Microelectronics (3036.TW). The agent gives no
investment advice: a question like "should I buy Nvidia?" shows the price with a fixed "I can't give
investment advice" reply, and the model isn't asked.

**Future Electronics questions.** `about_future_electronics` finds the one or two best-matching sections
of `files/knowledge/future-electronics.md` (installed to `/usr/share/ara-demos/knowledge/`); the model
answers from them only (`AGENT_ANSWER_TOKENS`, default 110) and the card shows them. Keep the file
accurate and add to it: one `## ` section per topic, a few sentences each, with a `Keywords:` line. On a
board, a file of the same name in `/etc/ara-demos/knowledge/` replaces it and other `*.md` files there
are added.

**Bluetooth and game controllers.** On the FRDM-IMX95 boards Bluetooth is on the NXP IW612 Wi-Fi /
Bluetooth chip behind a UART, and NXP's images blacklist its driver, `btnxpuart`
(`/etc/modprobe.d/blacklist.conf`), so there is no `hci0` after boot and `bluetooth.service` doesn't
start. `bluetooth_on` ("turn on Bluetooth") loads the driver by name (`modprobe btnxpuart`; a
blacklist only stops automatic loading), waits for `hci0`, starts `bluetooth.service` and powers the
adapter on, in about 2 s. `bluetooth_status` lists the paired game controllers and `pair_controller`
shows how to put a controller in pairing mode, searches (10 s), and pairs, trusts and connects the one
picked, all on a card (`files/app/bluetooth.py`, using `bluetoothctl`). Paired controllers are kept by
bluetoothd, so after that a controller connects by itself when it is switched on.

A demo whose manifest has `"controller": "bluetooth"` (the games of meta-future-fun) is not started
at once unless a controller is already connected: a card asks **Turn on Bluetooth** or **Start without a
controller**. After a yes it waits for a paired controller to connect (then starts the game), or, if
none is paired, walks through pairing one. Don't unload `btnxpuart` (`rmmod`): loading it again then
fails (the chip stays at the driver's fast baud rate) until the board is restarted.

**Adding a demo.** Add `recipes-demos/future-demo-agent/files/demos.d/<id>.json` (or drop one in
`/etc/ara-demos/demos.d/` on a board). The fields are described at the top of `files/app/registry.py`;
the two existing manifests are examples of a GUI demo and a web demo.

```sh
future-demo-agent                       # full screen;  --windowed: in a window
future-demo-agent --cli                 # text chat in a terminal (over SSH)
future-demo-agent --ask "Are the demos up to date?"
systemctl disable --now future-demo-agent   # stop it and don't start it at boot
```

To install it without starting it at boot, add `SYSTEMD_AUTO_ENABLE:future-demo-agent = "disable"` to
`conf/local.conf`.

Tests (on a PC, no board needed: a fake connector, systemd and update feed) are outside the layer,
in the repository's `tests/future-demo-agent`, since the build doesn't use them:
`cd tests/future-demo-agent && python3 -m unittest discover`. With PySide6 installed,
`python3 gui_preview.py` shows the window with a fake board and model.

## Snow Finder

`future-snow-finder` installs "Snow Finder" to `/opt/ara-demos/future-snow-finder/`, plus
`/usr/bin/future-snow-finder`, a systemd unit `future-snow-finder.service` (installed, not enabled)
and a manifest in `/usr/share/ara-demos/demos.d`, so the Demo Agent lists it and starts it
("run Snow Finder", "start the ski demo").

* **Left:** the five ski resorts with the most new snow in the last 24 hours, or the most snow
  forecast for the next 24 hours, 48 hours or 5 days, for the world, North America, Europe, Asia or the Southern Hemisphere. Only resorts in
  their usual ski season are ranked (glaciers such as Zermatt and Hintertux all year). It is
  refreshed every hour (`SNOW_REFRESH_MIN`); **Report** asks the agent about that resort.
* **Right:** the agent, Qwen2.5-7B-Instruct on the Ara240 through the eIQ AAF Connector (the same
  model as the other agent demos, loaded the same way). Ask about any ski hill: "how's Zermatt?",
  "Whistler or Vail?", "best snow in Japan?", "where will it snow next?". The report card shows
  fresh snow (24 h / 72 h / 7 days), snow depth, the weather now at the base and summit, freezing
  level and the next four days; the model adds a one- or two-sentence verdict.

Questions about the future rank by the forecast, not the snow that already fell: "where should I
ski tomorrow?" (or tonight) uses the next 24 hours, "this week" or "the next few days" the next 5
days, "this weekend" the next 5 days from Monday to Thursday, the next 48 hours on Friday and
Saturday and the next 24 on Sunday, and other future questions ("where will it snow next?") the
next 48 hours. Reports also give the snow forecast for the next 24 hours, 48 hours and 5 days.

As in the Demo Agent, clear questions are routed to a tool without asking the model, and numbers
are shown from the data, never from the model's text (at about 4 tokens/s the model only writes the
verdict). Without the model, the board and the reports still work.

```sh
future-snow-finder                  # full screen on the Weston display
future-snow-finder --windowed       # in a window
future-snow-finder --top europe     # the top 5 in a terminal (no model needed)
future-snow-finder --top --period next_5d   # ... by snow forecast for the next 5 days
future-snow-finder --cli            # chat in a terminal, e.g. over SSH
future-snow-finder --web            # only the web page, http://<board>:8080
```

**Data.** Snow comes from [Open-Meteo](https://open-meteo.com) (free, no key, needs internet):
weather-model snowfall and snow depth at each resort's upper-mid elevation (Open-Meteo picks the
best model for each place, e.g. HRRR, ICON-D2, AROME, JMA), not the resorts' own snow reports. The
155 resorts are in `resorts.json` (name, aliases, coordinates, base and summit elevation); add more
in `/etc/future-snow-finder/resorts.json`. A resort not in the list is looked up by name with
Open-Meteo's geocoding, and its card says so. Open-Meteo's free service is for non-commercial use
and allows 10,000 calls a day per internet address; a refresh is about 155 calls. Settings:
`/etc/default/future-snow-finder` (units, refresh, connector).

**On a phone or computer.** The app also serves the same top 5, resort reports and ski guide as
a web page at `http://<board>:8080` (the window shows the address), made for phones as well as
desktops; tap a resort for its report. It is `web.py` (Python's own `http.server`, no extra
packages) in the same process: the Ara240 answers one question at a time, so a question from a
phone waits while the window's is answered, and each browser has its own conversation.
The window's header shows a QR code for the address (tap it for a large one to scan across a room); `qr.py` draws it (a small QR encoder, no extra packages). `future-snow-finder --web` serves the page with no window (e.g. on a board without a display) and prints the QR code in the terminal.
Settings: `SNOW_WEB=0` (off), `SNOW_WEB_PORT`, `SNOW_WEB_BIND=127.0.0.1` (this board only). The page
has no password: anyone who can reach the board on the network can use it.

**HTTPS.** The page is also at `https://<board>:8443` (the window shows this address). With no
certificate of your own, the board makes a self-signed one (openssl, EC P-256, ten years) for its
hostname and address in `/etc/future-snow-finder/tls/`, and makes it again when its address
changes. Browsers warn about a self-signed certificate once ("Your connection is not private":
Advanced, Proceed); to avoid that, give it a certificate your devices trust, e.g. from your
company's CA: `SNOW_WEB_CERT=` and `SNOW_WEB_KEY=` (PEM files). `SNOW_WEB_HTTP=redirect` sends
plain-HTTP visitors to HTTPS, `SNOW_WEB_HTTP=0` turns HTTP off, `SNOW_WEB_HTTPS=0` turns HTTPS off,
`SNOW_WEB_HTTPS_PORT` changes its port. TLS 1.2 or later.

**Is it open?** Ask "is Zermatt open?", "are the lifts running at Verbier?" or "which resorts are
open in Europe?". Reports and the top 5 show a green **Open** (lifts running / total) or red
**Closed** badge from live lift status, by `lifts.py`:

* [LiftRadar](https://liftradar.eu/api) (on): about 1,000 resorts in Europe, from the resorts' own
  reports, updated about three times a day; read at most once an hour. CC BY 4.0, credited on
  screen; LiftRadar asks commercial users to get in touch.
* [status.live](https://status.live) (**off**; `SNOW_STATUSLIVE=1`): about 380 resorts in North
  America, Europe, Japan and Australia, checked about every 90 minutes. Its
  [terms](https://status.live/terms) allow personal and non-commercial use only; a company's demo
  or AI assistant needs a licence from them first.

A resort is matched to a source by distance and name; `"liftradar": "fr/avoriaz"` or
`"statuslive": "palisades"` in `resorts.json` pins the entry (`false`: none). A report older than
36 hours, or a resort no source covers, gets "no live lift report: usually open/closed now", marked
as an estimate. Today LiftRadar covers 56 of the 155 resorts; with status.live, 123.

Tests run on a PC with a fake connector and a fake Open-Meteo:
`python3 -m unittest discover -s tests/future-snow-finder` from the repository's top folder, and
`QT_QPA_PLATFORM=offscreen python3 tests/future-snow-finder/gui_preview.py out.png` (needs PySide6)
saves the window.

## Updates

Boards update their demo packages over the internet from a signed apt feed: the assets of the
GitHub release `apt-feed` of github.com/drgunn1/ara-demos. Only packages from this layer come
from it; the rest of the image stays as flashed.

**On the board.** Future Beets checks the feed 30 s after it starts and then every 6 hours
(`ARA_DEMOS_UPDATE_CHECK=0` turns that off). When something newer is there, it shows what's new
with **Install now** / **Later**, and an **Update available** button stays in the header.
**Info > Check for updates** checks at once. From a shell:

```sh
ara-demos-update check        # what's newer in the feed
ara-demos-update install      # install it (asks first; -y doesn't)
ara-demos-update status       # progress of the last install; full log in /var/log/ara-demos-update.log
```

An install runs in its own systemd unit (`ara-demos-update-*`), because upgrading a demo package
stops that demo's service and would otherwise kill the install. Afterwards it puts each demo
service back as it was: running services are restarted, and "start at boot" is kept (the
packages' install scripts would otherwise switch it off). A demo started from a shell offers
**Restart demo** instead.

The feed's date isn't checked (demo boards often have the wrong time), but its signature is:
boards only accept a feed signed with the key in
`recipes-core/ara-demos-update/files/ara-demos-feed.gpg`. HTTPS to GitHub still needs a roughly
correct clock: meta-networking's `ntp.conf` has only the board's own clock, so this layer adds
`pool.ntp.org` to it (`dynamic-layers/networking-layer/.../ntp_%.bbappend`), and ntpd sets the
time as soon as the board is online.

**Publishing an update.** Change the demo, then on the build machine:

```sh
cd ~/imx-yocto-bsp-6.18.37_2.1.0/sources/meta-ara-demos
scripts/publish-feed.py -m "What changed, in a sentence or two"
```

It builds the layer's recipes, finds the packages whose contents changed, raises those recipes'
`PR` (r0 -> r1 ...) so boards see a newer version, writes and signs the feed, shows what it will
upload and uploads it after you confirm. Commit the `PR` changes with your other changes. Each publish
adds to the release: older package versions stay in it and in the feed index, boards install the
newest, and a board can go back with `apt-get install <package>=<version>` (for example
`apt-get install future-beets=1.0-r1`; `apt-cache policy <package>` lists the versions). The
message goes into the feed's `NEWS`, which boards show as "What's new".

* **Other layers.** It also publishes the recipes of `sources/meta-future-fun` (games for the
  Demo Agent: Doom and SuperTuxKart) when that layer is there; `ARA_FEED_LAYERS=dir1:dir2` sets the
  other layers instead (empty: none). meta-future-fun makes `future-demo-agent` recommend its
  `future-fun` package, so boards get the games with the agent's update.
* **Dependencies.** Packages from other recipes that the feed's packages need (Depends and
  Recommends, recursively), and that the boards' image doesn't have, are published with them (for
  the games: OpenAL Soft, SDL2_mixer, SDL2_net, FluidSynth, WavPack). Their PR is never raised:
  once a version is in the feed, that copy stays. The image's packages are listed in
  `scripts/feed-base-packages.txt`. After changing what the boards' image contains, refresh it
  from a freshly flashed board:
  `ssh root@<board> "dpkg-query -W -f '\${Package}\n'" > scripts/feed-base-packages.txt`
* **Patched packages of other layers.** `FIXED` in the script lists packages that this layer
  patches with a bbappend, which the image already has: today `qtbase`, for the Qt Wayland cursor
  fixes in `dynamic-layers/qt6-layer` (the Demo Agent froze, or the mouse pointer was invisible
  over it after boot). They are built and published too, and `future-demo-agent` depends on the
  fixed version, so a board flashed with an older image gets it with the agent's update. Their
  PR is set in the bbappend: raise it there whenever the patches change (the script stops and
  says so if you forget).
* `--local DIR --serve 8765`: write the feed to a folder and serve it on the LAN instead (for
  testing: point a board's `/etc/apt/sources.list.d/ara-demos.sources` at
  `http://<build machine>:8765/`).
* The signing key is in `~/.ara-demos-feed-gnupg` on the build machine (made on first use, no
  passphrase). Keep a backup: boards trust only this key, and a new key needs a new image (or
  `ara-demos-update` installed by hand) on every board.

## Cameras

* USB UVC webcams work as they are (MJPEG is decoded in software: the i.MX95 hardware JPEG
  decoder scrambles UVC MJPEG from some webcams).
* USB 3 cameras (Logitech BRIO): the board's USB-C port runs at USB 3 speed with the plug one way
  round only. The other way everything falls back to USB 2, and the BRIO then sends 1024x576
  uncompressed at 15 fps instead of 30. Future Depth shows the camera's link under **USB link**
  and warns in amber when a USB 3 camera is on a USB 2 link.
* MIPI OS08A20: boot with `imx95-19x19-frdm-pro-os08a20-isp.dtb` (U-Boot `fdtfile`). The app sets
  `LIBCAMERA_PIPELINES_MATCH_LIST=nxp/neo,uvcvideo,imx8-isi` so libcamera uses the Neo ISP; the ISP
  delivers 1920x1080 at 60 fps and the G2D scales it to the model's 1024x576.

## Licences

* Application: Proprietary (see `recipes-demos/future-beets/files/LICENSE.txt`).
* Model (`future-beets-model`): trained with Ultralytics YOLO11 (**AGPL-3.0**) on PhenoBench
  (CC BY-SA 4.0). Check the Ultralytics licence before shipping it in a product.
* Videos (`future-beets-videos`): derived from PhenoBench (CC BY-SA 4.0).
* Future Depth application: Proprietary (see `recipes-demos/future-depth/files/LICENSE.txt`).
* Model (`future-depth-model`): Meta DINOv3 weights under the **DINOv3 License**; the depth head
  was trained on NYU Depth v2. Read the DINOv3 License before shipping it in a product.
* `future-demo-agent`: Proprietary (see `recipes-demos/future-demo-agent/files/LICENSE.txt`).
* `future-agentic-nms`: BSD-3-Clause (NXP), see `recipes-demos/future-agentic-nms/files/app/LICENSE.txt`.
  The Python packages it downloads on the board have their own licences.
* The Future Electronics logo is a trademark of Future Electronics. The NXP logo is a trademark of NXP.
