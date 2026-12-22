#!/usr/bin/env python3
"""Future Electronics Ara240 Demo Agent.

  future-demo-agent                 full screen on the Weston display
  future-demo-agent --windowed      in a window
  future-demo-agent --cli           text chat in this terminal (e.g. over SSH)
  future-demo-agent --ask "Are the demos up to date?"     one question, then exit

Environment: CONNECTOR_URL (default http://127.0.0.1:8000), LLM_MODEL (Qwen2.5-7B-Instruct),
AGENT_DEMO_DIRS (folders of demo manifests, ':'-separated), AGENT_ROUTER=0 / AGENT_COMMENT=0
(see agent.py).
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ara  # noqa: E402
from agent import Agent  # noqa: E402
from llm_client import Connector  # noqa: E402
from registry import Registry  # noqa: E402


def _print_card(c):
    kind = c.get("type")
    if kind == "demos":
        for d in c["demos"]:
            print(f"   • {d['title']:<42} {d['installed'] or 'not installed':<14} {d['state']}")
    elif kind == "updates":
        if c.get("error"):
            print(f"   ! {c['error'].strip()}")
        for u in c["updates"]:
            print(f"   ⬆ {u['demo']} ({u['package']}): {u['installed']} -> {u['candidate']}")
        if not c["updates"] and not c.get("error"):
            print("   ✓ all up to date: " + ", ".join(f"{t} {v}" for t, v in c.get("installed", {}).items()))
    elif kind == "action":
        print(f"   {'✓' if c.get('ok') else '✕'} {c.get('message')}")
    elif kind == "info":
        print(f"   {c['title']} ({c.get('installed') or 'not installed'}, {c.get('state')})\n   {c['details']}")
    elif kind == "install_confirm":
        for u in c["updates"]:
            print(f"   ⬆ {u['demo']}: {u['installed']} -> {u['candidate']}")
        print("   (from a shell: ara-demos-update install)")
    elif kind == "error":
        print(f"   ! {c.get('message')}")


def cli(agent, conn, questions=None):
    state = conn.model_state(timeout=20) if agent.reg.ara else "no Ara240 module"
    if state == "absent":
        conn.request_load()
    if state not in ("ready", "busy"):
        print(f"[model: {state}; clear requests still work without it]")
    agent.llm_ready = lambda: agent.reg.ara and conn.model_state(timeout=20) in ("ready", "busy")

    def emit(kind, data):
        if kind == "text":
            print(data, end="", flush=True)
        elif kind == "card":
            print()
            _print_card(data)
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
    print("Future Electronics Ara240 Demo Agent. Ask about the demos; Ctrl+D to quit.")
    while True:
        try:
            q = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if q:
            agent.ask(q, emit)


def main():
    ap = argparse.ArgumentParser(description="Future Electronics Ara240 Demo Agent")
    ap.add_argument("--windowed", action="store_true", help="don't go full screen")
    ap.add_argument("--cli", action="store_true", help="text chat in the terminal instead of the window")
    ap.add_argument("--ask", action="append", metavar="QUESTION", help="ask this (repeatable) and exit")
    ap.add_argument("--list-manifests", action="store_true", help="print the demos found and exit")
    ap.add_argument("--screenshot", help="save the window to this PNG after --shot-after seconds, then exit")
    ap.add_argument("--shot-after", type=float, default=8.0)
    a = ap.parse_args()

    reg = Registry(ara=ara.present())
    if not reg.ara:
        print("[agent] no Ara240 module found: starting without the AI model", flush=True)
    conn = Connector()
    agent = Agent(reg, conn)
    if a.list_manifests:
        print(json.dumps({k: {"title": m["title"], "kind": m["kind"], "hidden": m.get("hidden", False)}
                          for k, m in reg.demos.items()}, indent=1))
        return 0
    if a.cli or a.ask:
        return cli(agent, conn, a.ask)
    import gui  # Qt only when there is a window
    return gui.run(agent, reg, conn, windowed=a.windowed, screenshot=a.screenshot, shot_after=a.shot_after)


if __name__ == "__main__":
    sys.exit(main())
