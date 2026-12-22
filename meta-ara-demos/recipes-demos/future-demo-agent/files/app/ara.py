"""Is there an NXP Ara240 module on this board?

  present()      # True / False; looks for up to `wait` seconds, in case the PCIe link is still coming up

The AI model and some demos run on the Ara240. Without one the agent starts in a menu-only
configuration (gui.py, Registry(ara=False)). AGENT_ARA=0 / 1 overrides the check.
"""
import glob
import os
import time

IDS = (("/sys/bus/pci/devices/*/vendor", "1e58"),       # PCIe module (as ara2-hw-init looks for it)
       ("/sys/bus/usb/devices/*/idVendor", "318d"))     # USB


def _found(root=""):
    for pattern, vendor in IDS:
        for path in glob.glob(root + pattern):
            try:
                with open(path) as f:
                    if f.read().strip().lower().replace("0x", "") == vendor:
                        return True
            except OSError:
                pass
    return False


def present(wait=2.0, root="", sleep=time.sleep):
    forced = os.environ.get("AGENT_ARA", "").strip()
    if forced in ("0", "1"):
        return forced == "1"
    for _ in range(max(1, int(wait / 0.5))):
        if _found(root):
            return True
        sleep(0.5)
    return _found(root)
