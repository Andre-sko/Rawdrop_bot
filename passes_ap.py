"""
Alpine pass status from alpen-paesse.ch (IG Alpenpässe).

⚠️ The site's content is protected: reproduction requires written permission from IG Alpenpässe
and attribution (see https://www.alpen-paesse.ch/en/info/impressum).
So this source is only used with ALPENPAESSE_AUTHORIZED=1, once you have that permission.
"""

import os
import re
import time

import httpx
from bs4 import BeautifulSoup

AUTHORIZED = os.environ.get("ALPENPAESSE_AUTHORIZED", "") == "1"
# Any pass page carries the table of all passes
URL = "https://www.alpen-paesse.ch/en/alpenpaesse/grosser-sankt-bernhard"
CONTACT = os.environ.get("NOMINATIM_CONTACT", "")
USER_AGENT = "delivery-bot/2.0" + (f" (+{CONTACT})" if CONTACT else "")
CACHE_SECONDS = 3600

PASSES = ["Albulapass", "Berninapass", "Brünigpass", "Flüelapass", "Furkapass", "Forcola di Livigno",
          "Glaubenbergpass", "Glaubenbielenpass", "Gotthardpass", "Grimselpass", "Grosser Sankt Bernhard",
          "Grosse Scheidegg", "Ibergereggpass", "Julierpass", "Klausenpass", "Lukmanierpass", "Malojapass",
          "Nufenenpass", "Oberalppass", "Ofenpass", "Pragelpass", "San Bernardinopass", "Simplonpass",
          "Splügenpass", "Sustenpass", "Umbrailpass"]
RE_STATUS = re.compile(r"^(Open|Closed)\b.*", re.I)
RE_SINCE = re.compile(r"valid since:*\s*(\d{2}\.\d{2}\.\d{4}),?\s*(\d{2}:\d{2})", re.I)

_cache = {"when": 0.0, "data": {}}


def parse(html: str) -> dict[str, dict]:
    lines = [l.strip() for l in BeautifulSoup(html, "html.parser").get_text("\n").splitlines() if l.strip()]
    out = {}
    for i, l in enumerate(lines):
        name = next((p for p in PASSES if l.startswith(p)), None)
        if not name or name in out:
            continue
        status, since = None, None
        for nxt in lines[i + 1:i + 8]:
            if any(nxt.startswith(p) for p in PASSES):
                break
            if not status and RE_STATUS.match(nxt):
                status = nxt
            m = RE_SINCE.search(nxt)
            if m and not since:
                since = f"{m.group(1)} {m.group(2)}"
        if status:
            out[name] = {"status": status, "open": status.lower().startswith("open"), "since": since}
    return out


async def fetch(client: httpx.AsyncClient) -> dict[str, dict]:
    if not AUTHORIZED:
        return {}
    if time.time() - _cache["when"] < CACHE_SECONDS:
        return _cache["data"]
    r = await client.get(URL, headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True)
    r.raise_for_status()
    data = parse(r.text)
    _cache.update(when=time.time(), data=data)
    return data
