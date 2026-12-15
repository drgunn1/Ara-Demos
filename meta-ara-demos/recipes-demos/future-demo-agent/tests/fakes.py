"""Stand-ins for the board, for tests and previews on a PC: a fake eIQ AAF Connector (OpenAI-style,
streamed), a fake dpkg/systemctl, and a fake ara_demos_update."""
import http.server
import json
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(os.path.dirname(HERE), "files", "app")
DEMOS_D = os.path.join(os.path.dirname(HERE), "files", "demos.d")
sys.path.insert(0, APP)


class FakeConnector:
    """Serves /v1/models/<name> and /v1/chat/completions. Replies are taken from self.replies:
    a str (streamed as text in small chunks) or {"tool": name, "args": {...}} (a native tool call)."""

    def __init__(self, state="ready"):
        self.state = state
        self.replies = []
        self.requests = []
        self.default = "Here you go."
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith("/v1/models/"):
                    if fake.state == "absent":
                        self.send_response(404)
                        self.end_headers()
                        return
                    body = json.dumps({"id": "Qwen2.5-7B-Instruct", "status": {"ready": fake.state == "ready"}})
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body.encode())
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/v1/models":
                    fake.state = "ready"
                    self.send_response(202)
                    self.end_headers()
                    return
                fake.requests.append(req)
                reply = fake.replies.pop(0) if fake.replies else fake.default
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()

                def send(delta):
                    chunk = {"choices": [{"index": 0, "delta": delta}]}
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    self.wfile.flush()
                if isinstance(reply, dict):
                    args = json.dumps(reply.get("args", {}))
                    send({"tool_calls": [{"index": 0, "id": "call_x", "type": "function",
                                          "function": {"name": reply["tool"], "arguments": ""}}]})
                    for i in range(0, len(args), 7):
                        send({"tool_calls": [{"index": 0, "function": {"arguments": args[i:i + 7]}}]})
                else:
                    for i in range(0, len(reply), 5):
                        send({"content": reply[i:i + 5]})
                self.wfile.write(b"data: [DONE]\n\n")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FakeSystem:
    """dpkg-query, systemctl, systemd-run, pgrep, pkill, journalctl as on a board."""

    def __init__(self, installed=None):
        self.installed = installed if installed is not None else {
            "future-beets": "1.0-r3", "future-beets-model": "1.0-r0", "future-beets-videos": "1.0-r0",
            "future-agentic-nms": "1.0-r1", "future-demo-agent": "1.0-r0", "ara-demos-update": "1.0-r0"}
        self.active = set()          # active units
        self.calls = []
        self.die_on_start = set()    # units that exit at once
        self.journal = "Failed to open camera /dev/video3\n"
        self.jobs = set()            # units with a start job still waiting

    def __call__(self, cmd, timeout=15):
        self.calls.append(cmd)
        c = cmd[0]
        if c == "dpkg-query":
            pkgs = [a for a in cmd[3:]]
            out = "".join(f"{p}|install ok installed|{self.installed[p]}\n" for p in pkgs if p in self.installed)
            return (0 if all(p in self.installed for p in pkgs) else 1), out, ""
        if c == "systemctl":
            sub, units = cmd[1], [u for u in cmd[2:] if not u.startswith("-")]
            if sub == "is-active":
                return 0, "\n".join("active" if u in self.active else "inactive" for u in units) + "\n", ""
            if sub == "start":
                self.active.update(u.replace("bacnet-backend", "bacnet-backend") for u in units)
                return 0, "", ""
            if sub == "stop":
                self.active.difference_update(units)
                return 0, "", ""
            if sub == "show":
                return 0, ("1234\n" if units and units[-1] in self.jobs else "\n"), ""
            return 0, "", ""
        if c == "systemd-run":
            unit = next(a.split("=", 1)[1] for a in cmd if a.startswith("--unit=")) + ".service"
            if unit not in self.die_on_start:
                self.active.add(unit)
            return 0, "", ""
        if c == "pgrep":
            return 1, "", ""
        if c == "journalctl":
            return 0, self.journal, ""
        return 0, "", ""


class FakeUpdater:
    def __init__(self, updates=None, error=None):
        self.updates = updates if updates is not None else [
            {"package": "future-beets", "installed": "1.0-r3", "candidate": "1.0-r4", "size": 182000}]
        self.error = error
        self.installed = None

    def check(self, refresh=True):
        return {"updates": [] if self.error else list(self.updates), "error": self.error}

    def notes(self, timeout=10):
        return "2026-12-12  Future Beets: runs on the i.MX95 Neutron NPU too, to compare.\n"

    def _feed_packages(self):
        return {"future-beets": {}, "future-agentic-nms": {}, "future-demo-agent": {}}

    def start_install(self, pkgs):
        self.installed = pkgs

    def status(self):
        return {"state": "done", "lines": ["Unpacking future-beets (1.0-r4)"], "message": "Update installed."}


class FakeWeatherService:
    """Open-Meteo's geocoding and forecast answers (a fetch(url) for weather.Weather)."""

    def __init__(self, offline=False):
        self.offline = offline
        self.urls = []

    def __call__(self, url, timeout=8):
        from weather import WeatherError
        self.urls.append(url)
        if self.offline:
            raise WeatherError("the weather service can't be reached (no network)")
        if "/search?" in url:
            if "name=Atlantis" in url:
                return {}
            return {"results": [
                {"name": "Paris", "admin1": "Ile-de-France", "country": "France", "country_code": "FR",
                 "latitude": 48.85, "longitude": 2.35},
                {"name": "Paris", "admin1": "Texas", "country": "United States", "country_code": "US",
                 "latitude": 33.66, "longitude": -95.56}]} if "name=Paris" in url else {"results": [
                {"name": "Montreal", "admin1": "Quebec", "country": "Canada", "country_code": "CA",
                 "latitude": 45.5, "longitude": -73.57}]}
        return {"current": {"time": "2026-12-15T14:00", "temperature_2m": -6.4, "apparent_temperature": -12.8,
                            "relative_humidity_2m": 71, "weather_code": 73, "wind_speed_10m": 21.0,
                            "precipitation": 0.4, "is_day": 1},
                "daily": {"time": ["2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"],
                          "weather_code": [73, 3, 0, 61], "temperature_2m_max": [-4.0, -2.2, 1.0, 3.5],
                          "temperature_2m_min": [-11.0, -9.5, -8.0, -1.0], "precipitation_sum": [4.2, 0, 0, 6.1],
                          "precipitation_probability_max": [90, 20, 0, 75],
                          "wind_speed_10m_max": [30.0, 18.0, 12.0, 25.0]}}
