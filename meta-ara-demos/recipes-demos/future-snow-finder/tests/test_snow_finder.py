"""Tests for Snow Finder, on a PC: python3 -m unittest discover -s tests -v
No board, model or internet needed (fake connector and fake Open-Meteo, see fakes.py)."""
import json
import os
import time
import unittest

from fakes import NOW, FakeConnector, FakeOpenMeteo

import agent as agent_mod
from agent import Agent, clean_text, report_place, route, text_tool_calls
from llm_client import Connector
from snow import SnowData, SnowError, in_season, load_resorts, norm

WHISTLER, ZERMATT, NISEKO, THREDBO = 50.115, 46.02, 42.86, -36.505


def make_snow(storms=None, offline=False, units="metric", lifts=None, statuslive=None, later=None):
    om = FakeOpenMeteo(storms or {}, offline=offline, lifts=lifts, statuslive=statuslive, later=later)
    snow = SnowData(fetch=om, units=units, clock=lambda: NOW)
    snow.lifts.use_liftradar, snow.lifts.use_statuslive = True, statuslive is not None
    return snow, om


class Collector:
    def __init__(self):
        self.events = []

    def __call__(self, kind, data):
        self.events.append((kind, data))

    def kinds(self, kind):
        return [d for k, d in self.events if k == kind]

    def text(self):
        return "".join(self.kinds("text"))


class ResortFileTest(unittest.TestCase):
    def test_resorts_are_valid(self):
        rs = load_resorts()
        self.assertGreater(len(rs), 140)
        ids = [r["id"] for r in rs]
        self.assertEqual(len(ids), len(set(ids)), "duplicate resort names")
        for r in rs:
            self.assertTrue(-90 <= r["lat"] <= 90 and -180 <= r["lon"] <= 180, r["name"])
            self.assertLess(r["base"], r["top"], r["name"])
            self.assertIn(r["region"], ("north_america", "europe", "asia", "oceania", "south_america"), r["name"])
            self.assertEqual(r["lat"] < 0, r["region"] in ("oceania", "south_america"), r["name"])

    def test_norm(self):
        self.assertEqual(norm("Val d'Isère"), "val d isere")
        self.assertEqual(norm("  Åre "), "are")

    def test_season(self):
        whistler = {"lat": 50.1, "top": 2284}
        self.assertTrue(in_season(whistler, 12))
        self.assertFalse(in_season(whistler, 8))
        self.assertTrue(in_season({"lat": -36.5, "top": 2000}, 8))
        self.assertFalse(in_season({"lat": -36.5, "top": 2000}, 12))
        self.assertTrue(in_season({"lat": 47, "top": 3250, "year_round": True}, 8))


class SnowDataTest(unittest.TestCase):
    def test_scan_and_top(self):
        snow, om = make_snow({WHISTLER: 18, ZERMATT: 30, NISEKO: 6, THREDBO: 40})
        rows = snow.scan()
        self.assertEqual(len(rows), len(snow.resorts))
        forecast = [u for u in om.urls if "liftradar" not in u]
        self.assertEqual(len(forecast), -(-len(snow.resorts) // 50))     # bulk requests of 50
        self.assertEqual(len(om.urls) - len(forecast), 1)                # one lift-status index for all
        top = snow.top("world", "last_24h", 5)
        # Thredbo got the most but is closed in December
        self.assertEqual([r["name"] for r in top[:3]], ["Zermatt", "Whistler Blackcomb", "Niseko United"])
        self.assertEqual(top[0]["last_24h"], 24.0)          # only the last 24 h of a 30 h storm
        self.assertEqual(top[1]["last_24h"], 18.0)
        self.assertEqual(top[1]["next_48h"], 5.0)
        self.assertEqual(snow.top("europe")[0]["name"], "Zermatt")
        self.assertEqual(snow.top("north_america")[0]["name"], "Whistler Blackcomb")
        self.assertEqual(snow.top("asia")[0]["name"], "Niseko United")
        self.assertEqual(snow.top("southern"), [])
        self.assertEqual(snow.top("southern", include_closed=True)[0]["name"], "Thredbo")

    def test_scan_offline(self):
        snow, _ = make_snow(offline=True)
        with self.assertRaises(SnowError):
            snow.scan()

    def test_find(self):
        snow, _ = make_snow()
        self.assertEqual(snow.find_in_text("how is the snow at Val d'Isere?")["name"], "Val d'Isère")
        self.assertEqual(snow.find_in_text("Conditions at St. Anton tomorrow")["name"], "St. Anton am Arlberg")
        self.assertIsNone(snow.find_in_text("where are the best conditions?"))      # not Åre
        self.assertEqual(snow.lookup("Åre")["name"], "Åre")
        self.assertEqual(snow.lookup("whistlr")["name"], "Whistler Blackcomb")      # close spelling
        names = [r["name"] for r in snow.find_all_in_text("Zermatt or Verbier or Chamonix?")]
        self.assertEqual(names, ["Zermatt", "Verbier", "Chamonix Mont-Blanc"])
        self.assertEqual([r["name"] for r in snow.find_all_in_text("Mont Sutton")], ["Mont Sutton"])

    def test_report(self):
        snow, _ = make_snow({WHISTLER: 30})
        rep = snow.report("whistler")
        self.assertEqual(rep["name"], "Whistler Blackcomb")
        self.assertEqual((rep["last_24h"], rep["last_72h"], rep["last_7d"]), (24.0, 30.0, 30.0))
        self.assertEqual(rep["days"][0]["label"], "Today")
        self.assertEqual(rep["days"][1]["label"], "Tomorrow")
        self.assertLess(rep["now"]["temp_top"], rep["now"]["temp_base"])
        text = snow.report_text(rep)
        self.assertIn("last 24 h 24 cm", text)

    def test_report_imperial(self):
        snow, _ = make_snow({WHISTLER: 10}, units="imperial")
        self.assertIn("last 24 h 3.9 in", snow.report_text(snow.report("Whistler")))

    def test_report_geocoded(self):
        snow, _ = make_snow()
        rep = snow.report("Mont Garceau")
        self.assertTrue(rep["geocoded"])
        self.assertEqual(rep["name"], "Mont Garceau")
        with self.assertRaises(SnowError):
            snow.report("Bexhill ski resort")    # a low-lying town is not a ski area
        with self.assertRaises(SnowError):
            snow.report("Atlantis")


class RouterTest(unittest.TestCase):
    def setUp(self):
        self.snow, _ = make_snow()

    def r(self, text):
        return route(text, self.snow)

    def test_routes(self):
        self.assertEqual(self.r("Where's the best powder right now?"),
                         [("top_resorts", {"region": "world", "period": "last_24h"})])
        self.assertEqual(self.r("Best snow in Europe?"), [("top_resorts", {"region": "europe", "period": "last_24h"})])
        self.assertEqual(self.r("Where will it snow next?"),
                         [("top_resorts", {"region": "world", "period": "next_48h"})])
        self.assertEqual(self.r("Is it snowing in Colorado tomorrow?"),
                         [("top_resorts", {"region": "north_america", "period": "next_24h"})])
        self.assertEqual(self.r("How's the snow in Japan?"), [("top_resorts", {"region": "asia", "period": "last_24h"})])
        self.assertEqual(self.r("How are conditions at Whistler?"), [("resort_report", {"resort": "Whistler Blackcomb"})])
        self.assertEqual(self.r("Zermatt or Verbier this weekend?"),
                         [("resort_report", {"resort": "Zermatt"}), ("resort_report", {"resort": "Verbier"})])
        self.assertEqual(self.r("how is the snow at Mont Garceau today?"), [("resort_report", {"resort": "mont garceau"})])
        self.assertIsNone(self.r("what is the meaning of life"))
        self.assertIsNone(self.r("tell me a joke"))

    def test_place(self):
        self.assertEqual(report_place("what's the base depth at Mount Snow?"), "mount snow")
        self.assertEqual(report_place("How is Mont Garceau looking"), "mont garceau")
        self.assertIsNone(report_place("how are conditions in the alps"))
        self.assertIsNone(report_place("how is it"))


class CleanupTest(unittest.TestCase):
    def test_clean(self):
        self.assertEqual(clean_text('!Great powder day. <tool_call>{"name": "x"}</tool_call>'), "Great powder day.")
        self.assertEqual(clean_text("See [the site](https://example.com) now."), "See the site now.")

    def test_text_tool_calls(self):
        c = text_tool_calls('<tool_call>{"name": "resort_report", "arguments": {"resort": "Alta"}}</tool_call>')
        self.assertEqual((c[0]["name"], json.loads(c[0]["arguments"])), ("resort_report", {"resort": "Alta"}))
        c = text_tool_calls('resort_report("Taos")')
        self.assertEqual(json.loads(c[0]["arguments"]), {"resort": "Taos"})


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeConnector("ready")
        self.snow, _ = make_snow({WHISTLER: 18, ZERMATT: 30})
        self.agent = Agent(self.snow, Connector(self.fake.url))

    def tearDown(self):
        self.fake.close()

    def test_routed_report_with_verdict(self):
        self.fake.replies = ["A proper powder day: 18 cm overnight and cold. Go early!"]
        out = Collector()
        reply = self.agent.ask("How's Whistler?", out)
        cards = out.kinds("card")
        self.assertEqual(cards[0]["type"], "report")
        self.assertEqual(cards[0]["last_24h"], 18.0)
        self.assertEqual(reply, "A proper powder day: 18 cm overnight and cold. Go early!")
        req = self.fake.requests[0]
        self.assertNotIn("tools", req)                         # the verdict is asked without tools
        self.assertEqual(req["max_tokens"], agent_mod.VERDICT_TOKENS)
        self.assertEqual(req["messages"][-1]["role"], "tool")
        self.assertIn("last 24 h 18 cm", req["messages"][-1]["content"])

    def test_routed_top(self):
        self.fake.replies = ["Head to Zermatt: the most fresh snow in the world today."]
        out = Collector()
        self.agent.ask("Where should I go skiing?", out)
        card = out.kinds("card")[0]
        self.assertEqual(card["type"], "top")
        self.assertEqual(card["rows"][0]["name"], "Zermatt")

    def test_model_picks_tool(self):
        self.fake.replies = [{"tool": "resort_report", "args": {"resort": "Zermatt"}}, "Excellent: 24 cm fresh."]
        out = Collector()
        reply = self.agent.ask("Is the resort under that pyramid-shaped peak worth a trip?", out)
        self.assertEqual(out.kinds("card")[0]["name"], "Zermatt")
        self.assertEqual(reply, "Excellent: 24 cm fresh.")
        self.assertIn("tools", self.fake.requests[0])
        self.assertEqual(len(self.fake.requests), 2)

    def test_model_writes_tool_as_text(self):
        self.fake.replies = ['<tool_call>{"name": "top_resorts", "arguments": {"region": "europe"}}</tool_call>',
                             "Zermatt wins."]
        out = Collector()
        self.agent.ask("hmm, anywhere good across the pond?", out)
        self.assertEqual(out.kinds("card")[0]["region"], "europe")

    def test_chit_chat(self):
        self.fake.replies = ["I'm a ski guide, so I'd say: go skiing!"]
        out = Collector()
        reply = self.agent.ask("what is the meaning of life", out)
        self.assertEqual(reply, "I'm a ski guide, so I'd say: go skiing!")
        self.assertEqual(out.kinds("card"), [])

    def test_model_not_ready(self):
        self.agent.llm_ready = lambda: False
        out = Collector()
        reply = self.agent.ask("How's Whistler?", out)
        self.assertTrue(reply.startswith("Whistler Blackcomb: 18 cm of new snow"))
        self.assertEqual(self.fake.requests, [])
        reply = self.agent.ask("tell me a joke", Collector())
        self.assertIn("isn't ready", reply)

    def test_connector_down(self):
        self.agent.llm = Connector("http://127.0.0.1:9")    # nothing listening
        out = Collector()
        reply = self.agent.ask("How's Zermatt?", out)
        self.assertTrue(reply.startswith("Zermatt: 24 cm"))
        self.assertEqual(out.kinds("card")[0]["type"], "report")

    def test_offline_data(self):
        self.agent.snow = self.agent.tools.snow = SnowData(fetch=FakeOpenMeteo(offline=True), clock=lambda: NOW)
        out = Collector()
        reply = self.agent.ask("How's Zermatt?", out)
        self.assertEqual(out.kinds("card")[0]["type"], "error")
        self.assertIn("can't be reached", reply)
        self.assertEqual(self.fake.requests, [])               # no verdict on an error

    def test_prompt_fits(self):
        """System prompt, tools, history and a report stay under the connector's 2047 tokens."""
        for q in ["How's Whistler?", "Zermatt or Verbier or Chamonix?", "Best snow in Europe?"] * 3:
            self.agent.ask(q, Collector())
        for req in self.fake.requests:
            chars = len(json.dumps(req["messages"])) + len(json.dumps(req.get("tools", [])))
            self.assertLess(chars / agent_mod.CHARS_PER_TOKEN, 2047 - agent_mod.REPLY_TOKENS, req["messages"][0])


if __name__ == "__main__":
    unittest.main()


class LiftStatusTest(unittest.TestCase):
    LIFTS = {"Zermatt": ("open", 20, 36, 2), "Verbier": ("closed", 0, 30, 3), "Ischgl": ("open", 30, 45, 60)}

    def test_liftradar(self):
        snow, om = make_snow({ZERMATT: 10}, lifts=self.LIFTS)
        z = snow.lifts.status(snow.lookup("Zermatt"))
        self.assertEqual((z["state"], z["open"], z["total"], z["source"]), ("open", 20, 36, "LiftRadar"))
        self.assertIn("20 of 36 lifts", z["text"])
        self.assertIn("LiftRadar", z["credit"])
        self.assertIn("example-resort.test", z["credit"])
        self.assertEqual(snow.lifts.status(snow.lookup("Verbier"))["state"], "closed")
        old = snow.lifts.status(snow.lookup("Ischgl"))         # a 60-hour-old report is not trusted
        self.assertEqual((old["state"], old["estimate"]), ("unknown", True))
        w = snow.lifts.status(snow.lookup("Whistler"))         # not covered: the seasonal estimate
        self.assertEqual(w["state"], "unknown")
        self.assertTrue(w["usually_open"])
        self.assertIn("usually open", w["text"])
        n = len(om.urls)
        snow.lifts.status(snow.lookup("Zermatt"))
        self.assertEqual(len(om.urls), n)                     # the index is read once an hour at most

    def test_statuslive_off_unless_enabled(self):
        snow, om = make_snow(lifts=self.LIFTS)
        self.assertEqual(snow.lifts.status(snow.lookup("Whistler"))["state"], "unknown")
        self.assertFalse(any("status.live" in u for u in om.urls))

    def test_statuslive(self):
        snow, om = make_snow(statuslive={"Whistler Blackcomb": (16, 28), "Vail": (0, 31)})
        w = snow.lifts.status(snow.lookup("Whistler"))
        self.assertEqual((w["state"], w["open"], w["source"]), ("open", 16, "status.live"))
        v = snow.lifts.status(snow.lookup("Vail"), detail=True)
        self.assertEqual((v["state"], v["total"]), ("closed", 31))

    def test_pinned_ids(self):
        snow, _ = make_snow()
        r = dict(snow.lookup("Verbier"), liftradar="xx/zermatt")
        e = snow.lifts._match("liftradar", r, [{"id": "zermatt", "country": "xx", "name": "Zermatt"},
                                              {"id": "verbier", "country": "xx", "name": "Verbier",
                                               "location": {"lat": r["lat"], "lon": r["lon"]}}])
        self.assertEqual(e["id"], "zermatt")
        self.assertIsNone(snow.lifts._match("liftradar", dict(r, id="x", liftradar=False),
                                            [{"id": "verbier", "name": "Verbier",
                                              "location": {"lat": r["lat"], "lon": r["lon"]}}]))

    def test_scan_and_top(self):
        snow, _ = make_snow({ZERMATT: 10, 46.096: 20}, lifts=self.LIFTS)    # Verbier gets more snow, but is closed
        snow.scan()
        top = snow.top("europe", "last_24h", 5)
        self.assertEqual(top[0]["name"], "Verbier")
        self.assertEqual(top[0]["lifts"]["state"], "closed")
        top_open = snow.top("europe", "last_24h", 5, open_only=True)
        self.assertEqual(top_open[0]["name"], "Zermatt")
        self.assertIn("Zermatt (Switzerland, open)", snow.top_text(top_open, "europe", "last_24h"))

    def test_report_and_router(self):
        snow, _ = make_snow({ZERMATT: 10}, lifts=self.LIFTS)
        rep = snow.report("Zermatt")
        self.assertEqual(rep["lifts"]["state"], "open")
        self.assertIn("Open? Zermatt is open", snow.report_text(rep))
        r = lambda t: route(t, snow)       # noqa: E731
        self.assertEqual(r("Is Zermatt open?"), [("resort_report", {"resort": "Zermatt", "focus": "open"})])
        self.assertEqual(r("are the lifts running at Whistler today?"),
                         [("resort_report", {"resort": "Whistler Blackcomb", "focus": "open"})])
        self.assertEqual(r("is mont garceau open yet?"), [("resort_report", {"resort": "mont garceau", "focus": "open"})])
        self.assertEqual(r("Which resorts are open in Europe?"),
                         [("top_resorts", {"region": "europe", "period": "last_24h", "open_only": True})])
        self.assertEqual(r("is anywhere open?"),
                         [("top_resorts", {"region": "world", "period": "last_24h", "open_only": True})])
        self.assertEqual(r("How are conditions at Whistler?"), [("resort_report", {"resort": "Whistler Blackcomb"})])

    def test_agent_open_answer(self):
        snow, _ = make_snow({ZERMATT: 10}, lifts=self.LIFTS)
        a = Agent(snow, Connector("http://127.0.0.1:9"))          # no model: the router answers alone
        a.llm_ready = lambda: False
        out = Collector()
        reply = a.ask("Is Verbier open?", out)
        self.assertTrue(reply.startswith("Verbier is closed"), reply)
        self.assertEqual(out.kinds("card")[0]["lifts"]["state"], "closed")
        reply = a.ask("Is Whistler open?", Collector())
        self.assertIn("No live lift report", reply)
        reply = a.ask("which resorts are open in europe?", Collector())
        self.assertIn("1 of the 2 resorts with a live lift report", reply)


class WebTest(unittest.TestCase):
    """The web page's server (web.py) on a free port, with the fake connector and data."""

    def setUp(self):
        import web
        self.fake = FakeConnector("ready")
        self.snow, _ = make_snow({ZERMATT: 30, WHISTLER: 10}, lifts=LiftStatusTest.LIFTS)
        self.server = web.WebServer(self.snow, Connector(self.fake.url), lambda: "ready", port=0, bind="127.0.0.1",
                                    https_port=None)
        self.url = self.server.start()

    def tearDown(self):
        self.server.stop()
        self.fake.close()

    def get(self, path):
        import urllib.request
        with urllib.request.urlopen(self.url.rstrip("/") + path, timeout=20) as r:
            return r.headers.get("Content-Type"), r.read().decode("utf-8")

    def events(self, body):
        out = []
        for block in body.strip().split("\n\n"):
            lines = dict(line.split(": ", 1) for line in block.split("\n") if ": " in line)
            out.append((lines["event"], json.loads(lines["data"])["data"]))
        return out

    def test_page_and_data(self):
        ctype, page = self.get("/")
        self.assertIn("text/html", ctype)
        self.assertIn("Snow Finder", page)
        self.assertIn("svg", self.get("/logo.svg")[0])
        top = json.loads(self.get("/api/top?region=europe&period=last_24h")[1])
        self.assertEqual(top["rows"][0]["name"], "Zermatt")
        self.assertEqual(top["rows"][0]["fmt"]["amount"], "24 cm")
        self.assertEqual(top["rows"][0]["lifts"]["state"], "open")
        self.assertIn("LiftRadar", top["credits"]["lifts"])
        rep = json.loads(self.get("/api/report?resort=zermatt")[1])
        self.assertEqual((rep["name"], rep["type"]), ("Zermatt", "report"))
        self.assertEqual(rep["fmt"]["last_24h"], "24 cm")
        state = json.loads(self.get("/api/state")[1])
        self.assertEqual((state["model"], state["units"]), ("ready", "metric"))

    def test_ask_streams(self):
        self.fake.replies = ["Yes, Zermatt is open, with 30 cm of fresh snow."]
        ctype, body = self.get("/api/ask?q=Is+Zermatt+open%3F&sid=t1")
        self.assertIn("text/event-stream", ctype)
        ev = self.events(body)
        kinds = [k for k, _ in ev]
        self.assertEqual(kinds[-1], "done")
        card = next(d for k, d in ev if k == "card")
        self.assertEqual((card["name"], card["lifts"]["state"], card["fmt"]["last_24h"]), ("Zermatt", "open", "24 cm"))
        self.assertIn("Zermatt is open", ev[-1][1])
        # each browser has its own conversation
        self.assertIsNot(self.server.agent_for("t1"), self.server.agent_for("t2"))
        self.assertEqual(len(self.server.agent_for("t1").history), 2)

    def test_one_question_at_a_time(self):
        import threading
        import agent as agent_mod
        agent_mod.MODEL_LOCK.acquire()            # the window is asking something
        got = {}
        t = threading.Thread(target=lambda: got.setdefault("b", self.get("/api/ask?q=Best+powder%3F&sid=t3")[1]))
        t.start()
        t.join(1.0)
        self.assertTrue(t.is_alive())             # waits for the Ara240
        agent_mod.MODEL_LOCK.release()
        t.join(20)
        ev = self.events(got["b"])
        self.assertEqual(ev[0], ("status", "Waiting: the Ara240 is answering another question…"))
        self.assertEqual(ev[-1][0], "done")

    def test_bad_requests(self):
        import urllib.error
        for path in ("/nope", "/api/ask?q=", "/api/report?resort="):
            with self.assertRaises(urllib.error.HTTPError):
                self.get(path)


class HttpsTest(unittest.TestCase):
    """HTTPS with a self-signed certificate made by the board (needs the openssl command)."""

    def setUp(self):
        import shutil
        import tempfile
        import web
        if not shutil.which("openssl"):
            self.skipTest("no openssl command")
        self.web = web
        self.tmp = tempfile.mkdtemp()
        self.fake = FakeConnector("ready")
        self.snow, _ = make_snow({ZERMATT: 30}, lifts=LiftStatusTest.LIFTS)
        self.cert, self.key = web.self_signed(self.tmp, names=["127.0.0.1", "localhost"])
        self.server = web.WebServer(self.snow, Connector(self.fake.url), lambda: "ready", port=0, https_port=0,
                                    bind="127.0.0.1", cert=self.cert, key=self.key, http_mode="redirect")
        self.url = self.server.start()

    def tearDown(self):
        self.server.stop()
        self.fake.close()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_https_and_redirect(self):
        import http.client
        import ssl
        import urllib.request
        self.assertTrue(self.url.startswith("https://127.0.0.1:"))
        ctx = ssl.create_default_context(cafile=self.cert)        # checks the name and the signature
        with urllib.request.urlopen(self.url + "api/top?region=europe", context=ctx, timeout=20) as r:
            self.assertEqual(json.loads(r.read())["rows"][0]["name"], "Zermatt")
        with urllib.request.urlopen(self.url + "api/ask?q=Is+Zermatt+open%3F&sid=s", context=ctx, timeout=20) as r:
            self.assertIn("event: done", r.read().decode())
        # plain HTTP sends the browser to HTTPS
        c = http.client.HTTPConnection("127.0.0.1", self.server.httpd.server_address[1], timeout=10)
        c.request("GET", "/api/state", headers={"Host": "127.0.0.1:8080"})
        r = c.getresponse()
        self.assertEqual(r.status, 301)
        self.assertEqual(r.getheader("Location"), self.url + "api/state")
        # an untrusting client is refused without hurting the server
        with self.assertRaises(Exception):
            urllib.request.urlopen(self.url, context=ssl.create_default_context(), timeout=10)
        with urllib.request.urlopen(self.url, context=ctx, timeout=20) as r:
            self.assertEqual(r.status, 200)

    def test_certificate_is_kept_until_the_address_changes(self):
        again = self.web.self_signed(self.tmp, names=["127.0.0.1", "localhost"])
        self.assertEqual(again, (self.cert, self.key))
        before = os.path.getmtime(self.cert)
        import time
        time.sleep(1.1)
        self.web.self_signed(self.tmp, names=["10.0.0.9", "127.0.0.1", "localhost"])
        self.assertGreater(os.path.getmtime(self.cert), before)
        self.assertEqual(os.stat(self.key).st_mode & 0o777, 0o600)


class QrTest(unittest.TestCase):
    """qr.py: the symbol's structure here; decoding with OpenCV too where it is installed."""

    URLS = ["https://192.168.1.105:8443/", "http://10.0.0.7:8080/", "https://imx95-frdm-pro-iwxxx-matter:8443/",
            "https://[fe80::1]:8443/", "A", "x" * 200]

    def test_structure(self):
        import qr
        m = qr.encode("https://192.168.1.105:8443/")
        self.assertEqual(len(m), 29)                              # version 3 at level M
        self.assertTrue(all(len(r) == 29 for r in m))
        finder = [[max(abs(x - 3), abs(y - 3)) not in (2, 4) for x in range(7)] for y in range(7)]
        for ox, oy in ((0, 0), (22, 0), (0, 22)):                 # the three finder patterns
            self.assertEqual([row[ox:ox + 7] for row in m[oy:oy + 7]], finder)
        self.assertEqual([m[6][x] for x in range(8, 21)], [x % 2 == 0 for x in range(8, 21)])   # timing
        self.assertTrue(m[29 - 8][8])                             # the dark module
        self.assertEqual(qr.encode("https://192.168.1.105:8443/"), m)
        self.assertEqual(len(qr.encode("x" * 200)), 57)           # version 10
        with self.assertRaises(ValueError):
            qr.encode("x" * 400)
        self.assertIn("█", qr.to_text(m))

    def test_decodes(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest("no OpenCV to decode with")
        import qr
        det = cv2.QRCodeDetectorAruco()
        for ecl in "LMQH":
            for text in self.URLS:
                try:
                    m = qr.encode(text, ecl)
                except ValueError:
                    continue
                img = np.pad(np.array([[0 if v else 255 for v in row] for row in m], np.uint8), 4,
                             constant_values=255)
                img = cv2.resize(img, None, fx=8, fy=8, interpolation=cv2.INTER_NEAREST)
                self.assertEqual(det.detectAndDecode(img)[0], text, (ecl, text))


class ForecastWindowTest(unittest.TestCase):
    """The next 24 h / 48 h / 5 days: Whistler gets snow soon, Zermatt more but later."""
    LATER = {WHISTLER: (2, 20, 0.5), ZERMATT: (30, 90, 1.0)}

    def setUp(self):
        self.snow, _ = make_snow({NISEKO: 20}, later=self.LATER)
        self.snow.scan()

    def test_windows(self):
        top = lambda p: [(r["name"], r[p]) for r in self.snow.top("world", p, 3)]   # noqa: E731
        self.assertEqual(top("next_24h")[0], ("Whistler Blackcomb", 9.0))
        self.assertEqual(top("next_48h")[0], ("Zermatt", 18.0))
        self.assertEqual(top("next_5d")[0], ("Zermatt", 60.0))
        self.assertEqual(top("last_24h")[0], ("Niseko United", 20.0))
        self.assertIn("Most snow forecast in the next 5 days in the world", self.snow.top_text(
            self.snow.top("world", "next_5d"), "world", "next_5d"))
        rep = self.snow.report("Zermatt")
        self.assertEqual((rep["next_24h"], rep["next_48h"], rep["next_5d"]), (0.0, 18.0, 60.0))
        self.assertIn("next 5 days 60 cm", self.snow.report_text(rep))

    def test_routes(self):
        r = lambda t: route(t, self.snow)[0]      # noqa: E731
        self.assertEqual(r("Where should I ski tomorrow?"), ("top_resorts", {"region": "world", "period": "next_24h"}))
        self.assertEqual(r("I want to ski tomorrow"), ("top_resorts", {"region": "world", "period": "next_24h"}))
        self.assertEqual(r("where should I ski this weekend?"), ("top_resorts", {"region": "world", "period": "next_5d"}))
        # "this weekend" by the day of the week: Monday-Thursday 5 days, Friday and Saturday 48 hours, Sunday 24
        from agent import period_in
        want = ["next_5d"] * 4 + ["next_48h", "next_48h", "next_24h"]
        for day in range(7):                              # 2026-12-14 is a Monday; noon, local time
            t = time.mktime((2026, 12, 14 + day, 12, 0, 0, 0, 0, -1))
            self.assertEqual(time.localtime(t).tm_wday, day)
            self.assertEqual(period_in("ski this weekend?", t), want[day], day)
        self.assertEqual(r("Where should we go skiing this week?"), ("top_resorts", {"region": "world", "period": "next_5d"}))
        self.assertEqual(r("best skiing in the next 5 days in Japan"), ("top_resorts", {"region": "asia", "period": "next_5d"}))
        self.assertEqual(r("Where will it snow next?"), ("top_resorts", {"region": "world", "period": "next_48h"}))
        self.assertEqual(r("Where should I ski today?"), ("top_resorts", {"region": "world", "period": "last_24h"}))
        self.assertEqual(r("Best powder right now?"), ("top_resorts", {"region": "world", "period": "last_24h"}))

    def test_agent_answers_from_the_forecast(self):
        a = Agent(self.snow, Connector("http://127.0.0.1:9"))
        a.llm_ready = lambda: False
        out = Collector()
        reply = a.ask("Where should I ski this weekend?", out)
        self.assertTrue(reply.startswith("Most snow forecast in the next 5 days in the world: Zermatt, 60 cm"), reply)
        self.assertEqual(out.kinds("card")[0]["period"], "next_5d")
        reply = a.ask("Where should I ski tomorrow?", Collector())
        self.assertTrue(reply.startswith("Most snow forecast in the next 24 hours in the world: Whistler Blackcomb"), reply)


class VerdictPromptTest(unittest.TestCase):
    def test_forecast_is_called_a_forecast(self):
        snow, _ = make_snow()
        a = Agent(snow, Connector("http://127.0.0.1:9"))
        self.assertIn("FORECAST to fall in the next 5 days", a.verdict_prompt("top_resorts", period="next_5d"))
        self.assertNotIn("FORECAST", a.verdict_prompt("top_resorts", period="last_24h"))
