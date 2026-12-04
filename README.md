# Delivery bot (Switzerland)

A Telegram bot for parcel delivery drivers in Switzerland. It finds missing house numbers and phone numbers
from legal sources, reads parcel labels from photos, and reports road closures, accidents, snow, mountain
passes, commune roadworks notices and public transport disruptions — on request or as real-time alerts.

| File | What it does |
|---|---|
| `bot.py` | Telegram handlers, commands, background loops |
| `sources.py` | Address lookups: search.ch, geo.admin.ch, Zefix, OpenStreetMap |
| `label.py` | Reads parcel labels from photos (Tesseract OCR) |
| `traffic.py` | FEDRO traffic feed (DATEX II): closures, accidents, winter, jams, roadworks, passes |
| `traffic_alerts.py` | Real-time alerts: compares each round with the previous one |
| `transit.py` | Public transport disruptions (GTFS-RT Service Alerts) |
| `passes_ap.py` | alpen-paesse.ch pass status — **off** unless you have written permission |
| `notices.py` | Watches every commune's website for roadworks/closure notices |
| `access.py` | Group membership, access questionnaire, admin decisions |
| `tests/` | Offline test suite (`pytest`) |

## 1. Keys and access
| What | Where | Required |
|---|---|---|
| Bot token | @BotFather → `/newbot` | ✅ |
| search.ch key (free) | https://search.ch/tel/api/getkey.en.html | ✅ |
| Zefix (commercial register) | Request access to the public Zefix REST API (zefix.admin.ch) | optional |
| Nominatim contact | Your email or website (OpenStreetMap policy) | recommended |
| opentransportdata key (free) | https://api-manager.opentransportdata.swiss → create an account → subscribe to **Road traffic – Traffic Situations** → copy the key | for /routes |
| Same account: **GTFS-RT Service Alerts** product | If the API Manager gives you a separate key, put it in `OTD_GTFS_KEY` | for /postauto |

## 2. Install on the server (Ubuntu/Debian)
```bash
sudo apt install -y python3-venv tesseract-ocr tesseract-ocr-fra tesseract-ocr-deu tesseract-ocr-ita
git clone <your repo> ~/delivery-bot && cd ~/delivery-bot
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

export TELEGRAM_TOKEN="..."
export SEARCHCH_API_KEY="..."
export NOMINATIM_CONTACT="your-email"
export OTD_API_KEY="..."            # roadworks / closed roads
# optional: export TRAFFIC_LANGUAGE="fr" TRAFFIC_CANTON="VS"
# optional: export NOTICES_CANTON="VS" NOTICES_INTERVAL_MIN="60" DATA_DIR="/home/ubuntu/delivery-bot"
# optional: export ZEFIX_USER="..." ZEFIX_PASS="..."
python bot.py
```
Send `/start` to the bot: it shows your ID. Stop the bot, set `export ADMIN_IDS="your_id"` and start it again —
now only you (and, later, your group's members) can use it.

## 2b. Colleagues' group (optional)
1. Create the group in Telegram and add the bot.
2. Make the bot an **admin** with these rights: *Delete messages* and *Invite users* (the latter also lets it approve join requests).
3. In @BotFather leave **privacy mode on** (the default) — the bot then only sees commands, never the group conversation.
4. Type `/groupid` in the group → the bot replies with the ID (e.g. `-1001234567890`).
5. Set and restart:
   ```
   Environment=GROUP_ID=-1001234567890
   Environment=ADMIN_IDS=your_id          # several: comma-separated
   ```
6. In the group settings → *Invite links* → create a link with **"Request admin approval"** turned on. That's the one you share.

How it works:
- **Group members** use the bot in private (addresses, photos, everything). Anyone who leaves the group loses access automatically.
- **In the group** only `/routes`, `/passes`, `/notices` and `/postauto` work. If someone uses `/street`, `/company` or `/area` in the group, the bot deletes the message and sends them to a private chat.
- **Alerts for the group:** an admin types `/routes on`, `/passes on` or `/notices on` in the group. Turning alerts on/off and `/clear` in the group are admin-only.
- `ALLOWED_USER_IDS` still works to give access to someone who isn't in the group.

**Access requests** — two ways in, both with a questionnaire (name, company, area, who referred them + accepting the rules):
- **Through the invite link with approval:** the person asks to join → the bot writes to them in private with the questionnaire.
- **By writing to the bot:** anyone without access sees a "📝 Request access" button. If you accept, they get a link that works once (valid for 48 h).

You get each request in private with the answers and the buttons **✅ Accept · ❌ Refuse with note · 🚫 Refuse**. With "refuse with note", you type the note and the bot sends it to the person. After a refusal, they can only ask again after 7 days.

Admin commands (in private): `/requests` (pending requests) · `/invite` (single-use link with no questionnaire, for people you already know).
Requests are stored in `requests.json`. The questions and rules are at the top of `access.py` — you can change them.

## 3. Always on (systemd)
`/etc/systemd/system/delivery-bot.service`:
```ini
[Unit]
Description=Delivery bot
After=network-online.target

[Service]
WorkingDirectory=/home/ubuntu/delivery-bot
Environment=TELEGRAM_TOKEN=...
Environment=SEARCHCH_API_KEY=...
Environment=ADMIN_IDS=...
Environment=NOMINATIM_CONTACT=...
Environment=OTD_API_KEY=...
ExecStart=/home/ubuntu/delivery-bot/venv/bin/python bot.py
Restart=always

[Install]
WantedBy=multi-user.target
```
```bash
sudo systemctl daemon-reload && sudo systemctl enable --now delivery-bot
journalctl -u delivery-bot -f     # follow the logs
```

## Usage
| You send | You get |
|---|---|
| 📷 Photo of the label | Reads name, street and postcode and searches by itself |
| 📍 "Use my area" button | Sets the postcode where you are; then the name is enough |
| `Hans Müller` | Searches your area (also tries Mueller / Muller) |
| `Hans Müller ; 1964` | The person in that postcode |
| `Hans Müller ; Route de Savoie, Conthey` | Filtered by street; if not found, shows the street's numbers |
| `079 123 45 67` | The number's owner (ignores your area) |
| Several lines | List mode: one search per line (max. 25) |
| `/street Route de Savoie 1964` | Every house number on the street |
| `/company Migros ; Conthey` | Commercial register + OpenStreetMap |
| `/area` · `/area 1964` · `/area off` | Show / set / clear your area |
| `/clear` | Deletes every message in the chat now |
| `/routes VS` | Closures ⛔, accidents 💥, snow ❄️, jams 🚗 and roadworks 🚧 in the canton (in that order) |
| `/routes VS closed` · `accidents` · `snow` · `traffic` · `works` | One type only |
| `/routes Conthey` · `/routes A9` · `/routes Simplon` | By locality, road or pass |
| `/routes` | The default canton (`TRAFFIC_CANTON`, VS) |
| `/routes on` | 🔔 Real-time alerts for ⛔ closures and 💥 accidents in the canton (new, getting worse, ended) |
| `/routes on snow` · `/routes on all` · `/routes on VD` | Add ❄️ winter · everything · another canton |
| `/routes off` | Turn the alerts off |
| `/passes` · `/passes all` | Valais passes · all of Switzerland |
| `/passes on` · `/passes off` | Alerts when a Swiss pass closes, has snow/ice or reopens |
| `/postauto` · `/postauto Anniviers` · `/postauto 451` | PostAuto, train and bus disruptions |
| `/notices` | Roadworks and closures published by the communes in the last 7 days |
| `/notices Anniviers` | One commune only (`/routes Anniviers` shows them too) |
| `/notices on` · `/notices off` | Turn automatic alerts on/off |
| `/notices status` | How many communes and pages are watched, and which ones fail |
| `/notices refresh` | Check now, and rediscover every commune's pages |

In results: tap the phone number to call, **🗺️ Map** opens Google Maps, **🔢 Street numbers** lists the doors.

`/cols`, `/traffic`, `/transit` and `/bus` work as aliases.

## Traffic
Official FEDRO data (VMZ-CH and cantonal police), refreshed every 5 min. Covers motorways, main roads and mountain
passes. Closures on commune streets (e.g. notices from the commune of Conthey) usually aren't in this feed — that's
what `/notices` is for. The canton filter works on locality names in the message text; if one is missing, add it to
`CANTONS` in `traffic.py`. The feed is in French/German/Italian (`TRAFFIC_LANGUAGE`, default `fr`); there is no
English text in the source data, so traffic messages stay in that language.

## Real-time alerts
- The bot checks the FEDRO feed every 5 minutes (only if someone has alerts on).
- **The first round only records what already exists**; from then on it reports what's new, what gets worse (e.g. chains → road closed) and what ends.
- If the feed comes back empty or drops suddenly, the bot treats it as a failure and sends no false "reopened" alerts.
- State is kept in `traffic_alerts.json` (survives restarts).

## Commune notices
On startup the bot fetches from Wikidata the list of every commune in the canton (`NOTICES_CANTON`, default VS) and
each one's official website. On each site it finds the roadworks / closures / pilier public / news pages by itself
and reads them every hour (`NOTICES_INTERVAL_MIN`, minimum 60). **The first pass only records what already
exists** — alerts start from the second one. It respects each site's robots.txt.

In Valais, the Service de la mobilité news (vs.ch — openings and closures of cantonal roads and passes) is watched
automatically, as if it were a commune.

Everything is stored in `communes_VS.json` and `notices_VS.json` (in `DATA_DIR`). If a commune has no website or the
bot picks the wrong page, edit `communes_VS.json`:
```json
"Conthey": {"site": "https://www.conthey.ch/", "pages": ["https://www.conthey.ch/actualites"], "manual": true}
```
With `"manual": true` the bot never changes those pages.

## Mountain passes and alpen-paesse.ch
`/passes` uses the official FEDRO feed. alpen-paesse.ch has the most complete status (open/closed for every pass),
but its Impressum requires **written permission** from IG Alpenpässe to reuse the data. It's already coded and
turned off. Once you have written permission (info@alpen-paesse.ch), turn it on with:
```
Environment=ALPENPAESSE_AUTHORIZED=1
```

## Privacy
- **Photos:** the bot downloads the photo into memory, reads it and deletes it from the chat straight away. It is never saved on the server.
- **Messages:** your searches and the bot's answers delete themselves after `DELETE_AFTER_HOURS` (default 10 h; `0` turns it off; max. 47 h, Telegram's limit). It survives restarts: `delete_queue.json` only stores message IDs, no personal data.
- **/clear:** deletes the whole chat now — ideal at the end of a shift.
- **Cache:** results stay in memory for up to 24 h and disappear when the bot restarts.

To change the hours, add to the systemd service: `Environment=DELETE_AFTER_HOURS=8`

## Tests
```bash
pip install -r requirements-dev.txt
pytest
```
Everything runs offline: HTTP calls are mocked with `httpx.MockTransport`, Telegram with a `FakeBot`
(`tests/helpers.py`). The OCR test is skipped if Tesseract isn't installed.

## Notes
- Search order: phone directory → OpenStreetMap → street numbers (federal building register).
- Results are cached for 24 h to save the search.ch quota (1000/day).
- Label photos work best close up, straight and with good light. If it misreads, type `Name ; postcode`.
- Zefix: the field names follow the public documentation; it hasn't been tested against the live API yet.
