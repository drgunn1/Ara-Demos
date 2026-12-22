"""Stand-ins for the board and the internet, for tests and previews on a PC: a fake eIQ AAF Connector
(OpenAI-style, streamed) and a fake Open-Meteo (forecast + geocoding)."""
import datetime as dt
import http.server
import json
import os
import sys
import threading
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(os.path.dirname(HERE), "files", "app")
sys.path.insert(0, APP)

# 2026-12-15 14:30 UTC
NOW = dt.datetime(2026, 12, 15, 14, 30).replace(tzinfo=dt.timezone.utc).timestamp()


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
                if self.path.startswith("/v1/models/") and fake.state != "absent":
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


class FakeOpenMeteo:
    """A fetch(url) for snow.SnowData. Hourly snowfall is 1 cm an hour for the last `storm` hours at
    each place, where storm comes from self.storms by latitude (default: 0), so tests choose who
    got snow. Geocoding knows a few places."""

    def __init__(self, storms=None, offline=False, now=NOW, lifts=None, statuslive=None, later=None):
        self.storms = storms or {}      # {round(lat, 3): hours of 1 cm/h snow before now}
        # forecast storms: {round(lat, 3): (from hour, to hour, cm an hour)}, hours from now
        self.later = later or {}
        # LiftRadar's index: {resort name: (status, lifts open, lifts total, hours ago)}
        self.lifts = lifts or {}
        # status.live: {resort name: (lifts open, lifts total)}; 0 open: on the list, not open
        self.statuslive = statuslive or {}
        self.now = now
        self.offline = offline
        self.urls = []
        self.now_h = dt.datetime.fromtimestamp(now, dt.timezone.utc).replace(tzinfo=None, minute=0,
                                                                               second=0, microsecond=0)

    def __call__(self, url, timeout=20):
        from snow import SnowError
        self.urls.append(url)
        if self.offline:
            raise SnowError("the snow data service can't be reached (no network)")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        if "liftradar" in url:
            return self._liftradar()
        if "status.live" in url:
            return self._statuslive(url)
        if "/search" in url:
            return self._geocode(q["name"])
        lats = [float(x) for x in q["latitude"].split(",")]
        lons = [float(x) for x in q["longitude"].split(",")]
        elevs = [float(x) for x in q.get("elevation", "").split(",") if x] or [1000.0] * len(lats)
        past, days = int(q.get("past_days", 0)), int(q.get("forecast_days", 3))
        out = [self._place(la, lo, el, past, days) for la, lo, el in zip(lats, lons, elevs)]
        return out if len(out) > 1 else out[0]

    def _place(self, lat, lon, elev, past, days):
        storm = self.storms.get(round(lat, 3), 0)
        start = self.now_h.replace(hour=0) - dt.timedelta(days=past)
        hours = [start + dt.timedelta(hours=i) for i in range((past + days) * 24)]
        snow = [1.0 if 0 <= (self.now_h - t).total_seconds() / 3600 < storm else 0.0 for t in hours]
        # forecast: 0.5 cm an hour for the next 10 hours where it snowed
        snow = [0.5 if storm and 0 < (t - self.now_h).total_seconds() / 3600 <= 10 else s
                for s, t in zip(snow, hours)]
        if round(lat, 3) in self.later:
            a, b, rate = self.later[round(lat, 3)]
            snow = [s + rate if a < (t - self.now_h).total_seconds() / 3600 <= b else s for s, t in zip(snow, hours)]
        cold = -2.0 - elev / 400
        d = {"latitude": lat, "longitude": lon, "elevation": elev, "utc_offset_seconds": 0,
             "current": {"time": self.now_h.strftime("%Y-%m-%dT%H:%M"), "temperature_2m": round(cold, 1),
                         "weather_code": 73 if storm else 1, "wind_speed_10m": 12.0, "wind_gusts_10m": 30.0},
             "hourly": {"time": [t.strftime("%Y-%m-%dT%H:%M") for t in hours], "snowfall": snow,
                        "snow_depth": [0.8 + storm / 100] * len(hours),
                        "freezing_level_height": [1500.0] * len(hours)}}
        dates = sorted({t.date() for t in hours})
        d["daily"] = {"time": [x.isoformat() for x in dates],
                      "weather_code": [73 if storm else 3] * len(dates),
                      "temperature_2m_max": [cold + 4] * len(dates), "temperature_2m_min": [cold - 4] * len(dates),
                      "snowfall_sum": [round(sum(s for s, t in zip(snow, hours) if t.date() == x), 1) for x in dates],
                      "wind_speed_10m_max": [25.0] * len(dates)}
        return d

    @staticmethod
    def _geocode(name):
        places = {
            "mont garceau": [{"name": "Mont Garceau", "feature_code": "MT", "admin1": "Quebec", "country": "Canada",
                              "latitude": 46.339, "longitude": -74.2, "elevation": 661.0}],
            "garceau": [{"name": "Garceau", "feature_code": "PPL", "admin1": "Quebec", "country": "Canada",
                         "latitude": 46.3, "longitude": -74.1, "elevation": 300.0}],
            "bexhill": [{"name": "Bexhill", "feature_code": "PPL", "admin1": "England", "country": "United Kingdom",
                        "latitude": 50.84, "longitude": 0.47, "elevation": 10.0}],
        }
        return {"results": places[name.lower()]} if name.lower() in places else {}


def _resort(name):
    from snow import load_resorts
    return next(r for r in load_resorts() if r["name"] == name)


def _iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()


def _liftradar(self):
    out = []
    for name, (status, n_open, total, hours) in self.lifts.items():
        r = _resort(name)
        country, rid = (r.get("liftradar") or "xx/" + r["id"].replace(" ", "-")).split("/")
        out.append({"id": rid, "country": country, "name": r["name"], "aliases": [],
                    "location": {"lat": r["lat"] + 0.01, "lon": r["lon"]}, "status": status,
                    "checked_at": _iso(self.now - hours * 3600), "lifts": {"open": n_open, "total": total},
                    "source_details": {"conditions": [{"url": "https://www.example-resort.test/lifts",
                                                       "attribution_required": True}]}})
    return {"generated_at": _iso(self.now), "resorts": out}


def _statuslive(self, url):
    rs = {name: _resort(name) for name in self.statuslive}
    ids = {name: r["id"].replace(" ", "-") for name, r in rs.items()}
    if url.endswith("/ski/resorts"):
        return {"resorts": [{"id": ids[n], "name": n, "location": {"lat": r["lat"], "lon": r["lon"]}}
                            for n, r in rs.items()]}
    if url.endswith("/ski/open"):
        return {"resorts": [{"id": ids[n], "name": n, "lifts_open": o, "lifts_total": t, "as_of": _iso(self.now - 600)}
                            for n, (o, t) in self.statuslive.items() if o]}
    rid = url.rsplit("/", 1)[-1]
    n = next(n for n in ids if ids[n] == rid)
    o, t = self.statuslive[n]
    return {"lifts": {"state": "reported", "stale": False, "as_of": _iso(self.now - 600),
                      "counts": {"open": o, "total": t}}}


FakeOpenMeteo._liftradar = _liftradar
FakeOpenMeteo._statuslive = _statuslive
