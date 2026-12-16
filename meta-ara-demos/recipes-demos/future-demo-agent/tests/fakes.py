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


class FakeNewsService:
    """BBC News and Google News RSS answers (a fetch(url) for news.News). NOW is 2026-12-16 12:00 UTC."""
    NOW = 1797422400.0

    def __init__(self, offline=False):
        self.offline = offline
        self.urls = []

    def __call__(self, url):
        from news import NewsError
        self.urls.append(url)
        if self.offline:
            raise NewsError("the news feed can't be reached (no network)")
        if "news.google.com" in url:
            if "xyzzy" in url:
                return b"<rss version='2.0'><channel><title>none</title></channel></rss>"
            return """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
<item><title>NXP launches a new i.MX processor - EE Times</title><source url="https://eetimes.com">EE Times</source>
<pubDate>Tue, 15 Dec 2026 12:00:00 GMT</pubDate><description>&lt;a href="x"&gt;link&lt;/a&gt;</description></item>
<item><title>NXP results beat estimates - Reuters</title><source url="https://reuters.com">Reuters</source>
<pubDate>Wed, 16 Dec 2026 09:00:00 GMT</pubDate></item>
</channel></rss>""".encode()
        topic = url.split("/news/")[1].rsplit("rss.xml", 1)[0].strip("/") or "top"
        return f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>BBC</title>
<item><title><![CDATA[First {topic} story]]></title><description><![CDATA[What happened <b>today</b> &amp; why.]]></description>
<pubDate>Wed, 16 Dec 2026 11:35:00 GMT</pubDate></item>
<item><title><![CDATA[Second {topic} story]]></title><description><![CDATA[More.]]></description>
<pubDate>Wed, 16 Dec 2026 09:00:00 GMT</pubDate></item>
<item><title><![CDATA[Third {topic} story]]></title><description></description>
<pubDate>Sun, 13 Dec 2026 12:00:00 GMT</pubDate></item>
</channel></rss>""".encode()


class FakeStocksService:
    """Yahoo Finance search and chart answers (a fetch(url) for stocks.Stocks). NOW is 2026-12-16
    17:00 UTC (12:00 in New York: the market is open)."""
    NOW = 1797440400.0
    SEARCH = {
        "nvidia": [("NVDA", "NVIDIA Corporation", "EQUITY"), ("SNVDA=F", "NVIDIA futures", "FUTURE")],
        "apple": [("SAAPL=F", "Apple Inc Stock Futures", "FUTURE"), ("AAPL", "Apple Inc.", "EQUITY"),
                  ("APLE", "Apple Hospitality REIT, Inc.", "EQUITY")],
        "nxpi": [("NXPI", "NXP Semiconductors N.V.", "EQUITY")],
    }
    PRICES = {"NVDA": (180.0, 2.5), "AAPL": (250.0, -1.2), "NXPI": (254.44, 5.29), "^GSPC": (6974.23, 0.4),
              "^DJI": (48000.0, -0.1), "^IXIC": (23500.5, 0.8), "3036.TW": (177.5, 1.0)}

    def __init__(self, offline=False):
        self.offline = offline
        self.urls = []

    def __call__(self, url):
        import urllib.parse
        from stocks import StockError
        self.urls.append(url)
        if self.offline:
            raise StockError("the stock price service can't be reached (no network)")
        if "/search" in url:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"][0].lower()
            return {"quotes": [{"symbol": s, "longname": n, "quoteType": k} for s, n, k in self.SEARCH.get(q, [])]}
        sym = urllib.parse.unquote(url.split("/chart/")[1].split("?")[0])
        if sym not in self.PRICES:
            return None                                     # 404
        price, pct = self.PRICES[sym]
        start = 1797431400                                  # 09:30 New York
        return {"chart": {"result": [{
            "meta": {"symbol": sym, "longName": {"^GSPC": "S&P 500"}.get(sym, sym + " Inc."),
                     "fullExchangeName": "NasdaqGS", "currency": "TWD" if sym.endswith(".TW") else "USD",
                     "instrumentType": "INDEX" if sym.startswith("^") else "EQUITY",
                     "regularMarketPrice": price, "regularMarketChangePercent": pct,
                     "regularMarketDayLow": price * 0.98, "regularMarketDayHigh": price * 1.01,
                     "fiftyTwoWeekLow": price * 0.7, "fiftyTwoWeekHigh": price * 1.3,
                     "regularMarketTime": 1797440100, "gmtoffset": -18000, "timezone": "EST",
                     "currentTradingPeriod": {"regular": {"start": start, "end": start + 23400}}},
            "indicators": {"quote": [{"close": [price * 0.9, None, price * 0.95, price]}]}}]}}


class FakeBluez:
    """modprobe, systemctl and bluetoothctl for bluetooth.Bluetooth: Bluetooth(run=fake,
    sys_dir=fake.sys_dir). Starts with the driver not loaded, like a board after boot."""

    def __init__(self, sys_dir, paired=(), nearby=()):
        self.sys_dir = sys_dir
        self.powered = False
        self.modprobe_fails = False
        self.pair_fails = False
        self.calls = []
        # mac -> {name, icon, paired, trusted, connected}; nearby ones show up after a scan
        self.devices = {d["mac"]: dict({"icon": "", "paired": False, "trusted": False, "connected": False}, **d)
                        for d in paired}
        self.nearby = [dict({"icon": "", "paired": False, "trusted": False, "connected": False}, **d)
                       for d in nearby]

    def adapter(self):
        return os.path.exists(os.path.join(self.sys_dir, "hci0"))

    def __call__(self, cmd, timeout=15):
        self.calls.append(cmd)
        if cmd[0] == "modprobe":
            if self.modprobe_fails:
                return 1, "modprobe: FATAL: Module btnxpuart not found"
            os.makedirs(os.path.join(self.sys_dir, "hci0"), exist_ok=True)
            return 0, ""
        if cmd[0] == "systemctl":
            return 0, ""
        assert cmd[0] == "bluetoothctl", cmd
        args = [a for a in cmd[1:]]
        if args[0] == "--timeout":
            args = args[2:]
        if not self.adapter():
            return 1, "No default controller available\n"
        sub = args[0]
        if sub == "show":
            return 0, f"Controller 7C:B8:DA:FF:CE:F3 (public)\n\tPowered: {'yes' if self.powered else 'no'}\n"
        if sub == "power":
            self.powered = True
            return 0, "\x1b[0;94m[CHG]\x1b[0m Controller 7C:B8:DA:FF:CE:F3 Powered: yes\nChanging power on succeeded\n"
        if sub == "pairable":
            return 0, "Changing pairable on succeeded\n"
        if sub == "scan":
            for d in self.nearby:
                self.devices.setdefault(d["mac"], dict(d))
            return 0, "Discovery started\n"
        if sub == "devices":
            devs = [d for d in self.devices.values() if len(args) == 1 or d["paired"]]
            return 0, "".join(f"Device {d['mac']} {d['name']}\n" for d in devs)
        mac = args[1] if len(args) > 1 else ""
        d = self.devices.get(mac)
        if sub == "info":
            if not d:
                return 1, f"Device {mac} not available\n"
            yn = lambda b: "yes" if b else "no"  # noqa: E731
            return 0, (f"Device {mac} (public)\n\tName: {d['name']}\n\tAlias: {d['name']}\n"
                       + (f"\tIcon: {d['icon']}\n" if d["icon"] else "")
                       + f"\tPaired: {yn(d['paired'])}\n\tBREDR.Paired: no\n\tLE.Paired: {yn(d['paired'])}\n"
                       f"\tTrusted: {yn(d['trusted'])}\n\tConnected: {yn(d['connected'])}\n")
        if sub == "pair":
            if not d or self.pair_fails:
                return 1, f"Attempting to pair with {mac}\nFailed to pair: org.bluez.Error.AuthenticationFailed\n"
            d["paired"] = True
            return 0, f"Attempting to pair with {mac}\nPairing successful\n"
        if sub == "trust" and d:
            d["trusted"] = True
            return 0, "trust succeeded\n"
        if sub == "connect" and d:
            d["connected"] = True
            return 0, "Connection successful\n"
        return 1, "error\n"
