"""The Ara240's NPU utilization and temperature, for the Demo Agent's header.

NXP's hw_metrics tool (behind `ara2-metrics`) has a menu; option 6 prints, about once a second:
  Endpoint[0], Temperature : 46.910236 Celsius
  Endpoint[0] NPU Utilization : 70%
AraMetrics keeps one running, reads its lines in a thread and keeps the latest values.

  m = AraMetrics(); m.start()
  m.latest()   # (utilization %, temperature °C), or None when there is no recent reading
"""
import os
import re
import subprocess
import threading
import time

TOOL = os.environ.get("ARA_METRICS_TOOL", "/usr/libexec/ara2/scripts/hw_metrics.out")
STALE_S = 5.0       # a reading older than this isn't shown
RETRY_S = 30.0      # after the tool stops (no device, the proxy restarting)

_TEMP = re.compile(r"Temperature\s*:\s*([\d.]+)\s*Celsius")
_UTIL = re.compile(r"NPU Utilization\s*:\s*(\d+)\s*%")


def parse(line):
    """("temp", float) / ("util", int) / None for one line of the tool's output."""
    m = _TEMP.search(line)
    if m:
        return "temp", float(m.group(1))
    m = _UTIL.search(line)
    if m:
        return "util", int(m.group(1))
    return None


class AraMetrics:
    def __init__(self, tool=TOOL, mono=time.monotonic, retry=RETRY_S):
        self.tool, self.mono, self.retry = tool, mono, retry
        self.util = self.temp = None
        self.at = None            # monotonic time of the last reading
        self.proc = None
        self._stop = False

    def available(self):
        return os.access(self.tool, os.X_OK)

    def start(self):
        if self.available():
            threading.Thread(target=self._run, daemon=True).start()
        return self

    def stop(self):
        self._stop = True
        p = self.proc
        if p and p.poll() is None:
            p.kill()

    def latest(self):
        if self.at is None or self.mono() - self.at > STALE_S or self.temp is None:
            return None
        return self.util, self.temp

    def feed(self, line):
        r = parse(line)
        if r:
            setattr(self, r[0], r[1])
            self.at = self.mono()

    def _run(self):
        while not self._stop:
            try:
                # stdin stays open (never "0" to exit): the tool keeps printing until killed
                self.proc = subprocess.Popen([self.tool], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, text=True, bufsize=1)
                self.proc.stdin.write("6\n")
                self.proc.stdin.flush()
                for line in self.proc.stdout:
                    if self._stop:
                        break
                    self.feed(line)
            except OSError as e:
                print(f"[ara] metrics tool failed: {e}", flush=True)
            finally:
                if self.proc and self.proc.poll() is None:
                    self.proc.kill()
            if not self._stop:
                time.sleep(self.retry)
