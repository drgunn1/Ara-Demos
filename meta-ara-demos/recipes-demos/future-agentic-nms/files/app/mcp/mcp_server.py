"""
Copyright 2026 NXP
SPDX-License-Identifier: BSD-3-Clause
"""

import asyncio
import inspect
import json
import re
import sys
from fastmcp import FastMCP
from fastmcp.dependencies import Progress
from fastmcp.utilities.logging import get_logger
from pathlib import Path
from pydantic import BaseModel, Field
from typing import Optional

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from bacnet.anomaly_storage import AnomalyStorage
from bacnet.pcap_monitor import PCAPMonitor

logger = get_logger(__name__)


class DeviceInfo(BaseModel):
    instance_number: int
    ip_addresses: list[str] = Field(default_factory=list)
    mac_addresses: list[str] = Field(default_factory=list)
    mstp_addresses: list[str] = Field(default_factory=list)
    first_seen: Optional[str] = None
    last_seen: Optional[str] = None
    packet_count: int = 0

class DevicesResponse(BaseModel):
    status: str
    count: int
    devices: list[DeviceInfo]

class AnomalyInfo(BaseModel):
    # Compact on purpose: the whole LLM prompt (system prompt, tool definitions,
    # question and this result) must fit in the connector's 2047-token window.
    anomaly_type: str
    severity: str
    description: str
    action: Optional[str] = None
    timestamp: str

class AnomaliesResponse(BaseModel):
    status: str
    count: int
    total: int = 0
    omitted: int = 0
    anomalies: list[AnomalyInfo]

# Character budget for the anomalies returned (about 900 tokens; IPs and JSON
# punctuation tokenize at ~2.6 characters per token). The web backend shows this
# result itself and only sends it to the model in a short prompt asking for a
# comment (about 1,100 tokens in all), well inside the 2047-token window.
ANOMALY_RESULT_BUDGET = 2400
SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 3].rstrip() + "..."


def _compact_anomaly(a: dict) -> AnomalyInfo:
    action = (a.get("details") or {}).get("recommended_action")
    return AnomalyInfo(
        anomaly_type=a["anomaly_type"],
        severity=a["severity"],
        description=_clip(a["description"], 160),
        action=_clip(action, 120) if action else None,
        timestamp=a["timestamp"][:19].replace("T", " "),
    )

class StatisticsInfo(BaseModel):
    total_devices: int = 0
    total_anomalies: int = 0
    unresolved_anomalies: int = 0
    total_packets: int = 0
    severity_counts: dict[str, int] = Field(default_factory=dict)
    type_counts: dict[str, int] = Field(default_factory=dict)
    last_updated: str = ""

class StatisticsResponse(BaseModel):
    status: str
    statistics: StatisticsInfo

class DeviceDetailResponse(BaseModel):
    status: str
    device: Optional[DeviceInfo] = None
    error_message: Optional[str] = None

class CaptureResponse(BaseModel):
    status: str
    capturing: bool = False
    message: str = ""
    interface: Optional[str] = None
    capture_files: int = 0
    last_file: Optional[str] = None

class ResolveAnomalyResponse(BaseModel):
    status: str
    anomaly_id: int
    message: str

# Initialize the server
mcp = FastMCP("BACnet Security MCP Server")

# Initialize storage
storage = AnomalyStorage()

@mcp.tool()
def get_bacnet_anomalies(limit: int = 5) -> AnomaliesResponse:
    """Retrieves the most severe BACnet network anomalies, most severe first.

    Args:
        limit: Maximum number of anomalies to return (default: 5). Only as many as
            fit in the model's context are returned; "omitted" counts the rest.

    Returns:
        AnomaliesResponse: Anomalies with type, severity, description,
        recommended action and timestamp.
    """
    logger.info(f"Tool: get_bacnet_anomalies called with limit={limit}")
    # Rank the latest 200 (the database is cleared at every start) by severity,
    # so a critical anomaly is never hidden behind newer low ones.
    recent = storage.get_recent_anomalies(limit=200)
    recent.sort(key=lambda a: (SEVERITY_RANK.get(a["severity"], 9), -a["id"]))

    selected, used = [], 0
    for a in recent:
        item = _compact_anomaly(a)
        size = len(item.model_dump_json())
        if len(selected) >= max(1, limit) or (selected and used + size > ANOMALY_RESULT_BUDGET):
            break
        selected.append(item)
        used += size
    return AnomaliesResponse(
        status="success",
        anomalies=selected,
        count=len(selected),
        total=len(recent),
        omitted=len(recent) - len(selected),
    )


@mcp.tool()
def get_network_statistics() -> StatisticsResponse:
    """Retrieves BACnet network statistics and health metrics.

    Returns:
        StatisticsResponse: Network statistics and metrics.
    """
    logger.info("Tool: get_network_statistics called")
    stats = storage.get_statistics()
    return StatisticsResponse(status="success", statistics=stats)


@mcp.tool()
def get_device_details(instance_number: int) -> DeviceDetailResponse:
    """Retrieves detailed information about a specific BACnet device.

    Args:
        instance_number: The BACnet device instance number.

    Returns:
        DeviceDetailResponse: Device details or error message.
    """
    logger.info(f"Tool: get_device_details called for instance {instance_number}")
    device = storage.get_device_info(instance_number)

    if device:
        return DeviceDetailResponse(
            status="success",
            device=DeviceInfo(**device),
        )
    else:
        return DeviceDetailResponse(
            status="error",
            error_message=f"Device instance {instance_number} not found",
        )


# Live capture: bacnet-capture.service runs dumpcap and moves each finished
# capture file into pcap_files, where the PCAP monitor analyzes it.
CAPTURE_SERVICE = "bacnet-capture.service"
CAPTURE_DEFAULTS = Path("/etc/default/bacnet-capture")
# The interface asked for through this tool; bacnet-capture.sh reads it at start and
# it overrides CAPTURE_INTERFACE until the next reboot
CAPTURE_INTERFACE_FILE = Path("/run/bacnet-capture/interface")
PCAP_DIR = Path(__file__).parent.parent / "pcap_files"
_IFACE_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,14}$')


async def _systemctl(*args: str, timeout: float = 45) -> tuple[int, str]:
    """Run systemctl, returning (exit code, output)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl", *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        return proc.returncode, out.decode(errors="replace").strip()
    except FileNotFoundError:
        return 127, "systemctl is not available"
    except asyncio.TimeoutError:
        proc.kill()
        return 124, f"systemctl {' '.join(args)} timed out"


def _default_interface() -> str:
    """CAPTURE_INTERFACE from /etc/default/bacnet-capture (default eth0)."""
    try:
        for line in CAPTURE_DEFAULTS.read_text().splitlines():
            line = line.strip()
            if line.startswith("CAPTURE_INTERFACE="):
                return line.split("=", 1)[1].strip().strip("'\"") or "eth0"
    except OSError:
        pass
    return "eth0"


def _capture_interface() -> str:
    """The interface capture uses: the one asked for here, else the configured one."""
    try:
        name = CAPTURE_INTERFACE_FILE.read_text().strip()
        if _IFACE_NAME_RE.match(name):
            return name
    except OSError:
        pass
    return _default_interface()


def _interfaces() -> list[str]:
    """Network interfaces of this gateway (as dumpcap can open them)."""
    try:
        return sorted(p.name for p in Path("/sys/class/net").iterdir() if p.name != "lo")
    except OSError:
        return []


def _link_note(name: str) -> str:
    """A warning when the interface has no link, so nothing would be captured."""
    if name == "any":
        return ""
    try:
        carrier = (Path("/sys/class/net") / name / "carrier").read_text().strip()
    except OSError:
        carrier = "0"     # interface down: carrier cannot be read
    return "" if carrier == "1" else f" Note: {name} has no link (cable unplugged or interface down), so no packets will be captured until it comes up."


async def _capture_state(message: str, status: str = "success") -> CaptureResponse:
    _, state = await _systemctl("is-active", CAPTURE_SERVICE)
    files = sorted(PCAP_DIR.glob("capture_*.pcapng"), key=lambda p: p.stat().st_mtime)
    return CaptureResponse(
        status=status,
        capturing=state in ("active", "activating", "reloading"),
        message=message,
        interface=_capture_interface(),
        capture_files=len(files),
        last_file=files[-1].name if files else None,
    )


async def _start_capture(note: str = "") -> CaptureResponse:
    await _systemctl("reset-failed", CAPTURE_SERVICE)
    code, out = await _systemctl("start", CAPTURE_SERVICE)
    if code == 0:
        await asyncio.sleep(2)   # dumpcap exits at once on a bad interface or filter
        _, state = await _systemctl("is-active", CAPTURE_SERVICE)
    if code != 0 or state not in ("active", "activating"):
        _, log = await _systemctl("status", "--no-pager", "-n", "3", CAPTURE_SERVICE)
        last = log.splitlines()[-1] if log else out
        return await _capture_state(f"Capture failed to start: {_clip(last, 160)}", "error")
    iface = _capture_interface()
    return await _capture_state(
        f"Capture turned on for {iface}. Each minute's traffic is saved to pcap_files and "
        f"analyzed.{note}{_link_note(iface)}")


@mcp.tool()
async def control_capture(action: str = "status", interface: Optional[str] = None) -> CaptureResponse:
    """Turns live network capture to capture files on or off, or reports its state.

    Args:
        action: "start" (turn capture on), "stop" (turn it off) or "status".
        interface: Network interface to capture on, e.g. "eth1" (only for "start";
            default: the one used last).

    Returns:
        CaptureResponse: Whether capture is on, the interface and the capture files.
    """
    action = (action or "status").strip().lower()
    action = {"on": "start", "enable": "start", "off": "stop", "disable": "stop"}.get(action, action)
    interface = (interface or "").strip() or None
    logger.info(f"Tool: control_capture called with action={action}, interface={interface}")
    if action not in ("start", "stop", "status"):
        return await _capture_state(f'Unknown action "{action}"; use start, stop or status.', "error")

    code, _ = await _systemctl("cat", CAPTURE_SERVICE)
    if code != 0:
        return CaptureResponse(status="error", message=(
            "Live capture is not installed on this gateway (bacnet-capture.service is missing)."))

    _, state = await _systemctl("is-active", CAPTURE_SERVICE)
    running = state in ("active", "activating", "reloading")
    if action == "status":
        return await _capture_state(
            f"Capture is on ({_capture_interface()})." if running else "Capture is off.")

    if action == "stop":
        if not running:
            return await _capture_state("Capture was already off.")
        # Stopping moves the file in progress into pcap_files, where it is analyzed
        code, out = await _systemctl("stop", CAPTURE_SERVICE)
        if code != 0:
            return await _capture_state(f"Capture failed to stop: {_clip(out, 160)}", "error")
        return await _capture_state("Capture turned off. The last capture file will be analyzed.")

    # start, on the interface asked for (or the current one)
    note = ""
    if interface:
        available = _interfaces()
        if interface != "any" and (not _IFACE_NAME_RE.match(interface) or interface not in available):
            return await _capture_state(
                f'There is no network interface "{_clip(interface, 20)}" on this gateway. '
                f"Available: {', '.join(available + ['any'])}.", "error")
        previous = _capture_interface()
        if running and interface == previous:
            return await _capture_state(f"Capture was already on for {interface}.")
        try:
            CAPTURE_INTERFACE_FILE.parent.mkdir(parents=True, exist_ok=True)
            CAPTURE_INTERFACE_FILE.write_text(interface + "\n")
        except OSError as e:
            return await _capture_state(f"Could not select {interface}: {e}", "error")
        if running:
            # Switch: stopping saves the file in progress; then capture on the new interface
            await _systemctl("stop", CAPTURE_SERVICE)
            note = f" Switched from {previous}; what it captured so far was saved."
    elif running:
        return await _capture_state(f"Capture was already on for {_capture_interface()}.")
    return await _start_capture(note)


class InterfaceInfo(BaseModel):
    name: str
    kind: str                      # ethernet, wireless, can, other
    up: bool = False               # administratively up
    link: bool = False             # cable/carrier present
    active: bool = False           # up with a link: traffic can be captured
    ipv4: list[str] = Field(default_factory=list)
    mac: Optional[str] = None
    speed_mbps: Optional[int] = None
    capturing: bool = False        # live capture is running on it

class InterfacesResponse(BaseModel):
    status: str
    count: int
    active: int
    interfaces: list[InterfaceInfo]


def _sys_net(name: str, item: str) -> Optional[str]:
    try:
        return (Path("/sys/class/net") / name / item).read_text().strip()
    except OSError:
        return None


async def _ipv4_addresses() -> dict[str, list[str]]:
    """IPv4 addresses per interface, from `ip -j -4 addr`."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ip", "-j", "-4", "addr", "show",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 10)
        return {i["ifname"]: [f'{a["local"]}/{a["prefixlen"]}' for a in i.get("addr_info", [])
                              if a.get("family") == "inet"]
                for i in json.loads(out or b"[]")}
    except Exception:
        return {}


@mcp.tool()
async def get_network_interfaces() -> InterfacesResponse:
    """Lists the gateway's network interfaces: whether each is active (up with a link),
    its IPv4 addresses, and which one live capture is using.

    Returns:
        InterfacesResponse: The interfaces, active ones first.
    """
    logger.info("Tool: get_network_interfaces called")
    addresses = await _ipv4_addresses()
    _, state = await _systemctl("is-active", CAPTURE_SERVICE)
    capture_on = _capture_interface() if state in ("active", "activating") else None
    result = []
    for name in _interfaces():
        wireless = (Path("/sys/class/net") / name / "wireless").is_dir()
        kind = {"1": "wireless" if wireless else "ethernet", "280": "can"}.get(
            _sys_net(name, "type") or "", "other")
        up = _sys_net(name, "operstate") in ("up", "unknown") or \
            bool(int(_sys_net(name, "flags") or "0", 16) & 0x1)
        link = _sys_net(name, "carrier") == "1"
        speed = _sys_net(name, "speed") if link else None
        result.append(InterfaceInfo(
            name=name, kind=kind, up=up, link=link, active=up and link,
            ipv4=addresses.get(name, []),
            mac=_sys_net(name, "address") if kind != "can" else None,
            speed_mbps=int(speed) if speed and speed.lstrip("-").isdigit() and int(speed) > 0 else None,
            capturing=capture_on in (name, "any"),
        ))
    result.sort(key=lambda i: (not i.active, i.name))
    return InterfacesResponse(status="success", count=len(result),
                              active=sum(i.active for i in result), interfaces=result)


# Run the server
if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=8081)
