"""
Roadworks, closed roads and accidents in Switzerland.

Source: FEDRO/ASTRA / VMZ-CH (national traffic management centre), via opentransportdata.swiss
Format: DATEX II (SOAP). Free key at https://api-manager.opentransportdata.swiss
Covers mainly motorways and main roads (messages from FEDRO and the cantonal police).
"""

import os
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

OTD_KEY = os.environ.get("OTD_API_KEY", "")
LANGUAGE = os.environ.get("TRAFFIC_LANGUAGE", "fr")  # fr, de or it — the feed has no English text
URL = "https://api.opentransportdata.swiss/TDP/Soap_Datex2/TrafficSituations/Pull"
SOAP_ACTION = "http://opentransportdata.swiss/TDP/Soap_Datex2/Pull/v1/pullTrafficMessages"
CACHE_SECONDS = 300
TZ = ZoneInfo("Europe/Zurich")
XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"

REQUEST = """<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <d2LogicalModel xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns="http://datex2.eu/schema/2/2_0" modelBaseVersion="2">
      <exchange>
        <supplierIdentification><country>ch</country><nationalIdentifier>FEDRO</nationalIdentifier></supplierIdentification>
        <subscription>
          <operatingMode>operatingMode1</operatingMode>
          <subscriptionStartTime>{start}</subscriptionStartTime>
          <subscriptionState>active</subscriptionState>
          <updateMethod>singleElementUpdate</updateMethod>
          <target><address></address><protocol>http</protocol></target>
        </subscription>
      </exchange>
    </d2LogicalModel>
  </soap:Body>
</soap:Envelope>"""

# Localities, roads and passes per canton (the feed has no coordinates, only text)
CANTONS = {
    "VS": ["Valais", "Wallis", "Sion", "Sitten", "Conthey", "Martigny", "Sierre", "Siders", "Monthey",
           "Brig", "Brigue", "Visp", "Viège", "Saint-Maurice", "St-Maurice", "Riddes", "Saxon", "Ardon",
           "Vétroz", "Fully", "Leuk", "Loèche", "Raron", "Gampel", "Steg", "Naters", "Zermatt", "Saas",
           "Verbier", "Le Châble", "Crans-Montana", "Nendaz", "Evolène", "Hérens", "Bagnes", "Orsières",
           "Bourg-Saint-Pierre", "Grand-Saint-Bernard", "Grosser St. Bernhard", "Simplon", "Gondo",
           "Furka", "Grimsel", "Nufenen", "Novena", "Oberwald", "Goms", "Täsch", "Le Bouveret",
           "Port-Valais", "Vouvry", "Collombey", "Aigle-Monthey", "Lötschberg", "Goppenstein",
           "Pfynwald", "Finges", "Bois de Finges", "Châtelard", "Forclaz", "Col de la Forclaz", "A9 Martigny"],
    "VD": ["Vaud", "Waadt", "Lausanne", "Montreux", "Vevey", "Yverdon", "Nyon", "Morges", "Aigle",
           "Bex", "Villeneuve", "Payerne", "Rolle", "Gland", "Coppet", "Chexbres", "Oron", "Orbe",
           "Vallorbe", "Echallens", "Ecublens", "Crissier", "Villars", "Col du Pillon", "Mosses"],
    "GE": ["Genève", "Genf", "Geneva", "Ginevra", "Carouge", "Meyrin", "Vernier", "Lancy", "Bardonnex",
           "Perly", "Vengeron", "Coppet-Genève"],
    "FR": ["Fribourg", "Freiburg", "Bulle", "Romont", "Morat", "Murten", "Châtel-St-Denis",
           "Estavayer", "Düdingen", "Guin", "Matran", "Vaulruz", "Rossens", "Avenches"],
    "NE": ["Neuchâtel", "Neuenburg", "La Chaux-de-Fonds", "Le Locle", "Vue-des-Alpes", "Thielle",
           "Boudry", "Marin", "Val-de-Travers"],
    "JU": ["Jura", "Delémont", "Porrentruy", "Saignelégier", "Courgenay", "Boncourt", "Glovelier"],
    "BE": ["Bern", "Berne", "Biel", "Bienne", "Thun", "Spiez", "Interlaken", "Burgdorf", "Langenthal",
           "Grauholz", "Wankdorf", "Frutigen", "Kandersteg", "Gstaad", "Brünig", "Susten", "Grimsel",
           "Meiringen", "Lyss", "Schönbühl", "Muri", "Moutier", "Saint-Imier", "Tavannes"],
    "SO": ["Solothurn", "Soleure", "Olten", "Grenchen", "Oensingen", "Härkingen", "Egerkingen",
           "Belchen", "Wangen an der Aare"],
    "BS": ["Basel", "Bâle", "Basilea", "Gellert", "Wiese", "Osttangente"],
    "BL": ["Basel-Landschaft", "Liestal", "Pratteln", "Muttenz", "Augst", "Sissach", "Arisdorf",
           "Hagnau", "Schweizerhalle", "Reinach BL"],
    "AG": ["Aargau", "Argovie", "Aarau", "Baden", "Wettingen", "Brugg", "Lenzburg", "Zofingen",
           "Rheinfelden", "Birrfeld", "Neuenhof", "Oftringen", "Rothrist", "Wohlen", "Bözberg", "Mägenwil"],
    "ZH": ["Zürich", "Zurich", "Winterthur", "Uster", "Dietikon", "Kloten", "Wallisellen", "Brüttisellen",
           "Gubrist", "Limmattal", "Hardturm", "Affoltern", "Horgen", "Meilen", "Wädenswil", "Bülach",
           "Dübendorf", "Opfikon", "Schlieren", "Uetliberg", "Zürich-Nord", "Zürich-Süd"],
    "LU": ["Luzern", "Lucerne", "Kriens", "Emmen", "Sursee", "Rothenburg", "Ebikon", "Horw", "Hergiswil",
           "Sonnenberg", "Reussport"],
    "ZG": ["Zug", "Zoug", "Baar", "Cham", "Rotkreuz", "Blegi", "Steinhausen"],
    "SZ": ["Schwyz", "Brunnen", "Pfäffikon SZ", "Lachen", "Einsiedeln", "Küssnacht", "Arth", "Goldau",
           "Wollerau", "Morschach", "Mythen"],
    "UR": ["Uri", "Altdorf", "Erstfeld", "Amsteg", "Göschenen", "Andermatt", "Gotthard", "Gothard",
           "Gottardo", "Seelisberg", "Flüelen", "Klausen", "Oberalp"],
    "OW": ["Obwalden", "Sarnen", "Alpnach", "Giswil", "Lungern", "Engelberg"],
    "NW": ["Nidwalden", "Stans", "Stansstad", "Beckenried", "Buochs", "Hergiswil", "Lopper"],
    "GL": ["Glarus", "Glaris", "Näfels", "Niederurnen", "Linthal", "Kerenzerberg", "Bilten"],
    "SG": ["St. Gallen", "Saint-Gall", "Gossau", "Wil SG", "Rapperswil", "Buchs SG", "Sargans", "Walenstadt",
           "Rorschach", "Altstätten", "Rosenberg", "Uzwil", "Heerbrugg", "Kriessern", "Oberriet"],
    "AR": ["Appenzell Ausserrhoden", "Herisau", "Teufen", "Heiden", "Urnäsch"],
    "AI": ["Appenzell Innerrhoden", "Appenzell", "Gonten", "Oberegg"],
    "TG": ["Thurgau", "Thurgovie", "Frauenfeld", "Kreuzlingen", "Weinfelden", "Arbon", "Amriswil",
           "Romanshorn", "Matzingen", "Münchwilen", "Aadorf"],
    "SH": ["Schaffhausen", "Schaffhouse", "Neuhausen", "Thayngen", "Stein am Rhein", "Fäsenstaub"],
    "GR": ["Graubünden", "Grisons", "Grigioni", "Chur", "Coire", "Davos", "St. Moritz", "Landquart",
           "Thusis", "Ilanz", "Klosters", "Vereina", "San Bernardino", "Julier", "Albula", "Flüela",
           "Maloja", "Bernina", "Splügen", "Lukmanier", "Mesocco", "Roveredo", "Scuol", "Zernez",
           "Ofenpass", "Viamala", "Disentis", "Oberalp", "Lenzerheide", "Arosa", "Prättigau"],
    "TI": ["Ticino", "Tessin", "Lugano", "Bellinzona", "Locarno", "Mendrisio", "Chiasso", "Biasca",
           "Airolo", "Faido", "Leventina", "Melide", "Grancia", "Ceneri", "Monte Ceneri", "Brissago",
           "Gottardo", "Lukmanier", "Nufenen", "Novena", "Stabio", "Rivera", "Quinto"],
}
CANTON_NAMES = {"VS": "Valais", "VD": "Vaud", "GE": "Genève", "FR": "Fribourg", "NE": "Neuchâtel",
                "JU": "Jura", "BE": "Bern", "SO": "Solothurn", "BS": "Basel-Stadt", "BL": "Basel-Land",
                "AG": "Aargau", "ZH": "Zürich", "LU": "Luzern", "ZG": "Zug", "SZ": "Schwyz", "UR": "Uri",
                "OW": "Obwalden", "NW": "Nidwalden", "GL": "Glarus", "SG": "St. Gallen",
                "AR": "Appenzell AR", "AI": "Appenzell AI", "TG": "Thurgau", "SH": "Schaffhausen",
                "GR": "Graubünden", "TI": "Ticino"}

PRIORITY = {"closed": 0, "accident": 1, "winter": 2, "traffic": 3, "works": 4, "other": 5}
ICON = {"closed": "⛔", "accident": "💥", "winter": "❄️", "traffic": "🚗", "works": "🚧", "other": "⚠️"}
FILTERS = {
    "closed": "closed", "closures": "closed", "closure": "closed",
    "works": "works", "roadworks": "works", "travaux": "works",
    "accidents": "accident", "accident": "accident",
    "snow": "winter", "winter": "winter", "ice": "winter", "chains": "winter", "neige": "winter",
    "traffic": "traffic", "jams": "traffic", "queues": "traffic", "bouchons": "traffic",
}

# Keywords in the feed's languages (FR/DE/IT) — they match the data, so they stay multilingual
RE_CLOSED = re.compile(
    r"\b(ferm[ée]e?s?|fermeture|bloqu[ée]e?|barr[ée]e?|gesperrt|sperrung|vollsperrung|chius[ao]|chiusura)\b",
    re.I)
RE_WORKS = re.compile(r"\b(travaux|chantier|baustelle|bauarbeiten|arbeiten|lavori|cantiere|entretien|unterhalt)", re.I)
RE_TRAFFIC = re.compile(
    r"\b(bouchon|ralentissement|trafic dense|colonne|stau|stockend|zähflüssig|coda|code|rallentament|traffico intenso)", re.I)
RE_ACCIDENT = re.compile(r"\b(accident|unfall|incidente|collision|kollision)", re.I)
RE_WINTER = re.compile(
    r"(neige|enneig|cha[iî]nes?|verglas|avalanche|chasse-neige|d[ée]neig|pneus? d.hiver|schnee|ketten|lawine|"
    r"glatteis|eisgl[äa]tte|winterausr[üu]stung|schneeketten|neve|catene|valang|ghiaccio|sgombero|"
    r"gomme invernali|\bsnow|\bice\b)", re.I)


class TrafficError(Exception):
    pass


def enabled() -> bool:
    return bool(OTD_KEY)


def _no_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").lower()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(el, name):
    return [x for x in el.iter() if _local(x.tag) == name]


def _text(el, name) -> str:
    for x in el.iter():
        if _local(x.tag) == name and x.text and x.text.strip():
            return x.text.strip()
    return ""


def _comment(rec) -> str:
    """Public text in the preferred language (fr > de > it > any)."""
    by_language = {}
    for block in _children(rec, "generalPublicComment") or [rec]:
        for v in _children(block, "value"):
            if v.text and v.text.strip():
                by_language.setdefault(v.attrib.get("lang", "").lower()[:2], v.text.strip())
    for l in (LANGUAGE, "fr", "de", "it", "en", ""):
        if l in by_language:
            return by_language[l]
    return next(iter(by_language.values()), "")


def _category(rec_type: str, rec, text: str) -> str:
    values = " ".join((x.text or "") for x in rec.iter()).lower()
    official_closure = any(k in values for k in ("roadclosed", "carriagewayclosures", "closedpermanentlyfortheseason",
                                                 "roadblocked"))
    # "voie bloquée" in an accident is one lane, not the whole road
    text_closure = RE_CLOSED.search(text) and not re.search(r"\b(voie|spur|corsia|lane)s?\b", text, re.I)
    if official_closure or (text_closure and rec_type != "Accident"):
        return "closed"
    if rec_type == "Accident" or RE_ACCIDENT.search(text):
        return "accident"
    if rec_type in ("PoorEnvironmentConditions", "WinterDrivingManagement") \
            or any(k in values for k in ("snowchains", "snowtyres", "winterequipment", "snowfall", "snowonroad",
                                         "snowdrifts", "blackice", "icyroad", "freezing", "frost", "avalanche")) \
            or RE_WINTER.search(text):
        return "winter"
    if (rec_type in ("AbnormalTraffic", "TravelTimeData") and "queue" in values) \
            or any(k in values for k in ("stationarytraffic", "slowtraffic", "heavytraffic", "queuingtraffic")) \
            or RE_TRAFFIC.search(text):
        return "traffic"
    if rec_type in ("MaintenanceWorks", "ConstructionWorks", "Roadworks") or RE_WORKS.search(text):
        return "works"
    return "other"


def _date(s: str) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(TZ)
    except ValueError:
        return None


def parse(xml: bytes) -> list[dict]:
    root = ET.fromstring(xml)
    situations = {}
    for sit in _children(root, "situation"):
        sid = sit.attrib.get("id", str(id(sit)))
        for rec in _children(sit, "situationRecord"):
            if _text(rec, "cancel").lower() == "true":
                continue
            status = _text(rec, "validityStatus").lower()
            if status == "suspended":
                continue
            text = _comment(rec)
            if not text or re.search(r"\b(revoked|aufgehoben|lev[ée]e?|annul|revocat)", text, re.I) and len(text) < 60:
                continue
            rec_type = rec.attrib.get(XSI_TYPE, "").split(":")[-1]
            cat = _category(rec_type, rec, text)
            start = _date(_text(rec, "overallStartTime"))
            end = _date(_text(rec, "overallEndTime"))
            current = situations.get(sid)
            if not current or PRIORITY[cat] < PRIORITY[current["category"]]:
                situations[sid] = {"id": sid, "category": cat, "type": rec_type, "text": text,
                                   "start": start, "end": end}
            elif text not in current["text"]:
                current["text"] += f" — {text}"
    return list(situations.values())


_cache = {"when": 0.0, "data": []}


async def fetch(client: httpx.AsyncClient, force: bool = False) -> list[dict]:
    if not OTD_KEY:
        raise TrafficError("OTD_API_KEY is missing (free at api-manager.opentransportdata.swiss).")
    if not force and time.time() - _cache["when"] < CACHE_SECONDS:
        return _cache["data"]
    start = datetime.now(TZ).isoformat(timespec="seconds")
    r = await client.post(
        URL,
        content=REQUEST.format(start=start).encode(),
        headers={
            "Authorization": f"Bearer {OTD_KEY}",
            "SOAPAction": SOAP_ACTION,
            "Content-Type": "text/xml; charset=utf-8",
        },
        timeout=30,
    )
    if r.status_code in (401, 403):
        raise TrafficError("Invalid opentransportdata key, or no access to the “Traffic Situations” product.")
    if r.status_code == 429:
        raise TrafficError("Too many requests — try again in a minute.")
    r.raise_for_status()
    data = parse(r.content)
    _cache.update(when=time.time(), data=data)
    return data


def matches(text: str, terms: list[str]) -> bool:
    t = _no_accents(text)
    for term in terms:
        if re.search(rf"(?<![\w-]){re.escape(_no_accents(term))}(?![\w-])", t):
            return True
    return False


def filter_situations(situations: list[dict], area: str, category: str | None = None) -> tuple[str, list[dict]]:
    """area = canton code (VS) or free text (Conthey, A9, Simplon)."""
    code = area.upper()
    if code in CANTONS:
        terms, title = CANTONS[code], f"{code} — {CANTON_NAMES[code]}"
    else:
        terms, title = [area], area
    res = [s for s in situations if matches(s["text"], terms)]
    if category:
        res = [s for s in res if s["category"] == category]
    now = datetime.now(TZ)
    res.sort(key=lambda s: (PRIORITY[s["category"]], s["start"] is not None and s["start"] > now,
                            s["start"] or now))
    return title, res


def _time(d: datetime) -> str:
    return d.strftime("%d.%m %H:%M")


def format_situation(s: dict, limit: int = 400) -> str:
    text = s["text"] if len(s["text"]) <= limit else s["text"][:limit].rsplit(" ", 1)[0] + "…"
    icon = ICON[s["category"]]
    if s["category"] == "closed" and RE_WINTER.search(s["text"]):
        icon = "⛔❄️"
    lines = [f"{icon} {text}"]
    now = datetime.now(TZ)
    if s["start"] and s["start"] > now:
        lines.append(f"🗓️ from {_time(s['start'])}" + (f" until {_time(s['end'])}" if s["end"] else ""))
    elif s["end"]:
        lines.append(f"🕒 until {_time(s['end'])}")
    return "\n".join(lines)


# ---------------------------------------------------------------- mountain passes (from the FEDRO feed)

PASSES = {
    "Grand-Saint-Bernard": ["Grand-Saint-Bernard", "Grand-St-Bernard", "Gd-St-Bernard", "Grosser St. Bernhard", "Gran San Bernardo"],
    "Simplon": ["Simplon", "Sempione", "Simplonpass"],
    "Furka": ["Furka", "Furkapass"],
    "Grimsel": ["Grimsel", "Grimselpass"],
    "Nufenen / Novena": ["Nufenen", "Novena", "Nufenenpass"],
    "Forclaz": ["Forclaz", "Col de la Forclaz"],
    "Col des Mosses": ["Mosses", "Col des Mosses"],
    "Col du Pillon": ["Pillon", "Col du Pillon"],
    "Gothard": ["Gotthardpass", "Col du Gothard", "Passo del San Gottardo", "Gotthard Passstrasse", "Gotthard-Passstrasse"],
    "Susten": ["Susten", "Sustenpass"],
    "Oberalp": ["Oberalp", "Oberalppass"],
    "Lukmanier": ["Lukmanier", "Lucomagno"],
    "San Bernardino": ["San Bernardino Pass", "San-Bernardino-Pass", "Passo del San Bernardino", "San Bernardinopass"],
    "Splügen": ["Splügen", "Spluga"],
    "Julier": ["Julier", "Julierpass"],
    "Albula": ["Albula", "Albulapass"],
    "Flüela": ["Flüela", "Flüelapass"],
    "Bernina": ["Bernina", "Berninapass"],
    "Maloja": ["Maloja", "Malojapass"],
    "Ofen / Fuorn": ["Ofenpass", "Pass dal Fuorn"],
    "Umbrail": ["Umbrail"],
    "Klausen": ["Klausen", "Klausenpass"],
    "Brünig": ["Brünig", "Brünigpass"],
    "Jaun": ["Jaunpass", "Col du Jaun", "Bellegarde"],
    "Col du Marchairuz": ["Marchairuz"],
}
PASSES_VS = ["Grand-Saint-Bernard", "Simplon", "Furka", "Grimsel", "Nufenen / Novena", "Forclaz"]
ALL_PASS_TERMS = [t for terms in PASSES.values() for t in terms]


def pass_of(text: str) -> str | None:
    for name, terms in PASSES.items():
        if matches(text, terms):
            return name
    return None


def pass_status(situations: list[dict], names: list[str] | None = None) -> list[dict]:
    """For each pass: closed / winter / … / clear (no closure in the feed), with the situation."""
    out = []
    for name in names or list(PASSES):
        rel = [s for s in situations if matches(s["text"], PASSES[name])]
        rel.sort(key=lambda s: PRIORITY[s["category"]])
        if rel:
            status = rel[0]["category"]
        else:
            status = "clear"
        out.append({"name": name, "status": status, "situation": rel[0] if rel else None})
    return out
