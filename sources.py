"""
Legal data sources for the address bot.

- search.ch      : official Swiss phone directory (people who chose to be listed)
- geo.admin.ch   : federal building register (addresses without names) + GPS position -> postcode
- Zefix          : Swiss commercial register (legal address of companies) — optional, needs access
- OpenStreetMap  : Nominatim, for shops/companies and house numbers
"""

import asyncio
import os
import re
import time
import unicodedata
import xml.etree.ElementTree as ET

import httpx

SEARCHCH_KEY = os.environ.get("SEARCHCH_API_KEY", "")
ZEFIX_USER = os.environ.get("ZEFIX_USER", "")
ZEFIX_PASS = os.environ.get("ZEFIX_PASS", "")
# Nominatim policy: identify the application with a contact (email or website)
NOMINATIM_CONTACT = os.environ.get("NOMINATIM_CONTACT", "")

SEARCHCH_URL = "https://search.ch/tel/api/"
GEO_SEARCH_URL = "https://api3.geo.admin.ch/rest/services/api/SearchServer"
GEO_IDENTIFY_URL = "https://api3.geo.admin.ch/rest/services/api/MapServer/identify"
ZEFIX_URL = "https://www.zefix.admin.ch/ZefixPublicREST/api/v1"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"

MAX_RESULTS = 10
CACHE_TTL = 24 * 3600  # saves the search.ch daily quota

# Street words in French, German and Italian (they match the address data, so they stay multilingual)
STREET_WORDS = re.compile(
    r"\b(rue|route|chemin|avenue|place|impasse|all[ée]e|quai|via|vicolo|piazza|platz|ring)\b"
    r"|\b(ch|av|str|rte)\.|strasse\b|stra[sß]e\b|weg\b|gasse\b",
    re.IGNORECASE,
)


class SourceError(Exception):
    pass


# ---------------------------------------------------------------- helpers

_cache: dict[tuple, tuple[float, object]] = {}


def _cache_get(key):
    item = _cache.get(key)
    if item and time.time() - item[0] < CACHE_TTL:
        return item[1]
    return None


def _cache_set(key, value):
    if len(_cache) > 2000:
        _cache.clear()
    _cache[key] = (time.time(), value)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def has_street(text: str | None) -> bool:
    return bool(text) and bool(STREET_WORDS.search(text))


def name_variants(name: str) -> list[str]:
    """Müller -> Mueller, Muller (and the reverse). The first one is always the original."""
    seen = [name]

    def add(v):
        if v and v not in seen:
            seen.append(v)

    swaps = {"ü": "ue", "ö": "oe", "ä": "ae", "Ü": "Ue", "Ö": "Oe", "Ä": "Ae"}
    alt = name
    for a, b in swaps.items():
        alt = alt.replace(a, b)
    add(alt)

    no_accents = "".join(
        c for c in unicodedata.normalize("NFD", name) if unicodedata.category(c) != "Mn"
    )
    add(no_accents)

    reverse = name
    for a, b in [("ue", "ü"), ("oe", "ö"), ("ae", "ä")]:
        reverse = re.sub(rf"(?<=[A-Za-z]){a}", b, reverse)
    add(reverse)
    return seen


# ---------------------------------------------------------------- search.ch

def _entry_fields(entry: ET.Element) -> dict:
    d = {"source": "search.ch"}
    for el in entry:
        name = _local(el.tag)
        if name == "extra":
            d.setdefault(el.attrib.get("type", "extra"), (el.text or "").strip())
        elif name == "link" and el.attrib.get("rel") == "alternate":
            d.setdefault("url", el.attrib.get("href", ""))
        elif el.text and el.text.strip():
            d.setdefault(name, el.text.strip())
    return d


async def searchch(who: str, where: str | None, client: httpx.AsyncClient) -> tuple[int, list[dict]]:
    if not SEARCHCH_KEY:
        raise SourceError("SEARCHCH_API_KEY is missing.")
    key = ("sch", who.lower(), (where or "").lower())
    cached = _cache_get(key)
    if cached is not None:
        return cached

    params = {"was": who, "key": SEARCHCH_KEY, "lang": "fr", "maxnum": MAX_RESULTS}
    if where:
        params["wo"] = where
    r = await client.get(SEARCHCH_URL, params=params)
    if r.status_code == 403:
        raise SourceError("Invalid search.ch key or daily limit reached.")
    r.raise_for_status()

    root = ET.fromstring(r.content)
    total, entries = 0, []
    for el in root:
        name = _local(el.tag)
        if name == "totalResults" and el.text:
            total = int(el.text)
        elif name == "entry":
            entries.append(_entry_fields(el))
    result = (max(total, len(entries)), entries)
    _cache_set(key, result)
    return result


async def searchch_tolerant(who, where, client) -> tuple[int, list[dict], str]:
    """Tries the original name, then the variants (ü/ue/u). Returns the name that matched."""
    for v in name_variants(who):
        total, res = await searchch(v, where, client)
        if res:
            return total, res, v
    return 0, [], who


# ---------------------------------------------------------------- geo.admin.ch

def _clean_label(label: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", label)).strip()


def _address_key(s: str):
    m = re.search(r"\s(\d+)\s*([a-zA-Z]?)(?=\s|$)", s)
    street = s[: m.start()] if m else s
    return (street.lower(), int(m.group(1)) if m else 0, (m.group(2) if m else "").lower(), s)


async def street_numbers(text: str, client: httpx.AsyncClient) -> list[str]:
    key = ("street", text.lower())
    cached = _cache_get(key)
    if cached is not None:
        return cached

    params = {"searchText": text, "type": "locations", "origins": "address", "limit": 50, "sr": 4326}
    r = await client.get(GEO_SEARCH_URL, params=params)
    r.raise_for_status()
    labels = {
        _clean_label(res.get("attrs", {}).get("label", ""))
        for res in r.json().get("results", [])
    }
    addresses = sorted((l for l in labels if l), key=_address_key)
    _cache_set(key, addresses)
    return addresses


async def area_from_gps(lat: float, lon: float, client: httpx.AsyncClient) -> dict | None:
    """Nearest building to the position -> postcode, locality and street."""
    d = 0.003
    params = {
        "geometry": f"{lon},{lat}",
        "geometryType": "esriGeometryPoint",
        "sr": 4326,
        "layers": "all:ch.bfs.gebaeude_wohnungs_register",
        "mapExtent": f"{lon - d},{lat - d},{lon + d},{lat + d}",
        "imageDisplay": "500,500,96",
        "tolerance": 60,
        "returnGeometry": "false",
        "limit": 5,
    }
    r = await client.get(GEO_IDENTIFY_URL, params=params)
    r.raise_for_status()
    for res in r.json().get("results", []):
        a = res.get("attributes") or res.get("properties") or {}
        postcode = a.get("dplz4") or a.get("plz4")
        locality = a.get("dplzname") or a.get("ggdename") or ""
        street = a.get("strname")
        if isinstance(street, list):
            street = street[0] if street else ""
        if postcode:
            return {"postcode": str(postcode), "locality": locality, "street": street or "",
                    "number": a.get("deinr") or ""}
    return None


# ---------------------------------------------------------------- Zefix (commercial register)

def zefix_enabled() -> bool:
    return bool(ZEFIX_USER and ZEFIX_PASS)


async def zefix(name: str, client: httpx.AsyncClient, limit: int = 5) -> list[dict]:
    if not zefix_enabled():
        raise SourceError("Zefix is not configured (ZEFIX_USER / ZEFIX_PASS).")
    auth = (ZEFIX_USER, ZEFIX_PASS)
    r = await client.post(
        f"{ZEFIX_URL}/company/search",
        json={"name": name, "activeOnly": True},
        auth=auth,
    )
    if r.status_code == 404:
        return []
    r.raise_for_status()
    companies = r.json() if isinstance(r.json(), list) else r.json().get("list", [])

    out = []
    for c in companies[:limit]:
        uid = c.get("uid")
        item = {"source": "Zefix", "org": c.get("name", ""), "city": c.get("legalSeat", "")}
        if uid:
            det = await client.get(f"{ZEFIX_URL}/company/uid/{uid}", auth=auth)
            if det.status_code == 200:
                data = det.json()
                if isinstance(data, list) and data:
                    data = data[0]
                addr = data.get("address") or {}
                item.update({
                    "street": addr.get("street", ""),
                    "streetno": addr.get("houseNumber", ""),
                    "zip": str(addr.get("swissZipCode") or ""),
                    "city": addr.get("city") or addr.get("town") or item["city"],
                })
        out.append(item)
    return out


# ---------------------------------------------------------------- OpenStreetMap (Nominatim)

_nominatim_lock = asyncio.Lock()
_nominatim_last = 0.0


async def osm(who: str, where: str | None, client: httpx.AsyncClient, limit: int = 5) -> list[dict]:
    """Shops, companies, named buildings. Respects 1 request/second."""
    global _nominatim_last
    q = f"{who}, {where}" if where else who
    key = ("osm", q.lower())
    cached = _cache_get(key)
    if cached is not None:
        return cached

    ua = "delivery-bot/2.0" + (f" ({NOMINATIM_CONTACT})" if NOMINATIM_CONTACT else "")
    async with _nominatim_lock:
        wait = 1.1 - (time.time() - _nominatim_last)
        if wait > 0:
            await asyncio.sleep(wait)
        r = await client.get(
            NOMINATIM_URL,
            params={"q": q, "format": "jsonv2", "countrycodes": "ch", "addressdetails": 1,
                    "extratags": 1, "limit": limit},
            headers={"User-Agent": ua},
        )
        _nominatim_last = time.time()
    r.raise_for_status()

    out = []
    for p in r.json():
        a = p.get("address", {})
        extra = p.get("extratags") or {}
        out.append({
            "source": "OpenStreetMap",
            "org": p.get("name") or "",
            "street": a.get("road", ""),
            "streetno": a.get("house_number", ""),
            "zip": a.get("postcode", ""),
            "city": a.get("town") or a.get("village") or a.get("city") or a.get("hamlet") or "",
            "phone": extra.get("phone") or extra.get("contact:phone") or "",
            "lat": p.get("lat"),
            "lon": p.get("lon"),
        })
    _cache_set(key, out)
    return out
