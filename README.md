# Ara-Demos

**Edge AI demos for the NXP Ara240 DNPU on the i.MX95, packaged as a Yocto layer.**

![Platform](https://img.shields.io/badge/SoC-NXP_i.MX95-blue)
![Accelerator](https://img.shields.io/badge/NPU-NXP_Ara240-orange)
![Board](https://img.shields.io/badge/Board-FRDM--IMX95--PRO-blue)
![Yocto](https://img.shields.io/badge/Yocto-wrynose-purple)
![BSP](https://img.shields.io/badge/BSP-imx--yocto--bsp_6.18.37--2.1.0-purple)

This repository holds `meta-ara-demos`, a Yocto layer with ready-to-build demos. Two run computer
vision on the Ara240 and the others run a generative AI agent on it. Add the layer to an i.MX BSP build and
each demo installs as a package with its own command and systemd service.

| | Demo | AI workload | What it shows |
|---|---|---|---|
| 🌱 | [**Future Beets the Weeds**](#-future-beets-the-weeds) | YOLO11s-pose, int8, 1024×576 | Real-time precision agriculture: finds sugar beets and weeds in video and gives a laser aim point for each weed |
| 📏 | [**Future Depth**](#-future-depth) | Meta DINOv3 ViT-B/16 + DPT head, int8, 512×288 | Monocular depth: one ordinary camera, and how far away everything in the picture is |
| 🛡️ | [**Agentic AI Network Monitoring System**](#%EF%B8%8F-futurenxp-agentic-ai-network-monitoring-system) | Qwen2.5-7B-Instruct LLM + MCP tools | Building-automation security: detects BACnet network anomalies and lets you ask an AI agent about them in plain language |
| 🤖 | [**Ara240 Demo Agent**](#-ara240-demo-agent) | Qwen2.5-7B-Instruct LLM + tool calling | The front end for the demos: ask which demos are on the board, whether they are up to date, and have it run them |

---

## 🌱 Future Beets the Weeds

A Qt (PySide6) application for laser weeding. A fine-tuned **YOLO11s-pose** model finds sugar beets and
weeds in each frame and returns a laser **aim point** on every weed.

```mermaid
flowchart LR
    SRC["Video source<br/>MP4 · USB UVC · MIPI OS08A20"] --> DEC["Decode<br/>VPU / ISP"]
    DEC --> G2D["Scale to 1024×576<br/>G2D"]
    G2D --> NPU["YOLO11s-pose<br/>Ara240 via NNStreamer"]
    NPU --> AIM["Beet / weed boxes<br/>+ laser aim points"]
    AIM --> UI["Qt window<br/>waylandsink + stats panel"]
```

**Highlights**

- **Accelerated end to end:** the VPU decodes, the G2D scales, the Ara240 runs inference and Wayland
  displays the result.
- **Low latency:** about 45–58 ms from camera capture to aim point with an OS08A20 at 60 fps, and about
  40 ms headless. The model takes about 10.8 ms on the NPU.
- **Zero-copy host path:** the model takes interleaved RGB (HWC) input and transposes it on the NPU, so the
  host only quantises to int8 (about 1.5 ms).
- **Flexible sources:** bundled PhenoBench clips, any video file, USB webcams, or MIPI cameras through
  libcamera and the i.MX95 Neo ISP.
- **Headless mode** keeps inference and statistics running without drawing video. Use it for benchmarking.

**Run it**

```sh
future-beets                          # full screen on the Weston display
future-beets --windowed               # in a window
future-beets --headless               # inference + stats only
systemctl enable --now future-beets   # start now and at every boot
```

Keys: <kbd>Space</kbd>/<kbd>P</kbd> play/pause · <kbd>W</kbd> boxes · <kbd>H</kbd> headless ·
<kbd>I</kbd> info · <kbd>Esc</kbd>/<kbd>Q</kbd> close.

📦 Packages: `future-beets`, `future-beets-model`, `future-beets-videos` → `/opt/ara-demos/future-beets/`

---

## 📏 Future Depth

A Qt (PySide6) application for monocular depth. Meta's **DINOv3 ViT-B/16** vision foundation model,
with a DPT depth head trained on NYU Depth v2, estimates the distance of every part of a single
camera's picture. The camera and a colour depth map are shown side by side.

```mermaid
flowchart LR
    SRC["Video source<br/>USB UVC · MIPI OS08A20 · MP4"] --> DEC["Decode<br/>VPU / ISP"]
    DEC --> G2D["Scale to 512×288<br/>G2D"]
    G2D --> NPU["DINOv3 ViT-B/16 + DPT<br/>Ara240 via NNStreamer"]
    NPU --> MAP["Depth map<br/>centre / nearest distance"]
    MAP --> UI["Qt window<br/>camera + depth side by side"]
```

**Highlights**

- **A foundation model on the edge:** an 86 M-parameter vision transformer runs entirely on the Ara240,
  about 14 depth maps per second.
- **Made for int8:** DINOv3's register tokens carry huge activations that break int8. They are folded
  into per-layer constants, so only the image tokens run on the NPU, and the depth head is fine-tuned
  on a simulated int8 backbone.
- **Live distances:** distance at the centre of the picture and to the nearest object, auto or fixed
  depth range, three colour maps.
- **USB 3 check:** shows the camera's USB link and warns when a USB 3 camera has fallen back to USB 2.

**Run it**

```sh
future-depth                          # full screen on the Weston display
future-depth --windowed               # in a window
future-depth --camera C270            # start on another camera (default: Logitech BRIO)
systemctl enable --now future-depth   # start now and at every boot
```

Keys: <kbd>Space</kbd>/<kbd>P</kbd> play/pause · <kbd>R</kbd> range · <kbd>C</kbd> colours ·
<kbd>H</kbd> headless · <kbd>I</kbd> info · <kbd>Esc</kbd>/<kbd>Q</kbd> close.

📦 Packages: `future-depth`, `future-depth-model` → `/opt/ara-demos/future-depth/`

---

## 🛡️ Future/NXP Agentic AI Network Monitoring System

This demo is NXP's *dm-agentic-ai-network-management* with extensions from Future Electronics. It analyses
**BACnet** building-automation traffic, flags anomalies on a web dashboard, and includes an **AI agent**
that answers questions about the network. The agent runs **Qwen2.5-7B-Instruct entirely on the Ara240**,
with no cloud service involved.

```mermaid
flowchart LR
    CAP["Live capture<br/>dumpcap (optional)"] --> PCAP["pcap_files/"]
    PCAP --> MON["PCAP monitor<br/>BACnet decoder"]
    MON --> DB[("SQLite<br/>devices + anomalies")]
    DB <--> MCP["MCP server<br/>:8081"]
    MCP <--> AGENT["AI agent · Google ADK<br/>Qwen2.5-7B on Ara240"]
    AGENT <--> WEB["Web dashboard<br/>:8080"]
    MON -- alerts --> WEB
```

**Highlights**

- **50+ anomaly types** across addressing, transactions, security, traffic, network and link layers.
  Examples include duplicate IPs, password brute-forcing, cleartext passwords, BBMD reconnaissance,
  broadcast storms and routing loops. Each detector returns a recommended action.
- **Protocol coverage:** BACnet/IP on any UDP port, including BBMD Forwarded-NPDUs, plus BACnet/Ethernet and
  MS/TP. Captures are streamed and decoded in parallel, so large files are supported.
- **Natural-language agent:** ask questions such as *"Are there any security issues I should worry about?"*,
  *"Give me details on device 3001"* or *"Start the packet capture"*. The agent answers through MCP tools.
- **Live capture service** rotates a new capture file every 5 minutes and passes each file to the analyser.

**Run it** (needs internet access the first time to download the model, about 10.5 GB, and the Python packages)

```sh
/usr/share/eiq/aaf-connector/install.sh   # eIQ AAF Connector + uv (once)
bacnet-demo-setup                         # LLM + Python environment (once)
systemctl enable --now bacnet-backend     # start now and at every boot
```

Then open **`http://<board-ip>:8080`**.

📦 Packages: `future-agentic-nms`, `future-agentic-nms-capture` → `/usr/share/dm-agentic-ai-network-management/`

---

## 🤖 Ara240 Demo Agent

The Future Electronics front end for these demos: a full-screen Qt (PySide6) app on the board's
display with an AI agent, **Qwen2.5-7B-Instruct running on the Ara240** through the eIQ AAF Connector
(the same model as the network monitoring demo, shared). Ask it, by typing or with the buttons:

- *"What demos are available?"*: the demos on the board, their versions and whether they are running
- *"Are the demos up to date?"*: checks the signed update feed (`ara-demos-update`); updates install
  after a tap on **Install now**
- *"Run Future Beets on the Neutron NPU"*, *"Start the network monitor"*, *"Stop the weeds demo"*,
  *"What does the BACnet demo do?"*
- *"What's the weather?"*, *"Will it snow tomorrow in Toronto?"*: current weather and a 4-day forecast
  from Open-Meteo (needs internet; no API key)
- *"What's in the news?"*, *"Tech news"*, *"Any news about NXP?"*: the latest headlines from BBC News,
  or a Google News search (needs internet; no API key)
- *"NXP stock price"*, *"Compare NXP and Nvidia"*, *"How's the market?"*: stock prices from Yahoo
  Finance (may be delayed; needs internet; no API key; no investment advice)
- *"Who founded Future Electronics?"*, *"How do I get a quote?"*: answered from the Future Electronics
  information on the board (`/usr/share/ara-demos/knowledge/future-electronics.md`; edit it to add more)
- *"Turn on Bluetooth"*, *"Pair my Xbox controller"*, *"Is my controller connected?"*: brings up the
  board's Bluetooth (loads the `btnxpuart` driver) and helps pair a wireless game controller. Before
  starting a game (meta-future-fun) the agent asks whether to bring up Bluetooth for a controller

```mermaid
flowchart LR
    UI["Qt window<br/>chat + demo panel"] <--> AG["Agent<br/>router + tools"]
    AG <--> LLM["Qwen2.5-7B on Ara240<br/>eIQ AAF Connector :8000"]
    AG --> REG["Demo manifests<br/>demos.d/*.json"]
    AG --> SYS["systemd / dpkg<br/>start · stop · versions"]
    AG --> UPD["ara-demos-update<br/>signed apt feed"]
```

Clear requests are recognised directly and answered from the tools, with a short reply from the model,
so they work even while the model is still loading. Anything else goes to the model with the tools.
Each demo is a JSON manifest in `/usr/share/ara-demos/demos.d/`: add one there for a new demo.

It starts at boot, with a loading screen until the model is on the Ara240. When it starts a demo, a
loading screen with a progress bar shows what the demo is doing until it is on the display (or its
dashboard answers).

**Run it**

```sh
future-demo-agent                          # full screen on the Weston display
future-demo-agent --cli                    # text chat in a terminal (e.g. over SSH)
systemctl disable --now future-demo-agent # stop it, and don't start it at boot
```

📦 Package: `future-demo-agent` → `/opt/ara-demos/future-demo-agent/`

---

## 🔧 Getting started

### Hardware

- NXP **FRDM-IMX95-PRO** (tested) with an **NXP Ara240** DNPU
- Optional cameras for Future Beets: any USB UVC webcam, or a MIPI **OS08A20** (boot with
  `imx95-19x19-frdm-pro-os08a20-isp.dtb`)

### Build

```sh
cd ~/imx-yocto-bsp-6.18.37_2.1.0
source setup-environment bld-xwayland-imx95
bitbake-layers add-layer ../sources/meta-ara-demos
```

Add the demos you want to `conf/local.conf`:

```
IMAGE_INSTALL:append = " future-beets"
IMAGE_INSTALL:append = " future-depth"
IMAGE_INSTALL:append = " future-agentic-nms"
IMAGE_INSTALL:append = " future-demo-agent"
```

Then build your image as usual, or build a single package with `bitbake future-beets`.

The layer needs these layers from the i.MX BSP: **meta-qt6**, **meta-imx/meta-imx-ml**,
**meta-freescale-ml**, **meta-imx/meta-imx-bsp** and **meta-freescale**.

All services are installed but not enabled, so nothing starts at boot unless you enable it.

---

## 📁 Repository layout

```
meta-ara-demos/
├── conf/layer.conf
└── recipes-demos/
    ├── future-beets/              # 🌱 weed-detection demo
    │   ├── future-beets_1.0.bb
    │   └── files/
    │       ├── app/               # Qt app, GStreamer pipelines, launch scripts
    │       ├── model/             # YOLO11s-pose compiled for the Ara240
    │       └── videos/            # PhenoBench-derived demo clips
    ├── future-depth/              # 📏 monocular depth demo
    │   ├── future-depth_1.0.bb
    │   ├── future-depth-model_1.0.bb
    │   └── files/
    │       ├── app/               # Qt app, GStreamer pipelines, launch script
    │       └── model/             # DINOv3 ViT-B/16 + DPT head compiled for the Ara240
    ├── future-agentic-nms/        # 🛡️ BACnet agentic monitoring demo
    │   ├── future-agentic-nms_1.0.bb
    │   └── files/
    │       ├── app/               # BACnet parser, MCP server, web dashboard, systemd units
    │       └── bacnet-demo-setup  # one-time model + Python environment setup
    └── future-demo-agent/         # 🤖 AI front end for the demos
        ├── future-demo-agent_1.0.bb
        ├── tests/                 # off-board tests: fake connector, systemd and feed
        └── files/
            ├── app/               # Qt window, agent, connector client, demo registry
            └── demos.d/           # one JSON manifest per demo
```

📖 For full details on tuning, timing breakdowns, cameras, services and updating the NMS app sources, see
[`meta-ara-demos/README.md`](meta-ara-demos/README.md).

---

## ⚖️ Licences

| Component | Licence |
|---|---|
| Future Beets application | Proprietary ([LICENSE.txt](meta-ara-demos/recipes-demos/future-beets/files/LICENSE.txt)) |
| Future Beets model | Trained with Ultralytics YOLO11 (**AGPL-3.0**) on PhenoBench (CC BY-SA 4.0). Check the Ultralytics licence before you ship it in a product. |
| Future Beets videos | CC BY-SA 4.0 (derived from PhenoBench) |
| Future Depth application | Proprietary ([LICENSE.txt](meta-ara-demos/recipes-demos/future-depth/files/LICENSE.txt)) |
| Future Depth model | Meta DINOv3 weights under the **DINOv3 License**; depth head trained on NYU Depth v2. Read the DINOv3 License before you ship it in a product. |
| Ara240 Demo Agent | Proprietary ([LICENSE.txt](meta-ara-demos/recipes-demos/future-demo-agent/files/LICENSE.txt)). The Qwen2.5-7B-Instruct model it uses is downloaded on the board and has its own licence. |
| Agentic NMS | BSD-3-Clause, NXP ([LICENSE.txt](meta-ara-demos/recipes-demos/future-agentic-nms/files/app/LICENSE.txt)). Python packages downloaded on the board have their own licences. |

The Future Electronics logo is a trademark of Future Electronics. The NXP logo is a trademark of NXP.

