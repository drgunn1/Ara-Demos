"""The Ara240 demos the agent knows about, and what it can do with them.

Each demo is described by a JSON manifest in one of DEMO_DIRS (a later folder overrides an
earlier one with the same "id"). The agent package ships manifests for every demo of
meta-ara-demos in /usr/share/ara-demos/demos.d; to add a demo, add a manifest there (in the
layer: recipes-demos/future-demo-agent/files/demos.d) or drop one in /etc/ara-demos/demos.d.

Manifest fields (all but id and title optional):
  id               short name the agent and the model use, e.g. "future-beets"
  title, summary   shown in lists; details: longer text for "tell me about ..."
  aliases          words that name the demo in a question ("beets", "weeds", ...)
  main_package     package whose version is the demo's version (default: id)
  packages         all packages of the demo (for update checks)
  kind             "gui": a window on the Weston display, started by the agent itself
                   (command + args, in a transient systemd unit demo-agent-<id>.service)
                   "web" / "service": started with its systemd service; "web" also has a url
  command, environment, default_args, options
                   gui demos: the command, its environment, argument groups used unless an
                   option sets the same flag, and named options ({"windowed": ["--windowed"]})
  run_buttons      [[label, option], ...]: more start buttons on the demo's tile, one per named option;
                   run_buttons_title is the text before them
  service          the demo's own systemd unit (started for web/service demos; for gui demos
                   only looked at, to know whether the demo is already running)
  stop_also        more units to stop with the demo
  process_match    pgrep -f pattern of the demo's process (when started from a shell)
  url              web demos: e.g. "http://{ip}:8080" ({ip} = this board's address)
  installed_paths  files that show the demo is installed without its package (e.g. a git checkout);
                   its version is then "git <commit>" if the folder is a git checkout, else "local"
  requires_files   [{"path", "hint"}]: files that must be there before it can start
  conflicts        ids of demos to stop before this one starts
  uses_model       true: it sends requests to the eIQ AAF Connector too (the agent doesn't
                   send background ones while it runs)
  needs_ara        true: it can't run without an Ara240 module, so it isn't started on a board without one
  ara_options      options that need the Ara240 (refused without one)
  summary_no_ara   the summary shown on a board without an Ara240
  hidden           true: not offered as a demo (the agent itself), still checked for updates
  controller       "bluetooth": a game played with a game controller; before starting it the agent
                   offers to bring up Bluetooth and pair a wireless controller (agent.py)
  order            sort key in lists
  load_seconds     about how long the demo takes to load (for the progress bar; default 10 for
                   gui demos, 45 for web ones)
  load_steps       [[seconds, "what it is doing"], ...]: the status text under the progress bar
  ready_log        gui demos: a regex; the demo is loaded when a line of its log matches it
  ready_url        web demos: the demo is loaded when this answers (default: url, on 127.0.0.1)
"""
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DEMO_DIRS = [d for d in os.environ.get("AGENT_DEMO_DIRS", "").split(":") if d] or [
    os.path.join(os.path.dirname(APP_DIR), "demos.d"),   # running from the layer's source tree
    "/usr/share/ara-demos/demos.d",            # shipped with the agent package
    "/etc/ara-demos/demos.d",                  # local additions
]
UNIT_PREFIX = "demo-agent-"
NEEDS_ARA = "needs Ara240"     # state of a demo that can't run on this board

try:  # package ara-demos-update: the signed apt feed the demos update from
    import ara_demos_update as updater
except ImportError:
    updater = None


def _default_runner(cmd, timeout=15):
    """Run a command: (returncode, stdout, stderr); 127 if it doesn't exist."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"{cmd[0]}: timed out"


def board_ip():
    """This board's IPv4 address on the network (for web demos' URLs)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))   # no packet is sent; picks the outgoing interface
            ip = s.getsockname()[0]
        finally:
            s.close()
        if not ip.startswith("127."):
            return ip
    except OSError:
        pass
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=3).stdout.split()
        return out[0] if out else "<board-ip>"
    except (OSError, subprocess.TimeoutExpired):
        return "<board-ip>"


class Registry:
    def __init__(self, dirs=None, runner=None, updater_module=updater, ara=True):
        self.dirs = dirs or DEMO_DIRS
        self.ara = ara          # False: no Ara240 module on this board (ara.py)
        self.run_cmd = runner or _default_runner
        self.updater = updater_module
        self.demos = {}
        self.reload()

    # ------------------------------------------------------------ manifests
    def reload(self):
        demos = {}
        for d in self.dirs:
            for path in sorted(glob.glob(os.path.join(d, "*.json"))):
                try:
                    with open(path) as f:
                        m = json.load(f)
                    if not m.get("id") or not m.get("title"):
                        raise ValueError("needs id and title")
                except (OSError, ValueError) as e:
                    print(f"[registry] skipping {path}: {e}", file=sys.stderr)
                    continue
                m.setdefault("main_package", m["id"])
                m.setdefault("packages", [m["main_package"]])
                m.setdefault("kind", "gui")
                m.setdefault("aliases", [])
                m.setdefault("options", {})
                m.setdefault("order", 50)
                if not self.ara:
                    s = m.get("summary", "")
                    m["summary"] = m.get("summary_no_ara") or (
                        s + " (The part on the Ara240 is off without the module.)"
                        if "Ara240" in s and not m.get("needs_ara") else s)
                demos[m["id"]] = m
        self.demos = dict(sorted(demos.items(), key=lambda kv: (kv[1]["order"], kv[0])))

    def visible(self):
        return [m for m in self.demos.values() if not m.get("hidden")]

    def find(self, name):
        """The demo a name refers to (id, title or alias, any case); None if none or unclear."""
        if not name:
            return None
        key = re.sub(r"[^a-z0-9]+", " ", str(name).lower()).strip()
        if not key:
            return None
        for m in self.demos.values():
            if key in (m["id"].replace("-", " "), re.sub(r"[^a-z0-9]+", " ", m["title"].lower()).strip()):
                return m
        hits = [m for m in self.demos.values()
                if any(re.search(rf"\b{re.escape(a.lower())}\b", key) for a in m["aliases"])
                or re.search(rf"\b{re.escape(key)}\b", m["title"].lower())]
        visible = [m for m in hits if not m.get("hidden")]
        hits = visible or hits
        return hits[0] if len(hits) == 1 else None

    def find_in_text(self, text):
        """Demos named anywhere in a sentence, best first."""
        low = " " + re.sub(r"[^a-z0-9]+", " ", text.lower()) + " "
        scored = []
        for m in self.demos.values():
            words = [m["id"].replace("-", " "), m["title"].lower()] + [a.lower() for a in m["aliases"]]
            score = max((len(w) for w in words
                         if re.search(rf"\b{re.escape(re.sub(r'[^a-z0-9]+', ' ', w).strip())}\b", low)),
                        default=0)
            if score:
                scored.append((score, m))
        scored.sort(key=lambda s: -s[0])
        return [m for _, m in scored]

    # ------------------------------------------------------------ state
    def installed_versions(self, packages):
        """{package: version} of the installed ones."""
        if not packages:
            return {}
        rc, out, _ = self.run_cmd(["dpkg-query", "-W", "-f", "${Package}|${Status}|${Version}\\n"]
                                  + sorted(set(packages)))
        vers = {}
        for line in out.splitlines():
            parts = line.split("|")
            if len(parts) == 3 and parts[1].endswith(" installed"):
                vers[parts[0]] = parts[2]
        return vers

    def version(self, m, vers=None):
        """The demo's installed version: its package's, or for a demo installed by hand (files in
        installed_paths, no package) "git <commit>" / "local"; None if it isn't installed."""
        vers = self.installed_versions([m["main_package"]]) if vers is None else vers
        if m["main_package"] in vers:
            return vers[m["main_package"]]
        for p in m.get("installed_paths", []):
            if os.path.exists(p):
                return self._git_version(p) or "local"
        return None

    @staticmethod
    def _git_version(path):
        d = path if os.path.isdir(path) else os.path.dirname(path)
        while d and d != "/":
            head = os.path.join(d, ".git", "HEAD")
            if os.path.isfile(head):
                try:
                    with open(head) as f:
                        ref = f.read().strip()
                    if ref.startswith("ref: "):
                        with open(os.path.join(d, ".git", ref[5:])) as f:
                            ref = f.read().strip()
                    return f"git {ref[:7]}"
                except OSError:
                    return "git"
            d = os.path.dirname(d)
        return None

    def _units(self, m):
        units = []
        if m["kind"] == "gui":
            units.append(f"{UNIT_PREFIX}{m['id']}.service")
        if m.get("service"):
            units.append(m["service"])
        return units

    def run_state(self, m):
        """"running", "starting", "failed" or "stopped"."""
        units = self._units(m)
        states = []
        if units:
            rc, out, _ = self.run_cmd(["systemctl", "is-active"] + units, timeout=5)
            if rc != 127:
                states = out.split()
        if "active" in states:
            return "running"
        if "activating" in states or "reloading" in states:
            return "starting"
        if m.get("process_match"):
            rc, _, _ = self.run_cmd(["pgrep", "-f", m["process_match"]], timeout=5)
            if rc == 0:
                return "running"
        # a failed start of the demo's own service is worth telling (not our transient unit:
        # that one is collected and simply gone)
        if m.get("service") and len(states) == len(units) and states[-1] == "failed":
            return "failed"
        return "stopped"

    def model_users(self):
        """Titles of the running demos that use the AI model too (manifest "uses_model": true)."""
        return [m["title"] for m in self.demos.values()
                if m.get("uses_model") and self.run_state(m) in ("running", "starting")]

    def url(self, m):
        return m["url"].replace("{ip}", board_ip()) if m.get("url") else None

    def states(self, include_hidden=False):
        """[{id, title, summary, installed (version or None), state, url}] for every demo."""
        demos = list(self.demos.values()) if include_hidden else self.visible()
        vers = self.installed_versions([m["main_package"] for m in demos])
        out = []
        for m in demos:
            v = self.version(m, vers)
            state = self.run_state(m) if v else "not installed"
            if v and self.blocked(m) and state not in ("running", "starting"):
                state = NEEDS_ARA
            out.append({"id": m["id"], "title": m["title"], "summary": m.get("summary", ""),
                        "kind": m["kind"], "installed": v,
                        "state": state,
                        "url": self.url(m) if v else None,
                        "options": sorted(m["options"])})
        return out

    def missing_requirements(self, m):
        return [r for r in m.get("requires_files", []) if not os.path.exists(r["path"])]

    def blocked(self, m):
        """It needs an Ara240 and this board has none."""
        return bool(m.get("needs_ara")) and not self.ara

    # ------------------------------------------------------------ start / stop
    def _args(self, m, options):
        """The demo's command line for these options (unknown options are an error)."""
        opt_args = []
        for o in options or []:
            key = str(o).lower().strip().lstrip("-")
            if key not in m["options"]:
                raise ValueError(f"{m['title']} has no option '{o}'"
                                 + (f" (it has: {', '.join(sorted(m['options']))})" if m["options"] else ""))
            opt_args += m["options"][key]
        flags = {a for a in opt_args if a.startswith("-")}
        args = []
        for group in m.get("default_args", []):
            if not group or group[0] not in flags:
                args += group
        return list(m["command"]) + args + opt_args

    def start(self, demo_id, options=None):
        """Start a demo. Returns {"ok", "state", "message", "url"}."""
        m = self.demos.get(demo_id) or self.find(demo_id)
        if not m or m.get("hidden"):
            return {"ok": False, "state": "unknown", "message": f"There is no demo called '{demo_id}'."}
        title = m["title"]
        if not self.version(m):
            return {"ok": False, "state": "not installed",
                    "message": f"{title} is not installed on this board "
                               f"(package {m['main_package']}).", "id": m["id"]}
        wants = [o for o in options or [] if str(o).lower().strip().lstrip("-") in m.get("ara_options", [])]
        if self.blocked(m) or (wants and not self.ara):
            return {"ok": False, "state": NEEDS_ARA, "id": m["id"],
                    "message": f"{title} needs an NXP Ara240 module{' for that' if wants else ''}, "
                               "and this board doesn't have one."}
        missing = self.missing_requirements(m)
        if missing:
            return {"ok": False, "state": "not ready", "id": m["id"],
                    "message": f"{title} can't start yet: {missing[0]['path']} is missing. "
                               f"{missing[0].get('hint', '')}".strip()}
        try:
            argv = self._args(m, options) if m["kind"] == "gui" else None
        except ValueError as e:
            return {"ok": False, "state": "stopped", "message": str(e), "id": m["id"]}
        state = self.run_state(m)
        if state in ("running", "starting"):
            if not options:
                return {"ok": True, "state": state, "id": m["id"], "url": self.url(m),
                        "message": f"{title} is already {state}."}
            self.stop(m["id"])        # restart it with the options asked for
        stopped = []
        for other in m.get("conflicts", []):
            o = self.demos.get(other)
            if o and self.run_state(o) in ("running", "starting"):
                self.stop(other)
                stopped.append(o["title"])
        note = f" (stopped {', '.join(stopped)} first)" if stopped else ""

        t0 = time.time()
        if m["kind"] == "gui":
            unit = f"{UNIT_PREFIX}{m['id']}"
            if shutil.which("systemd-run") and os.path.isdir("/run/systemd/system"):
                env = [f"--setenv={k}={v}" for k, v in m.get("environment", {}).items()]
                self.run_cmd(["systemctl", "reset-failed", f"{unit}.service"], timeout=5)
                rc, _, err = self.run_cmd(["systemd-run", f"--unit={unit}", "--collect", "--quiet",
                                           f"--description={title} (started by the demo agent)"]
                                          + env + argv, timeout=15)
                if rc != 0:
                    return {"ok": False, "state": "stopped", "id": m["id"],
                            "message": f"Could not start {title}: {err.strip() or 'systemd-run failed'}"}
            else:   # no systemd (a development PC): a plain background process
                try:
                    subprocess.Popen(argv, start_new_session=True, env=dict(os.environ, **m.get("environment", {})),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
                except OSError as e:
                    return {"ok": False, "state": "stopped", "id": m["id"],
                            "message": f"Could not start {title}: {e}"}
            # a demo that dies at once (missing camera, display...) should be reported now
            time.sleep(float(os.environ.get("AGENT_START_CHECK_S", "2")))
            if self.run_state(m) not in ("running", "starting"):
                rc, log, _ = self.run_cmd(["journalctl", "-u", f"{unit}.service", "-n", "4", "--no-pager",
                                           "-o", "cat"], timeout=5)
                tail = " ".join(log.split())[-300:] if rc == 0 else ""
                return {"ok": False, "state": "stopped", "id": m["id"],
                        "message": f"{title} stopped right after starting." + (f" Last log: {tail}" if tail else "")}
            how = f" with {', '.join(options)}" if options else ""
            return {"ok": True, "state": "running", "id": m["id"], "url": None, "started_at": t0,
                    "message": f"{title} is starting on the display{how}{note}."}

        if not m.get("service"):
            return {"ok": False, "state": "stopped", "id": m["id"],
                    "message": f"{title} has no service to start."}
        # --no-block: a service may wait minutes in ExecStartPre (e.g. for the LLM to load)
        rc, _, err = self.run_cmd(["systemctl", "start", "--no-block", m["service"]], timeout=15)
        if rc != 0:
            return {"ok": False, "state": "stopped", "id": m["id"],
                    "message": f"Could not start {title}: {err.strip() or 'systemctl failed'}"}
        url = self.url(m)
        msg = f"{title} is starting{note}."
        if url:
            msg += f" Open {url} in a browser once it is up (it can take a minute or two)."
        return {"ok": True, "state": "starting", "id": m["id"], "url": url, "message": msg, "started_at": t0}

    # ------------------------------------------------------------ loading progress
    def load_seconds(self, m):
        return float(m.get("load_seconds") or (45 if m["kind"] in ("web", "service") else 10))

    def load_step(self, m, elapsed):
        """The status text for this moment of the demo's loading."""
        text = f"Starting {m.get('short_title', m['title'])}…"
        for at, step in m.get("load_steps", []):
            if elapsed >= at:
                text = step
        return text

    def _ready_url(self, m):
        if m.get("ready_url"):
            return m["ready_url"]
        return m["url"].replace("{ip}", "127.0.0.1") if m.get("url") else None

    @staticmethod
    def _http_up(url, timeout=2):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.status < 500
        except urllib.error.HTTPError as e:
            return e.code < 500        # it answers: up (a 404 on / is still a server)
        except (OSError, ValueError):
            return False

    def load_check(self, m, started_at):
        """How a demo started at started_at (time.time()) is loading:
        ("loading" | "ready" | "failed", message)."""
        elapsed = time.time() - started_at
        state = self.run_state(m)
        if state == "stopped" and m.get("service") and m["kind"] != "gui":
            # its start job may still wait for the units it comes after (e.g. bacnet-mcp)
            rc, job, _ = self.run_cmd(["systemctl", "show", "--property=Job", "--value", m["service"]], timeout=5)
            if rc == 0 and job.strip():
                return "loading", self.load_step(m, elapsed)
        if state in ("stopped", "failed"):
            unit = f"{UNIT_PREFIX}{m['id']}.service" if m["kind"] == "gui" else m.get("service", "")
            rc, log, _ = self.run_cmd(["journalctl", "-u", unit, "-n", "3", "--no-pager", "-o", "cat",
                                       f"--since=@{int(started_at)}"], timeout=5)
            tail = " ".join(log.split())[-300:] if rc == 0 else ""
            return "failed", f"{m['title']} stopped while loading." + (f" Last log: {tail}" if tail else "")
        url = self._ready_url(m) if m["kind"] in ("web", "service") else None
        if url:
            return ("ready", "The dashboard is up.") if state == "running" and self._http_up(url) else \
                ("loading", self.load_step(m, elapsed))
        if m["kind"] == "gui" and m.get("ready_log"):
            rc, log, _ = self.run_cmd(["journalctl", "-u", f"{UNIT_PREFIX}{m['id']}.service", "--no-pager",
                                       "-o", "cat", f"--since=@{int(started_at)}"], timeout=5)
            if rc == 0 and re.search(m["ready_log"], log, re.M):
                return "ready", f"{m['title']} is on the display."
            if rc == 0 and elapsed < 3 * self.load_seconds(m):
                return "loading", self.load_step(m, elapsed)
        # nothing to watch: loaded once it has run for its usual load time
        if state == "running" and elapsed >= self.load_seconds(m):
            return "ready", f"{m['title']} is running."
        return "loading", self.load_step(m, elapsed)

    def stop(self, demo_id):
        m = self.demos.get(demo_id) or self.find(demo_id)
        if not m or m.get("hidden"):
            return {"ok": False, "state": "unknown", "message": f"There is no demo called '{demo_id}'."}
        if self.run_state(m) in ("stopped", "failed"):
            return {"ok": True, "state": "stopped", "id": m["id"], "message": f"{m['title']} is not running."}
        units = self._units(m) + list(m.get("stop_also", []))
        self.run_cmd(["systemctl", "stop"] + units, timeout=30)
        if m.get("process_match") and self.run_cmd(["pgrep", "-f", m["process_match"]], timeout=5)[0] == 0:
            self.run_cmd(["pkill", "-f", m["process_match"]], timeout=5)
            time.sleep(1)
        state = self.run_state(m)
        ok = state in ("stopped", "failed")
        return {"ok": ok, "state": state, "id": m["id"],
                "message": f"{m['title']} stopped." if ok else f"{m['title']} is still {state}."}

    # ------------------------------------------------------------ updates
    def package_owner(self, pkg):
        for m in self.demos.values():
            if pkg in m["packages"]:
                return m
        return None

    def check_updates(self, refresh=True):
        """{"updates": [{package, installed, candidate, size, demo}], "error", "news",
        "installed": {demo title: version}, "not_installed": [demo titles in the feed]}"""
        all_pkgs = [p for m in self.demos.values() for p in m["packages"]]
        vers = self.installed_versions(all_pkgs)
        installed = {m["title"]: v for m in self.demos.values() if (v := self.version(m, vers))}
        if not self.updater:
            return {"updates": [], "installed": installed, "not_installed": [], "news": None,
                    "error": "the ara-demos-update package is not installed, so there is no update feed"}
        res = self.updater.check(refresh=refresh)
        ups = []
        for u in res.get("updates", []):
            owner = self.package_owner(u["package"])
            ups.append(dict(u, demo=owner["title"] if owner else u["package"]))
        not_installed = []
        feed = getattr(self.updater, "_feed_packages", None)
        if feed and not res.get("error"):
            try:
                in_feed = feed()
                not_installed = [m["title"] for m in self.visible()
                                 if m["main_package"] in in_feed and not self.version(m, vers)]
            except Exception:  # noqa: BLE001 - only extra information
                pass
        news = None
        if ups:
            try:
                news = self.updater.notes(timeout=8)
            except Exception:  # noqa: BLE001
                news = None
        return {"updates": ups, "error": res.get("error"), "installed": installed,
                "not_installed": not_installed, "news": news}

    def install_updates(self, packages):
        """Start installing in the background (see ara_demos_update.start_install)."""
        if not self.updater:
            raise RuntimeError("the ara-demos-update package is not installed")
        self.updater.start_install(packages)

    def install_status(self):
        return self.updater.status() if self.updater else None
