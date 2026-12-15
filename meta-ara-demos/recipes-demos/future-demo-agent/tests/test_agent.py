"""Tests of the demo agent off the board:  python3 -m unittest discover -s tests -v"""
import json
import os
import unittest
from unittest import mock

os.environ["AGENT_START_CHECK_S"] = "0"
from fakes import DEMOS_D, FakeConnector, FakeSystem, FakeUpdater, FakeWeatherService  # noqa: E402

import agent as agent_mod  # noqa: E402
import registry as registry_mod  # noqa: E402
from agent import Agent, StreamFilter, clean_text, route, text_tool_calls  # noqa: E402
from llm_client import Connector  # noqa: E402
from registry import Registry  # noqa: E402
from knowledge import Knowledge  # noqa: E402
from weather import Weather  # noqa: E402


def make(installed=None, updater=None, llm_state="ready"):
    sysm = FakeSystem(installed)
    reg = Registry(dirs=[DEMOS_D], runner=sysm, updater_module=updater or FakeUpdater())
    fake = FakeConnector(llm_state)
    conn = Connector(fake.url)
    ag = Agent(reg, conn, llm_ready=lambda: conn.model_state() == "ready",
               weather=Weather(fetch=FakeWeatherService(), default_location="Montreal"))
    return ag, reg, sysm, fake, conn


def collect(ag, q):
    ev = []
    reply = ag.ask(q, lambda k, d: ev.append((k, d)))
    shown = "".join(d for k, d in ev if k == "text")
    cards = [d for k, d in ev if k == "card"]
    return reply, shown, cards, ev


class SystemdHere:
    """Make registry.start() take the systemd path (the fake runner plays systemd)."""

    def __enter__(self):
        self.p = [mock.patch.object(registry_mod.shutil, "which", return_value="/usr/bin/systemd-run"),
                  mock.patch.object(registry_mod.os.path, "isdir", return_value=True)]
        for p in self.p:
            p.start()

    def __exit__(self, *a):
        for p in self.p:
            p.stop()


class TestRouter(unittest.TestCase):
    def setUp(self):
        self.reg = Registry(dirs=[DEMOS_D], runner=FakeSystem(), updater_module=FakeUpdater())

    def test_user_questions(self):
        cases = {
            "What demos are available?": ("list_demos", {}),
            "which demos do you have": ("list_demos", {}),
            "Are the demos up to date?": ("check_updates", {}),
            "is there an update for future beets?": ("check_updates", {}),
            "Can you install the updates?": ("install_updates", {}),
            "Can you run Future Beets?": ("run_demo", {"demo": "future-beets"}),
            "run the weed demo on the neutron npu": ("run_demo", {"demo": "future-beets", "option": "neutron"}),
            "start beets in a window": ("run_demo", {"demo": "future-beets", "option": "windowed"}),
            "show four videos of the beets demo": ("run_demo", {"demo": "future-beets", "option": "quad"}),
            "start the network monitor": ("run_demo", {"demo": "future-agentic-nms"}),
            "Launch the BACnet dashboard": ("run_demo", {"demo": "future-agentic-nms"}),
            "stop the weeds demo": ("stop_demo", {"demo": "future-beets"}),
            "tell me about the bacnet demo": ("demo_info", {"demo": "future-agentic-nms"}),
            "what does future beets do?": ("demo_info", {"demo": "future-beets"}),
            "Can you run a specific demo?": ("list_demos", {}),
            "Is the network monitor running?": ("demo_info", {"demo": "future-agentic-nms"}),
            "show me the updates": ("check_updates", {}),
        }
        for q, want in cases.items():
            self.assertEqual(route(q, self.reg), want, q)

    def test_left_to_the_model(self):
        for q in ("hello!", "start one for me", "which one would impress a farmer?",
                  "what is an NPU?"):
            self.assertIsNone(route(q, self.reg), q)


class TestCleanup(unittest.TestCase):
    def test_tool_markup_and_fake_turns(self):
        self.assertEqual(clean_text('Sure! <tool_call>{"name": "list_demos", "arguments": {}}</tool_call>'), "Sure!")
        self.assertEqual(clean_text("Done.\nuser\nNow run it"), "Done.")
        self.assertEqual(clean_text("Look ![pic](http://x/y.png) here"), "Look  here")
        self.assertEqual(clean_text('Ok. run_demo(demo="future-beets") Started.'), "Ok.  Started.")

    def test_stream_holds_back_partial_markup(self):
        out = []
        f = StreamFilter(out.append)
        for piece in ["It is ", "starting", " now. <to", "ol_call>{\"name\": \"x\"", "}</tool_call>"]:
            f.feed(piece)
        f.finish()
        self.assertEqual("".join(out), "It is starting now.")
        self.assertNotIn("<", "".join(out))

    def test_text_tool_calls(self):
        c = text_tool_calls('<tool_call>\n{"name": "run_demo", "arguments": {"demo": "future-beets"}}\n</tool_call>')
        self.assertEqual((c[0]["name"], json.loads(c[0]["arguments"])), ("run_demo", {"demo": "future-beets"}))
        c = text_tool_calls('stop_demo("future-agentic-nms")')
        self.assertEqual(json.loads(c[0]["arguments"]), {"demo": "future-agentic-nms"})
        self.assertEqual(text_tool_calls("list_demos()")[0]["name"], "list_demos")
        self.assertEqual(text_tool_calls("Nothing to call here."), [])


class TestRegistry(unittest.TestCase):
    def test_manifests_and_states(self):
        reg = Registry(dirs=[DEMOS_D], runner=FakeSystem(), updater_module=FakeUpdater())
        self.assertEqual([m["id"] for m in reg.visible()], ["future-beets", "future-depth", "future-agentic-nms"])
        st = {d["id"]: d for d in reg.states()}
        self.assertEqual(st["future-beets"]["installed"], "1.0-r3")
        self.assertEqual(st["future-beets"]["state"], "stopped")
        self.assertEqual(reg.find("Weeds")["id"], "future-beets")
        self.assertIsNone(reg.find("nonsense"))

    def test_start_gui_demo_with_option(self):
        sysm = FakeSystem()
        reg = Registry(dirs=[DEMOS_D], runner=sysm, updater_module=FakeUpdater())
        with SystemdHere():
            r = reg.start("future-beets", ["neutron"])
        self.assertTrue(r["ok"], r)
        run = next(c for c in sysm.calls if c[0] == "systemd-run")
        self.assertIn("--unit=demo-agent-future-beets", run)
        self.assertEqual(run[-3:], ["/usr/bin/future-beets", "--npu", "neutron"])   # default --npu replaced
        self.assertIn("--setenv=WAYLAND_DISPLAY=wayland-0", run)
        self.assertEqual(reg.run_state(reg.demos["future-beets"]), "running")
        with SystemdHere():
            self.assertIn("already running", reg.start("future-beets")["message"])
            self.assertTrue(reg.stop("future-beets")["ok"])

    def test_default_args(self):
        sysm = FakeSystem()
        reg = Registry(dirs=[DEMOS_D], runner=sysm, updater_module=FakeUpdater())
        with SystemdHere():
            reg.start("future-beets")
        run = next(c for c in sysm.calls if c[0] == "systemd-run")
        self.assertEqual(run[-3:], ["/usr/bin/future-beets", "--npu", "ara240"])

    def test_demo_that_dies_is_reported(self):
        sysm = FakeSystem()
        sysm.die_on_start.add("demo-agent-future-beets.service")
        reg = Registry(dirs=[DEMOS_D], runner=sysm, updater_module=FakeUpdater())
        with SystemdHere():
            r = reg.start("future-beets")
        self.assertFalse(r["ok"])
        self.assertIn("camera", r["message"])

    def test_web_demo_needs_model(self):
        reg = Registry(dirs=[DEMOS_D], runner=FakeSystem(), updater_module=FakeUpdater())
        with mock.patch.object(registry_mod.os.path, "exists", return_value=False):
            r = reg.start("future-agentic-nms")
        self.assertFalse(r["ok"])
        self.assertIn("bacnet-demo-setup", r["message"])
        with mock.patch.object(registry_mod.os.path, "exists", return_value=True):
            r = reg.start("future-agentic-nms")
        self.assertTrue(r["ok"])
        self.assertRegex(r["url"], r"^http://.+:8080$")

    def test_loading_gui_demo(self):
        sysm = FakeSystem()
        reg = Registry(dirs=[DEMOS_D], runner=sysm, updater_module=FakeUpdater())
        m = reg.demos["future-beets"]
        with SystemdHere():
            r = reg.start("future-beets")
        self.assertTrue(r["ok"])
        t0 = r["started_at"]
        sysm.journal = "INFO Camera camera_manager.cpp:340 libcamera\n"
        with mock.patch.object(registry_mod.time, "time", return_value=t0 + 4.5):
            state, msg = reg.load_check(m, t0)
        self.assertEqual(state, "loading")
        self.assertIn("YOLO11s-pose", msg)                 # load_steps at 4 s
        sysm.journal += "playing 09_sim-boom-camera.mp4\n"
        self.assertEqual(reg.load_check(m, t0)[0], "ready")
        sysm.active.clear()                                # it died
        state, msg = reg.load_check(m, t0)
        self.assertEqual(state, "failed")
        self.assertIn("stopped while loading", msg)

    def test_loading_web_demo(self):
        sysm = FakeSystem()
        reg = Registry(dirs=[DEMOS_D], runner=sysm, updater_module=FakeUpdater())
        m = reg.demos["future-agentic-nms"]
        with mock.patch.object(registry_mod.os.path, "exists", return_value=True):
            r = reg.start("future-agentic-nms")
        t0 = r["started_at"]
        self.assertEqual(reg.load_seconds(m), 45)
        sysm.active.clear()                                # waiting for bacnet-mcp: a queued job
        sysm.jobs.add("bacnet-backend.service")
        self.assertEqual(reg.load_check(m, t0)[0], "loading")
        sysm.jobs.clear()
        self.assertEqual(reg.load_check(m, t0)[0], "failed")
        sysm.active.add("bacnet-backend.service")
        with mock.patch.object(Registry, "_http_up", return_value=False) as up:
            self.assertEqual(reg.load_check(m, t0)[0], "loading")
        up.assert_called_with("http://127.0.0.1:8080/")
        with mock.patch.object(Registry, "_http_up", return_value=True):
            self.assertEqual(reg.load_check(m, t0)[0], "ready")

    def test_installed_without_package(self):
        import tempfile, shutil as sh
        tmp = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(tmp, "app", ".git", "refs", "heads"))
            os.makedirs(os.path.join(tmp, "app", "web"))
            open(os.path.join(tmp, "app", ".git", "HEAD"), "w").write("ref: refs/heads/main\n")
            open(os.path.join(tmp, "app", ".git", "refs", "heads", "main"), "w").write("41b76e1abcdef\n")
            open(os.path.join(tmp, "app", "web", "backend.py"), "w").write("")
            man = json.load(open(os.path.join(DEMOS_D, "future-agentic-nms.json")))
            man["installed_paths"] = [os.path.join(tmp, "app", "web", "backend.py")]
            man.pop("requires_files")
            os.makedirs(os.path.join(tmp, "d"))
            json.dump(man, open(os.path.join(tmp, "d", "nms.json"), "w"))
            reg = Registry(dirs=[os.path.join(tmp, "d")], runner=FakeSystem(installed={}), updater_module=FakeUpdater())
            self.assertEqual(reg.states()[0]["installed"], "git 41b76e1")
            self.assertTrue(reg.start("future-agentic-nms")["ok"])
        finally:
            sh.rmtree(tmp)

    def test_not_installed(self):
        reg = Registry(dirs=[DEMOS_D], runner=FakeSystem(installed={}), updater_module=FakeUpdater())
        r = reg.start("future-beets")
        self.assertFalse(r["ok"])
        self.assertIn("not installed", r["message"])

    def test_updates(self):
        res = Registry(dirs=[DEMOS_D], runner=FakeSystem(), updater_module=FakeUpdater()).check_updates()
        self.assertEqual(res["updates"][0]["demo"], "Future Beets the Weeds")
        self.assertIn("Neutron", res["news"])
        res = Registry(dirs=[DEMOS_D], runner=FakeSystem(), updater_module=None).check_updates()
        self.assertIn("ara-demos-update", res["error"])


class TestAgent(unittest.TestCase):
    def setUp(self):
        self.ag, self.reg, self.sys, self.fake, self.conn = make()

    def tearDown(self):
        self.fake.close()

    def test_list_demos_routed_with_comment(self):
        self.fake.replies = ["You have two demos: one for farms and one for buildings."]
        reply, shown, cards, _ = collect(self.ag, "What demos are available?")
        self.assertEqual(cards[0]["type"], "demos")
        self.assertEqual(len(cards[0]["demos"]), 3)
        self.assertEqual(reply, "You have two demos: one for farms and one for buildings.")
        req = self.fake.requests[0]
        self.assertNotIn("tools", req)                       # the comment turn gets no tools
        self.assertEqual(req["messages"][-1]["role"], "tool")
        self.assertIn("future-beets | Future Beets the Weeds | 1.0-r3 | stopped", req["messages"][-1]["content"])

    def test_up_to_date(self):
        self.fake.replies = ["There is an update for Future Beets."]
        reply, shown, cards, _ = collect(self.ag, "Are the demos up to date?")
        self.assertEqual(cards[0]["type"], "updates")
        self.assertEqual(cards[0]["updates"][0]["candidate"], "1.0-r4")
        self.assertIn("1.0-r3 -> 1.0-r4", self.fake.requests[0]["messages"][-1]["content"])

    def test_install_needs_confirmation(self):
        self.fake.replies = ["Tap Install now to update."]
        _, _, cards, _ = collect(self.ag, "please install the updates")
        self.assertEqual(cards[-1]["type"], "install_confirm")
        self.assertIsNone(self.reg.updater.installed)          # nothing installed without the tap

    def test_model_picks_tool_natively(self):
        self.fake.replies = [{"tool": "demo_info", "args": {"demo": "future-beets"}},
                             "Future Beets would impress a farmer: it finds weeds for a laser."]
        reply, shown, cards, _ = collect(self.ag, "Which one would impress a farmer?")
        self.assertEqual(cards[0]["type"], "info")
        self.assertIn("farmer", reply)
        self.assertIn("tools", self.fake.requests[0])
        self.assertEqual(self.fake.requests[1]["messages"][-1]["role"], "tool")

    def test_model_writes_tool_call_as_text(self):
        self.fake.replies = ['<tool_call>\n{"name": "run_demo", "arguments": {"demo": "future-beets"}}\n</tool_call>',
                             "Future Beets is starting on the screen."]
        with SystemdHere():
            reply, shown, cards, _ = collect(self.ag, "I'd like to see the farming one in action please")
        self.assertEqual(cards[0]["type"], "action")
        self.assertTrue(cards[0]["ok"])
        self.assertNotIn("tool_call", shown)
        self.assertIn("demo-agent-future-beets.service", self.sys.active)

    def test_without_model(self):
        self.fake.state = "loading"
        reply, shown, cards, _ = collect(self.ag, "Are the demos up to date?")
        self.assertEqual(reply, "1 update is available.")
        self.assertEqual(self.fake.requests, [])
        reply, _, _, _ = collect(self.ag, "hello")
        self.assertIn("isn't ready yet", reply)

    def test_model_failure_falls_back(self):
        self.fake.close()                                     # connector dies after the state check
        self.ag.llm_ready = lambda: True
        reply, shown, cards, _ = collect(self.ag, "What demos are available?")
        self.assertEqual(cards[0]["type"], "demos")
        self.assertIn("2 Ara240 demos", reply)

    def test_prompt_stays_under_limit(self):
        self.ag.history = [{"role": r, "content": "x" * 700} for r in ("user", "assistant") * 6]
        self.fake.replies = ["Hi!"]
        collect(self.ag, "hello there")
        req = self.fake.requests[0]
        size = len(json.dumps(req["messages"])) + len(json.dumps(req.get("tools", [])))
        self.assertLess(size / agent_mod.CHARS_PER_TOKEN, 2047 - agent_mod.REPLY_TOKENS)
        self.assertEqual(req["messages"][-1]["content"], "hello there")

    def test_busy_connector_is_not_down(self):
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)                       # accepts, never answers: like a connector generating
        try:
            busy = Connector(f"http://127.0.0.1:{srv.getsockname()[1]}")
            self.assertEqual(busy.model_state(timeout=0.5), "busy")
        finally:
            srv.close()
        self.assertEqual(Connector("http://127.0.0.1:9").model_state(), "down")

    def test_connector_load(self):
        self.fake.state = "absent"
        self.assertEqual(self.conn.model_state(), "absent")
        self.conn.request_load()
        self.assertEqual(self.conn.model_state(), "ready")


if __name__ == "__main__":
    unittest.main()


class TestWeatherAndCompany(unittest.TestCase):
    def setUp(self):
        self.ag, self.reg, self.sysm, self.fake, self.conn = make()

    def tearDown(self):
        self.fake.close()

    def test_routes(self):
        cases = {
            "What's the weather?": ("get_weather", {}),
            "Will it snow tomorrow?": ("get_weather", {}),
            "what's the weather in New York today?": ("get_weather", {"location": "new york"}),
            "How cold is it in Paris, France right now?": ("get_weather", {"location": "paris, france"}),
            "weather for tomorrow": ("get_weather", {}),
            "Who founded Future Electronics?": ("about_future_electronics",
                                                {"question": "Who founded Future Electronics?"}),
            "How do I get a quote for an i.MX95?": ("about_future_electronics",
                                                    {"question": "How do I get a quote for an i.MX95?"}),
            "Run Future Beets": ("run_demo", {"demo": "future-beets"}),
            "Tell me about Future Depth": ("demo_info", {"demo": "future-depth"}),
        }
        for q, want in cases.items():
            self.assertEqual(route(q, self.reg), want, q)

    def test_weather_report(self):
        w = Weather(fetch=FakeWeatherService(), default_location="Montreal")
        rep = w.report()
        self.assertEqual(rep["location"], "Montreal, Quebec, Canada")
        self.assertEqual(rep["current"]["text"], "snow")
        self.assertEqual([d["label"] for d in rep["days"][:2]], ["Today", "Tomorrow"])
        self.assertEqual(rep["days"][2]["label"], "Thursday")          # 2026-12-17
        text = w.summary(rep)
        self.assertIn("-6°C (feels like -13°C), snow", text)
        self.assertIn("Tomorrow (2026-12-16): overcast, high -2°C", text)
        self.assertEqual(w.geocode("Paris, Texas")[0], "Paris, Texas, United States")
        self.assertEqual(w.geocode("Paris")[0], "Paris, Ile-de-France, France")

    def test_weather_question(self):
        self.fake.replies = ["Bundle up: it's snowy and well below freezing."]
        reply, shown, cards, _ = collect(self.ag, "What's the weather like?")
        self.assertEqual(cards[0]["type"], "weather")
        self.assertEqual(reply, "Bundle up: it's snowy and well below freezing.")
        self.assertIn("Montreal, Quebec, Canada, now", self.fake.requests[0]["messages"][-1]["content"])

    def test_weather_offline(self):
        self.ag.tools.weather = Weather(fetch=FakeWeatherService(offline=True))
        self.fake.replies = ["Sorry, I can't reach the weather service right now."]
        _, _, cards, _ = collect(self.ag, "Is it raining?")
        self.assertEqual(cards[0]["type"], "error")
        self.assertIn("can't be reached", cards[0]["message"])
        self.ag.tools.weather = Weather(fetch=FakeWeatherService())
        r = self.ag.tools.execute("get_weather", {"location": "Atlantis"})
        self.assertIn("couldn't find a place", r.lead)

    def test_knowledge_search(self):
        k = Knowledge()
        self.assertEqual(k.search("Who founded Future Electronics?")[0]["title"], "History")
        self.assertEqual(k.search("Who owns Future Electronics now?")[0]["title"], "WT Microelectronics")
        self.assertEqual(k.search("Where is the head office?")[0]["title"], "Headquarters and locations")
        self.assertEqual(k.search("How do I get a quote?")[0]["title"], "Contact")
        self.assertEqual(k.search("xyzzy")[0]["title"], "Overview")      # nothing matches: the overview

    def test_company_question(self):
        self.fake.replies = ["Robert G. Miller founded Future Electronics in Montreal in 1968."]
        reply, shown, cards, _ = collect(self.ag, "Who founded Future Electronics?")
        self.assertEqual(cards[0]["type"], "knowledge")
        self.assertEqual(cards[0]["sections"][0]["title"], "History")
        req = self.fake.requests[0]
        self.assertIn("ONLY the information in the tool result", req["messages"][0]["content"])
        self.assertIn("1968", req["messages"][-1]["content"])
        self.assertEqual(req["max_tokens"], agent_mod.ANSWER_TOKENS)
        self.assertEqual(reply, "Robert G. Miller founded Future Electronics in Montreal in 1968.")

    def test_company_question_without_model(self):
        self.fake.state = "loading"
        reply, _, cards, _ = collect(self.ag, "Where is Future Electronics based?")
        self.assertEqual(cards[0]["type"], "knowledge")
        self.assertIn("Pointe-Claire", cards[0]["sections"][0]["text"])
        self.assertTrue(reply.startswith("Future Electronics has its headquarters"))
