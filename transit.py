"""
Swiss public transport disruptions (PostAuto, trains, buses).

Source: GTFS Realtime – Service Alerts, opentransportdata.swiss (same account as traffic).
Licence: reuse allowed with attribution.
"""

import os
import re
import time
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

URL = "https://api.opentransportdata.swiss/la/gtfs-sa"
# Each API Manager product may have its own key; if you only have one, the traffic key is used
KEY = os.environ.get("OTD_GTFS_KEY") or os.environ.get("OTD_API_KEY", "")
LANGUAGE = os.environ.get("TRAFFIC_LANGUAGE", "fr")
CACHE_SECONDS = 120
TZ = ZoneInfo("Europe/Zurich")

try:
    from google.transit import gtfs_realtime_pb2  # optional, in case the API returns protobuf
    from google.protobuf.json_format import MessageToDict
except ImportError:
    gtfs_realtime_pb2 = None


class TransitError(Exception):
    pass


def _no_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").lower()


def _g(d: dict, *names, default=None):
    """Accepts both camelCase and snake_case."""
    for n in names:
        if n in d:
            return d[n]
    return default


def _translation(field: dict | None) -> str:
    if not field:
        return ""
    tr = {(_g(t, "language", default="") or "")[:2].lower(): _g(t, "text", default="")
          for t in _g(field, "translation", default=[])}
    for l in ("en", LANGUAGE, "fr", "de", "it", ""):
        if tr.get(l):
            return tr[l].strip()
    return next((v for v in tr.values() if v), "").strip()


def parse(data: dict) -> list[dict]:
    now = time.time()
    out = []
    for ent in _g(data, "entity", default=[]):
        al = _g(ent, "alert")
        if not al:
            continue
        periods = _g(al, "activePeriod", "active_period", default=[])
        active, end_ts = not periods, None
        for p in periods:
            start = int(_g(p, "start", default=0) or 0)
            end = int(_g(p, "end", default=0) or 0)
            if start <= now and (not end or end >= now):
                active, end_ts = True, end or None
                break
        if not active:
            continue
        title = _translation(_g(al, "headerText", "header_text"))
        description = _translation(_g(al, "descriptionText", "description_text"))
        if not (title or description):
            continue
        entities = _g(al, "informedEntity", "informed_entity", default=[])
        out.append({
            "id": _g(ent, "id", default=""),
            "title": title,
            "description": description,
            "end": end_ts,
            "routes": sorted({str(_g(e, "routeId", "route_id")) for e in entities if _g(e, "routeId", "route_id")}),
            "agencies": sorted({str(_g(e, "agencyId", "agency_id")) for e in entities if _g(e, "agencyId", "agency_id")}),
        })
    return out


_cache = {"when": 0.0, "data": []}


async def fetch(client: httpx.AsyncClient) -> list[dict]:
    if not KEY:
        raise TransitError("The opentransportdata.swiss key (OTD_GTFS_KEY or OTD_API_KEY) is missing.")
    if time.time() - _cache["when"] < CACHE_SECONDS:
        return _cache["data"]
    r = await client.get(URL, params={"format": "JSON"},
                         headers={"Authorization": f"Bearer {KEY}", "Accept": "application/json"}, timeout=30)
    if r.status_code in (401, 403):
        raise TransitError("The key has no access to the “GTFS-RT Service Alerts” product — subscribe to it in the API Manager.")
    if r.status_code == 429:
        raise TransitError("Too many requests — try again in a minute.")
    r.raise_for_status()
    if "json" in r.headers.get("content-type", "") or r.content[:1] in (b"{", b"["):
        data = r.json()
    elif gtfs_realtime_pb2:
        msg = gtfs_realtime_pb2.FeedMessage()
        msg.ParseFromString(r.content)
        data = MessageToDict(msg)
    else:
        raise TransitError("The API returned protobuf: install gtfs-realtime-bindings (pip).")
    alerts = parse(data)
    _cache.update(when=time.time(), data=alerts)
    return alerts


def filter_alerts(alerts: list[dict], terms: list[str]) -> list[dict]:
    patterns = [re.compile(rf"(?<![\w-]){re.escape(_no_accents(t))}(?![\w-])") for t in terms if t]
    res = []
    for a in alerts:
        text = _no_accents(f"{a['title']} {a['description']} {' '.join(a['routes'])}")
        if any(p.search(text) for p in patterns):
            res.append(a)
    return res


def format_alert(a: dict, limit: int = 350) -> str:
    desc = a["description"]
    if desc.startswith(a["title"]):
        desc = desc[len(a["title"]):].lstrip(" .:-")
    if len(desc) > limit:
        desc = desc[:limit].rsplit(" ", 1)[0] + "…"
    lines = [f"🚌 {a['title']}" if a["title"] else "🚌"]
    if desc:
        lines.append(desc)
    if a["end"]:
        lines.append("🕒 until " + datetime.fromtimestamp(a["end"], TZ).strftime("%d.%m %H:%M"))
    return "\n".join(lines)
