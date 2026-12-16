#!/usr/bin/env python3
"""Updates for the Ara240 demos from the signed apt feed in /etc/apt/sources.list.d/ara-demos.sources.

Used by the demo apps (check for updates, start one, follow its progress) and from a shell:

  ara-demos-update check          list demo packages that have a newer version in the feed, and
                                  demos new to this board
  ara-demos-update install        install them (asks first; -y: don't ask)

New demos: a feed package in section "demos" that isn't installed is offered once. After it is
installed it is remembered in /var/lib/ara-demos-update/known-demos, so a demo removed later
(apt-get remove) isn't put back by the next update.
  ara-demos-update status         progress of the last install

An install runs in its own transient systemd unit, not as a child of the app that asked for it:
upgrading a demo package stops the demo's service (the package's prerm), and that would kill an
apt-get started by the demo halfway through. The unit also puts the demo services back the way they
were (enabled at boot or not, running or not) once the packages are in.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

SOURCES = "/etc/apt/sources.list.d/ara-demos.sources"
STATE_DIR = "/run/ara-demos-update"
STATUS = os.path.join(STATE_DIR, "status.json")
LOG = "/var/log/ara-demos-update.log"
KNOWN = "/var/lib/ara-demos-update/known-demos"
DEMO_SECTION = "demos"
UNIT = "ara-demos-update"
APT_ENV = dict(os.environ, DEBIAN_FRONTEND="noninteractive", LC_ALL="C")


def feed_url():
    """The feed's base URL (from its .sources file), ending in '/'; None without a feed."""
    try:
        with open(SOURCES) as f:
            for line in f:
                m = re.match(r"\s*URIs:\s*(\S+)", line)
                if m:
                    return m.group(1).rstrip("/") + "/"
    except OSError:
        pass
    return None


def _apt_opts(parts_dir):
    # Only the demo feed: a board with more apt sources doesn't refresh or upgrade those here.
    # Check-Date: demo boards often have a wrong clock (no network time at a show), and apt would
    # reject the feed as "not valid yet"; the signature still proves where it came from.
    return ["-o", "Dir::Etc::SourceList=/dev/null", "-o", f"Dir::Etc::SourceParts={parts_dir}",
            "-o", "APT::Get::List-Cleanup=0", "-o", "Acquire::Check-Date=false"]


class _OnlyFeed:
    """A temporary sources.list.d holding just the demo feed."""

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="ara-demos-apt-")
        os.symlink(SOURCES, os.path.join(self.dir, "ara-demos.sources"))
        return self.dir

    def __exit__(self, *_):
        shutil.rmtree(self.dir, ignore_errors=True)


def _feed_packages():
    """{package: {"Version", "Size", ...}} from the feed's index as apt last downloaded it."""
    if not feed_url():
        return {}
    with _OnlyFeed() as parts:
        r = subprocess.run(["apt-get", "indextargets", "--format", "$(FILENAME)", "Created-By: Packages"]
                           + _apt_opts(parts), capture_output=True, text=True, env=APT_ENV)
    pkgs = {}
    for path in r.stdout.split():
        if not os.path.exists(path):
            continue
        with open(path, errors="replace") as f:
            for block in f.read().split("\n\n"):
                fields = dict(m.groups() for m in re.finditer(r"^([\w-]+):\s*(.*)$", block, re.M))
                if "Package" in fields:
                    p = pkgs.get(fields["Package"])
                    if p is None or _newer(fields.get("Version", ""), p.get("Version", "")):
                        pkgs[fields["Package"]] = fields
    return pkgs


def _newer(a, b):
    return subprocess.run(["dpkg", "--compare-versions", a, "gt", b]).returncode == 0


def installed_version(pkg):
    r = subprocess.run(["dpkg-query", "-W", "-f", "${Status}|${Version}", pkg],
                       capture_output=True, text=True)
    status, _, ver = r.stdout.partition("|")
    return ver if r.returncode == 0 and status.endswith(" installed") else None


def _known():
    try:
        with open(KNOWN) as f:
            return set(f.read().split())
    except OSError:
        return set()


def _remember(packages):
    """Add the demo packages that are now installed to KNOWN."""
    feed = _feed_packages()
    demos = {p for p, f in feed.items() if f.get("Section") == DEMO_SECTION and installed_version(p)}
    names = _known() | demos | {p for p in packages if p in demos}
    os.makedirs(os.path.dirname(KNOWN), exist_ok=True)
    tmp = KNOWN + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(sorted(names)) + "\n")
    os.replace(tmp, KNOWN)


def notes(timeout=10):
    """The feed's NEWS file (release notes, newest first), or None."""
    url = feed_url()
    if not url:
        return None
    try:
        with urllib.request.urlopen(url + "NEWS", timeout=timeout) as r:
            return r.read(64 * 1024).decode("utf-8", "replace")
    except Exception:
        return None


def check(refresh=True, timeout=180):
    """Look for newer versions of installed demo packages, and for demos new to this board.

    Returns {"updates": [{"package", "installed", "candidate", "size"}], "error": str or None}.
    A new demo has "installed": "not installed" and "new": True.
    refresh=False uses the index from the last check instead of downloading it."""
    if not feed_url():
        return {"updates": [], "error": f"no update feed ({SOURCES} is missing)"}
    if refresh:
        with _OnlyFeed() as parts:
            try:
                r = subprocess.run(["apt-get", "update", "-q"] + _apt_opts(parts), capture_output=True,
                                   text=True, timeout=timeout, env=APT_ENV)
            except subprocess.TimeoutExpired:
                return {"updates": [], "error": "the update server did not answer"}
        if r.returncode != 0 or re.search(r"^(E|W): ", r.stdout + r.stderr, re.M):
            msg = [ln for ln in (r.stdout + r.stderr).splitlines() if ln.startswith(("E:", "W:"))]
            return {"updates": [], "error": "\n".join(msg[-3:]) or "apt-get update failed"}
    ups, known = [], _known()
    for pkg, f in sorted(_feed_packages().items()):
        have = installed_version(pkg)
        if have and _newer(f["Version"], have):
            ups.append({"package": pkg, "installed": have, "candidate": f["Version"],
                        "size": int(f.get("Size", 0))})
        elif not have and f.get("Section") == DEMO_SECTION and pkg not in known:
            ups.append({"package": pkg, "installed": "not installed", "candidate": f["Version"],
                        "size": int(f.get("Size", 0)), "new": True})
    return {"updates": ups, "error": None}


# ---------------------------------------------------------------- install
def _write_status(**st):
    os.makedirs(STATE_DIR, exist_ok=True)
    st["time"] = time.time()
    tmp = STATUS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATUS)


def status():
    """Progress of the last install: {"state": "running"|"done"|"failed", "packages", "lines",
    "message"}, or None if there hasn't been one since boot."""
    try:
        with open(STATUS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def running():
    st = status()
    return bool(st and st.get("state") == "running")


def start_install(packages):
    """Start installing packages in the background (own systemd unit) and return at once.
    Follow it with status()."""
    if not packages:
        raise ValueError("nothing to install")
    if running():
        raise RuntimeError("an update is already being installed")
    _write_status(state="running", packages=list(packages), lines=["Starting..."], message="")
    cmd = [sys.executable, os.path.abspath(__file__), "_worker"] + list(packages)
    if shutil.which("systemd-run") and os.path.isdir("/run/systemd/system"):
        unit = f"{UNIT}-{int(time.time())}"
        r = subprocess.run(["systemd-run", f"--unit={unit}", "--collect", "--quiet",
                            "--description=Ara demos update"] + cmd, capture_output=True, text=True)
        if r.returncode != 0:
            _write_status(state="failed", packages=list(packages), lines=[], message=r.stderr.strip())
            raise RuntimeError(r.stderr.strip() or "systemd-run failed")
    else:  # no systemd: at least out of the caller's session
        subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _services_of(packages):
    units = []
    for pkg in packages:
        r = subprocess.run(["dpkg-query", "-L", pkg], capture_output=True, text=True)
        units += [os.path.basename(p) for p in r.stdout.split()
                  if re.search(r"/systemd/system/[^/]+\.service$", p)]
    return sorted(set(units))


def _unit_state(unit):
    q = lambda *a: subprocess.run(["systemctl", *a, unit], capture_output=True, text=True).stdout.strip()
    return {"enabled": q("is-enabled") == "enabled", "active": q("is-active") == "active"}


def _worker(packages):
    lines = []

    def say(text):
        lines.append(text)
        del lines[:-200]
        _write_status(state="running", packages=packages, lines=lines, message="")

    log = open(LOG, "a")
    log.write(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} install {' '.join(packages)}\n")
    services = _services_of(packages) if shutil.which("systemctl") else []
    before = {u: _unit_state(u) for u in services}
    rc = 1
    try:
        with _OnlyFeed() as parts:
            # not --only-upgrade: the list can hold demos new to this board (see check())
            cmd = ["apt-get", "install", "-y", "-q", "-o", "Dpkg::Options::=--force-confold",
                   "-o", "Dpkg::Use-Pty=0"] + _apt_opts(parts) + list(packages)
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=APT_ENV)
            for line in p.stdout:
                log.write(line)
                line = line.rstrip()
                if line and not re.match(r"tar: .*time stamp .* in the future", line):  # wrong clock: noise
                    say(line)
            rc = p.wait()
    except Exception as e:  # noqa: BLE001
        say(f"error: {e}")
    # packages' maintainer scripts stop the demo service and may change whether it starts at boot
    for u, was in before.items():
        now = _unit_state(u)
        if was["enabled"] != now["enabled"]:
            subprocess.run(["systemctl", "enable" if was["enabled"] else "disable", u], capture_output=True)
        if was["active"]:
            subprocess.run(["systemctl", "restart", u], capture_output=True)
            say(f"restarted {u}")
    ok = rc == 0
    if ok:
        try:
            _remember(packages)
        except Exception as e:  # noqa: BLE001 - only means a removed demo may be offered again
            log.write(f"could not update {KNOWN}: {e}\n")
    msg = "Update installed." if ok else f"apt-get failed (exit {rc}); see {LOG}"
    log.write(msg + "\n")
    log.close()
    _write_status(state="done" if ok else "failed", packages=packages, lines=lines, message=msg)
    return 0 if ok else 1


# ---------------------------------------------------------------- command line
def _size(n):
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{n / 1e3:.0f} kB"


def main(argv):
    if len(argv) >= 1 and argv[0] == "_worker":
        return _worker(argv[1:])
    cmd = argv[0] if argv else "check"
    if cmd in ("check", "install"):
        res = check()
        if res["error"]:
            print(f"error: {res['error']}", file=sys.stderr)
            return 2
        ups = res["updates"]
        if not ups:
            print("The demos are up to date.")
            return 0
        for u in ups:
            if u.get("new"):
                print(f"  {u['package']}: new demo {u['candidate']} ({_size(u['size'])})")
            else:
                print(f"  {u['package']}: {u['installed']} -> {u['candidate']} ({_size(u['size'])})")
        if cmd == "check":
            return 0
        if "-y" not in argv and input("Install now? [y/N] ").strip().lower() not in ("y", "yes"):
            return 0
        start_install([u["package"] for u in ups])
        seen = 0
        while True:
            time.sleep(0.5)
            st = status() or {}
            for line in st.get("lines", [])[seen:]:
                print(line)
            seen = len(st.get("lines", []))
            if st.get("state") in ("done", "failed"):
                print(st.get("message", ""))
                return 0 if st["state"] == "done" else 1
    if cmd == "status":
        st = status()
        print(json.dumps(st, indent=1) if st else "no update since boot")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
