"""Stock prices from Yahoo Finance's public chart and search endpoints: free, no API key.

A company name ("Nvidia"), a ticker ("NVDA", "3036.TW"), an index ("the Dow", "S&P 500") or nothing
(the market: S&P 500, Dow Jones, Nasdaq). Prices may be delayed (15 minutes or more on some
exchanges). For information only: the agent gives no investment advice.

  AGENT_STOCKS_MARKET   symbols for "how's the market?" (default: ^GSPC,^DJI,^IXIC)

Only the company names or symbols asked about go to Yahoo Finance.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

CHART_URL = os.environ.get("AGENT_STOCKS_CHART_URL", "https://query1.finance.yahoo.com/v8/finance/chart/{}")
SEARCH_URL = os.environ.get("AGENT_STOCKS_SEARCH_URL", "https://query1.finance.yahoo.com/v1/finance/search")
MARKET = [s.strip() for s in os.environ.get("AGENT_STOCKS_MARKET", "^GSPC,^DJI,^IXIC").split(",") if s.strip()]
CACHE_S = 120
MAX_SYMBOLS = 4
KINDS = ("EQUITY", "ETF", "INDEX", "CRYPTOCURRENCY", "MUTUALFUND", "CURRENCY")

# names that the search gets wrong, or that aren't company names
ALIASES = {
    "nxp": "NXPI", "nxp semiconductors": "NXPI",
    "wt micro": "3036.TW", "wt microelectronics": "3036.TW",
    "future electronics": "3036.TW", "future": "3036.TW",   # private; owned by WT Microelectronics
    "s&p": "^GSPC", "s&p 500": "^GSPC", "s and p": "^GSPC", "sp500": "^GSPC", "s&p500": "^GSPC",
    "dow": "^DJI", "dow jones": "^DJI", "the dow": "^DJI",
    "nasdaq": "^IXIC", "nasdaq composite": "^IXIC",
    "tsx": "^GSPTSE", "s&p/tsx": "^GSPTSE", "toronto stock exchange": "^GSPTSE",
    "ftse": "^FTSE", "nikkei": "^N225", "dax": "^GDAXI",
    "bitcoin": "BTC-USD", "ethereum": "ETH-USD",
    "google": "GOOGL", "alphabet": "GOOGL", "facebook": "META", "meta": "META",
}
NOTES = {"future electronics": "Future Electronics is private: it's owned by WT Microelectronics (3036.TW).",
         "future": "Future Electronics is private: it's owned by WT Microelectronics (3036.TW)."}
SYMBOL = re.compile(r"^\^?[A-Z0-9]{1,6}([.=-][A-Z0-9]{1,4})?$")


class StockError(Exception):
    pass


class Stocks:
    def __init__(self, fetch=None, now=time.time):
        self.fetch = fetch or self._fetch
        self.now = now
        self._cache = {}

    @staticmethod
    def _fetch(url, timeout=8):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 future-demo-agent/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise StockError(f"the stock price service answered {e.code}") from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise StockError(f"the stock price service can't be reached ({getattr(e, 'reason', e)}); "
                             "is this board connected to the internet?") from e

    def symbol_for(self, name):
        """The Yahoo symbol of a company name, ticker or index."""
        key = name.lower().strip(" .?!'\"")
        if key in ALIASES:
            return ALIASES[key]
        q = urllib.parse.urlencode({"q": name, "quotesCount": 8, "newsCount": 0})
        res = [r for r in ((self.fetch(f"{SEARCH_URL}?{q}") or {}).get("quotes") or [])
               if r.get("symbol") and r.get("quoteType") in KINDS]
        if not res:
            if SYMBOL.match(name.strip()):
                return name.strip()
            raise StockError(f"I couldn't find a stock called '{name}'")

        def rank(i_r):
            i, r = i_r
            nm = (r.get("longname") or r.get("shortname") or "").lower()
            return (0 if nm.startswith(key) else 1 if r["symbol"].lower() == key else 2,
                    0 if r.get("quoteType") != "FUTURE" else 1, i)
        return min(enumerate(res), key=rank)[1]["symbol"]

    def quote(self, symbol):
        hit = self._cache.get(symbol)
        if hit and time.monotonic() - hit[0] < CACHE_S:
            return hit[1]
        d = self.fetch(CHART_URL.format(urllib.parse.quote(symbol)) + "?range=1mo&interval=1d")
        res = ((d or {}).get("chart") or {}).get("result") or []
        if not res:
            raise StockError(f"there's no price for {symbol}")
        r = res[0]
        m = r.get("meta") or {}
        price = m.get("regularMarketPrice")
        if price is None:
            raise StockError(f"there's no price for {symbol}")
        closes = [c for c in (((r.get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
                  if c is not None]
        pct = m.get("regularMarketChangePercent")
        if pct is not None:
            prev = price / (1 + pct / 100) if pct > -100 else None
        else:
            prev = closes[-2] if len(closes) > 1 else m.get("chartPreviousClose")
            pct = (price / prev - 1) * 100 if prev else None
        reg = (m.get("currentTradingPeriod") or {}).get("regular") or {}
        now = self.now()
        is_open = bool(reg) and reg.get("start", 0) <= now < reg.get("end", 0)
        t = m.get("regularMarketTime")
        when = ""
        if t:
            local = time.gmtime(t + (m.get("gmtoffset") or 0))
            when = (time.strftime("%-I:%M %p", local) if is_open else time.strftime("%b %-d, %-I:%M %p", local)) \
                + f" {m.get('timezone', '')}".rstrip()
        q = {"symbol": m.get("symbol", symbol), "name": m.get("longName") or m.get("shortName") or symbol,
             "exchange": m.get("fullExchangeName") or m.get("exchangeName") or "",
             "currency": m.get("currency") or "", "kind": (m.get("instrumentType") or "").upper(),
             "price": price, "change": price - prev if prev else None, "change_pct": pct,
             "day_low": m.get("regularMarketDayLow"), "day_high": m.get("regularMarketDayHigh"),
             "year_low": m.get("fiftyTwoWeekLow"), "year_high": m.get("fiftyTwoWeekHigh"),
             "open": is_open, "when": when, "history": [round(c, 4) for c in closes][-22:]}
        self._cache[symbol] = (time.monotonic(), q)
        return q

    def quotes(self, names=None):
        """{"market": bool, "quotes": [...], "notes": [...], "missing": [...]}"""
        names = [n.strip() for n in (names or []) if n and n.strip()][:MAX_SYMBOLS]
        market = not names
        notes, missing, out, seen = [], [], [], set()
        for n in names or MARKET:
            try:
                sym = n if market else self.symbol_for(n)
                if sym in seen:
                    continue
                seen.add(sym)
                out.append(self.quote(sym))
                if n.lower().strip() in NOTES:
                    notes.append(NOTES[n.lower().strip()])
            except StockError as e:
                if "can't be reached" in str(e) or "answered" in str(e):
                    raise
                missing.append(n)
        if not out:
            raise StockError(f"I couldn't find a stock called '{missing[0]}'" if missing
                             else "there are no prices")
        return {"market": market, "quotes": out, "notes": notes, "missing": missing}

    @staticmethod
    def price_text(q):
        p = q["price"]
        s = f"{p:,.2f}" if p < 100000 else f"{p:,.0f}"
        return s + (f" {q['currency']}" if q["kind"] != "INDEX" and q["currency"] else "")

    @staticmethod
    def change_text(q):
        if q["change"] is None:
            return ""
        sign = "+" if q["change"] >= 0 else "−"
        return f"{sign}{abs(q['change']):,.2f} ({sign}{abs(q['change_pct']):.2f}%)"

    @classmethod
    def summary(cls, rep):
        """The quotes as compact text for the model."""
        lines = []
        for q in rep["quotes"]:
            state = "market open, as of " if q["open"] else "market closed, last price "
            month = ""
            if len(q["history"]) > 1:
                m = (q["history"][-1] / q["history"][0] - 1) * 100
                month = f"; {m:+.1f}% over the past month"
            lines.append(f"{q['name']} ({q['symbol']}, {q['exchange']}): {cls.price_text(q)}, "
                         f"{cls.change_text(q) or 'no change data'} today ({state}{q['when']}){month}.")
        lines += rep["notes"]
        if rep["missing"]:
            lines.append("Not found: " + ", ".join(rep["missing"]) + ".")
        return "\n".join(lines)
