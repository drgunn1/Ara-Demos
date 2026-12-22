"""The demo agent: Qwen2.5-7B-Instruct on the Ara240 (through the eIQ AAF Connector) with tools
over the demo registry. No Qt here: the GUI and the command line both use Agent.ask().

How a question is answered
  1. Clear requests ("what demos are available?", "are the demos up to date?", "run future
     beets", "stop the network monitor") are recognised by route(); the agent runs that tool
     itself and asks the model only for a short reply about the result. This is faster (one
     model turn instead of two) and the 7B model never picks the wrong tool for them.
  2. Anything else goes to the model with the tools offered (native tool calling, plus tool
     calls the model writes as text, which Qwen does now and then).
  3. Facts (demo names, versions, states, URLs, the weather) are shown exactly as the tools
     returned them, as cards in the GUI; the model's text only comments on them. Questions about
     Future Electronics are answered by the model from the matching sections of the knowledge
     files (knowledge.py), which are shown as a card too. Without the model (still loading,
     or not answering) the agent still answers clear requests, from the tool results alone.
  4. Games played with a game controller (manifest "controller": "bluetooth") are not started
     at once: the screen first asks whether to bring up Bluetooth for a wireless controller and,
     if no controller is paired yet, helps pair one (bluetooth.py does the work).

AGENT_ROUTER=0 sends everything to the model; AGENT_COMMENT=0 skips the model's comment after a
routed tool.
"""
import json
import os
import re
import time

from bluetooth import PAIRING_HELP, Bluetooth, BluetoothError
from knowledge import Knowledge
from llm_client import MAX_PROMPT_TOKENS, LLMError
from news import News, NewsError, topic_of
from registry import NEEDS_ARA
from stocks import Stocks, StockError
from weather import Weather, WeatherError

TOOL_NAMES = ("list_demos", "demo_info", "check_updates", "run_demo", "stop_demo", "install_updates",
              "get_weather", "get_news", "get_stock_price", "about_future_electronics", "bluetooth_status", "bluetooth_on", "pair_controller")
# skip_ask is not offered to the model: the screen's "start without/with a controller" buttons use it
TOOL_ARGS = ("demo", "option", "location", "question", "topic", "query", "symbols", "skip_ask")
USE_ROUTER = os.environ.get("AGENT_ROUTER", "1") != "0"
USE_COMMENT = os.environ.get("AGENT_COMMENT", "1") != "0"
MAX_TOOL_ROUNDS = 3
MAX_TURN_CHARS = 2500        # a reply longer than this has run away
CHARS_PER_TOKEN = 3.2        # rough, for keeping prompts under the connector's limit
REPLY_TOKENS = 300
# The 7B model generates about 4 tokens/s on the Ara240 (prompt: about 100 tokens/s), so a reply
# about a tool result shown on screen anyway is kept to one short sentence.
COMMENT_TOKENS = int(os.environ.get("AGENT_COMMENT_TOKENS", "60"))
# answers about Future Electronics are written by the model (the card shows the source meanwhile)
ANSWER_TOKENS = int(os.environ.get("AGENT_ANSWER_TOKENS", "110"))
UPDATE_CHECK_MAX_AGE = 600   # s: install_updates reuses a check this recent


def needs_controller(m):
    """Is this demo a game played with a (Bluetooth) game controller?"""
    return m.get("controller") == "bluetooth"


def _controllers_text(st):
    if not st["on"]:
        return "Bluetooth is off"
    names = [c["name"] + (" (connected)" if c["connected"] else " (paired, not connected)")
             for c in st["controllers"]]
    return "Bluetooth is on. Game controllers: " + (", ".join(names) if names else "none paired")


def _fn(name, desc, props=None, required=()):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props or {}, "required": list(required)}}}


class ToolResult:
    """What a tool did: text for the model, a card for the screen, and a plain-text answer for
    when there is no model (lead: one sentence; answer: lead + the data in Markdown)."""

    def __init__(self, name, args, llm, card, lead, answer=None):
        self.name, self.args, self.llm, self.card, self.lead = name, args, llm, card, lead
        self.answer = answer or lead


# ---------------------------------------------------------------------------------- tools
class Tools:
    def __init__(self, registry, weather=None, knowledge=None, bluetooth=None, news=None, stocks=None):
        self.reg = registry
        self.weather = weather or Weather()
        self.news = news or News()
        self.stocks = stocks or Stocks()
        self.knowledge = knowledge or Knowledge()
        self.bt = bluetooth or Bluetooth()
        self.last_check = None      # (time, result of check_updates)

    def schemas(self):
        demos = self.reg.visible()
        demo = {"type": "string", "enum": [m["id"] for m in demos], "description": "demo id"}
        opts = sorted({o for m in demos for o in m["options"]})
        run_props = {"demo": demo}
        if opts:
            run_props["option"] = {"type": "string", "enum": opts, "description": "optional way to run it"}
        return [
            _fn("list_demos", "List the demos on this board, with version and whether each is running."),
            _fn("demo_info", "Describe one demo: what it shows and how to use it.", {"demo": demo}, ["demo"]),
            _fn("check_updates", "Check the online feed: are the demos up to date?"),
            _fn("run_demo", "Start a demo.", run_props, ["demo"]),
            _fn("stop_demo", "Stop a running demo.", {"demo": demo}, ["demo"]),
            _fn("install_updates", "Offer to install available demo updates (the user confirms on screen)."),
            _fn("get_weather", "Current weather and the forecast for the next days.",
                {"location": {"type": "string", "description": "city, e.g. 'Toronto' or 'Paris, France'; "
                              "leave out for the local weather"}}),
            _fn("get_news", "The latest news headlines: world news by default, a topic or region, or news "
                "about something.",
                {"topic": {"type": "string", "enum": ["world", "top", "business", "technology", "science",
                                                      "health", "entertainment", "us & canada", "europe",
                                                      "asia", "africa", "middle east", "latin america", "uk"],
                           "description": "leave out for world news"},
                 "query": {"type": "string", "description": "a company, person or subject to find news "
                           "about, e.g. 'NXP'; leave out for general news"}}),
            _fn("get_stock_price", "Current stock prices (may be delayed) of companies, tickers or indexes; "
                "with no symbols, how the stock market is doing (S&P 500, Dow Jones, Nasdaq).",
                {"symbols": {"type": "array", "items": {"type": "string"}, "maxItems": 4,
                             "description": "company names or ticker symbols, e.g. ['NXP', 'NVDA', 'S&P 500']"}}),
            _fn("about_future_electronics", "Facts about Future Electronics (the company that made these "
                "demos): history, owner, locations, products, services, contact.",
                {"question": {"type": "string", "description": "the user's question"}}, ["question"]),
            _fn("bluetooth_status", "Is Bluetooth on, and which wireless game controllers are paired or connected?"),
            _fn("bluetooth_on", "Turn on Bluetooth (loads the btnxpuart driver) so a wireless game controller "
                "can connect."),
            _fn("pair_controller", "Help the user pair (connect) a new wireless game controller over Bluetooth."),
        ]

    def execute(self, name, args):
        args = args if isinstance(args, dict) else {}
        try:
            fn = getattr(self, "_" + name) if name in TOOL_NAMES else None
            if fn is None:
                return ToolResult(name, args, f"error: unknown tool {name}", None,
                                  f"I don't have a tool called {name}.")
            return fn(**{k: v for k, v in args.items() if k in TOOL_ARGS})
        except TypeError as e:   # missing or wrong arguments from the model
            return ToolResult(name, args, f"error: {e}", None, "I didn't get which demo you mean.")
        except WeatherError as e:
            return ToolResult(name, args, f"error: {e}", {"type": "error", "message": f"Weather: {e}"},
                              f"Sorry, I couldn't get the weather: {e}.")
        except NewsError as e:
            return ToolResult(name, args, f"error: {e}", {"type": "error", "message": f"News: {e}"},
                              f"Sorry, I couldn't get the news: {e}.")
        except StockError as e:
            return ToolResult(name, args, f"error: {e}", {"type": "error", "message": f"Stocks: {e}"},
                              f"Sorry, I couldn't get the stock price: {e}.")
        except BluetoothError as e:
            return ToolResult(name, args, f"error: {e}", {"type": "error", "message": f"Bluetooth: {e}"},
                              f"Sorry, I couldn't turn on Bluetooth: {e}")
        except Exception as e:  # noqa: BLE001 - a tool failure must not end the conversation
            return ToolResult(name, args, f"error: {e}", {"type": "error", "message": str(e)},
                              f"Something went wrong: {e}")

    # -- the tools ------------------------------------------------------------------------
    def _list_demos(self):
        st = self.reg.states()
        lines, md = [], []
        for d in st:
            ver = d["installed"] or "not installed"
            lines.append(f"{d['id']} | {d['title']} | {ver} | "
                         f"{'RUNNING' if d['state'] in ('running', 'starting') else d['state']}"
                         + (f" | options: {', '.join(d['options'])}" if d["options"] and d["installed"] else ""))
            md.append(f"- **{d['title']}** ({ver}, {d['state']}): {d['summary']}")
        n = sum(1 for d in st if d["installed"])
        lead = (f"There {'is' if n == 1 else 'are'} {n} {'Ara240 ' if self.reg.ara else ''}demo"
                f"{'s' if n != 1 else ''} on this board."
                if st else "I don't know of any demos yet.")
        off = sum(1 for d in st if d["state"] == NEEDS_ARA)
        if off:
            lead += f" {off} of them need{'s' if off == 1 else ''} an Ara240 module, which isn't connected."
        return ToolResult("list_demos", {}, "\n".join(lines) or "no demos", {"type": "demos", "demos": st},
                          lead, lead + "\n\n" + "\n".join(md))

    def _demo(self, demo):
        m = self.reg.demos.get(demo) or self.reg.find(demo)
        if not m or m.get("hidden"):
            raise LookupError(f"there is no demo called '{demo}' "
                              f"(demos: {', '.join(x['id'] for x in self.reg.visible())})")
        return m

    def _demo_info(self, demo):
        m = self._demo(demo)
        st = next((d for d in self.reg.states() if d["id"] == m["id"]), {})
        how = {"gui": "It opens full screen on this display; close it with Esc or Q to come back here.",
               "web": "It runs as a service with a web dashboard"
                      + (f" at {st.get('url')}" if st.get("url") else "") + "."}.get(m["kind"], "")
        opts = f" Options: {', '.join(sorted(m['options']))}." if m["options"] else ""
        details = m.get("details") or m.get("summary", "")
        card = {"type": "info", "id": m["id"], "title": m["title"], "details": details, "how": how + opts,
                "installed": st.get("installed"), "state": st.get("state")}
        running = {"running": "it IS running now", "starting": "it is starting now"}.get(
            st.get("state"), "it is NOT running now")
        llm = (f"{m['title']}. Installed: {st.get('installed') or 'no'}; {running}. {details} {how}{opts}")
        return ToolResult("demo_info", {"demo": m["id"]}, llm, card, m.get("summary", m["title"]),
                          f"**{m['title']}**: {details}\n\n{how}{opts}")

    def _check_updates(self, refresh=True):
        res = self.reg.check_updates(refresh=refresh)
        self.last_check = (time.monotonic(), res)
        ups, err = res["updates"], res["error"]
        inst = "; ".join(f"{t} {v}" for t, v in res["installed"].items())
        if err:
            lead = f"I couldn't reach the update feed: {err.splitlines()[0][:200]}"
            llm = f"error: {err[:300]}. Installed: {inst}"
        elif ups:
            lead = f"{len(ups)} update{'s are' if len(ups) != 1 else ' is'} available."
            llm = "updates available: " + "; ".join(f"{u['demo']} ({u['package']}) {u['installed']} -> "
                                                    f"{u['candidate']}" for u in ups)
        else:
            lead = "All the demos are up to date."
            llm = f"all up to date. Installed: {inst}"
        if res.get("not_installed"):
            llm += f". In the feed but not installed: {', '.join(res['not_installed'])}"
        md = "\n".join(f"- **{u['demo']}** `{u['package']}`: {u['installed']} → {u['candidate']}" for u in ups)
        return ToolResult("check_updates", {}, llm, dict(res, type="updates"), lead,
                          lead + ("\n\n" + md if md else ""))

    def _run_demo(self, demo, option=None, skip_ask=False):
        m = self._demo(demo)
        if needs_controller(m) and not skip_ask and self.reg.run_state(m) not in ("running", "starting"):
            st = self.bt.status()
            if not st["connected"]:
                # ask on screen first: bring up Bluetooth (and pair a controller) or start without
                args = {"demo": m["id"], **({"option": option} if option else {})}
                lead = (f"{m['title']} is played with a game controller. Do you want to "
                        + ("connect your wireless controller" if st["on"] else "turn on Bluetooth")
                        + " first? Choose on the screen.")
                return ToolResult("run_demo", args,
                                  f"not started yet: waiting for the user to choose on screen whether to "
                                  f"{'connect' if st['on'] else 'turn on Bluetooth for'} a wireless game "
                                  f"controller before starting {m['title']}. {_controllers_text(st)}.",
                                  {"type": "controller", "mode": "ask", "id": m["id"], "title": m["title"],
                                   "option": option, "status": st}, lead)
        opts = [option] if option else []
        r = self.reg.start(m["id"], opts)
        card = dict(r, type="action", action="run", title=m["title"])
        llm = ("ok: " if r["ok"] else "failed: ") + r["message"]
        return ToolResult("run_demo", {"demo": m["id"], **({"option": option} if option else {})},
                          llm, card, r["message"])

    def _stop_demo(self, demo):
        m = self._demo(demo)
        r = self.reg.stop(m["id"])
        return ToolResult("stop_demo", {"demo": m["id"]}, ("ok: " if r["ok"] else "failed: ") + r["message"],
                          dict(r, type="action", action="stop", title=m["title"]), r["message"])

    def _get_weather(self, location=None):
        rep = self.weather.report(location)
        t, w, _ = self.weather.units_of(rep)
        c = rep["current"]
        lead = f"It's {c['temp']:.0f}{t} and {c['text']} in {rep['location'].split(',')[0]} right now."
        md = "\n".join(f"- {d['label']}: {d['text']}, {d['high']:.0f}{t} / {d['low']:.0f}{t}" for d in rep["days"])
        return ToolResult("get_weather", {"location": location} if location else {},
                          self.weather.summary(rep), dict(rep, type="weather"), lead, lead + "\n\n" + md)

    def _get_news(self, topic=None, query=None):
        rep = self.news.headlines(topic, query)
        args = {k: v for k, v in (("topic", topic), ("query", query)) if v}
        if rep["query"]:
            lead = f"Here's the latest news about {rep['query']}."
        else:
            what = (rep["title"][0].lower() + rep["title"][1:]).replace(" news", " headlines")
            lead = f"Here are the latest {what} from {rep['source']}."
        md = "\n".join(f"- {i['title']}" for i in rep["items"][:5])
        return ToolResult("get_news", args, self.news.summary(rep), dict(rep, type="news"), lead,
                          lead + "\n\n" + md)

    def _get_stock_price(self, symbols=None):
        if isinstance(symbols, str):
            symbols = [x for x in re.split(r"\s*,\s*|\s+and\s+", symbols) if x]
        rep = self.stocks.quotes(symbols or [])
        parts = []
        for q in rep["quotes"]:
            ch = f", {'up' if q['change'] >= 0 else 'down'} {abs(q['change_pct']):.1f}%" \
                if q["change"] is not None else ""
            parts.append(f"{q['name'] if q['kind'] == 'INDEX' else q['symbol']} is at "
                         f"{Stocks.price_text(q)}{ch}")
        lead = ("; ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]) + "."
        lead = lead[0].upper() + lead[1:]
        if rep["notes"]:
            lead = rep["notes"][0] + " " + lead
        if rep["missing"]:
            lead += f" I couldn't find {', '.join(rep['missing'])}."
        return ToolResult("get_stock_price", {"symbols": symbols} if symbols else {},
                          Stocks.summary(rep), dict(rep, type="stocks"), lead)

    def _about_future_electronics(self, question=""):
        secs = self.knowledge.search(question or "Future Electronics")
        if not secs:
            return ToolResult("about_future_electronics", {"question": question},
                              "no information available", None,
                              "I don't have information about Future Electronics on this board. "
                              "See www.futureelectronics.com.")
        llm = "\n".join(f"[{s['title']}] {s['text']}" for s in secs)
        first = re.match(r"(.+?[.!?])(\s|$)", secs[0]["text"])
        lead = first.group(1) if first else secs[0]["text"][:200]
        return ToolResult("about_future_electronics", {"question": question}, llm,
                          {"type": "knowledge", "sections": [{"title": s["title"], "text": s["text"]} for s in secs]},
                          lead, "\n\n".join(f"**{s['title']}**: {s['text']}" for s in secs))

    def _bluetooth_status(self):
        st = self.bt.status()
        if not st["on"]:
            lead = "Bluetooth is off. Ask me to turn it on to connect a wireless controller."
        elif st["connected"]:
            lead = f"Bluetooth is on and your {st['connected'][0]['name']} is connected."
        elif st["controllers"]:
            lead = (f"Bluetooth is on. Your {st['controllers'][0]['name']} is paired but not connected: "
                    "switch it on to connect it.")
        else:
            lead = "Bluetooth is on, but no game controller is paired yet."
        return ToolResult("bluetooth_status", {}, _controllers_text(st),
                          {"type": "controller", "mode": "status", "status": st}, lead)

    def _bluetooth_on(self):
        st = self.bt.up()
        if st["connected"]:
            lead = f"Bluetooth is on and your {st['connected'][0]['name']} is connected."
        elif st["controllers"]:
            lead = f"Bluetooth is on. Switch on your {st['controllers'][0]['name']} and it connects by itself."
        else:
            lead = "Bluetooth is on. No game controller is paired yet: I can help you pair one."
        return ToolResult("bluetooth_on", {}, "ok: " + _controllers_text(st),
                          {"type": "controller", "mode": "on", "status": st}, lead)

    def _pair_controller(self):
        st = self.bt.up()
        steps = "; ".join(f"{n}: {h}" for n, h in PAIRING_HELP[:2])
        lead = ("Put your controller in pairing mode, then tap **Search for controllers**. " + steps + ".")
        return ToolResult("pair_controller", {}, "Bluetooth is on; the screen shows how to put a controller in "
                          "pairing mode and a Search button. " + _controllers_text(st),
                          {"type": "controller", "mode": "pair", "status": st}, lead)

    def _install_updates(self):
        if self.last_check and time.monotonic() - self.last_check[0] < UPDATE_CHECK_MAX_AGE \
                and not self.last_check[1]["error"]:
            res = self.last_check[1]
        else:
            res = self._check_updates().card
        if res["error"]:
            return ToolResult("install_updates", {}, f"error: {res['error'][:300]}",
                              dict(res, type="updates"), f"I couldn't reach the update feed: {res['error'][:200]}")
        ups = res["updates"]
        if not ups:
            return ToolResult("install_updates", {}, "nothing to install, all up to date",
                              dict(res, type="updates"), "Everything is already up to date.")
        lst = ", ".join(f"{u['demo']} {u['candidate']}" for u in ups)
        return ToolResult("install_updates", {}, f"waiting for the user to tap Install on screen: {lst}",
                          {"type": "install_confirm", "updates": ups, "news": res.get("news")},
                          f"I can install {len(ups)} update{'s' if len(ups) != 1 else ''} ({lst}). "
                          "Tap **Install now** to start.")


# ---------------------------------------------------------------------------------- router
_UPDATE_INSTALL = re.compile(r"\b(install|apply|get|download|do)\b.*\b(updates?|upgrades?|new versions?)\b"
                             r"|\bupdate (them|it|everything|all|the demos|now)\b|\bupgrade\b")
_UPDATE_CHECK = re.compile(r"up[\s-]?to[\s-]?date|\bupdates?\b|\bupgrad|\blatest\b|\bnewer\b|out[\s-]?of[\s-]?date"
                           r"|\boutdated\b|new versions?|what'?s new")
_STOP = re.compile(r"\b(stop|close|quit|exit|end|kill|shut|turn off)\b")
_RUN = re.compile(r"\b(run|start|launch|open|play|show|try|fire up|demo it|turn on)\b")
_ASK_ABOUT = re.compile(r"\b(what|tell|describe|explain|how|about|info|which|why|does|difference)\b")
_STATUS = re.compile(r"\b(running|active|on|up|started|status|state|working|installed)\b")
_LIST = re.compile(r"\b(demos?|available|installed|list|options|what can (you|i) (do|run|show|try))\b")
_WEATHER = re.compile(r"\b(weather|temperature|forecast|raining|rain|snowing|snow|sunny|umbrella|degrees|"
                      r"windy|humid(ity)?|how (cold|hot|warm) is it|is it (cold|hot|warm))\b")
_PLACE = re.compile(r"\b(?:in|at|for|near|around)\s+([a-z][a-z .,'-]*?)\s*"
                    r"(?:\b(?:today|tomorrow|tonight|now|right now|this|next|on|later|currently)\b|[?!.]|$)")
_NOT_PLACE = re.compile(r"^(the )?(today|tomorrow|tonight|now|weekend|week|morning|afternoon|evening|night|moment|day|days|here|"
                        r"outside|celsius|fahrenheit|general)$")
_NEWS = re.compile(r"\bnews\b|\bheadlines?\b|\bcurrent events\b|\bnews ?stor(y|ies)\b"
                   r"|what'?s (happening|going on) (in|around) the world|\bin the news\b")
_NEWS_ABOUT = re.compile(r"\b(?:news|headlines?|stories|stor(?:y|ies))\s+(?:about|on|regarding|for|from|in|of)\s+"
                         r"(?:the\s+)?(.+?)\s*(?:\b(?:today|now|right now|this week|lately|recently)\b|[?!.]|$)")
_NEWS_BEFORE = re.compile(r"(?:any|the|latest|recent|today'?s)?\s*([a-z][a-z0-9 .&'-]*?)\s+(?:news|headlines?)\b")
_NOT_NEWS_WORDS = re.compile(r"^(?:(?:what'?s|what is|what are|show|tell|give|get|me|us|the|in|any|some|latest|recent|"
                             r"today'?s|top|good|bad|new|current|most|important|big|biggest|world|global|"
                             r"international|breaking|is|are|there|can|you|please|check|read)\s*)+$")
_STOCKS = re.compile(r"\b(stocks?|shares?|share price|ticker|trading at|market cap|nasdaq|dow jones|the dow|"
                     r"s ?& ?p|sp ?500|tsx|stock ?market|bitcoin|ethereum|crypto)\b"
                     r"|\bhow (is|are|'?s) the markets?\b|\bmarkets? (today|doing|right now)\b")
_STOCK_FILLER = re.compile(
    r"\b(what'?s|what is|what are|how'?s|how is|how are|how did|how'?re|tell me|show me|show|give me|get me|get|"
    r"check|look up|find|can you|could you|please|i want to know|i'?d like to know|me|the|a|an|current|currently|"
    r"latest|today'?s?|right now|now|this morning|at the moment|price|prices|value|worth|stocks?|shares?|"
    r"share price|stock price|ticker|symbol|quotes?|trading at|trading|doing|performing|of|for|on|in|at|is|are|"
    r"did|do|does|its|their|market cap|how much|compare|up|down|going|cost|costs|change|changed|move|moving|"
    r"higher|lower|right|so far|this week|should|i|we|buy|buying|sell|selling|invest|investing|investment|hold|"
    r"good|great|bad|time|idea|to|into|worth it|it|recommend|predict|will|go|rise|fall|drop|crash|any|more|"
    r"think|you|about)\b|'s\b|[?!.]", re.I)
# a stock question asking for advice: the price is shown, the model doesn't comment
_ADVICE = re.compile(r"\b(should (i|we)|buy|sell|invest(ing|ment)?|hold|short it|good (time|idea|investment|buy|pick)"
                     r"|worth (buying|it)|recommend|predict|forecast|price target|will (it|they|\w+) (go|rise|fall|"
                     r"drop|crash|recover))\b", re.I)
ADVICE_LEAD = "I can't give investment advice, but here's where it stands: "
_MARKET_WORDS = re.compile(r"^(the )?(stock )?markets?( today)?$|^$")


def stock_names(text):
    """Company names, tickers or indexes a stock question names ("NXP and Nvidia stock" ->
    ["NXP", "Nvidia"]); [] for the market as a whole."""
    s = re.sub(r"\s+", " ", _STOCK_FILLER.sub(" ", text)).strip(" ,")
    if _MARKET_WORDS.match(s.lower()):
        return []
    parts = [p.strip(" ,'\"") for p in re.split(r"\s*,\s*|\s+(?:and|vs\.?|versus|or|compared to|&(?!\s*p))\s+", s)]
    return [p for p in parts if p and not _MARKET_WORDS.match(p.lower())][:4]


_BLUETOOTH = re.compile(r"\bbluetooth\b|\bbtnxpuart\b|\b(game ?)?controllers?\b|\bgame ?pads?\b|\bjoysticks?\b|\bjoy-?pads?\b"
                        r"|\bxbox\b|\bdual ?(shock|sense)\b")
_PAIR = re.compile(r"\b(pair|pairing|connect|sync|add|set ?up|hook up|link)\b")
_BT_ON = re.compile(r"\b(turn on|switch on|enable|start|bring up|activate|power on|load|on)\b")
_COMPANY = re.compile(r"future electronics|\bfuture\b|\byour company\b|\bwt micro|\bwho (made|built|makes|created) "
                      r"(you|this|these)|\bdistributor\b|\bfae\b|\bline ?card\b"
                      r"|\b(quote|quotes|pricing|price|prices|buy|purchase|order|sales (rep|office|team|representative)"
                      r"|contact (you|someone|sales)|samples?|lead times?)\b")


def weather_place(text):
    """The place a weather question names ("weather in Paris, France tomorrow" -> "paris, france")."""
    m = _PLACE.search(text.lower())
    if not m:
        return None
    place = m.group(1).strip(" ,.'-")
    return None if not place or _NOT_PLACE.match(place) else place


def news_args(text):
    """get_news arguments for a news question: {} (world news), {"topic": ...} or {"query": ...}."""
    s = text.strip()
    t = s.lower()
    m = _NEWS_ABOUT.search(t)
    words = m.group(1).strip(" ,.'-") if m else None
    if not words:
        b = _NEWS_BEFORE.search(t)        # "tech news", "Canadian headlines", "NXP news"
        if b and not _NOT_NEWS_WORDS.match(b.group(1).strip()):
            words = re.sub(r"^.*\b(?:latest|recent|any|the|some|me|today'?s|top)\s+", "", b.group(1)).strip()
    if not words or _NOT_NEWS_WORDS.match(words) or words in ("world", "the world"):
        return {}
    topic = topic_of(words)
    if topic:
        return {"topic": topic}
    i = t.find(words)                     # the words as typed ("NXP", not "nxp")
    return {"query": s[i:i + len(words)] if i >= 0 else words}


def route(text, reg):
    """(tool, args) for a clear request, or None to let the model decide."""
    t = text.lower()
    named = [m for m in reg.find_in_text(text) if not m.get("hidden")]
    demo = named[0] if named else None
    if not demo and _WEATHER.search(t):
        place = weather_place(text)
        return "get_weather", ({"location": place} if place else {})
    if not demo and _NEWS.search(t) and not re.search(r"\b(demos?|updates?|versions?)\b", t):
        return "get_news", news_args(text)
    if not demo and _STOCKS.search(t):
        names = stock_names(text)
        return "get_stock_price", ({"symbols": names} if names else {})
    if not demo and _BLUETOOTH.search(t) and not _UPDATE_CHECK.search(t):
        if _PAIR.search(t):
            return "pair_controller", {}
        if _BT_ON.search(t) and not re.search(r"\b(is|are)\b", t.split(" ")[0]):
            return "bluetooth_on", {}
        return "bluetooth_status", {}
    if not demo and _COMPANY.search(t) and not _UPDATE_CHECK.search(t):
        return "about_future_electronics", {"question": text.strip()}
    if _UPDATE_INSTALL.search(t) and not _ASK_ABOUT.search(t.split(" ")[0]):
        return "install_updates", {}
    if _UPDATE_CHECK.search(t) and not (demo and _RUN.search(t)):
        return "check_updates", {}
    if demo and _STOP.search(t):
        return "stop_demo", {"demo": demo["id"]}
    if demo and _RUN.search(t) and not re.search(r"\b(what|how|why|describe|explain|tell me about)\b", t):
        args = {"demo": demo["id"]}
        words = demo.get("option_words", {})
        for opt in demo["options"]:
            for w in [opt] + words.get(opt, []):
                if re.search(rf"\b{re.escape(w.lower())}\b", t):
                    args["option"] = opt
                    break
            if "option" in args:
                break
        return "run_demo", args
    if demo and (_ASK_ABOUT.search(t) or _STATUS.search(t)):
        return "demo_info", {"demo": demo["id"]}
    if not demo and _LIST.search(t):
        return "list_demos", {}
    return None


# ---------------------------------------------------------------------------------- cleanup
_TOOLS_RE = "(?:" + "|".join(TOOL_NAMES) + ")"
_CUT_RE = re.compile(r"<tool_call>|<\|im_(?:start|end)\|>|<\|endoftext\|>|\n[ \t]*(?:user|assistant|system)[ \t]*\n",
                     re.I)
_BARE_CALL_RE = re.compile(r'\{\s*"name"\s*:\s*"\w+"\s*,\s*"arguments"\s*:\s*\{[^{}]*\}\s*\}')
_FUNC_CALL_RE = re.compile(r"`?\b" + _TOOLS_RE + r"\s*(?:\([^()\n]*\)|\{[^{}\n]*\})`?")
_IMAGE_RE = re.compile(r"!\[[^\]\n]*\]\([^)\n]*\)")
_RUNAWAY_RE = re.compile(r"data:image|base64,|\S{150,}|(.{12,}?)\1{4,}", re.S)


def clean_text(text, partial=False):
    """Text of a model turn as it should be shown: no tool-call markup, invented images or
    invented next turns. partial=True (while streaming) also holds back the unfinished end."""
    m = _CUT_RE.search(text)
    if m:
        text = text[:m.start()]
    if partial:
        stripped = text.lstrip()
        if stripped.startswith("{") or stripped.startswith("`{"):
            return ""                                   # likely a tool call as JSON: wait
        text = re.sub(r"<[^>\s]*$", "", text)           # a tag being written
        text = re.sub(r"`?\b[a-z]+_[a-z_]*\s*[({][^)}\n]*$", "", text)   # a call being written
        text = re.sub(r"!\[[^\n]*$", "", text)          # an image being written
        text = re.sub(r"\S+$", "", text).rstrip()       # the word still being written
    text = _BARE_CALL_RE.sub("", text)
    text = _FUNC_CALL_RE.sub("", text)
    text = _IMAGE_RE.sub("", text)
    text = re.sub(r"^\s*!+\s*", "", text)               # the connector often opens with "!"
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text if partial else text.strip()


class StreamFilter:
    """Feeds streamed deltas through clean_text and passes on only the new clean text."""

    def __init__(self, emit):
        self.emit, self.raw, self.shown = emit, "", ""

    def feed(self, delta):
        self.raw += delta
        self._push(clean_text(self.raw, partial=True))

    def finish(self):
        self._push(clean_text(self.raw))
        return clean_text(self.raw)

    def _push(self, clean):
        if clean.startswith(self.shown) and len(clean) > len(self.shown):
            self.emit(clean[len(self.shown):])
            self.shown = clean

    def runaway(self):
        return len(self.raw) > MAX_TURN_CHARS or bool(_RUNAWAY_RE.search(self.raw[-600:]))


def text_tool_calls(text):
    """Tool calls the model wrote as text: <tool_call>{...}</tool_call>, bare JSON or
    run_demo(demo="future-beets") / run_demo("future-beets") / list_demos()."""
    calls = []
    dec = json.JSONDecoder()
    for m in re.finditer(r'\{\s*"name"\s*:', text):
        try:
            obj, _ = dec.raw_decode(text[m.start():])
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("name") in TOOL_NAMES:
            args = obj.get("arguments", obj.get("parameters", {}))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            calls.append({"id": "", "name": obj["name"], "arguments": json.dumps(args or {})})
    if calls:
        return calls
    for m in re.finditer(r"\b(" + "|".join(TOOL_NAMES) + r")\s*\(([^()\n]*)\)", text):
        name, inner = m.group(1), m.group(2).strip()
        args = {}
        for k, v in re.findall(r'(\w+)\s*=\s*["\']([^"\']*)["\']', inner):
            args[k] = v
        if not args and inner:
            pos = re.findall(r'["\']([^"\']+)["\']', inner)
            if pos and name in ("demo_info", "run_demo", "stop_demo"):
                args["demo"] = pos[0]
        calls.append({"id": "", "name": name, "arguments": json.dumps(args)})
    return calls


# ---------------------------------------------------------------------------------- agent
class Agent:
    def __init__(self, registry, llm, llm_ready=lambda: True, weather=None, knowledge=None, bluetooth=None,
                 news=None, stocks=None):
        self.reg = registry
        self.llm = llm
        self.llm_ready = llm_ready
        self.tools = Tools(registry, weather, knowledge, bluetooth, news, stocks)
        self.history = []           # [{"role": "user"|"assistant", "content": str}]
        self.last_facts = ""        # the last tool result, for follow-up questions
        self._cached = None         # the start of the connector's last request, if it had the tools (see prime)
        self._stop = False

    def stop(self):
        self._stop = True

    # -- prompt ---------------------------------------------------------------------------
    def system_prompt(self):
        demos = "\n".join(f"- {m['id']}: {m['title']}"
                          + (f" (options: {', '.join(sorted(m['options']))})" if m["options"] else "")
                          for m in self.reg.visible())
        facts = f"\nLatest tool result: {self.last_facts}" if self.last_facts else ""
        return ("You are the Future Electronics demo assistant on an NXP i.MX95 FRDM board with an "
                "NXP Ara240 NPU. You are Qwen2.5-7B-Instruct running on the Ara240 itself, with no cloud. "
                "You help people find, update and run the Ara240 demos:\n" + demos + "\n"
                "You can also give the weather (get_weather), the latest news headlines (get_news), stock prices (get_stock_price) and answer questions about Future Electronics "
                "(about_future_electronics); for buying parts, prices, quotes, samples or contacts, call "
                "about_future_electronics. For wireless game controllers use bluetooth_status, bluetooth_on "
                "and pair_controller. "
                "Never give investment advice or predict prices. Use the tools for facts; never guess versions, states, demo names, the weather, the news, stock prices or facts "
                "about Future Electronics. The screen shows "
                "tool results as cards, so don't repeat lists or version numbers: reply in one to three "
                "short, friendly sentences. Never write URLs no tool gave you, images or code." + facts)

    def comment_prompt(self):
        """A short system prompt for the reply about a tool result (less to read: faster)."""
        return ("You are the Future Electronics demo assistant, running as Qwen2.5-7B on an NXP Ara240 "
                "NPU on an NXP i.MX95 board. The screen already shows the tool result to the user. "
                "Reply to the user in ONE short, friendly sentence (at most 25 words) about it. "
                "Do not repeat version numbers or lists. Never give investment advice or predict prices. "
                "No URLs, images or code.")

    def answer_prompt(self):
        """For a question about Future Electronics: answer it from the tool result only."""
        return ("You are the Future Electronics demo assistant on an NXP i.MX95 board. Answer the user's "
                "question about Future Electronics in one to three short sentences, using ONLY the "
                "information in the tool result. If the answer isn't there, say you don't know and suggest "
                "www.futureelectronics.com or a Future Electronics sales representative. No other URLs.")

    def _budget_messages(self, system, extra):
        """System prompt + as much recent history as fits + extra messages."""
        tools_chars = len(json.dumps(self.tools.schemas()))
        budget = (MAX_PROMPT_TOKENS - REPLY_TOKENS - 60) * CHARS_PER_TOKEN - tools_chars - len(system) \
            - sum(len(json.dumps(m)) for m in extra)
        hist = []
        for msg in reversed(self.history[-8:]):
            size = len(msg["content"]) + 20
            if size > budget:
                break
            hist.insert(0, msg)
            budget -= size
        while hist and hist[0]["role"] != "user":
            hist.pop(0)
        return [{"role": "system", "content": system}] + hist + extra

    # -- one question ---------------------------------------------------------------------
    def ask(self, text, emit):
        """Answer one question. emit(kind, data) is called with:
          ("status", str)    what the agent is doing (show it as a hint)
          ("text", str)      more reply text (stream it into the reply)
          ("card", dict)     a tool result to show (see Tools for the shapes)
          ("done", str)      the whole reply text; the last event
        """
        self._stop = False
        text = text.strip()
        results, reply = [], ""
        try:
            reply = self._answer(text, emit, results)
        except LLMError as e:
            print(f"[agent] model error: {e}", flush=True)
            if not results:
                routed = route(text, self.reg)
                if routed:
                    results.append(self._run_tool(*routed, emit=emit))
            reply = " ".join(r.lead for r in results) or (
                "The AI model didn't answer this time. You can still tap the buttons on the right, "
                "or ask me which demos are available, whether they're up to date, or to run one.")
            emit("text", reply)
        self.history += [{"role": "user", "content": text},
                         {"role": "assistant", "content": reply or "(done)"}]
        del self.history[:-12]
        emit("done", reply)
        return reply

    @staticmethod
    def _stock_reply(text, r):
        """A fixed reply for a stock question the model shouldn't comment on: one asking for advice
        (buy, sell, will it go up?) or one whose prices couldn't be found."""
        if r.name != "get_stock_price":
            return None
        if (r.card or {}).get("type") == "error":
            return r.lead
        if _ADVICE.search(text):
            return ADVICE_LEAD + r.lead
        return None

    def _run_tool(self, name, args, emit, call_id=None):
        hints = {"check_updates": "Checking the update feed…", "install_updates": "Checking the update feed…",
                 "run_demo": "Starting the demo…", "stop_demo": "Stopping the demo…",
                 "get_weather": "Checking the weather…", "get_news": "Getting the latest news…", "get_stock_price": "Checking stock prices…", "bluetooth_on": "Turning on Bluetooth…",
                 "pair_controller": "Turning on Bluetooth…", "bluetooth_status": "Checking Bluetooth…"}
        emit("status", hints.get(name, "Looking that up…"))
        print(f"[agent] tool {name}({json.dumps(args)})", flush=True)
        r = self.tools.execute(name, args)
        if r.card:
            emit("card", r.card)
        self.last_facts = f"{name}: {r.llm}"[:400]
        return r

    def _answer(self, text, emit, results):
        routed = route(text, self.reg) if USE_ROUTER else None
        ready = self.llm_ready()
        if not ready:
            if routed:
                r = self._run_tool(*routed, emit=emit)
                results.append(r)
                lead = self._stock_reply(text, r) or r.lead
                emit("text", lead)
                return lead
            why = ("The AI model isn't ready yet (it may still be loading onto the Ara240). Meanwhile I can "
                   if self.reg.ara else
                   "I can't answer that: the AI model needs an Ara240 module, and this board has none. I can ")
            msg = (why +
                   "tell you which demos are available, check for updates, start or stop a demo by name, "
                   "or give you the weather, the news and stock prices.")
            emit("text", msg)
            return msg

        if routed:
            r = self._run_tool(*routed, emit=emit)
            results.append(r)
            fixed = self._stock_reply(text, r)
            if fixed:
                emit("text", fixed)
                return fixed
            if not USE_COMMENT:
                emit("text", r.lead)
                return r.lead
            call = {"id": "call_0", "type": "function",
                    "function": {"name": r.name, "arguments": json.dumps(r.args)}}
            extra = [{"role": "user", "content": text},
                     {"role": "assistant", "content": "", "tool_calls": [call]},
                     {"role": "tool", "tool_call_id": "call_0", "name": r.name, "content": r.llm[:900]}]
            emit("status", "Thinking on the Ara240…")
            if r.name == "about_future_electronics":
                prompt, tokens = self.answer_prompt(), ANSWER_TOKENS
            else:
                prompt, tokens = self.comment_prompt(), COMMENT_TOKENS
            reply = self._model_turn(self._budget_messages(prompt, extra), None, emit, max_tokens=tokens)[0]
            if not reply:
                emit("text", r.lead)
                reply = r.lead
            return reply

        # the model chooses the tools
        messages = self._budget_messages(self.system_prompt(), [{"role": "user", "content": text}])
        seen, reply = set(), ""
        for rnd in range(MAX_TOOL_ROUNDS + 1):
            emit("status", "Thinking on the Ara240…")
            tools = self.tools.schemas() if rnd < MAX_TOOL_ROUNDS else None
            reply, calls = self._model_turn(messages, tools, emit)
            calls = [c for c in calls if c["name"] in TOOL_NAMES]
            new = [c for c in calls if (c["name"], c["arguments"]) not in seen][:2]
            if not new or self._stop:
                break
            tc_msgs, tool_msgs = [], []
            for i, c in enumerate(new):
                seen.add((c["name"], c["arguments"]))
                try:
                    args = json.loads(c["arguments"] or "{}")
                except ValueError:
                    args = {}
                cid = c["id"] or f"call_{rnd}_{i}"
                r = self._run_tool(c["name"], args, emit=emit)
                results.append(r)
                tc_msgs.append({"id": cid, "type": "function",
                                "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}})
                tool_msgs.append({"role": "tool", "tool_call_id": cid, "name": c["name"], "content": r.llm[:900]})
            messages += [{"role": "assistant", "content": reply or "", "tool_calls": tc_msgs}] + tool_msgs
            if reply:
                emit("text", "\n\n")
            if all(r.name in ("run_demo", "stop_demo", "install_updates", "bluetooth_on", "pair_controller")
                   for r in results[-len(new):]):
                # an action: one short reply about it, no more tools
                emit("status", "Thinking on the Ara240…")
                messages[0] = {"role": "system", "content": self.comment_prompt()}
                reply = self._model_turn(messages, None, emit, max_tokens=COMMENT_TOKENS)[0]
                break
        if not reply and results:
            reply = " ".join(r.lead for r in results[-2:])
            emit("text", reply)
        if not reply:
            reply = "Sorry, I didn't get that. Ask me which demos are available, whether they're up to date, or to run one."
            emit("text", reply)
        return reply

    def warm_up(self):
        """A one-token request with the tools, as soon as the model is ready. At the first request
        with tools, the eIQ AAF Connector builds the index it uses to keep tool calls well-formed
        (about 45 s on the i.MX95) and keeps it until it restarts: done here, the first question
        that the model answers itself doesn't wait for it. Returns the seconds it took."""
        self._cached = None
        return self.prime()

    def prime(self):
        """Have the connector read this agent's prompt (system prompt, tools, history) again, if its
        last request with the tools started differently: a one-token request. The connector keeps
        what it read for the previous request and reuses the part the next one starts with, and the
        system prompt with the tools is about 1,500 tokens (12-13 s on the Ara240). Primed after a
        question that ended with another prompt (a reply about a tool result, a changed "latest
        tool result"), the next question the model answers itself starts in 1.5-2.5 s instead.
        Returns the seconds it took, or None if the connector already had it, or if another demo
        that uses the model is running: the connector doesn't keep two requests at a time apart
        (each answer gets words from the other), so this mustn't send one behind its back."""
        if self.reg.model_users():
            return None
        messages = self._budget_messages(self.system_prompt(), [{"role": "user", "content": "Hi"}])
        c = self._cached
        if c and c[0] == messages[0] and (len(messages) == 2 or (len(c) > 1 and c[1] == messages[1])):
            return None   # same system prompt, and the history starts the same (or there is none)
        t0 = time.monotonic()
        self.llm.chat(messages, tools=self.tools.schemas(), max_tokens=1)
        self._cached = messages[:2]
        return time.monotonic() - t0

    def _model_turn(self, messages, tools, emit, max_tokens=REPLY_TOKENS):
        """One streamed model turn: (clean text, tool calls)."""
        shown = []

        def out(t):
            shown.append(t)
            emit("text", t)

        f = StreamFilter(out)
        # what the connector will have read (see prime): this prompt start with the tools, or another
        self._cached = [dict(m) for m in messages[:2]] if tools else None
        raw, calls = self.llm.chat(messages, tools=tools, max_tokens=max_tokens, on_text=f.feed,
                                   should_stop=lambda: self._stop or f.runaway())
        if f.runaway():
            print("[agent] runaway model output stopped", flush=True)
            return "".join(shown).strip(), []
        clean = f.finish()
        if max_tokens < REPLY_TOKENS and clean and clean[-1] not in ".!?)":
            # cut off by the token limit: keep the complete sentences (the GUI replaces the text on done)
            m = re.match(r"(.*[.!?])\s", clean + " ", re.S)
            if m:
                clean = m.group(1)
        if tools and not calls:
            calls = text_tool_calls(raw)
        return clean, calls
