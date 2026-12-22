"""Snow Finder in a web browser: the same top 5, resort reports and ski guide (Qwen2.5-7B on the
Ara240) on a page for phones and computers on the board's network. Only the Python standard library.

  server = WebServer(snow, connector, model_state)   # model_state() -> "ready", "loading", ...
  server.start()                                     # a thread; server.url() is the address to show

Routes:
  GET /                      the page (web/index.html)
  GET /logo.svg              the logo
  GET /api/top?region=&period=&open=1      the top 5 (rows with display strings)
  GET /api/report?resort=    one resort's report card
  GET /api/state             the model's state, the units and the data credits
  GET /api/ask?q=&sid=       the ski guide's answer, streamed as server-sent events:
                             status / text / card / done, each data: {"data": ...}
Each browser (sid, kept in the page's storage) gets its own conversation; the Ara240 answers one
question at a time (agent.MODEL_LOCK), so a question may wait for another's answer.

HTTPS: https://<board>:8443 as well (on by default). With no certificate of your own, the board
makes a self-signed one for its name and address (openssl, in /etc/future-snow-finder/tls, made
again when the address changes); browsers warn about it once ("not private" / "not trusted"):
accept it, or give a certificate your devices trust (SNOW_WEB_CERT and SNOW_WEB_KEY).

Environment:
  SNOW_WEB=0                 no web page
  SNOW_WEB_PORT=8080         the HTTP port
  SNOW_WEB_HTTP=1            1: plain HTTP too; redirect: send HTTP visitors to HTTPS; 0: no HTTP
  SNOW_WEB_HTTPS=1           0: no HTTPS
  SNOW_WEB_HTTPS_PORT=8443   the HTTPS port
  SNOW_WEB_CERT, SNOW_WEB_KEY   your certificate (chain) and its private key, PEM files
  SNOW_WEB_BIND=0.0.0.0      the address to listen on (127.0.0.1: this board only)
"""
import collections
import json
import os
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent import Agent
from snow import PERIOD_HOURS, PERIODS, REGIONS, SnowError, period_title

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "web", "index.html")
LOGO = os.path.join(HERE, "assets", "future_electronics_logo.svg")
ENABLED = os.environ.get("SNOW_WEB", "1") != "0"
PORT = int(os.environ.get("SNOW_WEB_PORT", "8080"))
BIND = os.environ.get("SNOW_WEB_BIND", "0.0.0.0")
HTTP_MODE = os.environ.get("SNOW_WEB_HTTP", "1")               # "1", "redirect" or "0"
HTTPS_PORT = int(os.environ.get("SNOW_WEB_HTTPS_PORT", "8443")) if os.environ.get("SNOW_WEB_HTTPS", "1") != "0" \
    else None
CERT = os.environ.get("SNOW_WEB_CERT", "")
KEY = os.environ.get("SNOW_WEB_KEY", "")
TLS_DIR = os.environ.get("SNOW_WEB_TLS_DIR", "/etc/future-snow-finder/tls")
MAX_SESSIONS = 50
MAX_QUESTION = 300


def lan_address():
    """This board's address on the network (the one its default route uses), or None."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))      # no packet is sent: this only picks the route
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


# ------------------------------------------------------------------------- display strings
def fmt_row(r, u, period):
    return dict(r, fmt={"amount": u.snow(r.get(period)), "last_24h": u.snow(r.get("last_24h")),
                        **{k: u.snow(r.get(k)) for k in PERIOD_HOURS if k != "last_24h"},
                        "depth": u.depth(r.get("depth")),
                        "temp": u.temp(r.get("temp")), "elev": _elev(u, r)})


def fmt_report(c, u):
    n = c.get("now") or {}
    days = [dict(d, fmt={"snow": u.snow(d.get("snow")), "low": u.temp(d.get("low")), "high": u.temp(d.get("high"))})
            for d in c.get("days") or []]
    return dict(c, days=days, fmt={
        "last_24h": u.snow(c.get("last_24h")), "last_72h": u.snow(c.get("last_72h")),
        "last_7d": u.snow(c.get("last_7d")), **{k: u.snow(c.get(k)) for k in PERIOD_HOURS if k != "last_24h"},
        "depth": u.depth(c.get("depth")), "elev": _elev(u, c), "freezing_level": u.height(c.get("freezing_level")),
        "temp": u.temp(n.get("temp")), "temp_top": u.temp(n.get("temp_top")), "temp_base": u.temp(n.get("temp_base")),
        "wind": u.wind(n.get("wind")), "gusts": u.wind(n.get("gusts"))})


def fmt_card(c, u):
    if c.get("type") == "top":
        return dict(c, rows=[fmt_row(r, u, c["period"]) for r in c["rows"]],
                    title=f"{period_title(c['period'])}: {REGIONS[c['region']]}"
                          + (", open resorts" if c.get("open_only") else ""))
    if c.get("type") == "report":
        return fmt_report(c, u)
    return c


def _elev(u, r):
    if r.get("top") and r.get("base") is not None and r["top"] > r["base"]:
        return f"{u.height(r['base'])}–{u.height(r['top'])}"
    return u.height(r.get("base"))


# ------------------------------------------------------------------------- the model, headless
class ModelWatch:
    """The model's state for a page with no window (snow_finder.py --web): checks the connector
    and asks it to load the model when it isn't loaded, like the window does."""

    def __init__(self, conn):
        self.conn, self.state = conn, "down"
        threading.Thread(target=self._run, daemon=True).start()

    def __call__(self):
        return self.state

    def _run(self):
        asked = 0.0
        while True:
            if not self.conn.model_downloaded():
                state = "missing"
            else:
                state = self.conn.model_state()
                if state == "busy":
                    state = "ready" if self.state in ("ready", "busy") else self.state
                if state == "absent" and time.monotonic() - asked > 30:
                    asked = time.monotonic()
                    self.conn.request_load()
            self.state = state
            time.sleep(2 if state != "ready" else 5)


# ------------------------------------------------------------------------- HTTPS
def self_signed(tls_dir=TLS_DIR, names=None):
    """(cert, key) paths of a self-signed certificate for this board's name and addresses, made
    with openssl if there is none yet or the board's address changed. None if it can't be made."""
    names = names or sorted({socket.gethostname(), "localhost", "127.0.0.1"} | ({lan_address()} - {None}))
    cert, key, made_for = (os.path.join(tls_dir, f) for f in ("snow-finder.crt", "snow-finder.key", "names"))
    try:
        with open(made_for, encoding="utf-8") as f:
            if f.read().split() == names and os.path.exists(cert) and os.path.exists(key):
                return cert, key
    except OSError:
        pass
    san = ",".join(("IP:" if n.replace(".", "").isdigit() or ":" in n else "DNS:") + n for n in names)
    try:
        os.makedirs(tls_dir, mode=0o700, exist_ok=True)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                        "-nodes", "-days", "3650", "-sha256", "-keyout", key + ".new", "-out", cert + ".new",
                        "-subj", f"/O=Future Electronics demo/CN=Snow Finder on {socket.gethostname()}",
                        "-addext", f"subjectAltName={san}", "-addext", "basicConstraints=critical,CA:FALSE",
                        "-addext", "extendedKeyUsage=serverAuth"],
                       check=True, capture_output=True, timeout=60)
        os.chmod(key + ".new", 0o600)
        os.replace(key + ".new", key)
        os.replace(cert + ".new", cert)
        with open(made_for, "w", encoding="utf-8") as f:
            f.write("\n".join(names) + "\n")
    except (OSError, subprocess.SubprocessError) as e:
        err = getattr(e, "stderr", b"") or b""
        print(f"[web] can't make a certificate in {tls_dir}: {e} {err.decode(errors='replace').strip()}", flush=True)
        return None
    print(f"[web] made a self-signed certificate for {', '.join(names)} in {tls_dir}", flush=True)
    return cert, key


class _TLSServer(ThreadingHTTPServer):
    """HTTPS: the TLS handshake happens in each request's own thread, so a slow or broken client
    doesn't hold up the others."""
    context = None

    def finish_request(self, request, client_address):
        request.settimeout(15)
        try:
            request = self.context.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return          # e.g. a browser that doesn't trust the certificate yet, or plain HTTP
        request.settimeout(None)
        try:
            super().finish_request(request, client_address)
        finally:
            try:
                request.close()
            except OSError:
                pass


# ------------------------------------------------------------------------- the server
class WebServer:
    def __init__(self, snow, connector, model_state, port=PORT, bind=BIND, https_port=HTTPS_PORT,
                 cert=CERT, key=KEY, http_mode=HTTP_MODE, tls_dir=TLS_DIR):
        self.snow, self.conn, self.model_state = snow, connector, model_state
        self.port, self.bind, self.https_port = port, bind, https_port
        self.cert, self.key, self.http_mode, self.tls_dir = cert, key, http_mode, tls_dir
        self.sessions = collections.OrderedDict()     # sid -> Agent
        self._lock = threading.Lock()
        self.httpd = self.httpsd = None

    def _host(self):
        return (lan_address() if self.bind in ("0.0.0.0", "") else self.bind) or "localhost"

    def url(self, scheme=None):
        """The address to show: HTTPS if it is on (or scheme="http")."""
        if self.httpsd and scheme != "http":
            return f"https://{self._host()}:{self.httpsd.server_address[1]}/"
        if self.httpd:
            return f"http://{self._host()}:{self.httpd.server_address[1]}/"
        return None

    def _serve(self, cls, port, handler):
        try:
            srv = cls((self.bind, port), handler)
        except OSError as e:
            print(f"[web] can't listen on port {port}: {e}", flush=True)
            return None
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    def _tls_context(self):
        if self.cert and self.key:
            files = (self.cert, self.key)
        else:
            files = self_signed(self.tls_dir)
            if not files:
                return None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            ctx.load_cert_chain(*files)
        except (OSError, ssl.SSLError) as e:
            print(f"[web] can't use the certificate {files[0]}: {e}", flush=True)
            return None
        return ctx

    def start(self):
        """Listen in threads (HTTPS and/or HTTP). Returns the URL to show, or None if neither
        could be opened."""
        server = self

        class Handler(_Handler):
            app = server

        if self.https_port is not None:
            ctx = self._tls_context()
            if ctx:
                tls = type("TLSServer", (_TLSServer,), {"context": ctx})
                self.httpsd = self._serve(tls, self.https_port, Handler)
                if self.httpsd:
                    print(f"[web] serving {self.url()}", flush=True)
        if self.http_mode != "0" or not self.httpsd:      # no HTTPS after all: keep HTTP
            redirect = self.http_mode == "redirect" and self.httpsd

            class HTTPHandler(_Handler):
                app = server
                to_https = redirect

            self.httpd = self._serve(ThreadingHTTPServer, self.port, HTTPHandler)
            if self.httpd:
                print(f"[web] serving {self.url('http')}" + (" (redirects to HTTPS)" if redirect else ""), flush=True)
        return self.url()

    def stop(self):
        for srv in (self.httpd, self.httpsd):
            if srv:
                srv.shutdown()
                srv.server_close()

    def agent_for(self, sid):
        sid = (sid or "anon")[:64]
        with self._lock:
            a = self.sessions.pop(sid, None)
            if a is None:
                a = Agent(self.snow, self.conn)
                a.llm_ready = lambda: self.model_state() in ("ready", "busy")
            self.sessions[sid] = a
            while len(self.sessions) > MAX_SESSIONS:
                self.sessions.popitem(last=False)
            return a

    def credits(self):
        lifts = [x for x, on in (("LiftRadar (liftradar.eu), CC BY 4.0", self.snow.lifts.use_liftradar),
                                 ("status.live", self.snow.lifts.use_statuslive)) if on]
        return {"weather": "Weather-model data from Open-Meteo.com (CC BY 4.0)",
                "lifts": ("Lift status: " + " and ".join(lifts)) if lifts else ""}


class _Handler(BaseHTTPRequestHandler):
    app = None
    to_https = False
    server_version = "SnowFinder/1.0"

    def log_message(self, fmt, *args):       # quiet: only errors, below
        pass

    # -- replies
    def _send(self, code, body, ctype="application/json; charset=utf-8", cache="no-store"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, default=str, ensure_ascii=False))

    def _file(self, path, ctype, cache="no-cache"):
        try:
            with open(path, "rb") as f:
                self._send(200, f.read(), ctype, cache=cache)
        except OSError:
            self._json({"error": "not found"}, 404)

    def do_GET(self):  # noqa: N802 - the http.server name
        if self.to_https:
            host = (self.headers.get("Host") or self.app._host()).rsplit(":", 1)[0].strip("[]")
            if ":" in host:
                host = f"[{host}]"
            self.send_response(301)
            self.send_header("Location", f"https://{host}:{self.app.httpsd.server_address[1]}{self.path}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        url = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            route = {"/": self.page, "/index.html": self.page, "/logo.svg": self.logo,
                     "/api/top": self.top, "/api/report": self.report, "/api/state": self.state,
                     "/api/ask": self.ask, "/api/resorts": self.resorts}.get(url.path)
            if route is None:
                return self._json({"error": "not found"}, 404)
            route(q)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001 - one bad request must not stop the server
            print(f"[web] {url.path}: {e!r}", flush=True)
            try:
                self._json({"error": str(e)}, 500)
            except OSError:
                pass

    # -- routes
    def page(self, q):
        self._file(PAGE, "text/html; charset=utf-8")

    def logo(self, q):
        self._file(LOGO, "image/svg+xml", cache="max-age=86400")

    def state(self, q):
        a = self.app
        self._json({"model": a.model_state(), "rate": a.conn.last_rate, "units": a.snow.units.imperial and
                    "imperial" or "metric", "updated": a.snow.updated, "resorts": len(a.snow.resorts),
                    "credits": a.credits(), "regions": REGIONS, "periods": PERIODS})

    def resorts(self, q):
        self._json([{"name": r["name"], "country": r["country"]} for r in self.app.snow.resorts])

    def top(self, q):
        snow = self.app.snow
        region = q.get("region") if q.get("region") in REGIONS else "world"
        period = q.get("period") if q.get("period") in PERIODS else "last_24h"
        open_only = q.get("open") == "1"
        try:
            snow.fresh()
        except SnowError as e:
            return self._json({"error": str(e)}, 503)
        rows = snow.top(region, period, 5, open_only=open_only)
        u = snow.units
        self._json({"region": region, "period": period, "open_only": open_only, "updated": snow.updated,
                    "checked": sum(1 for r in snow.rows if r["in_season"]),
                    "rows": [fmt_row(r, u, period) for r in rows], "credits": self.app.credits()})

    def report(self, q):
        name = (q.get("resort") or "").strip()[:80]
        if not name:
            return self._json({"error": "which resort?"}, 400)
        try:
            rep = self.app.snow.report(name)
        except SnowError as e:
            return self._json({"error": str(e)}, 404)
        self._json(fmt_report(dict(rep, type="report"), self.app.snow.units))

    def ask(self, q):
        text = (q.get("q") or "").strip()[:MAX_QUESTION]
        if not text:
            return self._json({"error": "ask me something"}, 400)
        agent = self.app.agent_for(q.get("sid"))
        u = self.app.snow.units
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        gone = []

        def emit(kind, data):
            if gone:
                return
            if kind == "card":
                data = fmt_card(data, u)
            try:
                self.wfile.write(f"event: {kind}\ndata: {json.dumps({'data': data}, default=str, ensure_ascii=False)}\n\n"
                                 .encode("utf-8"))
                self.wfile.flush()
            except OSError:
                gone.append(True)
                agent.stop()            # the page went away: stop generating

        print(f"[web] ask: {text}", flush=True)
        agent.ask(text, emit)
