"""Snow conditions at ski resorts around the world, from Open-Meteo (https://open-meteo.com): free,
no API key. Only the Python standard library is used.

  snow = SnowData()
  snow.scan()                              # fresh snow at every resort in resorts.json (bulk requests)
  snow.top("europe", "last_24h", 5)        # the five resorts with the most new snow
  snow.report("Whistler")                  # one resort in detail (any place name works too)

The numbers are weather-model data (Open-Meteo picks the best model for each place, e.g. HRRR in
the US, ICON-D2 or AROME in the Alps, JMA in Japan) at each resort's upper-mid elevation, not the
resorts' own snow reports. Snow depth is the model's natural snowpack (no grooming, no
snowmaking).

Environment:
  SNOW_UNITS          metric (default: cm, °C, km/h) or imperial (in, °F, mph)
  SNOW_RESORTS        resorts file (default: resorts.json next to this file)
  SNOW_RESORTS_EXTRA  more resorts, same format (default: /etc/future-snow-finder/resorts.json)
  SNOW_FORECAST_URL / SNOW_GEOCODE_URL   other Open-Meteo servers (e.g. a self-hosted one)
"""
import datetime as dt
import difflib
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from lifts import LiftStatus

HERE = os.path.dirname(os.path.abspath(__file__))
RESORTS_FILE = os.environ.get("SNOW_RESORTS", os.path.join(HERE, "resorts.json"))
RESORTS_EXTRA = os.environ.get("SNOW_RESORTS_EXTRA", "/etc/future-snow-finder/resorts.json")
FORECAST_URL = os.environ.get("SNOW_FORECAST_URL", "https://api.open-meteo.com/v1/forecast")
GEOCODE_URL = os.environ.get("SNOW_GEOCODE_URL", "https://geocoding-api.open-meteo.com/v1/search")
UNITS = os.environ.get("SNOW_UNITS", "metric").lower()
CHUNK = 50              # resorts per bulk request
REPORT_CACHE_S = 600
# how old the world scan may get before it is done again (each scan counts as one Open-Meteo
# call per resort: about 150 calls; the free service allows 10,000 a day)
REFRESH_S = float(os.environ.get("SNOW_REFRESH_MIN", "60")) * 60

REGIONS = {"world": "the world", "north_america": "North America", "europe": "Europe", "asia": "Asia",
           "southern": "the Southern Hemisphere", "oceania": "Australia & New Zealand",
           "south_america": "South America"}
# the windows the top 5 can rank by: snow that fell, or snow forecast to fall (hours from now)
PERIODS = {"last_24h": "in the last 24 hours", "next_24h": "in the next 24 hours",
           "next_48h": "in the next 48 hours", "next_5d": "in the next 5 days"}
PERIOD_HOURS = {"last_24h": -24, "next_24h": 24, "next_48h": 48, "next_5d": 120}


def period_title(period):
    """'Most new snow in the last 24 hours' / 'Most snow forecast in the next 5 days'."""
    return ("Most new snow " if PERIOD_HOURS[period] < 0 else "Most snow forecast ") + PERIODS[period]

# WMO weather codes (Open-Meteo "weather_code") with emoji (the package pulls in the Noto Color
# Emoji font, ttf-noto-emoji-color, to draw them)
CODES = {
    0: ("clear sky", "☀️"), 1: ("mainly clear", "🌤️"), 2: ("partly cloudy", "⛅"), 3: ("overcast", "☁️"),
    45: ("fog", "🌫️"), 48: ("freezing fog", "🌫️"),
    51: ("light drizzle", "🌦️"), 53: ("drizzle", "🌦️"), 55: ("heavy drizzle", "🌧️"),
    56: ("light freezing drizzle", "🌧️"), 57: ("freezing drizzle", "🌧️"),
    61: ("light rain", "🌦️"), 63: ("rain", "🌧️"), 65: ("heavy rain", "🌧️"),
    66: ("light freezing rain", "🌧️"), 67: ("freezing rain", "🌧️"),
    71: ("light snow", "🌨️"), 73: ("snow", "🌨️"), 75: ("heavy snow", "❄️"), 77: ("snow grains", "🌨️"),
    80: ("light rain showers", "🌦️"), 81: ("rain showers", "🌧️"), 82: ("violent rain showers", "⛈️"),
    85: ("light snow showers", "🌨️"), 86: ("heavy snow showers", "❄️"),
    95: ("thunderstorm", "⛈️"), 96: ("thunderstorm with hail", "⛈️"), 99: ("thunderstorm with heavy hail", "⛈️"),
}
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
# words that are part of many ski-area names but not of the place names the geocoder knows
_SKI_WORDS = re.compile(r"\b(ski|skiing|resort|area|hill|mountain|mtn|station|domaine|skiable|alpine|"
                        r"the|conditions?|report|snow)\b", re.I)
# GeoNames feature codes of mountains and ski areas (a town of the same name ranks below them)
_MOUNTAIN_CODES = {"MT", "MTS", "PK", "PKS", "HLL", "HLLS", "RSRT", "SLP", "RDGE", "SPUR", "VLC"}
# resort names and aliases that are everyday words too ("where ARE the best...")
_COMMON_WORDS = {"are", "sunshine", "copper", "massif", "tux", "hood", "jackson", "jasper", "levi",
                 "alpine meadows", "catedral", "milky way", "granada", "almaty"}


class SnowError(Exception):
    pass


def describe(code):
    return CODES.get(int(code) if code is not None else -1, ("unknown", "🌡️"))


def norm(text):
    """Lower case, no accents, words separated by single spaces ("Val d'Isère" -> "val d isere")."""
    t = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def mid_elevation(r):
    """Upper-mid mountain, where snow reports are usually measured."""
    return int(round(r["base"] + 0.6 * (r["top"] - r["base"])))


def in_season(r, month):
    """Is the resort usually open this month? (glaciers marked year_round always are)"""
    if r.get("year_round"):
        return True
    if r["lat"] >= 0:
        return month in (11, 12, 1, 2, 3, 4) or (month == 5 and r["top"] >= 2500)
    return month in (6, 7, 8, 9, 10)


class Units:
    """Shows metric data (Open-Meteo answers in cm, m, °C, km/h) in the chosen units."""

    def __init__(self, units=UNITS):
        self.imperial = units == "imperial"

    def snow(self, cm, digits=None):
        if cm is None:
            return "–"
        if self.imperial:
            v = cm / 2.54
            return f"{v:.1f} in" if (digits is None and v < 10) or digits == 1 else f"{v:.0f} in"
        return f"{cm:.1f} cm" if (digits is None and 0 < cm < 1) or digits == 1 else f"{cm:.0f} cm"

    def depth(self, m):
        if m is None:
            return "–"
        return f"{m * 100 / 2.54:.0f} in" if self.imperial else f"{m * 100:.0f} cm"

    def temp(self, c):
        if c is None:
            return "–"
        return f"{c * 9 / 5 + 32:.0f}°F" if self.imperial else f"{c:.0f}°C"

    def wind(self, kmh):
        if kmh is None:
            return "–"
        return f"{kmh / 1.609:.0f} mph" if self.imperial else f"{kmh:.0f} km/h"

    def height(self, m):
        if m is None:
            return "–"
        return f"{m * 3.281:,.0f} ft" if self.imperial else f"{m:,.0f} m"


def load_resorts(paths=None):
    """The resorts, each with an "id" (its normalized name) and its search words."""
    paths = paths or [RESORTS_FILE, RESORTS_EXTRA]
    out = {}
    for p in paths:
        if not p or not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                items = json.load(f)
        except (OSError, ValueError) as e:
            print(f"[snow] can't read {p}: {e}", flush=True)
            continue
        for r in items:
            try:
                r = dict(r, lat=float(r["lat"]), lon=float(r["lon"]), base=int(r["base"]), top=int(r["top"]))
            except (KeyError, TypeError, ValueError):
                print(f"[snow] {p}: skipped an entry without name/lat/lon/base/top: {r}", flush=True)
                continue
            r["id"] = norm(r["name"]).replace(" ", "-")
            r.setdefault("aliases", [])
            r.setdefault("region", "world")
            r.setdefault("country", "")
            r["words"] = sorted({norm(w) for w in [r["name"]] + r["aliases"] if norm(w)}, key=len, reverse=True)
            out[r["id"]] = r       # a later file replaces an entry with the same name
    return list(out.values())


class SnowData:
    def __init__(self, fetch=None, resorts=None, units=UNITS, clock=time.time):
        self.fetch = fetch or self._fetch
        self.resorts = resorts if resorts is not None else load_resorts()
        self.units = Units(units)
        self.clock = clock
        self.rows = []          # one per resort, from the last scan
        self.updated = None     # time of the last scan
        self.errors = []
        self._reports = {}
        self._lock = threading.Lock()   # the window's refresh and the agent may scan at once
        # is it open? live lift status (LiftRadar; status.live if enabled), see lifts.py
        self.lifts = LiftStatus(self._fetch_any, norm, in_season, clock=clock)

    def _fetch_any(self, url):
        return self.fetch(url)

    # ------------------------------------------------------------------ network
    @staticmethod
    def _fetch(url, timeout=20):
        req = urllib.request.Request(url, headers={"User-Agent": "future-snow-finder/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                reason = json.loads(e.read()).get("reason", e.reason)
            except ValueError:
                reason = e.reason
            raise SnowError(f"the snow data service answered {e.code}: {reason}") from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise SnowError(f"the snow data service can't be reached ({getattr(e, 'reason', e)}); "
                            "is this board connected to the internet?") from e

    # ------------------------------------------------------------------ the world scan
    def _now_hour(self):
        now = dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc).replace(tzinfo=None)
        return now.replace(minute=0, second=0, microsecond=0)

    @staticmethod
    def _sum(times, values, start, end):
        """Sum of hourly values whose hour ends in (start, end] (Open-Meteo's hourly snowfall at
        time T is what fell in the hour before T)."""
        total, seen = 0.0, False
        for t, v in zip(times, values):
            if v is None:
                continue
            tt = dt.datetime.fromisoformat(t)
            if start < tt <= end:
                total += v
                seen = True
        return round(total, 2) if seen else None

    def scan(self):
        """Fresh snow (last 24 h), forecast (next 48 h), snow depth and the weather now at every
        resort. A few bulk requests of CHUNK resorts each. Returns the rows."""
        with self._lock:
            return self._scan()

    def fresh(self, max_age=REFRESH_S):
        """The rows, scanning first if there are none or they are older than max_age seconds."""
        with self._lock:
            if not self.rows or self.updated is None or self.clock() - self.updated > max_age:
                self._scan()
            return self.rows

    def age(self):
        return None if self.updated is None else self.clock() - self.updated

    def _scan(self):
        now_h = self._now_hour()
        month = now_h.month
        rows, errors = [], []
        for i in range(0, len(self.resorts), CHUNK):
            chunk = self.resorts[i:i + CHUNK]
            q = urllib.parse.urlencode({
                "latitude": ",".join(f"{r['lat']:.4f}" for r in chunk),
                "longitude": ",".join(f"{r['lon']:.4f}" for r in chunk),
                "elevation": ",".join(str(mid_elevation(r)) for r in chunk),
                "hourly": "snowfall,snow_depth",
                "current": "temperature_2m,weather_code,wind_speed_10m",
                "past_days": 1, "forecast_days": 7, "timezone": "GMT",     # 7: 5 days from now, from GMT midnight
            })
            try:
                data = self.fetch(f"{FORECAST_URL}?{q}")
            except SnowError as e:
                errors.append(str(e))
                continue
            if isinstance(data, dict):     # one location: Open-Meteo answers an object, not a list
                data = [data]
            for r, d in zip(chunk, data):
                h, cur = d.get("hourly") or {}, d.get("current") or {}
                times = h.get("time") or []
                snow = h.get("snowfall") or []
                depth_now = None
                for t, v in zip(times, h.get("snow_depth") or []):
                    if v is not None and dt.datetime.fromisoformat(t) <= now_h:
                        depth_now = v
                text, icon = describe(cur.get("weather_code"))
                rows.append({
                    "id": r["id"], "name": r["name"], "country": r["country"], "area": r.get("area", ""),
                    "region": r["region"], "base": r["base"], "top": r["top"], "lat": r["lat"], "lon": r["lon"],
                    "last_24h": self._sum(times, snow, now_h - dt.timedelta(hours=24), now_h),
                    **{k: self._sum(times, snow, now_h, now_h + dt.timedelta(hours=h))
                       for k, h in PERIOD_HOURS.items() if h > 0},
                    "depth": depth_now, "temp": cur.get("temperature_2m"), "wind": cur.get("wind_speed_10m"),
                    "text": text, "icon": icon, "in_season": in_season(r, month),
                    "lifts": self.lifts.status(r, month),
                })
        if rows or not self.rows:
            self.rows = rows
            self.updated = self.clock()
        self.errors = errors
        if not rows and errors:
            raise SnowError(errors[0])
        return self.rows

    def top(self, region="world", period="last_24h", n=5, include_closed=False, open_only=False):
        """The n resorts with the most snow in the period (in-season resorts only, unless
        include_closed; with open_only, only those whose lifts are reported running, in season or
        not), deepest snowpack first on a tie."""
        region = region if region in REGIONS else "world"
        period = period if period in PERIODS else "last_24h"

        def wanted(r):
            if region == "world":
                return True
            if region == "southern":
                return r["lat"] < 0
            return r["region"] == region
        if open_only:
            rows = [r for r in self.rows if wanted(r) and r[period] is not None
                    and (r.get("lifts") or {}).get("state") == "open"]
        else:
            rows = [r for r in self.rows if wanted(r) and r[period] is not None and (include_closed or r["in_season"])]
        rows.sort(key=lambda r: (-(r[period] or 0), -(r["depth"] or 0)))
        return rows[:n]

    # ------------------------------------------------------------------ finding a resort
    def find_in_text(self, text):
        """The resort a sentence names, or None (the longest name or alias that matches wins;
        names that are also everyday words, like Åre, only count when asked for by name)."""
        low = f" {norm(text)} "
        best, best_len = None, 0
        for r in self.resorts:
            for w in r["words"]:
                if w in _COMMON_WORDS:
                    continue
                if len(w) > best_len and f" {w} " in low:
                    best, best_len = r, len(w)
                    break
        return best

    def find_all_in_text(self, text, limit=3):
        """All the resorts a sentence names, in the order it names them ("Whistler or Vail?")."""
        low = f" {norm(text)} "
        hits = []          # (start, end, resort)
        for r in self.resorts:
            for w in r["words"]:
                if w in _COMMON_WORDS:
                    continue
                i = low.find(f" {w} ")
                if i >= 0:
                    hits.append((i, i + len(w) + 1, r))
                    break
        hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
        out, end = [], -1
        for s, e, r in hits:
            if s >= end and r not in out:      # skip a match inside a longer one
                out.append(r)
                end = e
        return out[:limit]

    def lookup(self, name):
        """The resort called name (exact name or alias, a sentence naming it, or a close spelling)."""
        n = norm(name)
        if not n:
            return None
        for r in self.resorts:
            if n in r["words"]:
                return r
        r = self.find_in_text(name)
        if r:
            return r
        words = {w: r for r in self.resorts for w in r["words"]}
        close = difflib.get_close_matches(n, list(words), n=1, cutoff=0.82)
        return words[close[0]] if close else None

    def geocode(self, name):
        """A ski area that isn't in resorts.json, from Open-Meteo's place names (GeoNames): {name,
        country, area, lat, lon, elevation} or None. Tries the name, then without words like "ski"
        or "resort". Of the places with that name, a mountain or ski resort wins over a town, and
        a lone low-lying town (below 150 m) is not taken for a ski area."""
        tries = [name.strip()]
        bare = re.sub(r"\s+", " ", _SKI_WORDS.sub(" ", name)).strip(" ,.-")
        if bare and bare.lower() != name.strip().lower():
            tries.append(bare)
        for t in tries:
            if not t:
                continue
            q = urllib.parse.urlencode({"name": t, "count": 10, "language": "en", "format": "json"})
            res = self.fetch(f"{GEOCODE_URL}?{q}").get("results") or []
            mountains = [g for g in res if g.get("feature_code") in _MOUNTAIN_CODES]
            high = [g for g in res if (g.get("elevation") or 0) >= 150]
            pick = (mountains or high or [None])[0]
            if pick:
                return {"name": pick.get("name") or t, "country": pick.get("country", ""),
                        "area": pick.get("admin1", ""), "lat": pick["latitude"], "lon": pick["longitude"],
                        "elevation": pick.get("elevation")}
        return None

    # ------------------------------------------------------------------ one resort in detail
    def report(self, name):
        """Conditions at one resort: fresh snow (24 h, 72 h, 7 days), snow depth, the weather now at
        the base and the summit, and the next four days. Cached for 10 minutes."""
        name = (name or "").strip()
        if not name:
            raise SnowError("which ski resort?")
        r = self.lookup(name)
        if r is None:
            g = self.geocode(name)
            if g is None:
                raise SnowError(f"I don't know a ski area called '{name}'")
            elev = int(g["elevation"] or 1500)
            r = {"id": "geo-" + norm(g["name"]).replace(" ", "-"), "name": g["name"], "country": g["country"],
                 "area": g["area"], "region": "world", "lat": g["lat"], "lon": g["lon"],
                 "base": elev, "top": elev, "aliases": [], "geocoded": True}
        key = r["id"]
        hit = self._reports.get(key)
        if hit and self.clock() - hit[0] < REPORT_CACHE_S:
            return hit[1]

        elevs = [mid_elevation(r)] + ([r["base"], r["top"]] if r["top"] > r["base"] else [])
        q = urllib.parse.urlencode({
            "latitude": ",".join([f"{r['lat']:.4f}"] * len(elevs)),
            "longitude": ",".join([f"{r['lon']:.4f}"] * len(elevs)),
            "elevation": ",".join(str(e) for e in elevs),
            "hourly": "snowfall,snow_depth,freezing_level_height",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,snowfall_sum,wind_speed_10m_max",
            "current": "temperature_2m,weather_code,wind_speed_10m,wind_gusts_10m",
            "past_days": 7, "forecast_days": 7, "timezone": "auto",
        })
        data = self.fetch(f"{FORECAST_URL}?{q}")
        if isinstance(data, dict):
            data = [data]
        mid = data[0]
        base = data[1] if len(data) > 2 else mid
        top = data[2] if len(data) > 2 else mid
        h, cur, daily = mid.get("hourly") or {}, mid.get("current") or {}, mid.get("daily") or {}
        if not h.get("time"):
            raise SnowError("the snow data service sent no data for this place")
        # hourly times are local here (timezone=auto): work in the resort's local time
        offset = dt.timedelta(seconds=mid.get("utc_offset_seconds") or 0)
        now_h = self._now_hour() + offset
        times, snow = h["time"], h.get("snowfall") or []
        depth_now, freezing = None, None
        for t, d, f in zip(times, h.get("snow_depth") or [], h.get("freezing_level_height") or []):
            if dt.datetime.fromisoformat(t) <= now_h:
                depth_now = d if d is not None else depth_now
                freezing = f if f is not None else freezing
        text, icon = describe(cur.get("weather_code"))
        today = now_h.date().isoformat()
        days = []
        for i, date in enumerate(daily.get("time") or []):
            if date < today:
                continue
            d = dt.date.fromisoformat(date)
            label = "Today" if date == today else "Tomorrow" if len(days) == 1 else DAYS[d.weekday()]
            dtext, dicon = describe(daily["weather_code"][i])
            days.append({"label": label, "date": date, "text": dtext, "icon": dicon,
                         "snow": daily["snowfall_sum"][i], "high": daily["temperature_2m_max"][i],
                         "low": daily["temperature_2m_min"][i], "wind": daily["wind_speed_10m_max"][i]})
        rep = {
            "id": r["id"], "name": r["name"], "country": r.get("country", ""), "area": r.get("area", ""),
            "lat": r["lat"], "lon": r["lon"], "base": r["base"], "top": r["top"], "mid": elevs[0],
            "geocoded": bool(r.get("geocoded")), "in_season": in_season(r, now_h.month),
            "local_time": (cur.get("time") or "").replace("T", " "),
            "last_24h": self._sum(times, snow, now_h - dt.timedelta(hours=24), now_h),
            "last_72h": self._sum(times, snow, now_h - dt.timedelta(hours=72), now_h),
            "last_7d": self._sum(times, snow, now_h - dt.timedelta(days=7), now_h),
            **{k: self._sum(times, snow, now_h, now_h + dt.timedelta(hours=h))
               for k, h in PERIOD_HOURS.items() if h > 0},
            "depth": depth_now, "freezing_level": freezing,
            "now": {"text": text, "icon": icon, "temp": cur.get("temperature_2m"),
                    "temp_base": (base.get("current") or {}).get("temperature_2m"),
                    "temp_top": (top.get("current") or {}).get("temperature_2m"),
                    "wind": cur.get("wind_speed_10m"), "gusts": cur.get("wind_gusts_10m")},
            "days": days[:4],
            "lifts": self.lifts.status(r, now_h.month, detail=True),
        }
        self._reports[key] = (self.clock(), rep)
        return rep

    # ------------------------------------------------------------------ text for the model
    def where(self, x):
        return ", ".join(p for p in (x.get("area"), x.get("country")) if p)

    def report_text(self, rep):
        u = self.units
        n = rep["now"]
        elev = (f"{u.height(rep['base'])}–{u.height(rep['top'])}" if rep["top"] > rep["base"]
                else u.height(rep["base"]))
        temps = (f"{u.temp(n['temp_top'])} at the top, {u.temp(n['temp_base'])} at the base"
                 if rep["top"] > rep["base"] else u.temp(n["temp"]))
        lifts = rep.get("lifts") or {}
        lines = [f"{rep['name']} ({self.where(rep)}), {elev}"
                 + ("" if rep["in_season"] or lifts.get("text") else ", usually closed this month") + "."]
        if lifts.get("text"):
            lines.append("Open? " + ("No live lift report; usually " + ("open" if lifts.get("usually_open")
                                                                        else "closed") + " this month."
                                     if lifts.get("estimate") else lifts["text"]))
        lines += [f"New snow: last 24 h {u.snow(rep['last_24h'])}, last 72 h {u.snow(rep['last_72h'])}, "
                  f"last 7 days {u.snow(rep['last_7d'])}. Snow depth {u.depth(rep['depth'])}.",
                  f"Now: {n['text']}, {temps}, wind {u.wind(n['wind'])} (gusts {u.wind(n['gusts'])}), "
                  f"freezing level {u.height(rep['freezing_level'])}.",
                  f"Snow forecast: next 24 h {u.snow(rep.get('next_24h'))}, next 48 h {u.snow(rep.get('next_48h'))}, "
                  f"next 5 days {u.snow(rep.get('next_5d'))}."]
        for d in rep["days"]:
            lines.append(f"{d['label']}: {d['text']}, snow {u.snow(d['snow'])}, "
                         f"{u.temp(d['low'])} to {u.temp(d['high'])}.")
        return "\n".join(lines)

    def top_text(self, rows, region, period, open_only=False):
        u = self.units
        if not rows:
            return f"no data for {REGIONS.get(region, region)}"
        head = (f"{period_title(period)} in {REGIONS[region]} "
                f"({'resorts reported open' if open_only else 'in-season resorts'}):")
        return head + "\n" + "\n".join(
            f"{i}. {r['name']} ({r['country']}{_open_tag(r)}): {u.snow(r[period])}, depth {u.depth(r['depth'])}, "
            f"{r['text']}, {u.temp(r['temp'])}" for i, r in enumerate(rows, 1))


def _open_tag(row):
    """", open" / ", closed" for the model, from the live lift status (nothing if unknown)."""
    state = (row.get("lifts") or {}).get("state")
    return f", {state}" if state in ("open", "closed") else ""
