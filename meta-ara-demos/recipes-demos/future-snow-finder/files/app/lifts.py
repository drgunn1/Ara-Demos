"""Is a ski resort open? Live lift status from free sources, with a seasonal estimate as fallback.

  lifts = LiftStatus(fetch)
  lifts.status(resort)       # {"state": "open"|"closed"|"unknown", "open", "total", "as_of", ...}

Sources (each read in bulk, so one request covers every resort):
  LiftRadar   https://liftradar.eu/api  about 1,000 resorts in Europe, read from the resorts' own
              reports three times a day. Data CC BY 4.0: credit "LiftRadar (liftradar.eu)" and the
              resort sources it names. Read at most once an hour, as LiftRadar asks.
  status.live https://status.live       about 380 resorts in North America, Europe, Japan and
              Australia, checked about every 90 minutes. Free for personal and non-commercial use
              only; a company demo needs a licence (info@status.live). So it is OFF unless
              SNOW_STATUSLIVE=1.
A resort is matched to a source's entry by distance (within 15 km) and name. Where no source
covers it (or the source has no report), status() says whether the resort is usually open in
this month, and says that this is an estimate.

Environment:
  SNOW_LIFTRADAR=0     don't use LiftRadar
  SNOW_STATUSLIVE=1    use status.live too (needs a licence for commercial use, see above)
"""
import datetime as dt
import difflib
import math
import os
import threading
import time

LIFTRADAR_INDEX = os.environ.get("SNOW_LIFTRADAR_URL", "https://liftradar.eu/json/index.json")
STATUSLIVE_API = os.environ.get("SNOW_STATUSLIVE_URL", "https://status.live/api/v1")
USE_LIFTRADAR = os.environ.get("SNOW_LIFTRADAR", "1") != "0"
USE_STATUSLIVE = os.environ.get("SNOW_STATUSLIVE", "0") == "1"
LIFTRADAR_MAX_AGE = 3600         # LiftRadar asks for at most one read an hour
STATUSLIVE_OPEN_MAX_AGE = 1800
STATUSLIVE_LIST_MAX_AGE = 86400
MATCH_KM = 15.0
STALE_H = 36                     # a report older than this is not trusted as "open now"


def km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def _parse_time(s):
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


class LiftStatus:
    def __init__(self, fetch, norm, in_season, clock=time.time,
                 liftradar=USE_LIFTRADAR, statuslive=USE_STATUSLIVE):
        self.fetch, self.norm, self.in_season, self.clock = fetch, norm, in_season, clock
        self.use_liftradar, self.use_statuslive = liftradar, statuslive
        self._cache = {}             # name -> (time, data)
        self._matches = {}           # (source, resort id) -> entry or None
        self._lock = threading.Lock()
        self.errors = {}

    # ------------------------------------------------------------------ the sources, cached
    def _get(self, key, url, max_age):
        hit = self._cache.get(key)
        if hit and self.clock() - hit[0] < max_age:
            return hit[1]
        try:
            data = self.fetch(url)
        except Exception as e:  # noqa: BLE001 - one source down must not break the others
            self.errors[key] = str(e)
            print(f"[lifts] {key}: {e}", flush=True)
            if hit:                  # keep the old data a while longer
                self._cache[key] = (self.clock() - max_age + 600, hit[1])
                return hit[1]
            self._cache[key] = (self.clock() - max_age + 600, None)    # retry in 10 minutes
            return None
        self.errors.pop(key, None)
        self._cache[key] = (self.clock(), data)
        if key.endswith("index") or key.endswith("list"):
            self._matches = {k: v for k, v in self._matches.items() if k[0] not in key}
        return data

    def _liftradar(self):
        d = self._get("liftradar-index", LIFTRADAR_INDEX, LIFTRADAR_MAX_AGE) if self.use_liftradar else None
        return (d or {}).get("resorts") or []

    def _statuslive(self):
        if not self.use_statuslive:
            return [], {}
        lst = self._get("statuslive-list", f"{STATUSLIVE_API}/ski/resorts", STATUSLIVE_LIST_MAX_AGE)
        opn = self._get("statuslive-open", f"{STATUSLIVE_API}/ski/open", STATUSLIVE_OPEN_MAX_AGE)
        return (lst or {}).get("resorts") or [], {r["id"]: r for r in (opn or {}).get("resorts") or []}

    # ------------------------------------------------------------------ matching
    def _match(self, source, resort, entries):
        """The source's entry for a resort. resorts.json can name it ("liftradar": "fr/avoriaz",
        "statuslive": "palisades") or rule it out (false); otherwise the best name match within
        MATCH_KM wins (the same name, then a name containing the other, then a similar one;
        the nearest on a tie), or failing that an entry less than 4 km away."""
        key = (source, resort["id"])
        if key in self._matches:
            return self._matches[key]
        pinned = resort.get(source)
        if pinned is not None:
            best = None
            if pinned:
                best = next((e for e in entries
                             if pinned in (e.get("id"), f"{e.get('country')}/{e.get('id')}")), None)
            self._matches[key] = best
            return best
        names = {self.norm(n) for n in [resort["name"]] + list(resort.get("aliases") or [])} - {""}
        best, best_score = None, (0.0, 0.0)
        for e in entries:
            loc = e.get("location") or {}
            if loc.get("lat") is None or loc.get("lon") is None:
                continue
            d = km(resort["lat"], resort["lon"], loc["lat"], loc["lon"])
            if d > MATCH_KM:
                continue
            their = {self.norm(n) for n in [e.get("name", "")] + list(e.get("aliases") or [])} - {""}
            sim = 0.0
            for a in names:
                for b in their:
                    s = 1.0 if a == b else 0.8 if (a in b or b in a) else \
                        difflib.SequenceMatcher(None, a, b).ratio()
                    sim = max(sim, s)
            # a very close entry with another name (a lift company's name for the same ski
            # area) still counts, a farther one doesn't
            score = (sim, -d) if sim >= 0.6 else ((0.5, -d) if d < 4 else (0.0, 0.0))
            if score > best_score:
                best, best_score = e, score
        self._matches[key] = best
        return best

    # ------------------------------------------------------------------ the answer
    def _statuslive_status(self, e, o, detail):
        """status.live's answer for one resort. Its open list has every resort whose lift board
        shows running lifts; with detail, the resort's own record says whether one that isn't on
        it reported its lifts closed or posted no lift board (off season, or a source error)."""
        base = {"source": "status.live", "source_url": e.get("url") or f"https://status.live/ski/{e['id']}",
                "credit": "Lift status: status.live, from the resort's own lift board"}
        if o and o.get("lifts_open"):
            return dict(base, state="open", open=o["lifts_open"], total=o.get("lifts_total"), as_of=o.get("as_of"))
        if not detail:
            return dict(base, state="closed", open=0, total=None, as_of=None)
        d = self._get(f"statuslive-{e['id']}", f"{STATUSLIVE_API}/ski/resorts/{e['id']}", 600)
        lifts = (d or {}).get("lifts") or {}
        counts = lifts.get("counts") or {}
        if lifts.get("state") != "reported" or lifts.get("stale"):
            return None              # no lift board right now: the seasonal estimate instead
        return dict(base, state="open" if counts.get("open") else "closed", open=counts.get("open", 0),
                    total=counts.get("total"), as_of=lifts.get("as_of"))

    def status(self, resort, month=None, detail=False):
        """{"state": "open" | "closed" | "unknown", "open": lifts running or None, "total",
        "as_of": ISO time of the report, "source", "source_url", "credit", "estimate": bool,
        "text": one sentence}. detail: one more request where a bulk list can't tell (for a
        resort report, not for the top 5)."""
        month = month or dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc).month
        with self._lock:
            radar = self._liftradar()
            sl_list, sl_open = self._statuslive()
            out = None
            e = self._match("liftradar", resort, radar) if radar else None
            if e and e.get("status") in ("open", "closed"):
                lifts = e.get("lifts") or {}
                srcs = [s["url"] for s in (e.get("source_details") or {}).get("conditions") or []
                        if s.get("attribution_required") is not False and s.get("url")]
                out = {"state": e["status"], "open": lifts.get("open"), "total": lifts.get("total"),
                       "as_of": e.get("lifts_updated_at") or e.get("checked_at"), "source": "LiftRadar",
                       "source_url": f"https://liftradar.eu/{e.get('country', '')}/{e.get('id', '')}",
                       "credit": "Lift status: LiftRadar (liftradar.eu), CC BY 4.0"
                                 + (", from " + ", ".join(_host(u) for u in srcs[:3]) if srcs else "")}
            if out is None and sl_list:
                e = self._match("statuslive", resort, sl_list)
                if e:
                    out = self._statuslive_status(e, sl_open.get(e["id"]), detail)
        if out and out["as_of"]:
            t = _parse_time(out["as_of"])
            if t and (self.clock() - t.timestamp()) / 3600 > STALE_H:
                out = None           # an old report says nothing about today
        if out is None:
            usual = self.in_season(resort, month)
            out = {"state": "unknown", "open": None, "total": None, "as_of": None, "source": None,
                   "source_url": None, "credit": "", "estimate": True, "usually_open": usual,
                   "text": (f"No live lift report for {resort['name']}; it is usually "
                            f"{'open' if usual else 'closed'} at this time of year.")}
            return out
        out["estimate"] = False
        when = _parse_time(out["as_of"])
        ago = _ago(self.clock() - when.timestamp()) if when else ""
        if out["state"] == "open":
            lifts = (f"{out['open']} of {out['total']} lifts" if out["total"] else f"{out['open']} lifts")
            out["text"] = f"{resort['name']} is open: {lifts} running" + (f" ({ago})." if ago else ".")
            if not self.in_season(resort, month):
                out["text"] += " It's outside the ski season, so these may be summer lifts."
                out["summer"] = True
        elif out["as_of"]:
            out["text"] = f"{resort['name']} is closed: no lifts running" + (f" ({ago})." if ago else ".")
        else:
            out["text"] = f"{resort['name']} has no lifts reported running right now."
        return out

    def bulk(self, resorts, month=None):
        """status() for many resorts (each source is read once for all of them)."""
        return {r["id"]: self.status(r, month) for r in resorts}


def _host(url):
    return url.split("//", 1)[-1].split("/", 1)[0].removeprefix("www.")


def _ago(seconds):
    if seconds < 0 or seconds > 7 * 86400:
        return ""
    if seconds < 3600:
        return f"reported {max(1, int(seconds // 60))} min ago"
    h = int(seconds // 3600)
    return f"reported {h} h ago"
