"""Current weather and a short forecast from Open-Meteo (https://open-meteo.com): free, no API key.

  AGENT_WEATHER_LOCATION   place used when the question names none (default: Montreal, where
                           Future Electronics has its head office)
  AGENT_WEATHER_UNITS      metric (default: °C, km/h, mm) or imperial (°F, mph, inch)

Only the place name goes to Open-Meteo (geocoding), then its coordinates (forecast).
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

GEOCODE_URL = os.environ.get("AGENT_WEATHER_GEOCODE_URL", "https://geocoding-api.open-meteo.com/v1/search")
FORECAST_URL = os.environ.get("AGENT_WEATHER_FORECAST_URL", "https://api.open-meteo.com/v1/forecast")
DEFAULT_LOCATION = os.environ.get("AGENT_WEATHER_LOCATION", "Montreal")
UNITS = os.environ.get("AGENT_WEATHER_UNITS", "metric").lower()
CACHE_S = 600

# WMO weather interpretation codes (Open-Meteo "weather_code"), with emoji (the package pulls in
# the Noto Color Emoji font, ttf-noto-emoji-color, to draw them)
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


class WeatherError(Exception):
    pass


def describe(code):
    return CODES.get(int(code) if code is not None else -1, ("unknown", "🌡️"))


class Weather:
    def __init__(self, fetch=None, units=UNITS, default_location=DEFAULT_LOCATION):
        self.fetch = fetch or self._fetch
        self.units = "imperial" if units == "imperial" else "metric"
        self.default_location = default_location
        self._cache = {}

    @staticmethod
    def _fetch(url, timeout=8):
        req = urllib.request.Request(url, headers={"User-Agent": "future-demo-agent/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise WeatherError(f"the weather service can't be reached ({getattr(e, 'reason', e)}); "
                               "is this board connected to the internet?") from e

    def geocode(self, name):
        """(display name, latitude, longitude) of a place: "Toronto", "Paris, France", "Austin, TX"."""
        parts = [p.strip() for p in name.split(",") if p.strip()]
        if not parts:
            raise WeatherError("no place given")
        q = urllib.parse.urlencode({"name": parts[0], "count": 10, "language": "en", "format": "json"})
        res = self.fetch(f"{GEOCODE_URL}?{q}").get("results") or []
        if len(parts) > 1:   # "Paris, Texas": prefer a match on country / state / country code
            hint = parts[1].lower()
            res = [r for r in res if any(hint == str(r.get(k, "")).lower() or
                                         (len(hint) > 2 and hint in str(r.get(k, "")).lower())
                                         for k in ("country", "admin1", "country_code"))] or res
        if not res:
            raise WeatherError(f"I couldn't find a place called '{name}'")
        r = res[0]
        where = ", ".join(x for x in (r.get("name"), r.get("admin1"), r.get("country")) if x)
        return where, r["latitude"], r["longitude"]

    def report(self, location=None):
        """{"location", "units", "current": {...}, "days": [{...}] x 4} (cached for 10 minutes)."""
        location = (location or "").strip() or self.default_location
        key = location.lower()
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_S:
            return hit[1]
        where, lat, lon = self.geocode(location)
        imperial = self.units == "imperial"
        q = urllib.parse.urlencode({
            "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 4,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,"
                       "wind_speed_10m,precipitation,is_day",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                     "precipitation_probability_max,wind_speed_10m_max",
            "temperature_unit": "fahrenheit" if imperial else "celsius",
            "wind_speed_unit": "mph" if imperial else "kmh",
            "precipitation_unit": "inch" if imperial else "mm",
        })
        d = self.fetch(f"{FORECAST_URL}?{q}")
        cur, daily = d.get("current") or {}, d.get("daily") or {}
        if not cur:
            raise WeatherError("the weather service sent no current conditions")
        text, icon = describe(cur.get("weather_code"))
        days = []
        for i, date in enumerate(daily.get("time", [])):
            dt = time.strptime(date, "%Y-%m-%d")
            label = "Today" if i == 0 else "Tomorrow" if i == 1 else DAYS[dt.tm_wday]
            dtext, dicon = describe(daily["weather_code"][i])
            days.append({"label": label, "date": date, "text": dtext, "icon": dicon,
                         "high": daily["temperature_2m_max"][i], "low": daily["temperature_2m_min"][i],
                         "precip": daily["precipitation_sum"][i],
                         "precip_chance": (daily.get("precipitation_probability_max") or [None] * 9)[i],
                         "wind": daily["wind_speed_10m_max"][i]})
        rep = {"location": where, "units": self.units, "local_time": cur.get("time", "").replace("T", " "),
               "current": {"temp": cur.get("temperature_2m"), "feels": cur.get("apparent_temperature"),
                           "humidity": cur.get("relative_humidity_2m"), "wind": cur.get("wind_speed_10m"),
                           "precip": cur.get("precipitation"), "text": text, "icon": icon},
               "days": days}
        self._cache[key] = (time.monotonic(), rep)
        return rep

    @staticmethod
    def units_of(rep):
        return ("°F", "mph", "in") if rep["units"] == "imperial" else ("°C", "km/h", "mm")

    def summary(self, rep):
        """The report as compact text for the model."""
        t, w, p = self.units_of(rep)
        c = rep["current"]
        lines = [f"{rep['location']}, now (local time {rep['local_time']}): {c['temp']:.0f}{t} "
                 f"(feels like {c['feels']:.0f}{t}), {c['text']}, wind {c['wind']:.0f} {w}, "
                 f"humidity {c['humidity']:.0f}%."]
        for d in rep["days"]:
            chance = f", {d['precip_chance']:.0f}% chance of precipitation" if d["precip_chance"] is not None else ""
            lines.append(f"{d['label']} ({d['date']}): {d['text']}, high {d['high']:.0f}{t}, low {d['low']:.0f}{t}"
                         f"{chance}, {d['precip']:.1f} {p}, wind up to {d['wind']:.0f} {w}.")
        return "\n".join(lines)
