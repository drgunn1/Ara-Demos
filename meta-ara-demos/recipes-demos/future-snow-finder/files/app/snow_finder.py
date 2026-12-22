#!/usr/bin/env python3
"""Snow Finder: where is the best fresh snow for skiing right now? An AI agent demo, Qwen2.5-7B-Instruct
running on the NXP Ara240 next to an NXP i.MX95, with live snow data from Open-Meteo.

  future-snow-finder                  full screen on the Weston display
  future-snow-finder --windowed       in a window
  future-snow-finder --cli            text chat in this terminal (e.g. over SSH)
  future-snow-finder --ask "How's Whistler?"      one question, then exit
  future-snow-finder --top [REGION]   print the top 5 for fresh snow and exit (no AI model needed)

Environment: CONNECTOR_URL (default http://127.0.0.1:8000), LLM_MODEL (Qwen2.5-7B-Instruct),
SNOW_UNITS (metric / imperial), SNOW_REFRESH_MIN (60), SNOW_ROUTER=0 / SNOW_COMMENT=0 (see agent.py).
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agent import Agent  # noqa: E402
from llm_client import Connector  # noqa: E402
from snow import PERIODS, REGIONS, SnowData, SnowError, period_title  # noqa: E402


def print_top(snow, rows, region, period):
    u = snow.units
    print(f"{period_title(period)} in {REGIONS[region]}:")
    for i, r in enumerate(rows, 1):
        lift = (r.get('lifts') or {}).get('state')
        lift = lift if lift in ('open', 'closed') else ''
        print(f"  {i}. {r['name']:<28} {r['country']:<14} {u.snow(r[period]):>8}   depth {u.depth(r['depth']):>7}   {lift:<6}"
              f"   {u.temp(r['temp']):>5} {r['text']}")


def print_card(snow, c):
    kind = c.get("type")
    u = snow.units
    if kind == "top":
        print_top(snow, c["rows"], c["region"], c["period"])
    elif kind == "report":
        print("   " + snow.report_text(c).replace("\n", "\n   "))
    elif kind == "error":
        print(f"   ! {c.get('message')}")


def cli(agent, conn, snow, questions=None):
    state = conn.model_state(timeout=20)
    if state == "absent":
        conn.request_load()
    if state not in ("ready", "busy"):
        print(f"[model: {state}; clear questions still work without it]")
    agent.llm_ready = lambda: conn.model_state(timeout=20) in ("ready", "busy")

    def emit(kind, data):
        if kind == "text":
            print(data, end="", flush=True)
        elif kind == "card":
            print()
            print_card(snow, data)
        elif kind == "status":
            print(f"\x1b[2m[{data}]\x1b[0m", flush=True)
        elif kind == "done":
            print()

    def one(q):
        t0 = time.monotonic()
        print(f"\n> {q}")
        agent.ask(q, emit)
        rate = f", {conn.last_rate:.1f} tok/s" if conn.last_rate else ""
        print(f"\x1b[2m[{time.monotonic() - t0:.1f} s{rate}]\x1b[0m")

    if questions:
        for q in questions:
            one(q)
        return 0
    print("Snow Finder. Ask where the best snow is, or about any ski resort; Ctrl+D to quit.")
    while True:
        try:
            q = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if q:
            one(q)


def main():
    ap = argparse.ArgumentParser(description="Snow Finder: fresh snow at ski resorts around the world")
    ap.add_argument("--windowed", action="store_true", help="don't go full screen")
    ap.add_argument("--cli", action="store_true", help="text chat in the terminal instead of the window")
    ap.add_argument("--ask", action="append", metavar="QUESTION", help="ask this (repeatable) and exit")
    ap.add_argument("--top", nargs="?", const="world", metavar="REGION",
                    help=f"print the top 5 and exit; REGION: {', '.join(REGIONS)}")
    ap.add_argument("--forecast", action="store_true", help="with --top: snow in the next 48 h instead")
    ap.add_argument("--period", choices=list(PERIODS), help="with --top: the snow window to rank by")
    ap.add_argument("--web", action="store_true",
                    help="only the web page (no window): http://<this board>:SNOW_WEB_PORT (8080)")
    ap.add_argument("--screenshot", help="save the window to this PNG after --shot-after seconds, then exit")
    ap.add_argument("--shot-after", type=float, default=10.0)
    a = ap.parse_args()

    snow = SnowData()
    if a.top:
        if a.top not in REGIONS:
            ap.error(f"unknown region '{a.top}' (one of: {', '.join(REGIONS)})")
        try:
            snow.scan()
        except SnowError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        period = a.period or ("next_48h" if a.forecast else "last_24h")
        print_top(snow, snow.top(a.top, period), a.top, period)
        return 0

    conn = Connector()
    if a.web:
        import web
        server = web.WebServer(snow, conn, web.ModelWatch(conn))
        if not server.start():
            return 1
        import qr
        print(qr.to_text(qr.encode(server.url())), flush=True)
        print(f"[snow] ready: web page only at {server.url()} (scan the code above); Ctrl+C to stop", flush=True)
        try:
            while True:
                try:
                    snow.fresh()
                except SnowError as e:
                    print(f"[snow] refresh failed: {e}", flush=True)
                time.sleep(300)
        except KeyboardInterrupt:
            return 0
    agent = Agent(snow, conn)
    if a.cli or a.ask:
        return cli(agent, conn, snow, a.ask)
    import gui  # Qt only when there is a window
    return gui.run(agent, snow, conn, windowed=a.windowed, screenshot=a.screenshot, shot_after=a.shot_after)


if __name__ == "__main__":
    sys.exit(main())
