"""The Snow Finder agent: Qwen2.5-7B-Instruct on the Ara240 (through the eIQ AAF Connector) with two
tools over the snow data. No Qt here: the window and the command line both use Agent.ask().

How a question is answered
  1. Clear requests are recognised by route() and the agent runs the tool itself: "where's the
     best powder?" / "best snow in Europe this weekend?" -> top_resorts; a question that names a
     resort ("how's Whistler?", "Zermatt or Verbier?") -> resort_report for each. The model then
     only writes a short verdict about the result: one model turn instead of two, and the 7B model
     never picks the wrong tool for these.
  2. Anything else goes to the model with the tools offered (native tool calling, plus tool calls
     the model writes as text, which Qwen does now and then). A resort that isn't in resorts.json
     is looked up by name (Open-Meteo geocoding).
  3. Numbers are shown exactly as the tools returned them, as cards; the model's text only
     comments on them (the 7B model misquotes numbers now and then). Without the model (still
     loading, or not answering) clear requests are still answered, from the tool results alone.

SNOW_ROUTER=0 sends everything to the model; SNOW_COMMENT=0 skips the model's verdict.
"""
import json
import os
import re
import threading
import time

from llm_client import MAX_PROMPT_TOKENS, LLMError
from snow import PERIOD_HOURS, PERIODS, REGIONS, SnowData, SnowError, period_title

TOOL_NAMES = ("top_resorts", "resort_report")
TOOL_ARGS = ("region", "period", "resort", "open_only", "focus")
USE_ROUTER = os.environ.get("SNOW_ROUTER", "1") != "0"
USE_COMMENT = os.environ.get("SNOW_COMMENT", "1") != "0"
MAX_TURN_CHARS = 2000        # a reply longer than this has run away
CHARS_PER_TOKEN = 3.2        # rough, for keeping prompts under the connector's limit
REPLY_TOKENS = 200
# The 7B model writes about 4 tokens/s on the Ara240 (it reads the prompt at about 100 tokens/s),
# so the verdict about a result already on screen is kept short.
VERDICT_TOKENS = int(os.environ.get("SNOW_VERDICT_TOKENS", "70"))


def _fn(name, desc, props=None, required=()):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props or {}, "required": list(required)}}}


class ToolResult:
    """What a tool did: text for the model, a card for the screen, and a one-sentence lead for
    when there is no model."""

    def __init__(self, name, args, llm, card, lead):
        self.name, self.args, self.llm, self.card, self.lead = name, args, llm, card, lead


# ---------------------------------------------------------------------------------- tools
class Tools:
    def __init__(self, snow):
        self.snow = snow

    @staticmethod
    def schemas():
        return [
            _fn("top_resorts", "The ski resorts with the most new snow, to decide where to go skiing.",
                {"region": {"type": "string", "enum": list(REGIONS), "description": "default world"},
                 "period": {"type": "string", "enum": list(PERIODS),
                            "description": "last_24h: snow that fell (today, now; default); next_24h: "
                                           "forecast for tomorrow or tonight; next_48h: the next two days; "
                                           "next_5d: this weekend, this week, the next few days"},
                 "open_only": {"type": "boolean", "description": "true: only resorts that are open now"}}),
            _fn("resort_report", "Latest snow conditions, whether it is open (lifts running) and the "
                                 "forecast at one ski resort.",
                {"resort": {"type": "string", "description": "ski resort name, e.g. 'Whistler'"}}, ["resort"]),
        ]

    def execute(self, name, args):
        args = args if isinstance(args, dict) else {}
        try:
            if name not in TOOL_NAMES:
                return ToolResult(name, args, f"error: unknown tool {name}", None,
                                  f"I don't have a tool called {name}.")
            return getattr(self, "_" + name)(**{k: v for k, v in args.items() if k in TOOL_ARGS})
        except TypeError as e:   # missing or wrong arguments from the model
            return ToolResult(name, args, f"error: {e}", None, "I didn't get which ski resort you mean.")
        except SnowError as e:
            return ToolResult(name, args, f"error: {e}", {"type": "error", "message": str(e)},
                              f"Sorry, {e}.")
        except Exception as e:  # noqa: BLE001 - a tool failure must not end the conversation
            return ToolResult(name, args, f"error: {e}", {"type": "error", "message": str(e)},
                              f"Something went wrong: {e}")

    def _top_resorts(self, region="world", period="last_24h", open_only=False, focus=None):
        region = region if region in REGIONS else "world"
        period = period if period in PERIODS else "last_24h"
        open_only = open_only in (True, "true", "True", 1)
        self.snow.fresh()
        rows = self.snow.top(region, period, 5, open_only=open_only)
        u = self.snow.units
        where = REGIONS[region]
        if open_only:
            live = [r for r in self.snow.rows if (r.get("lifts") or {}).get("state") in ("open", "closed")
                    and (region == "world" or r["region"] == region or (region == "southern" and r["lat"] < 0))]
            n_open = sum(1 for r in live if r["lifts"]["state"] == "open")
        if not rows and open_only:
            lead = (f"None of the resorts with a live lift report in {where} is open right now." if live else
                    f"I have no live lift reports for {where}; ask me about a resort to see if it is usually "
                    "open at this time of year.")
        elif not rows:
            lead = f"No resort in {where} is in its ski season right now."
        elif (rows[0][period] or 0) < 0.5:
            what = "new snow" if PERIOD_HOURS[period] < 0 else "snow forecast"
            lead = (f"No real {what} at the resorts open in {where} {PERIODS[period]}. "
                    f"The deepest snowpack is at {rows[0]['name']}.")
        else:
            rest = [f"{r['name']} ({u.snow(r[period])})" for r in rows[1:3]]
            lead = (f"{period_title(period)} in {where}: {rows[0]['name']}, "
                    f"{u.snow(rows[0][period])}" + (", then " + " and ".join(rest) if rest else "") + ".")
        if open_only and live and rows:
            lead = f"{n_open} of the {len(live)} resorts with a live lift report in {where} are open. " + lead
        card = {"type": "top", "region": region, "period": period, "rows": rows, "open_only": open_only,
                "updated": self.snow.updated, "checked": sum(1 for r in self.snow.rows if r["in_season"])}
        return ToolResult("top_resorts", {"region": region, "period": period, "open_only": open_only},
                          self.snow.top_text(rows, region, period, open_only), card, lead)

    def _resort_report(self, resort, focus=None, **_):
        rep = self.snow.report(str(resort))
        u = self.snow.units
        n = rep["now"]
        lifts = rep.get("lifts") or {}
        snow = (f"{u.snow(rep['last_24h'])} of new snow in the last 24 hours, "
                f"{u.depth(rep['depth'])} snow depth, {n['text']} and {u.temp(n['temp'])} right now.")
        if lifts.get("text") and (focus == "open" or not lifts.get("estimate")):
            lead = lifts["text"] + " " + snow[0].upper() + snow[1:]
        else:
            lead = f"{rep['name']}: {snow}"
            if not rep["in_season"]:
                lead += " It is usually closed at this time of year."
        args = {"resort": rep["name"]}
        if focus == "open":
            args["focus"] = "open"
        return ToolResult("resort_report", args, self.snow.report_text(rep), dict(rep, type="report"), lead)


# ---------------------------------------------------------------------------------- router
_TOP = re.compile(r"\b(best|top|most|where|which|powder|pow|fresh(est)?|deepest|snowiest|dump(ed|ing)?|"
                  r"recommend\w*|ranking|leaderboard|go skiing|should (i|we) (go|ski)|biggest|storm|"
                  r"good snow|great snow)\b")
_FUTURE = re.compile(r"\b(next|coming|tomorrow|weekend|forecast|will|going to|upcoming|later|this week|"
                     r"48)\b")
# which forecast window a question means (the first that matches); otherwise 48 hours
_WHEN = [
    ("weekend", re.compile(r"\bweekend\b")),
    ("next_5d", re.compile(r"\b(this week|next week|week ahead|(next|coming) (few|several|couple of) days|"
                           r"coming days|(5|five)[ -]days?|5-day|later this week|(next|coming) \d+ days)\b")),
    ("next_24h", re.compile(r"\b(tomorrow|tmrw|tonight|overnight|next 24|24 hours from now|in the morning)\b")),
    ("next_48h", re.compile(r"\b(next 48|48 hours|two days|2 days|day after tomorrow|next couple)\b")),
]
_SKI = re.compile(r"\b(ski|skiing|skis|snowboard\w*|ride|riding|slopes?)\b")


def period_in(text, now=None):
    """The snow window a question is about: last_24h (fell already) unless it asks about the future.
    "This weekend" depends on the day (now: a time.time(), this board's local time): from Monday to
    Thursday the next 5 days reach it; on Friday and Saturday the next 48 hours; on Sunday, the
    next 24."""
    t = text.lower()
    for key, rx in _WHEN:
        if rx.search(t):
            if key == "weekend":
                day = time.localtime(now).tm_wday              # Monday is 0
                return "next_24h" if day == 6 else "next_48h" if day >= 4 else "next_5d"
            return key
    return "next_48h" if _FUTURE.search(t) else "last_24h"

_REPORT = re.compile(r"\b(conditions?|report|how('?s| is| are| does| about)|snow (at|in|on)|like at|"
                     r"depth|base|what about|tell me about|status|open)\b")
# is it open? (lifts running): "is Whistler open?", "are the lifts running at Vail?", "which resorts are open?"
_OPEN = re.compile(r"\b(open(ed)?|closed?|lifts?|running|operating|spinning|chairs?|gondolas?|"
                   r"(ski )?season (started|begun|over|ended))\b")
# the place after a preposition, up to a time word or the end; the prepositions are tried in this
# order and the last match wins ("how is the snow AT mont sutton today?")
_PLACE_END = (r"\s+((?:mt\.? |mont |mount )?[a-z][a-z .'’-]*?)\s*(?:\b(?:today|tomorrow|tonight|now|right now|"
              r"this|next|currently|looking|like|ski (?:resort|area)|resort|conditions?|open(?:ed)?|closed?|"
              r"running|operating|still|yet)\b|[?!.,]|$)")
_PLACES = [re.compile(r"\b(?:" + p + r")" + _PLACE_END) for p in ("at|in|on|for", "about|of", "is|'s|are")]
_NOT_PLACE = re.compile(r"^(the )?(world|weekend|week|moment|mountains?|hills?|slopes?|area|region|snow|powder|"
                        r"last \d+ hours|morning|afternoon|day|days|it|there|that|this|them|skiing|conditions?|"
                        r"best|top|resorts?|ski resorts?|a powder day|good|great|fresh snow|lifts?|the lifts?|chairs?|"
                        r"gondolas?|ski hills?|hills open|anywhere|any resorts?|which resorts?|what resorts?|open|closed?)$")
REGION_WORDS = [
    ("southern", r"southern hemisphere|south of the equator"),
    ("south_america", r"south america|chile|argentina|andes|patagonia"),
    ("oceania", r"australia|new zealand|\bnz\b|oceania|aussie|kiwi"),
    ("north_america", r"north america|\bamerica|\busa\b|united states|\bthe us\b|\bu\.?s\.?a?\.?$|\bcanada|rockies|"
                      r"colorado|\butah|california|tahoe|vermont|new england|\bb\.?c\.?\b|british columbia|"
                      r"quebec|alberta|ontario|wyoming|montana|idaho|oregon|washington state|east coast|west coast"),
    ("europe", r"europe|\balps\b|alpine|france|french|switzerland|swiss|austria|italy|italian|dolomites|"
               r"pyrenees|spain|andorra|germany|scandinavia|norway|sweden|finland|scotland"),
    ("asia", r"\basia|japan|japow|hokkaido|nagano|korea|china|india|kazakhstan"),
]


def region_in(text):
    t = text.lower()
    for key, rx in REGION_WORDS:
        if re.search(rx, t):
            return key
    return None


def report_place(text):
    """The ski area a conditions question names ("how is the snow at Mont Sutton today?" ->
    "mont sutton"), or None."""
    low = text.lower()
    for rx in _PLACES:
        found = list(rx.finditer(low))
        if not found:
            continue
        place = found[-1].group(1).strip(" ,.'’-")
        place = re.sub(r"^the ", "", place)
        if place and not _NOT_PLACE.match(place) and not region_in(place):
            return place
    return None


def route(text, snow):
    """[(tool, args), ...] for a clear request, or None to let the model decide."""
    t = text.lower()
    is_open = bool(_OPEN.search(t))
    named = snow.find_all_in_text(text)
    if named:
        return [("resort_report", dict({"resort": r["name"]}, **({"focus": "open"} if is_open else {})))
                for r in named]
    region = region_in(t)
    period = period_in(t, snow.clock())
    future_ski = period != "last_24h" and _SKI.search(t) and not report_place(text)    # "ski tomorrow?"
    if _TOP.search(t) or (region and not _REPORT.search(t)) or (region and is_open) or future_ski:
        args = {"region": region or "world", "period": period}
        if is_open:
            args["open_only"] = True
        return [("top_resorts", args)]
    if region:      # "how is the snow in the Alps?"
        return [("top_resorts", {"region": region, "period": period})]
    if _REPORT.search(t) or is_open:
        place = report_place(text)
        if place:
            return [("resort_report", dict({"resort": place}, **({"focus": "open"} if is_open else {})))]
        if is_open and re.search(r"\b(which|what|any|anywhere|where)\b", t):
            return [("top_resorts", {"region": "world", "period": "last_24h", "open_only": True})]
    return None


# ---------------------------------------------------------------------------------- cleanup
_TOOLS_RE = "(?:" + "|".join(TOOL_NAMES) + ")"
_CUT_RE = re.compile(r"<tool_call>|<\|im_(?:start|end)\|>|<\|endoftext\|>|\n[ \t]*(?:user|assistant|system)[ \t]*\n",
                     re.I)
_BARE_CALL_RE = re.compile(r'\{\s*"name"\s*:\s*"\w+"\s*,\s*"arguments"\s*:\s*\{[^{}]*\}\s*\}')
_FUNC_CALL_RE = re.compile(r"`?\b" + _TOOLS_RE + r"\s*(?:\([^()\n]*\)|\{[^{}\n]*\})`?")
_IMAGE_RE = re.compile(r"!\[[^\]\n]*\]\([^)\n]*\)")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((?:https?://)[^)\n]*\)")
_RUNAWAY_RE = re.compile(r"data:image|base64,|\S{150,}|(.{12,}?)\1{4,}", re.S)


def clean_text(text, partial=False):
    """Text of a model turn as it should be shown: no tool-call markup, invented images or links,
    or invented next turns. partial=True (while streaming) also holds back the unfinished end."""
    m = _CUT_RE.search(text)
    if m:
        text = text[:m.start()]
    if partial:
        stripped = text.lstrip()
        if stripped.startswith("{") or stripped.startswith("`{"):
            return ""                                   # likely a tool call as JSON: wait
        text = re.sub(r"<[^>\s]*$", "", text)           # a tag being written
        text = re.sub(r"`?\b[a-z]+_[a-z_]*\s*[({][^)}\n]*$", "", text)   # a call being written
        text = re.sub(r"!?\[[^\n]*$", "", text)         # an image or link being written
        text = re.sub(r"\S+$", "", text).rstrip()       # the word still being written
    text = _BARE_CALL_RE.sub("", text)
    text = _FUNC_CALL_RE.sub("", text)
    text = _IMAGE_RE.sub("", text)
    text = _LINK_RE.sub(r"\1", text)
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
    resort_report(resort="Whistler") / resort_report("Whistler") / top_resorts()."""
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
        args = dict(re.findall(r'(\w+)\s*=\s*["\']([^"\']*)["\']', inner))
        if not args and inner and name == "resort_report":
            pos = re.findall(r'["\']([^"\']+)["\']', inner)
            if pos:
                args["resort"] = pos[0]
        calls.append({"id": "", "name": name, "arguments": json.dumps(args)})
    return calls


# ---------------------------------------------------------------------------------- agent
# The Ara240 answers one question at a time: the window and every web page take turns.
MODEL_LOCK = threading.Lock()


class Agent:
    def __init__(self, snow, llm, llm_ready=lambda: True):
        self.snow = snow
        self.llm = llm
        self.llm_ready = llm_ready
        self.tools = Tools(snow)
        self.history = []           # [{"role": "user"|"assistant", "content": str}]
        self.last_facts = ""        # the last tool result, for follow-up questions
        self._stop = False

    def stop(self):
        self._stop = True

    # -- prompts --------------------------------------------------------------------------
    def system_prompt(self):
        facts = f"\nLatest tool result: {self.last_facts}" if self.last_facts else ""
        return ("You are Snow Finder, a ski conditions assistant. You are Qwen2.5-7B-Instruct running on an "
                "NXP Ara240 NPU on an NXP i.MX95 board, with no cloud. You help people decide where to go "
                "skiing. Call top_resorts for where-to-ski questions (open_only for which resorts are open) "
                "and resort_report for one ski resort, including whether it is open. "
                "Never guess snow amounts or weather: use the tools. The screen shows tool results as cards, "
                "so reply in one to three short, friendly sentences. No URLs, images or code." + facts)

    def verdict_prompt(self, kind, n=1, focus=None, period=None):
        """A short system prompt for the reply about a tool result (less to read: faster)."""
        base = ("You are Snow Finder, running as Qwen2.5-7B on an NXP Ara240 NPU. The screen already shows the "
                "data to the user. Use ONLY the data; don't repeat all the numbers. No URLs, images or code. ")
        if kind == "resort_report" and focus == "open":
            return base + ("The user asked whether the resort is open. Start with yes or no (from the 'Open?' "
                           "line; if it has no live report, say it is usually open or closed now and to check "
                           "with the resort), then in one short sentence say how the skiing is.")
        if kind == "resort_report" and n > 1:
            return base + "In at most two short sentences, say which resort has the better skiing now and why."
        if kind == "resort_report":
            return base + ("In at most two short sentences, give a skier's verdict: a powder day, good, fair "
                           "or poor, and why (fresh snow, temperature, wind, coming snow).")
        if period in PERIOD_HOURS and PERIOD_HOURS[period] > 0:
            return base + (f"The amounts are snow FORECAST to fall {PERIODS[period]}, not snow that has fallen: "
                           "say \"expected\" or \"forecast\". In one short sentence (at most 25 words), tell "
                           "the skier where to go and why.")
        return base + "In one short sentence (at most 25 words), tell the skier where to go and why."

    def _budget_messages(self, system, extra, tools=True):
        """System prompt + as much recent history as fits + extra messages."""
        tools_chars = len(json.dumps(self.tools.schemas())) if tools else 0
        budget = (MAX_PROMPT_TOKENS - REPLY_TOKENS - 60) * CHARS_PER_TOKEN - tools_chars - len(system) \
            - sum(len(json.dumps(m)) for m in extra)
        hist = []
        for msg in reversed(self.history[-6:]):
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
          ("card", dict)     a tool result to show ("top", "report" or "error")
          ("done", str)      the whole reply text; the last event
        """
        self._stop = False
        text = text.strip()
        results, reply = [], ""
        if not MODEL_LOCK.acquire(blocking=False):
            emit("status", "Waiting: the Ara240 is answering another question…")
            MODEL_LOCK.acquire()
        try:
            reply = self._answer(text, emit, results)
        except LLMError as e:
            print(f"[agent] model error: {e}", flush=True)
            if not results:
                for name, args in route(text, self.snow) or []:
                    results.append(self._run_tool(name, args, emit))
            reply = " ".join(r.lead for r in results) or (
                "The AI model didn't answer this time. You can still tap Report on a resort, or ask me "
                "where the best snow is, or about a resort by name.")
            emit("text", reply)
        finally:
            MODEL_LOCK.release()
        self.history += [{"role": "user", "content": text},
                         {"role": "assistant", "content": reply or "(done)"}]
        del self.history[:-8]
        emit("done", reply)
        return reply

    def _run_tool(self, name, args, emit):
        hint = {"top_resorts": "Checking snow at ski resorts around the world…"}.get(
            name, f"Getting the latest conditions at {args.get('resort', 'the resort')}…")
        emit("status", hint)
        print(f"[agent] tool {name}({json.dumps(args)})", flush=True)
        r = self.tools.execute(name, args)
        if r.card:
            emit("card", r.card)
        self.last_facts = f"{name}: {r.llm}"[:500]
        return r

    def _answer(self, text, emit, results):
        routed = route(text, self.snow) if USE_ROUTER else None
        if not self.llm_ready():
            if routed:
                for name, args in routed:
                    results.append(self._run_tool(name, args, emit))
                lead = " ".join(r.lead for r in results)
                emit("text", lead)
                return lead
            msg = ("The AI model isn't ready yet (it may still be loading onto the Ara240). Meanwhile, ask me "
                   "where the best snow is, or about a ski resort by name, e.g. \"conditions at Zermatt\".")
            emit("text", msg)
            return msg

        if routed:
            for name, args in routed:
                results.append(self._run_tool(name, args, emit))
            ok = [r for r in results if not r.llm.startswith("error")]
            if not USE_COMMENT or not ok:
                lead = " ".join(r.lead for r in results)
                emit("text", lead)
                return lead
            return self._verdict(text, ok, emit)

        # the model chooses the tool
        messages = self._budget_messages(self.system_prompt(), [{"role": "user", "content": text}])
        emit("status", "Thinking on the Ara240…")
        reply, calls = self._model_turn(messages, self.tools.schemas(), emit)
        calls = [c for c in calls if c["name"] in TOOL_NAMES][:3]
        if not calls or self._stop:
            if not reply:
                reply = ("Sorry, I didn't get that. Ask me where the best snow is right now, or about a ski "
                         "resort, e.g. \"How's Whistler?\"")
                emit("text", reply)
            return reply
        if reply:
            emit("text", "\n\n")
        for c in calls:
            try:
                args = json.loads(c["arguments"] or "{}")
            except ValueError:
                args = {}
            results.append(self._run_tool(c["name"], args, emit))
        ok = [r for r in results if not r.llm.startswith("error")]
        if not ok or not USE_COMMENT:
            lead = " ".join(r.lead for r in results)
            emit("text", lead)
            return lead
        return self._verdict(text, ok, emit)

    def _verdict(self, text, results, emit):
        """The model's short verdict on tool results (no tools offered)."""
        calls, tool_msgs = [], []
        per = max(300, 1100 // len(results))
        for i, r in enumerate(results):
            calls.append({"id": f"call_{i}", "type": "function",
                          "function": {"name": r.name, "arguments": json.dumps(r.args)}})
            tool_msgs.append({"role": "tool", "tool_call_id": f"call_{i}", "name": r.name, "content": r.llm[:per]})
        extra = [{"role": "user", "content": text},
                 {"role": "assistant", "content": "", "tool_calls": calls}] + tool_msgs
        emit("status", "Writing a verdict on the Ara240…")
        prompt = self.verdict_prompt(results[0].name, len(results), results[0].args.get("focus"),
                                     results[0].args.get("period"))
        reply = self._model_turn(self._budget_messages(prompt, extra, tools=False), None, emit,
                                 max_tokens=VERDICT_TOKENS)[0]
        if not reply:
            reply = " ".join(r.lead for r in results)
            emit("text", reply)
        return reply

    def _model_turn(self, messages, tools, emit, max_tokens=REPLY_TOKENS):
        """One streamed model turn: (clean text, tool calls)."""
        shown = []

        def out(t):
            shown.append(t)
            emit("text", t)

        f = StreamFilter(out)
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


def make_agent(connector, snow=None):
    return Agent(snow or SnowData(), connector)
