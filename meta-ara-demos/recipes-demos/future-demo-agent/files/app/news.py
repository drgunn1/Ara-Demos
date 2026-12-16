"""The latest news headlines from public RSS feeds: free, no API key.

  topic    BBC News feeds: world (the default), top, business, technology, science, health,
           entertainment, and the regions us & canada, europe, asia, africa, middle east,
           latin america, uk
  query    anything else ("news about NXP"): a Google News RSS search

  AGENT_NEWS_FEED         feed for the default (world) news, instead of BBC World
  AGENT_NEWS_SEARCH_URL   search feed, with {q} where the words go (default: Google News)
  AGENT_NEWS_REGION       Google News edition, e.g. "CA:en" (default) or "US:en"

Only the topic's feed is fetched; for a search, the search words go to Google News.
"""
import email.utils
import html
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BBC = "https://feeds.bbci.co.uk/news/{}rss.xml"
TOPICS = {   # topic -> (title, BBC feed path)
    "world": ("World news", "world/"),
    "top": ("Top stories", ""),
    "business": ("Business news", "business/"),
    "technology": ("Technology news", "technology/"),
    "science": ("Science and environment news", "science_and_environment/"),
    "health": ("Health news", "health/"),
    "entertainment": ("Entertainment and arts news", "entertainment_and_arts/"),
    "us & canada": ("US and Canada news", "world/us_and_canada/"),
    "europe": ("Europe news", "world/europe/"),
    "asia": ("Asia news", "world/asia/"),
    "africa": ("Africa news", "world/africa/"),
    "middle east": ("Middle East news", "world/middle_east/"),
    "latin america": ("Latin America news", "world/latin_america/"),
    "uk": ("UK news", "uk/"),
}
# words people use -> topic
TOPIC_WORDS = [
    (r"world|global|international|worldwide|around the world", "world"),
    (r"top|main|breaking|biggest|headlines?", "top"),
    (r"business|economy|economic|markets?|finance|financial|stocks?", "business"),
    (r"tech(nology)?|ai|computing|gadgets?", "technology"),
    (r"science|environment|climate|space", "science"),
    (r"health|medical|medicine", "health"),
    (r"entertainment|arts?|movies?|films?|music|celebrit(y|ies)", "entertainment"),
    (r"canada|canadian|us|usa|u\.s\.|america|american|united states|north america", "us & canada"),
    (r"europe|european|eu", "europe"),
    (r"asia|asian|china|chinese|japan|india|korea", "asia"),
    (r"africa|african", "africa"),
    (r"middle east|israel|iran|gaza", "middle east"),
    (r"latin america|south america|mexico|brazil", "latin america"),
    (r"uk|britain|british|england|united kingdom", "uk"),
]
WORLD_FEED = os.environ.get("AGENT_NEWS_FEED", "")
SEARCH_URL = os.environ.get("AGENT_NEWS_SEARCH_URL", "https://news.google.com/rss/search?q={q}")
REGION = os.environ.get("AGENT_NEWS_REGION", "CA:en")
CACHE_S = 600
COUNT = 8


class NewsError(Exception):
    pass


def topic_of(words):
    """The topic a few words name ("tech", "Canada", "global"), or None."""
    w = (words or "").lower().strip()
    if w in TOPICS:
        return w
    for pat, topic in TOPIC_WORDS:
        if re.fullmatch(rf"(the )?({pat})( news)?", w):
            return topic
    return None


def _text(el, tag):
    x = el.find(tag)
    return (x.text or "").strip() if x is not None and x.text else ""


def _plain(s):
    """Text of an RSS description (which may hold HTML)."""
    s = re.sub(r"<[^>]+>", " ", html.unescape(s or ""))
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def age(ts, now=None):
    """'just now', '25 min ago', '3 h ago', '2 days ago' for a time.time() value."""
    if not ts:
        return ""
    s = max(0, (now or time.time()) - ts)
    if s < 120:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    d = int(s // 86400)
    return f"{d} day{'s' if d != 1 else ''} ago"


class News:
    def __init__(self, fetch=None, now=time.time):
        self.fetch = fetch or self._fetch
        self.now = now
        self._cache = {}

    @staticmethod
    def _fetch(url, timeout=8):
        req = urllib.request.Request(url, headers={"User-Agent": "future-demo-agent/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except (urllib.error.URLError, OSError) as e:
            raise NewsError(f"the news feed can't be reached ({getattr(e, 'reason', e)}); "
                            "is this board connected to the internet?") from e

    def feed_for(self, topic=None, query=None):
        """(title, source, url) of what to fetch."""
        if query:
            lang = REGION.split(":")[-1]
            url = SEARCH_URL.format(q=urllib.parse.quote(query))
            if "news.google.com" in url:
                url += "&" + urllib.parse.urlencode({"hl": f"{lang}-{REGION.split(':')[0]}",
                                                     "gl": REGION.split(":")[0], "ceid": REGION})
            return f"News about {query}", "Google News", url
        topic = topic_of(topic) or "world"
        title, path = TOPICS[topic]
        if topic == "world" and WORLD_FEED:
            return title, urllib.parse.urlparse(WORLD_FEED).hostname or "news", WORLD_FEED
        return title, "BBC News", BBC.format(path)

    def headlines(self, topic=None, query=None, count=COUNT):
        """{"title", "source", "topic", "query", "items": [{"title", "source", "summary", "time", "age"}]}
        (cached for 10 minutes)."""
        query = (query or "").strip() or None
        if query and topic_of(query):           # "news about technology": a topic, not a search
            topic, query = topic_of(query), None
        title, source, url = self.feed_for(topic, query)
        hit = self._cache.get(url)
        if hit and time.monotonic() - hit[0] < CACHE_S:
            items = hit[1]
        else:
            try:
                root = ET.fromstring(self.fetch(url))
            except ET.ParseError as e:
                raise NewsError(f"the news feed sent something that isn't RSS ({e})") from e
            items = []
            for it in root.iter("item"):
                head = _plain(_text(it, "title"))
                if not head:
                    continue
                src = _text(it, "source")
                if src and head.endswith(" - " + src):     # Google News: "Headline - Publisher"
                    head = head[: -len(src) - 3].rstrip()
                try:
                    ts = email.utils.parsedate_to_datetime(_text(it, "pubDate")).timestamp()
                except (TypeError, ValueError, IndexError):
                    ts = None
                summary = "" if src else _plain(_text(it, "description"))   # Google's is only links
                items.append({"title": head, "source": src or source, "summary": summary[:240], "time": ts})
            if query:                                # a search comes back by relevance: newest first
                items.sort(key=lambda i: i["time"] or 0, reverse=True)
            self._cache[url] = (time.monotonic(), items)
        now = self.now()
        shown = [dict(i, age=age(i["time"], now)) for i in items[:count]]
        if not shown:
            raise NewsError(f"I found no news about {query}" if query else "the news feed is empty")
        return {"title": title, "source": source, "topic": None if query else (topic_of(topic) or "world"),
                "query": query, "items": shown}

    @staticmethod
    def summary(rep):
        """The headlines as compact text for the model."""
        lines = [f"{rep['title']} ({rep['source']}):"]
        for n, i in enumerate(rep["items"], 1):
            when = f", {i['age']}" if i["age"] else ""
            src = f" [{i['source']}]" if i["source"] != rep["source"] else ""
            lines.append(f"{n}. {i['title']}{src}{when}" + (f": {i['summary']}" if i["summary"] else ""))
        return "\n".join(lines)
