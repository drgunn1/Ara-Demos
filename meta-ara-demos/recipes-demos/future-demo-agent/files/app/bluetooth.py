"""Bluetooth for wireless game controllers: bring up the board's Bluetooth and pair controllers.

On the FRDM-IMX95 boards Bluetooth is on the NXP IW612 Wi-Fi/Bluetooth chip, behind a UART. Its
driver, btnxpuart, is blacklisted in NXP's images (/etc/modprobe.d/blacklist.conf), so nothing
creates hci0 at boot, and bluetooth.service (ConditionPathIsDirectory=/sys/class/bluetooth) does
not start. up() loads the driver by name (a blacklist only stops automatic loading), waits for
hci0, starts bluetoothd and powers the adapter on. The rest is bluetoothctl.

Paired controllers are remembered by bluetoothd (/var/lib/bluetooth): once Bluetooth is up, a
paired controller connects by itself when it is switched on.

Environment: AGENT_BT_MODULE (default btnxpuart), AGENT_BT_ADAPTER (default hci0).
"""
import os
import re
import select
import subprocess
import time

MODULE = os.environ.get("AGENT_BT_MODULE", "btnxpuart")
ADAPTER = os.environ.get("AGENT_BT_ADAPTER", "hci0")
CONTROLLER_NAME = re.compile(r"controller|gamepad|game ?pad|joystick|joy-?con|xbox|dualshock|dualsense|"
                             r"8bitdo|stadia|shield|wireless gamepad|nimbus|gamesir", re.I)
_MAC = re.compile(r"^([0-9A-F]{2}[:-]){5}[0-9A-F]{2}$", re.I)
_ANSI = re.compile(r"\x1b\[[0-9;]*m|\x01|\x02")

# How to put the common controllers in pairing mode (shown on screen)
PAIRING_HELP = [
    ("Xbox Wireless Controller", "switch it on with the Xbox button, then hold the small pair button on "
                                 "top until the Xbox button flashes quickly"),
    ("PlayStation DualShock 4 / DualSense", "hold Share (or Create) and the PS button until the light bar "
                                            "flashes"),
    ("Switch Pro Controller", "hold the small sync button on top until the lights run back and forth"),
    ("8BitDo and others", "hold the pair button (or Start + a mode button) until the lights flash quickly"),
]


class BluetoothError(Exception):
    pass


class Bluetooth:
    def __init__(self, run=None, sys_dir="/sys/class/bluetooth", sleep=time.sleep, session=None):
        self._run = run or self._subprocess
        self._session = session or self._bluetoothctl_session
        self.sys_dir = sys_dir
        self.sleep = sleep

    @staticmethod
    def _subprocess(cmd, timeout):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout + r.stderr
        except FileNotFoundError:
            return 127, f"{cmd[0]} is not installed"
        except subprocess.TimeoutExpired as e:
            out = e.stdout or ""
            return 124, out.decode(errors="replace") if isinstance(out, bytes) else out

    @staticmethod
    def _bluetoothctl_session(steps, timeout):
        """One interactive bluetoothctl: send each (command, regex) step's command once the previous
        step's regex has been printed, answer "yes" to the agent's questions (confirm a passkey,
        authorize a service), and stop at the last step's regex or after timeout seconds.
        Returns (rc, output): rc 0 if the last regex was seen, 124 on a timeout."""
        try:
            p = subprocess.Popen(["bluetoothctl"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT)
        except FileNotFoundError:
            return 127, "bluetoothctl is not installed"
        out, seen, answered, rc = "", 0, 0, 124
        step, end = 0, time.monotonic() + timeout

        def send(line):
            p.stdin.write((line + "\n").encode())
            p.stdin.flush()
        try:
            send(steps[0][0])
            while time.monotonic() < end:
                r, _, _ = select.select([p.stdout], [], [], 0.2)
                if r:
                    data = os.read(p.stdout.fileno(), 4096)
                    if not data:
                        break
                    out += _ANSI.sub("", data.decode("utf-8", "replace"))
                if out.count("(yes/no)") > answered:        # [agent] Confirm passkey 123456 (yes/no):
                    answered += 1
                    send("yes")
                if re.search(steps[step][1], out[seen:]):
                    seen = len(out)
                    step += 1
                    if step == len(steps):
                        rc = 0
                        break
                    send(steps[step][0])
            send("quit")
        except OSError:
            pass
        finally:
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        return rc, out

    def _ctl(self, *args, timeout=15):
        rc, out = self._run(["bluetoothctl", *args], timeout)
        return rc, _ANSI.sub("", out or "")

    # -- state ------------------------------------------------------------------------------
    def adapter_present(self):
        return os.path.exists(os.path.join(self.sys_dir, ADAPTER))

    def powered(self):
        rc, out = self._ctl("show", timeout=5)
        return rc == 0 and bool(re.search(r"^\s*Powered: yes", out, re.M))

    def info(self, mac):
        """bluetoothctl info as a dict: name, icon, paired, trusted, connected (and mac)."""
        rc, out = self._ctl("info", mac, timeout=5)
        d = {"mac": mac}
        for k, v in re.findall(r"^\s+(\w+): (.*)$", out, re.M):   # dotted keys (LE.Paired) are skipped
            d.setdefault(k.lower(), v.strip())
        return {"mac": mac, "name": d.get("alias") or d.get("name") or mac, "icon": d.get("icon", ""),
                "paired": d.get("paired") == "yes", "trusted": d.get("trusted") == "yes",
                "connected": d.get("connected") == "yes"}

    def _devices(self, which=None):
        rc, out = self._ctl("devices", *([which] if which else []), timeout=5)
        devs = []
        for mac, name in re.findall(r"^Device ((?:[0-9A-F]{2}:){5}[0-9A-F]{2}) ?(.*)$", out, re.M | re.I):
            devs.append((mac.upper(), name.strip()))
        return devs

    @staticmethod
    def is_controller(dev):
        return dev.get("icon") == "input-gaming" or bool(CONTROLLER_NAME.search(dev.get("name", "")))

    def controllers(self):
        """The paired devices that look like game controllers."""
        out = []
        for mac, _ in self._devices("Paired"):
            d = self.info(mac)
            if self.is_controller(d):
                out.append(d)
        return out

    def status(self):
        present = self.adapter_present()
        powered = present and self.powered()
        ctrls = self.controllers() if powered else []
        return {"adapter": present, "powered": powered, "on": powered, "controllers": ctrls,
                "connected": [c for c in ctrls if c["connected"]]}

    # -- actions ----------------------------------------------------------------------------
    def up(self, wait=12.0):
        """Load the driver, start bluetoothd, power on. Returns status(); raises BluetoothError."""
        if not self.adapter_present():
            rc, out = self._run(["modprobe", MODULE], 20)
            if rc != 0:
                raise BluetoothError(f"couldn't load the {MODULE} driver: {out.strip()[:200]}")
            t0 = time.monotonic()
            while not self.adapter_present():
                if time.monotonic() - t0 > wait:
                    raise BluetoothError(f"the {MODULE} driver loaded but no Bluetooth adapter ({ADAPTER}) "
                                         "appeared")
                self.sleep(0.3)
        self._run(["systemctl", "start", "bluetooth.service"], 20)
        t0 = time.monotonic()
        while True:   # bluetoothd needs a moment to find the adapter
            rc, out = self._ctl("power", "on", timeout=8)
            if rc == 0 and "succeeded" in out.lower() or self.powered():
                break
            if time.monotonic() - t0 > wait:
                # e.g. after btnxpuart was unloaded and loaded again: the chip stays at the
                # driver's fast baud rate and only a power cycle resets it
                raise BluetoothError("the Bluetooth chip isn't answering (" + (out.strip()[:120] or "no answer")
                                     + "). Restart the board and try again.")
            self.sleep(0.5)
        self._ctl("pairable", "on", timeout=5)
        return self.status()

    def scan(self, seconds=10):
        """Search for devices for a few seconds. Returns (controllers, others) not yet paired,
        each a list of info dicts; others only has devices with a name."""
        self._ctl("--timeout", str(int(seconds)), "scan", "on", timeout=seconds + 10)
        ctrls, others = [], []
        for mac, name in self._devices():
            if not name or _MAC.match(name.replace("-", ":")):
                continue                     # no name: not something a person can pick
            d = self.info(mac)
            if d["paired"]:
                continue
            (ctrls if self.is_controller(d) else others).append(d)
        return ctrls, others[:8]

    def pair(self, mac):
        """Pair, trust and connect. Returns info(mac); raises BluetoothError."""
        mac = mac.upper()
        if not _MAC.match(mac):
            raise BluetoothError(f"'{mac}' isn't a Bluetooth address")
        d = self.info(mac)
        if not d["paired"]:
            # An agent must answer while pairing: a controller on Bluetooth LE (Xbox) asks to
            # confirm a passkey, and with no agent BlueZ refuses ("No agent available").
            # `bluetoothctl pair` as a one-off command has none, so: one interactive session, as
            # when pairing by hand. It registers its agent at start (older versions on "agent"),
            # makes it the default, and says yes to its questions.
            rc, out = self._session([
                ("agent NoInputNoOutput", r"Agent registered|Agent is already registered"),
                ("default-agent", r"Default agent request successful|Failed to request default agent"),
                (f"pair {mac}", r"Pairing successful|Failed to pair|not available"),
            ], timeout=45)
            if not self.info(mac)["paired"]:
                msg = re.findall(r"Failed to pair: (.*)", out)
                raise BluetoothError("pairing failed" + (f": {msg[-1].strip()}" if msg else "")
                                     + ". Put the controller in pairing mode and try again.")
        self._ctl("trust", mac, timeout=10)
        for _ in range(3):
            if self.info(mac)["connected"]:
                break
            self._ctl("connect", mac, timeout=20)
        return self.info(mac)

    def wait_connected(self, seconds=30, poll=2.0, should_stop=lambda: False):
        """Wait for a paired controller to connect (it does when it is switched on)."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < seconds and not should_stop():
            st = self.status()
            if st["connected"]:
                return st["connected"][0]
            self.sleep(poll)
        return None
