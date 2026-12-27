#!/usr/bin/env python3
"""Build films.json for the portrait film-guide tablet: one entry per film now listed on
The Station Cinema "What's On" page, with poster, rating logo, runtime, genre, description and cast.

Standard library only, so it runs anywhere with Python 3.9+.

Usage:
    python scrape.py                # fetch the live pages
    python scrape.py --file x.html  # parse a saved listing page (no film pages; for testing)
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

URL = "https://www.stationcinema.com/whatson"
BASE = "https://www.stationcinema.com"
OUT = "films.json"
DEBUG_OUT = "debug_page.html"
LONDON = ZoneInfo("Europe/London")

# Extras (best effort - if any of this fails the listings are still saved)
PAUSE = 0.4       # seconds between requests, to be polite to the sites
BUDGET = 300      # give up on film pages after this many seconds

MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
TAB_RE = re.compile(
    r"^(today|tomorrow|(mon|tue|wed|thu|fri|sat|sun) (\d{1,2}) "
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec))$",
    re.I,
)
TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
MINS_RE = re.compile(r"(\d+)\s*min", re.I)
EVENT_RE = re.compile(r"event/(\d+)")  # real links are relative: href="event/105952"
TAB_FIND_RE = re.compile(
    r"\b(Today|Tomorrow|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w* \d{1,2} "
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*)\b",
    re.I,
)
HEADINGS = {"h1", "h2", "h3", "h4"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr"}


def decode(raw, charset):
    """UTF-8 if it is valid UTF-8, otherwise Windows-1252 (fixes curly quotes etc.)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    cs = (charset or "cp1252").lower()
    if cs in ("iso-8859-1", "latin-1", "latin1", "utf-8", "utf8"):
        cs = "cp1252"
    try:
        return raw.decode(cs, errors="replace")
    except LookupError:
        return raw.decode("cp1252", errors="replace")


def fetch(url, timeout=30):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        charset = r.headers.get_content_charset()
    return decode(raw, charset)


TIME_SAMPLES = []


class Page(HTMLParser):
    """Walks the page in order and collects one record per film block."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.films = []
        self.pre_texts = []  # visible text seen before the first film (day tabs live here)
        self.cur = None
        self.poster = None
        self.in_title = False
        self.title_buf = []
        self.title_href = None
        self.a_href = None
        self.skip = 0
        self.want_rt = False
        self.stack = []  # open elements as (tag, unique id), used to find day containers
        self.n = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag not in VOID:
            self.n += 1
            self.stack.append((tag, self.n))
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "a":
            self.a_href = a.get("href")
            self.a_attrs = " ".join(str(v) for v in a.values() if v)
            if self.in_title:
                self.title_href = self.a_href
        elif tag in HEADINGS:
            self.in_title = True
            self.title_buf = []
            self.title_href = None
        elif tag == "img":
            src = a.get("src") or a.get("data-src") or ""
            if "/ratings/" in src:
                if self.cur is not None and not self.cur["rating"]:
                    self.cur["rating"] = (a.get("alt") or "").strip()
                    self.cur["rating_img"] = urljoin(BASE, src)
            elif re.search(r"/(customFilmImages|filmimages)/", src):
                self.poster = urljoin(BASE, src)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag == "a":
            self.a_href = None
            self.a_attrs = ""
        elif tag in HEADINGS and self.in_title:
            self.in_title = False
            title = "".join(self.title_buf).strip()
            m = EVENT_RE.search(self.title_href or "")
            if title and m:
                self.cur = {
                    "id": m.group(1),
                    "title": title,
                    "url": urljoin(BASE, self.title_href),
                    "poster": self.poster,
                    "rating": "",
                    "rating_img": "",
                    "runtime": None,
                    "times": [],
                    "path": tuple(i for _, i in self.stack),
                }
                self.poster = None
                self.want_rt = False
                self.films.append(self.cur)
        # close the matching open element (tolerates sloppy HTML)
        for k in range(len(self.stack) - 1, -1, -1):
            if self.stack[k][0] == tag:
                del self.stack[k:]
                break

    def handle_data(self, data):
        if self.skip:
            return
        t = data.strip()
        if not t:
            return
        if self.in_title:
            self.title_buf.append(data)
            return
        if self.cur is None:
            self.pre_texts.append(t)
            return
        if "running time" in t.lower():
            m = MINS_RE.search(t)
            if m:
                self.cur["runtime"] = int(m.group(1))
            else:
                self.want_rt = True  # the number is in the next text node
            return
        if self.want_rt:
            m = MINS_RE.search(t)
            if m:
                self.cur["runtime"] = int(m.group(1))
                self.want_rt = False
                return
        m = TIME_RE.match(t)
        if m:
            href = self.a_href or ""
            link = None
            if re.search(r"perfcode|admit-one", href, re.I):
                link = urljoin(BASE, href)
            else:
                # look in the other attributes of the link (data-href, onclick ...)
                m2 = re.search(r"https?://[^\s'\"<>]*(?:perfcode|admit-one)[^\s'\"<>]*", self.a_attrs, re.I)
                if m2:
                    link = m2.group(0)
            if link is None and len(TIME_SAMPLES) < 4:
                TIME_SAMPLES.append((t, href, self.a_attrs[:150]))
            self.cur["times"].append(
                {
                    "time": f"{int(m.group(1)):02d}:{m.group(2)}",
                    "url": link,
                }
            )


def parse_tabs(labels, today):
    """Turn ['Tomorrow', 'Sun 20 Dec', ...] into real dates."""
    dates, year, prev = [], today.year, today
    for lab in labels:
        low = lab.lower()
        if low == "today":
            d = today
        elif low == "tomorrow":
            d = today + timedelta(days=1)
        else:
            m = TAB_RE.match(lab)
            day, mon = int(m.group(3)), MONTHS[m.group(4).lower()]
            d = date(year, mon, day)
            if d < prev:
                year += 1
                d = date(year, mon, day)
            if d.strftime("%a").lower() != m.group(2).lower():
                raise ValueError(f"Weekday mismatch for tab '{lab}' (computed {d})")
        dates.append(d)
        prev = d
    return dates


def common_len(a, b):
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def split_days(films):
    """Group films by day using the page structure. Two films from the same day
    share the same day container, so they have the deepest shared ancestry;
    a shallower overlap means the next film belongs to a different day."""
    lcas = [common_len(films[i]["path"], films[i + 1]["path"]) for i in range(len(films) - 1)]
    top = max(lcas) if lcas else 0
    groups = [[films[0]]]
    for f, l in zip(films[1:], lcas):
        if l < top:
            groups.append([])
        groups[-1].append(f)
    return groups, lcas


def build(html, today):
    p = Page()
    p.feed(html)
    p.close()
    if not p.films:
        raise ValueError("No films found - the page layout may have changed.")

    # Day tabs: scan the text before the first film (tolerates labels split across tags).
    joined = " ".join(p.pre_texts)
    labels = [re.sub(r"\s+", " ", m.group(1)).strip() for m in TAB_FIND_RE.finditer(joined)]
    labels = [  # normalise e.g. "Sunday 20 December" -> "Sun 20 Dec"
        l if l.lower() in ("today", "tomorrow") else re.sub(r"^(\w{3})\w* (\d{1,2}) (\w{3})\w*$", r"\1 \2 \3", l)
        for l in labels
    ]
    half = len(labels) // 2
    if labels and len(labels) % 2 == 0 and labels[:half] == labels[half:]:
        labels = labels[:half]  # tab list duplicated (e.g. mobile + desktop)
    if not labels:
        raise ValueError("No date tabs found. Text before first film: " + repr(p.pre_texts[-40:])[:900])
    dates = parse_tabs(labels, today)
    groups, lcas = split_days(p.films)
    if len(groups) != len(dates):
        raise ValueError(
            f"Found {len(groups)} day-groups of films but {len(dates)} date tabs; "
            f"cannot safely assign dates. Tabs: {labels[:6]}... "
            f"Films per group: {[len(g) for g in groups]} "
            f"Overlap depths: {sorted(Counter(lcas).items())}"
        )

    days = []
    for d, films in zip(dates, groups):
        out = []
        for f in films:
            f = dict(f)
            f.pop("path", None)
            f["times"] = sorted(f["times"], key=lambda t: t["time"])
            out.append(f)
        days.append({"date": d.isoformat(), "films": out})
    return {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": URL,
        "days": days,
    }


BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol", "br",
              "section", "article", "tr", "td", "table", "main", "aside", "blockquote"}
JUNK_RE = re.compile(
    r"watch trailer|book (now|tickets)|cookies?\b|privacy policy|terms (and|&) conditions|"
    r"newsletter|all rights reserved|copyright",
    re.I,
)
class EventPage(HTMLParser):
    """Splits a film page into blocks of visible text (one per paragraph/div/heading)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks, self.buf, self.skip, self.meta = [], [], 0, {}

    def _flush(self):
        t = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        if t:
            self.blocks.append(t)
        self.buf = []

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            a = dict(attrs)
            k = (a.get("property") or a.get("name") or "").lower()
            if k in ("og:description", "description") and a.get("content"):
                self.meta.setdefault(k, a["content"])
        if tag in ("script", "style", "noscript"):
            self.skip += 1
        if tag in BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.skip = max(0, self.skip - 1)
        if tag in BLOCK_TAGS:
            self._flush()

    def handle_data(self, data):
        if not self.skip:
            self.buf.append(data)

    def close(self):
        super().close()
        self._flush()


def clip(text, n):
    text = text.strip()
    if len(text) <= n:
        return text
    cut = text[:n]
    k = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if k > n * 0.5:
        return cut[: k + 1]
    return cut.rsplit(" ", 1)[0].rstrip(",;:") + "..."


def extract_description(html, limit=650):
    """The synopsis sits after the 'Running time' and genre lines on a film page."""
    p = EventPage()
    p.feed(html)
    p.close()
    blocks = p.blocks
    start = next((i for i, b in enumerate(blocks) if "running time" in b.lower()), None)
    cands = blocks[start + 1:] if start is not None else blocks
    desc = ""
    for i, b in enumerate(cands):
        if len(b) >= 80 and not JUNK_RE.search(b):
            desc = b
            nxt = cands[i + 1] if i + 1 < len(cands) else ""
            if len(desc) < 220 and len(nxt) >= 80 and not JUNK_RE.search(nxt):
                desc += " " + nxt
            break
    if not desc:
        for k in ("og:description", "description"):
            m = re.sub(r"\s+", " ", p.meta.get(k, "")).strip()
            if len(m) >= 60:
                desc = m
                break
    return clip(desc, limit)


def diagnose(html):
    """Print a short description of what the server actually sent (for debugging)."""
    flat = re.sub(r"\s+", " ", html)
    title = re.search(r"<title[^>]*>(.*?)</title>", flat, re.I)
    print("--- DIAGNOSTICS ---", file=sys.stderr)
    print(f"length={len(html)} title={title.group(1)[:80] if title else None}", file=sys.stderr)
    print(
        f"count: /event/={flat.count('/event/')} 'Running time'={flat.count('Running time')} "
        f"<h2={flat.lower().count('<h2')} perfCode={flat.count('perfCode')} "
        f"customFilmImages={flat.count('customFilmImages')}",
        file=sys.stderr,
    )
    i = flat.find("Running time")
    if i < 0:
        i = flat.find("/event/")
    if i >= 0:
        print("excerpt:", flat[max(0, i - 500): i + 300], file=sys.stderr)
    else:
        text = re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", " ", flat))
        print("page text:", re.sub(r"\s+", " ", text)[:600], file=sys.stderr)



GENRE_BAD = re.compile(r"running time|today|tomorrow|available|sold out|trailer|book|login|cookie|tickets?", re.I)
RUNTIME_BIT = re.compile(r"running time:?\s*\d+\s*mins?", re.I)
CAST_RE = re.compile(r"^(?:starring|cast|featuring)\s*:\s*(.{3,400})$", re.I)
DIRECTOR_RE = re.compile(r"^(?:directed by|director)\s*:\s*(.{3,150})$", re.I)


def looks_like_genre(b):
    return (3 <= len(b) <= 60 and not GENRE_BAD.search(b) and not b.endswith((".", "!", "?"))
            and re.fullmatch(r"[A-Za-z&' ,/\-]+", b) is not None)


def split_names(s):
    parts = re.split(r",|;|\band\b|&", s)
    return [p.strip(" .") for p in parts if 2 <= len(p.strip(" .")) <= 40][:8]


def parse_film_page(html):
    """description, genre, cast and director from one film page (whatever the page offers)."""
    p = EventPage()
    p.feed(html)
    p.close()
    blocks = p.blocks
    start = next((i for i, b in enumerate(blocks) if "running time" in b.lower()), None)
    genre = ""
    if start is not None:
        left = RUNTIME_BIT.sub("", blocks[start]).strip(" |-/")
        cands = ([left] if left else []) + blocks[start + 1: start + 5]
        genre = next((b for b in cands if looks_like_genre(b)), "")
    cast, director = [], ""
    for b in blocks:
        m = CAST_RE.match(b)
        if m and not cast:
            cast = split_names(m.group(1))
        m = DIRECTOR_RE.match(b)
        if m and not director:
            director = m.group(1).strip(" .")
    return {"description": extract_description(html, 1100), "genre": genre, "cast": cast, "director": director}


# ---------- optional: cast and director from The Movie Database (only if a key is set) ----------
def norm(s):
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def tmdb_get(path, key):
    url = "https://api.themoviedb.org/3" + path
    headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0 (station-cinema-guide)"}
    if key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + key
    else:
        url += ("&" if "?" in url else "?") + "api_key=" + urllib.parse.quote(key)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def tmdb_credits(title, key):
    """Cast and director, only when TMDB has a film whose title matches exactly."""
    res = tmdb_get("/search/movie?language=en-GB&query=" + urllib.parse.quote(title), key).get("results", [])
    hit = next((r for r in res if norm(r.get("title", "")) == norm(title) or norm(r.get("original_title", "")) == norm(title)), None)
    if not hit:
        return None
    cr = tmdb_get(f"/movie/{hit['id']}/credits", key)
    cast = [c["name"] for c in cr.get("cast", [])[:6] if c.get("name")]
    director = next((c["name"] for c in cr.get("crew", []) if c.get("job") == "Director"), "")
    return {"cast": cast, "director": director}


def film_index(data):
    """One entry per film, in the order films first appear on the listing, with the dates it plays."""
    films, order = {}, []
    for d in data["days"]:
        for f in d["films"]:
            e = films.get(f["id"])
            if e is None:
                e = films[f["id"]] = {
                    "id": f["id"], "title": f["title"], "url": f["url"], "poster": f["poster"],
                    "rating": f["rating"], "rating_img": f.get("rating_img", ""),
                    "runtime": f["runtime"], "dates": [], "times": {},
                }
                order.append(f["id"])
            if d["date"] not in e["dates"]:
                e["dates"].append(d["date"])
            ts = sorted({t["time"] for t in f.get("times", []) if t.get("time")})
            if ts:
                e["times"][d["date"]] = ts
    return [films[i] for i in order]


def mark_new(films, prev, today):
    """first_seen date per film, so the guide can show a NEW badge for a week.
    The very first run marks nothing as new."""
    seen = {f["id"]: (f.get("first_seen") or "2000-01-01") for f in (prev or {}).get("films", [])}
    first_run = not seen
    for f in films:
        f["first_seen"] = seen.get(f["id"]) or ("2000-01-01" if first_run else today)
    print(f"New films this run: {sum(f['first_seen'] == today for f in films)}")


def enrich(films, prev):
    """Fetch each film's own page (one request each, politely spaced). Never fails the whole run."""
    old = {f["id"]: f for f in (prev or {}).get("films", [])}
    key = os.environ.get("TMDB_API_KEY", "").strip()
    start, got_desc, got_cast, tried = time.time(), 0, 0, 0
    for f in films:
        o = old.get(f["id"], {})
        for k in ("description", "genre", "cast", "director", "cast_source"):   # start from yesterday's values
            f[k] = o.get(k, [] if k == "cast" else "")
        if time.time() - start > BUDGET:
            continue
        tried += 1
        try:
            info = parse_film_page(fetch(urljoin(BASE, f["url"]), timeout=25))
            for k in ("description", "genre", "director"):
                if info[k]:
                    f[k] = info[k]
            if info["cast"]:
                f["cast"], f["cast_source"] = info["cast"], "cinema"
        except Exception as e:
            print(f"  film page failed for {f['title']}: {e}")
        if key and not f["cast"]:
            try:
                c = tmdb_credits(f["title"], key)
                if c and c["cast"]:
                    f["cast"], f["cast_source"] = c["cast"], "tmdb"
                    if c["director"] and not f["director"]:
                        f["director"] = c["director"]
            except Exception as e:
                print(f"  TMDB lookup failed for {f['title']}: {e}")
        got_desc += bool(f["description"])
        got_cast += bool(f["cast"])
        time.sleep(PAUSE)
    print(f"Film pages read: {tried}/{len(films)}")
    print(f"Descriptions: {got_desc}/{len(films)}  Genres: {sum(bool(f['genre']) for f in films)}/{len(films)}  "
          f"Cast: {got_cast}/{len(films)}" + ("" if key else "  (no TMDB key set, so only cast listed on the cinema's own pages)"))
    if films and not got_desc:
        print("  No descriptions found - the film page layout may have changed.")


def main():
    html = None
    try:
        if "--file" in sys.argv:
            with open(sys.argv[sys.argv.index("--file") + 1], encoding="utf-8") as fh:
                html = fh.read()
        else:
            html = fetch(URL)
        data = build(html, datetime.now(LONDON).date())
        films = film_index(data)
        if not films:
            raise RuntimeError("No films found - the page layout may have changed.")
        prev = None
        try:
            with open(OUT, encoding="utf-8") as fh:
                prev = json.load(fh)
        except Exception:
            pass
        mark_new(films, prev, datetime.now(LONDON).date().isoformat())
        if "--file" not in sys.argv:   # film pages need the internet
            try:
                enrich(films, prev)
            except Exception as e:
                print(f"Film pages skipped: {e}")
        out = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "source": URL, "films": films}
    except Exception as e:   # fail loudly; never overwrite good data with bad
        print(f"ERROR: {e}", file=sys.stderr)
        if html:
            with open(DEBUG_OUT, "w", encoding="utf-8") as fh:
                fh.write(html)
            print(f"Saved raw page to {DEBUG_OUT}", file=sys.stderr)
            diagnose(html)
        sys.exit(1)

    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    print(f"Wrote {OUT}: {len(out['films'])} films")


if __name__ == "__main__":
    main()
