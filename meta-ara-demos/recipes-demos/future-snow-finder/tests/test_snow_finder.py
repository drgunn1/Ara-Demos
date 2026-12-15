"""Tests for Snow Finder, on a PC: python3 -m unittest discover -s tests -v
No board, model or internet needed (fake connector and fake Open-Meteo, see fakes.py)."""
import json
import unittest

from fakes import NOW, FakeConnector, FakeOpenMeteo

import agent as agent_mod
from agent import Agent, clean_text, report_place, route, text_tool_calls
from llm_client import Connector
from snow import SnowData, SnowError, in_season, load_resorts, norm

WHISTLER, ZERMATT, NISEKO, THREDBO = 50.115, 46.02, 42.86, -36.505


def make_snow(storms=None, offline=False, units="metric"):
    om = FakeOpenMeteo(storms or {}, offline=offline)
    return SnowData(fetch=om, units=units, clock=lambda: NOW), om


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
        self.assertEqual(len(om.urls), -(-len(snow.resorts) // 50))     # bulk requests of 50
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
                         [("top_resorts", {"region": "north_america", "period": "next_48h"})])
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
