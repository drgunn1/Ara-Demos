"""When the Demo Agent checks the update feed by itself, and which updates it offers.

The window asks this every half minute whether a check is due, runs it in a thread, and shows an
"Install these updates?" card for what offer() returns.  Nothing is installed without a tap.

  - the first check comes a minute and a half after the agent starts (the network, the clock and
    the model load settle first), then every AGENT_UPDATE_HOURS hours (default 6);
  - with no network (no default route) there is no check and no message: it looks again every
    minute, so a cable plugged in later is noticed soon;
  - a feed that can't be reached is tried again after 15 minutes, silently;
  - the same versions are offered once a day at most, whether the answer was "Not now" or no
    answer at all; the offers are remembered across restarts (the agent starts at every boot).
AGENT_AUTO_UPDATE=0 turns it off.
"""
import json
import os
import time

FIRST_DELAY = 90          # s after the agent starts
OFFLINE_RETRY = 60        # s: no network, look again
ERROR_RETRY = 15 * 60     # s: the feed didn't answer
REOFFER = 24 * 3600       # s of wall time before the same versions are offered again
STATE_DIR = os.environ.get("AGENT_STATE_DIR", "/var/lib/future-demo-agent")
OFFERS = os.path.join(STATE_DIR, "update-offers.json")


def enabled():
    return os.environ.get("AGENT_AUTO_UPDATE", "1") != "0"


def interval():
    try:
        return max(0.25, float(os.environ.get("AGENT_UPDATE_HOURS", "6"))) * 3600
    except ValueError:
        return 6 * 3600


def online(route_file="/proc/net/route"):
    """True when there is an IPv4 default route (a network that may reach the feed)."""
    try:
        with open(route_file) as f:
            next(f, None)
            return any(len(p) > 2 and p[1] == "00000000" for p in (ln.split() for ln in f))
    except OSError:
        return True   # can't tell: try, the check reports its own error


class AutoUpdate:
    def __init__(self, check, offers_file=OFFERS, every=None, mono=time.monotonic, wall=time.time,
                 is_online=online):
        self.check = check            # () -> registry.check_updates() style dict
        self.offers_file = offers_file
        self.every = every or interval()
        self.mono, self.wall, self.is_online = mono, wall, is_online
        self.next_at = mono() + FIRST_DELAY
        self.last = None              # the last result

    def due(self):
        return self.mono() >= self.next_at

    def later(self, seconds):
        self.next_at = self.mono() + seconds

    def run(self):
        """Check now (blocking, call it in a thread). Returns the result to offer, or None."""
        if not self.is_online():
            self.later(OFFLINE_RETRY)
            return None
        try:
            res = self.check()
        except Exception as e:  # noqa: BLE001 - a failed check is retried, never shown
            res = {"updates": [], "error": str(e)}
        self.last = res
        if res.get("error"):
            self.later(ERROR_RETRY)
            return None
        self.later(self.every)
        return self.offer(res)

    # -- what was offered -----------------------------------------------------------------
    def _load(self):
        try:
            with open(self.offers_file) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def offer(self, res):
        """res, keeping the updates not offered in the last day; None if there are none."""
        seen, now = self._load(), self.wall()
        fresh = [u for u in res.get("updates", [])
                 if not 0 <= now - seen.get(f"{u['package']}={u['candidate']}", -1e18) < REOFFER]
        return dict(res, updates=fresh) if fresh else None

    def offered(self, updates):
        """Remember that these versions were put to the user."""
        seen, now = self._load(), self.wall()
        seen = {k: t for k, t in seen.items() if 0 <= now - t < REOFFER}
        seen.update({f"{u['package']}={u['candidate']}": now for u in updates})
        try:
            os.makedirs(os.path.dirname(self.offers_file), exist_ok=True)
            tmp = self.offers_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(seen, f)
            os.replace(tmp, self.offers_file)
        except OSError as e:
            print(f"[gui] couldn't save the update offers: {e}", flush=True)
