"""Get the AI model ready on this board: room for it, the download, and the eIQ AAF Connector.

The Demo Agent's "Download the model" button runs this as a transient systemd unit
(demo-agent-model-fetch), so it carries on if the window is closed. It does only what is missing:

  1. room: if the root filesystem hasn't the space for the model, grows the root partition to the
     end of its disk, and the ext4 filesystem with it (a freshly flashed image is only as big as its
     files; the SD card or eMMC is usually much bigger). Done while the system runs; nothing is
     formatted or moved.
  2. the model: Qwen2.5-7B-Instruct for the Ara240 (about 10.5 GB), with NXP's ara2-fetch-models.
     Progress is the bytes in the model directory against the sizes the Hugging Face Hub gives for
     the files. An interrupted download resumes.
  3. the connector: runs NXP's /usr/share/eiq/aaf-connector/install.sh if the connector isn't
     installed yet, then enables and starts eiq-aaf-connector.service.

Progress goes to STATUS as JSON, which the window reads every second:
  {"stage": "space"|"download"|"connector"|"done"|"failed", "message": str,
   "done": bytes, "total": bytes, "rate": bytes/s, "updated": time.time()}

  python3 model_setup.py            do what is missing
  python3 model_setup.py --status   print the last status
"""
import json
import os
import shutil
import subprocess
import sys
import time

from llm_client import CONNECTOR_UNIT, LLM_DIR, MODEL_REPO

STATUS_DIR = os.environ.get("AGENT_SETUP_STATUS_DIR", "/run/future-demo-agent")
STATUS = os.path.join(STATUS_DIR, "model-setup.json")
LOG = "/var/log/future-demo-agent-model-setup.log"
REVISION = os.environ.get("MODEL_REVISION", "r3.0")      # as ara2-fetch-models downloads by default
MODEL_BYTES_GUESS = 11_300_000_000                        # if the Hub can't be asked for the sizes
HEADROOM = 1_000_000_000                                  # free space to leave after the download
CONNECTOR_DIR = "/usr/share/eiq/aaf-connector"
CONNECTOR_INSTALL = os.path.join(CONNECTOR_DIR, "install.sh")
CONNECTOR_BIN = os.path.join(CONNECTOR_DIR, "venv", "bin", "connector")
GB = 1e9


class SetupError(Exception):
    pass


def _gb(n):
    return f"{n / GB:.1f} GB"


def describe(st, now=None):
    """What the window shows for a status: (step text, fraction 0..1 or None, detail text)."""
    if not st:
        return "Starting…", None, ""
    stage, msg = st.get("stage"), st.get("message", "")
    if stage == "download":
        done, total, rate = st.get("done", 0), st.get("total") or 0, st.get("rate") or 0
        frac = min(done / total, 1.0) if total else None
        detail = f"{_gb(done)} of {_gb(total)}" if total else _gb(done)
        if rate > 0:
            detail += f"  ·  {rate / 1e6:.1f} MB/s"
            if total > done:
                s = (total - done) / rate
                detail += ("  ·  about " + (f"{s / 60:.0f} min left" if s >= 90 else f"{s:.0f} s left"))
        if now and st.get("updated") and now - st["updated"] > 30:
            detail += "  ·  no progress for a while"
        return msg or "Downloading Qwen2.5-7B-Instruct…", frac, detail
    if stage == "done":
        return "✓ " + (msg or "The AI model is ready."), 1.0, ""
    if stage == "failed":
        return "✕ " + (msg or "The setup failed."), None, f"Details: {LOG}"
    return msg or "Working…", None, ""


def read_status(path=STATUS):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class Setup:
    def __init__(self, run=subprocess.run, popen=subprocess.Popen, model_dir=LLM_DIR, status=STATUS,
                 log=LOG, sizes=None, sleep=time.sleep, root_mount="/"):
        self.run, self.popen, self.sleep = run, popen, sleep
        self.model_dir, self.status, self.log_path = model_dir, status, log
        self.sizes = sizes or self._hub_sizes
        self.root_mount = root_mount
        self.st = {}

    # -- status and log -------------------------------------------------------------------
    def write(self, stage, message="", **kw):
        self.st = dict(stage=stage, message=message, updated=time.time(), **kw)
        os.makedirs(os.path.dirname(self.status), exist_ok=True)
        tmp = self.status + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.st, f)
        os.replace(tmp, self.status)
        if stage != "download" or message != getattr(self, "_last_msg", None):
            self.log(f"[{stage}] {message}")
            self._last_msg = message

    def log(self, text):
        print(text, flush=True)
        try:
            with open(self.log_path, "a") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
        except OSError:
            pass

    def sh(self, cmd, timeout=60, **kw):
        r = self.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
        if r.stdout or r.stderr:
            self.log(f"$ {' '.join(cmd)}\n{(r.stdout or '') + (r.stderr or '')}".rstrip())
        return r

    # -- 1. room --------------------------------------------------------------------------
    def model_bytes(self):
        """Bytes of the model's files in the model directory (finished or still downloading)."""
        n = 0
        for d, _, files in os.walk(self.model_dir):
            for f in files:
                try:
                    n += os.lstat(os.path.join(d, f)).st_size
                except OSError:
                    pass
        return n

    @staticmethod
    def _hub_sizes():
        """Total bytes of the model's files, from the Hugging Face Hub (None if it can't be asked)."""
        try:
            from huggingface_hub import HfApi
            info = HfApi().model_info(MODEL_REPO, revision=REVISION, files_metadata=True)
            total = sum(s.size or 0 for s in info.siblings or [])
            return total or None
        except Exception:  # noqa: BLE001  offline, or an older huggingface_hub
            return None

    def _free(self):
        d = self.model_dir
        while not os.path.isdir(d):
            d = os.path.dirname(d) or "/"
        return shutil.disk_usage(d).free

    def ensure_space(self, total):
        need = max(0, total - self.model_bytes()) + HEADROOM
        if self._free() >= need:
            return
        self.write("space", f"Making room for the model: growing the root partition "
                            f"({_gb(self._free())} free, {_gb(need)} needed)…")
        self.grow_root()
        free = self._free()
        if free < need:
            raise SetupError(f"There isn't room for the model: {_gb(free)} free, {_gb(need)} needed. "
                             "Use a bigger SD card, or free some space.")

    def _root_partition(self):
        """(partition, disk, partition number, start, size, disk size) of the root filesystem
        (sectors of 512 bytes), or a SetupError saying why it can't be grown."""
        r = self.sh(["mountpoint", "-d", self.root_mount])
        if r.returncode != 0:
            raise SetupError("can't find the root device")
        sysdir = os.path.realpath(f"/sys/dev/block/{r.stdout.strip()}")
        part, disk = os.path.basename(sysdir), os.path.basename(os.path.dirname(sysdir))

        def num(path):
            with open(path) as f:
                return int(f.read().strip())
        if not os.path.exists(os.path.join(sysdir, "partition")) or not os.path.exists(f"/dev/{disk}"):
            raise SetupError(f"/dev/{part} isn't a partition of a disk, so it can't be grown")
        fstype = self.sh(["findmnt", "-n", "-o", "FSTYPE", self.root_mount]).stdout.strip()
        if fstype != "ext4":
            raise SetupError(f"the root filesystem is {fstype or 'unknown'}, not ext4, so it can't be grown")
        start, size = num(os.path.join(sysdir, "start")), num(os.path.join(sysdir, "size"))
        for p in os.listdir(f"/sys/block/{disk}"):
            sp = os.path.join(f"/sys/block/{disk}", p, "start")
            if p.startswith(disk) and os.path.exists(sp) and num(sp) > start:
                raise SetupError(f"/dev/{part} isn't the last partition on /dev/{disk}, so it can't be grown")
        return part, disk, num(os.path.join(sysdir, "partition")), start, size, num(f"/sys/block/{disk}/size")

    def grow_root(self):
        """Grow the root partition to the end of its disk, and its ext4 filesystem (as
        bacnet-demo-setup does)."""
        try:
            part, disk, partnum, start, size, disk_size = self._root_partition()
        except SetupError as e:
            self.log(f"not growing the root partition: {e}")
            return
        free = disk_size - (start + size) - 2048         # keep 1 MiB at the end for the backup GPT
        if free < 2 * 1024 * 1024:                       # less than 1 GiB more: only the filesystem
            self.sh(["resize2fs", f"/dev/{part}"], timeout=600)
            return
        self.log(f"growing /dev/{part} by {free / 2 / 1024 / 1024:.0f} GiB to the end of /dev/{disk}")
        dump = self.sh(["sfdisk", "--dump", f"/dev/{disk}"]).stdout
        if "label: gpt" in dump:
            # an image written to a bigger disk has its backup GPT where the image ended
            self.sh(["sfdisk", "--relocate", "gpt-bak-std", f"/dev/{disk}"])
        r = self.sh(["sfdisk", "--no-reread", "--no-tell-kernel", "-q", "-N", str(partnum), f"/dev/{disk}"],
                    input=", +\n")
        if r.returncode != 0:
            raise SetupError("changing the partition table failed (the disk is unchanged)")
        new_size = None
        for line in self.sh(["sfdisk", "-l", "-o", "Device,Sectors", f"/dev/{disk}"]).stdout.splitlines():
            f = line.split()
            if len(f) == 2 and f[0] == f"/dev/{part}" and f[1].isdigit():
                new_size = f[1]
        if self.sh(["partx", "-u", "-n", str(partnum), f"/dev/{disk}"]).returncode != 0 and \
                (not new_size or self.sh(["resizepart", f"/dev/{disk}", str(partnum), new_size]).returncode != 0):
            raise SetupError("the partition is bigger now, but the kernel only sees that after a reboot. "
                             "Restart the board and press Download again.")
        if self.sh(["resize2fs", f"/dev/{part}"], timeout=600).returncode != 0:
            raise SetupError(f"growing the filesystem failed; try: resize2fs /dev/{part}")
        self.log(f"root partition grown: {_gb(self._free())} free for the model now")

    # -- 2. the model ---------------------------------------------------------------------
    def model_ready(self):
        return os.path.isfile(os.path.join(self.model_dir, "model.dvm"))

    def download(self, total):
        os.makedirs(self.model_dir, exist_ok=True)
        cmd = ["ara2-fetch-models", "--repo-id", MODEL_REPO]
        if REVISION != "r3.0":
            cmd += ["--revision", REVISION]
        self.log("$ " + " ".join(cmd))
        with open(self.log_path, "a") as logf:
            p = self.popen(cmd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            samples = []
            while True:
                rc = p.poll()
                now, done = time.monotonic(), self.model_bytes()
                samples = [s for s in samples if now - s[0] <= 10] + [(now, done)]
                rate = (done - samples[0][1]) / (now - samples[0][0]) if now > samples[0][0] else 0
                self.write("download", "Downloading Qwen2.5-7B-Instruct…", done=done,
                           total=max(total, done), rate=max(rate, 0))
                if rc is not None:
                    break
                self.sleep(1)
        if rc != 0 or not self.model_ready():
            raise SetupError("the download stopped (no internet, or the Hugging Face Hub didn't answer). "
                             "Press Download again to carry on where it stopped.")

    # -- 3. the connector -----------------------------------------------------------------
    def _unit_state(self, prop):
        return self.sh(["systemctl", "show", "-p", prop, "--value", CONNECTOR_UNIT]).stdout.strip()

    def connector(self):
        if not os.path.exists(CONNECTOR_BIN) or self._unit_state("LoadState") != "loaded":
            if not os.path.exists(CONNECTOR_INSTALL):
                raise SetupError(f"the eIQ AAF Connector isn't on this board ({CONNECTOR_INSTALL} is missing)")
            self.write("connector", "Setting up the eIQ AAF Connector, which runs the model on the Ara240 "
                                    "(about a minute)…")
            r = self.sh(["bash", CONNECTOR_INSTALL], timeout=1800, cwd=CONNECTOR_DIR, stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                raise SetupError("the eIQ AAF Connector's install.sh failed (it needs internet)")
            self.sh(["systemctl", "daemon-reload"])
        if self._unit_state("UnitFileState") != "enabled" or self._unit_state("ActiveState") != "active":
            self.write("connector", "Starting the eIQ AAF Connector…")
            r = self.sh(["systemctl", "enable", "--now", CONNECTOR_UNIT], timeout=240)
            if r.returncode != 0:
                raise SetupError("the eIQ AAF Connector didn't start; see: systemctl status eiq-aaf-connector")

    # -- all of it ------------------------------------------------------------------------
    def main(self):
        try:
            if not self.model_ready():
                self.write("download", "Checking how big the model is…")
                total = self.sizes() or MODEL_BYTES_GUESS
                self.ensure_space(total)
                self.download(total)
            self.connector()
            self.write("done", "The AI model is downloaded and the eIQ AAF Connector is running. "
                               "Loading the model onto the Ara240 now…")
            return 0
        except SetupError as e:
            self.write("failed", str(e)[:1].upper() + str(e)[1:], done=self.st.get("done", 0),
                       total=self.st.get("total", 0))
        except Exception as e:  # noqa: BLE001
            self.write("failed", f"The setup failed: {e}")
        return 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--status"]:
        print(json.dumps(read_status(), indent=1))
        sys.exit(0)
    sys.exit(Setup().main())
