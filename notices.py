"""
Commune notices: roadworks, road closures, detours.

1. List of the canton's communes + official website (Wikidata) -> communes_<CANTON>.json (editable by hand)
2. On each website, find the roadworks / closures / pilier public / news pages
3. Every hour, read those pages and record the new notices (links and PDFs about roads)

Good manners: respects robots.txt, identifies itself, few parallel requests, at most once an hour.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

log = logging.getLogger("notices")

CANTON = os.environ.get("NOTICES_CANTON", "VS")
DATA_DIR = Path(os.environ.get("DATA_DIR", "."))
INTERVAL_MIN = max(60, int(os.environ.get("NOTICES_INTERVAL_MIN", "60")))
CONTACT = os.environ.get("NOMINATIM_CONTACT", "")
USER_AGENT = "commune-notices-bot/1.0" + (f" (+{CONTACT})" if CONTACT else "")
PARALLEL = 5
MAX_PAGES_PER_COMMUNE = 4
MAX_NOTICES_KEPT = 3000
TZ = ZoneInfo("Europe/Zurich")

WIKIDATA = "https://query.wikidata.org/sparql"
CANTON_QID = {
    "VS": "Q834", "VD": "Q12771", "GE": "Q11917", "FR": "Q12640", "NE": "Q12738", "JU": "Q12755",
    "BE": "Q11911", "SO": "Q11929", "BS": "Q12172", "BL": "Q12146", "AG": "Q11972", "ZH": "Q11943",
    "LU": "Q12121", "ZG": "Q11933", "SZ": "Q12433", "UR": "Q12404", "OW": "Q12573", "NW": "Q12592",
    "GL": "Q11922", "SG": "Q12746", "AR": "Q12079", "AI": "Q12094", "TG": "Q12713", "SH": "Q12697",
    "GR": "Q11925", "TI": "Q12724",
}

# Cantonal sources watched as if they were a commune (closures/openings of cantonal roads and passes)
EXTRA_SOURCES = {
    "VS": {
        "Canton du Valais — mobilité": {
            "site": "https://www.vs.ch/",
            "pages": ["https://www.vs.ch/web/sdm/toutes-les-actualites"],
            "manual": True,
        },
    },
}

# Keywords below are French/German/Italian on purpose: they match the communes' own websites.

# Pages worth watching on a commune's website
RE_PAGE_STRONG = re.compile(
    r"travaux|fermeture|chantier|circulation|routes?\b|d[ée]viation|pilier|avis\s+officiel|"
    r"baustell|sperrung|strassen|verkehr|umleitung|amtlich|anschlag|"
    r"lavori|chiusur|cantier|viabilit|strade|albo",
    re.I,
)
RE_PAGE_WEAK = re.compile(r"actualit|news|infos?\b|communiqu|avis\b|aktuell|mitteilung|neuigkeit|notizie|comunicat", re.I)
RE_EXCLUDE = re.compile(r"facebook|instagram|twitter|linkedin|youtube|mailto:|tel:|javascript:|\.(jpg|png|gif|zip)$", re.I)

# What counts as a road notice
RE_NOTICE = re.compile(
    r"ferm[ée]|fermeture|travaux|chantier|d[ée]viation|circulation|enrob[ée]|goudron|"
    r"route|chemin|rue\b|pont\b|tunnel|interdi|restriction|"
    r"sperr|gesperrt|baustell|bauarbeit|umleitung|strasse|belag|verkehr|"
    r"chius|lavori|cantier|deviazion|strada|viabilit",
    re.I,
)
RE_STRONG_TEXT = re.compile(
    r"ferm[ée]e?|fermeture|d[ée]viation|travaux|gesperrt|sperrung|umleitung|chius[ao]|deviazione", re.I)
RE_GENERIC = re.compile(r"^(plan|pdf|télécharger|download|lire la suite|en savoir plus|mehr|weiterlesen|plus|ici|hier|qui|>+|»)$", re.I)


# ---------------------------------------------------------------- state

def _file(name: str) -> Path:
    return DATA_DIR / f"{name}_{CANTON}.json"


def _load(name: str, default):
    try:
        return json.loads(_file(name).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def _save(name: str, data):
    tmp = _file(name).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_file(name))


class State:
    def __init__(self):
        self.communes: dict = _load("communes", {})     # name -> {"site":..., "pages":[...], "error":...}
        e = _load("notices", {})
        self.seen: dict = e.get("seen", {})              # notice url -> timestamp
        self.notices: list = e.get("notices", [])        # [{commune, text, url, page, when}]
        self.subscribers: list = e.get("subscribers", [])
        self.last_round: float = e.get("last_round", 0)
        self.baselined_pages: list = e.get("baselined_pages", [])  # pages that already have a baseline
        for name, info in EXTRA_SOURCES.get(CANTON, {}).items():
            self.communes.setdefault(name, dict(info, pages=list(info["pages"])))

    def save(self):
        self.notices = self.notices[-MAX_NOTICES_KEPT:]
        _save("communes", self.communes)
        _save("notices", {"seen": self.seen, "notices": self.notices, "subscribers": self.subscribers,
                          "last_round": self.last_round, "baselined_pages": self.baselined_pages})


# ---------------------------------------------------------------- commune list

async def load_communes(client: httpx.AsyncClient, state: State) -> int:
    """Wikidata: the canton's current communes with their official website. Keeps manual edits."""
    qid = CANTON_QID[CANTON]
    sparql = f"""
    SELECT ?c ?cLabel ?site WHERE {{
      ?c wdt:P31 wd:Q70208; wdt:P131+ wd:{qid}.
      FILTER NOT EXISTS {{ ?c wdt:P576 ?dissolved }}
      OPTIONAL {{ ?c wdt:P856 ?site }}
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "fr,de,it". }}
    }}"""
    r = await client.get(WIKIDATA, params={"query": sparql, "format": "json"},
                         headers={"User-Agent": USER_AGENT, "Accept": "application/sparql-results+json"},
                         timeout=60)
    r.raise_for_status()
    added = 0
    for b in r.json()["results"]["bindings"]:
        name = b["cLabel"]["value"]
        site = b.get("site", {}).get("value", "")
        current = state.communes.get(name)
        if current is None:
            state.communes[name] = {"site": site, "pages": [], "manual": False}
            added += 1
        elif not current.get("site") and site:
            current["site"] = site
    state.save()
    return added


# ---------------------------------------------------------------- polite HTTP

_robots: dict[str, RobotFileParser | None] = {}


async def _allowed(client: httpx.AsyncClient, url: str) -> bool:
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = RobotFileParser()
        try:
            r = await client.get(base + "/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=10)
            if r.status_code == 200:
                rp.parse(r.text.splitlines())
            else:
                rp = None  # no robots.txt = allowed
        except Exception:
            rp = None
        _robots[base] = rp
    rp = _robots[base]
    return rp is None or rp.can_fetch(USER_AGENT, url)


async def _get(client: httpx.AsyncClient, url: str) -> str | None:
    if not await _allowed(client, url):
        log.info("robots.txt does not allow: %s", url)
        return None
    r = await client.get(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "fr,de;q=0.8"},
                         timeout=20, follow_redirects=True)
    if r.status_code != 200 or "html" not in r.headers.get("content-type", "html"):
        return None
    return r.text


def _links(html: str, base: str) -> list[tuple[str, str, BeautifulSoup]]:
    soup = BeautifulSoup(html, "html.parser")
    for junk in soup(["script", "style", "noscript"]):
        junk.decompose()
    out = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#") or RE_EXCLUDE.search(href):
            continue
        text = " ".join(a.get_text(" ", strip=True).split()) or a.get("title", "")
        out.append((text, urljoin(base, href), a))
    return out


def _same_site(url: str, site: str) -> bool:
    a = urlparse(url).netloc.lower().removeprefix("www.")
    b = urlparse(site).netloc.lower().removeprefix("www.")
    return a == b or a.endswith("." + b)


# ---------------------------------------------------------------- discovery

async def discover(client: httpx.AsyncClient, name: str, info: dict) -> None:
    """Finds the roadworks/notice pages on the commune's website (leaves hand-picked ones alone)."""
    if info.get("manual") or not info.get("site"):
        return
    site = info["site"]
    try:
        html = await _get(client, site)
    except Exception as e:
        info["error"] = f"website unreachable ({type(e).__name__})"
        return
    if not html:
        info["error"] = "website unreachable or blocked by robots.txt"
        return

    scores = {}
    for text, url, _ in _links(html, site):
        if not _same_site(url, site) or url.lower().endswith(".pdf"):
            continue
        target = f"{text} {urlparse(url).path}"
        if RE_PAGE_STRONG.search(target):
            scores[url] = max(scores.get(url, 0), 2)
        elif RE_PAGE_WEAK.search(target):
            scores[url] = max(scores.get(url, 0), 1)
    chosen = sorted(scores, key=lambda u: (-scores[u], len(u)))[:MAX_PAGES_PER_COMMUNE]
    info["pages"] = chosen or [site]  # nothing obvious: watch the home page
    info.pop("error", None)


# ---------------------------------------------------------------- watching

def _context(a) -> str:
    """Text around the link (the notice's title or paragraph)."""
    for parent in a.parents:
        if parent.name in ("article", "li", "tr", "section", "div", "p"):
            t = " ".join(parent.get_text(" ", strip=True).split())
            if 20 <= len(t) <= 600:
                return t
            if len(t) > 600:
                break
    prev = a.find_previous(["h1", "h2", "h3", "h4", "strong", "b"])
    return " ".join(prev.get_text(" ", strip=True).split()) if prev else ""


def extract_notices(html: str, page: str) -> list[dict]:
    out, seen = [], set()
    for text, url, a in _links(html, page):
        if url in seen or url.rstrip("/") == page.rstrip("/"):
            continue
        context = _context(a)
        description = text if text and not RE_GENERIC.match(text) and len(text) > 6 else ""
        if not description:
            description = context
            if text and description.endswith(text):
                description = description[: -len(text)].rstrip(" -–:|")
            description = description[:250]
        target = f"{text} {urlparse(url).path} {context if not text or RE_GENERIC.match(text) else ''}"
        if not description or not RE_NOTICE.search(target):
            continue
        seen.add(url)
        out.append({"text": description[:300], "url": url, "context": context[:400]})

    # Text-only notices (no link of their own): paragraphs about closures/works
    soup = BeautifulSoup(html, "html.parser")
    for junk in soup(["script", "style", "noscript", "nav", "header", "footer"]):
        junk.decompose()
    already = " ".join(n["context"] for n in out)
    for el in soup.find_all(["p", "li", "h2", "h3", "h4"]):
        t = " ".join(el.get_text(" ", strip=True).split())
        if not (40 <= len(t) <= 600) or not RE_STRONG_TEXT.search(t) or t in already:
            continue
        key = f"{page}#t{hashlib.sha1(t.encode()).hexdigest()[:10]}"
        if key in seen:
            continue
        seen.add(key)
        out.append({"text": t[:300], "url": key, "context": t[:400]})
    return out


async def check_commune(client, name: str, info: dict, state: State) -> list[dict]:
    new = []
    for page in info.get("pages", []):
        try:
            html = await _get(client, page)
        except Exception:
            continue
        if not html:
            continue
        first_time = page not in state.baselined_pages
        for n in extract_notices(html, page):
            if n["url"] in state.seen:
                continue
            state.seen[n["url"]] = time.time()
            if first_time:
                continue  # baseline: what was already there does not trigger an alert
            n.update(commune=name, page=page, when=time.time())
            state.notices.append(n)
            new.append(n)
        if first_time:
            state.baselined_pages.append(page)
        await asyncio.sleep(1)  # one request at a time per site
    return new


async def full_round(client: httpx.AsyncClient, state: State, rediscover: bool = False) -> list[dict]:
    extras = EXTRA_SOURCES.get(CANTON, {})
    if not any(n not in extras for n in state.communes):
        await load_communes(client, state)
    sem = asyncio.Semaphore(PARALLEL)
    new: list[dict] = []

    async def one(name, info):
        async with sem:
            if rediscover or not info.get("pages"):
                await discover(client, name, info)
            new.extend(await check_commune(client, name, info, state))

    await asyncio.gather(*(one(n, i) for n, i in state.communes.items()))
    state.last_round = time.time()
    state.save()
    return new


# ---------------------------------------------------------------- queries

def recent(state: State, days: float = 7, commune: str | None = None) -> list[dict]:
    limit = time.time() - days * 86400
    res = [n for n in state.notices if n["when"] >= limit]
    if commune:
        c = commune.lower()
        res = [n for n in res if c in n["commune"].lower()]
    return sorted(res, key=lambda n: -n["when"])


def status_summary(state: State) -> dict:
    with_site = [n for n, i in state.communes.items() if i.get("site")]
    with_error = [n for n, i in state.communes.items() if i.get("error")]
    return {
        "total": len(state.communes),
        "with_site": len(with_site),
        "no_site": sorted(n for n, i in state.communes.items() if not i.get("site")),
        "with_error": sorted(with_error),
        "pages": sum(len(i.get("pages", [])) for i in state.communes.values()),
        "notices": len(state.notices),
        "last_round": state.last_round,
    }


def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M")
