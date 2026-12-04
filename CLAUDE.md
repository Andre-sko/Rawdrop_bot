# CLAUDE.md

Context for Claude Code working on this repository.

## What this is
A Telegram bot (python-telegram-bot 21, asyncio, httpx) for parcel delivery drivers in Switzerland (Valais).
It looks up missing house/phone numbers from legal sources, reads parcel labels by OCR, and reports traffic,
mountain passes, commune roadworks notices and public transport disruptions, with real-time alerts.
See README.md for setup and the full command list.

The owner (André) is a delivery driver and developer based in Conthey (VS). He writes in Portuguese;
the code, comments, bot messages and docs are in English.

## Commands
- Run tests: `pytest` (offline, ~2 s). Run them after every change.
- Lint: `python -m pyflakes *.py tests/*.py`
- Run the bot: `python bot.py` (needs `TELEGRAM_TOKEN`, `SEARCHCH_API_KEY`, and `OTD_API_KEY` for traffic)

## Architecture
- `bot.py` — handlers and background loops. A `gatekeeper` TypeHandler (group -2) runs before every update and
  decides access; it raises `ApplicationHandlerStop` to block. `LEVEL[user_id]` holds the result
  (`admin` / `group_admin` / `member` / None); `authorized()` and `is_admin()` read it.
- Group mode: only `GROUP_CMDS` work in the group; `PRIVATE_CMDS` (customer lookups) are deleted there and the
  user is sent to a private chat. Plain group chat is ignored.
- `SelfCleaningBot.send_message` schedules every bot message for deletion (`DELETE_AFTER_HOURS`);
  `track_incoming` does the same for user messages. Use `ExtBot.send_message(...)` directly to bypass it.
- Background loops started in `on_startup`: `delete_loop` (60 s), `traffic_loop` (300 s, only with subscribers),
  `notices_loop` (`NOTICES_INTERVAL_MIN`, ≥ 60 min).
- Data modules expose plain async functions taking an `httpx.AsyncClient`; they keep small in-memory caches.
- State files (JSON, in the working dir or `DATA_DIR`): `requests.json`, `delete_queue.json`,
  `traffic_alerts.json`, `communes_<CANTON>.json`, `notices_<CANTON>.json`. They're git-ignored.

## Conventions and constraints
- Keyword regexes and place-name lists in `traffic.py`, `notices.py`, `label.py` and `sources.py` are
  French/German/Italian **on purpose** — they match the source data. Don't translate them.
- Only legal sources. Don't add scraping of LinkedIn, Facebook, X, local.ch or people-search sites; the user
  agreed to this. alpen-paesse.ch stays behind `ALPENPAESSE_AUTHORIZED=1` (written permission required).
- Customer data (names, addresses, phones) must never be shown in the group, logged, or written to disk.
- Polite crawling in `notices.py`: respect robots.txt, identify with `USER_AGENT`, ≤ 5 parallel, 1 s between
  requests per site.
- New features: add tests in `tests/` using `helpers.FakeBot`, `helpers.mock_client` and the DATEX builders.
  Module configuration is read from env vars at import time — `tests/conftest.py` sets them first.

## Not verified against live APIs yet
Everything was tested only with mocked responses. When the bot first runs for real, check:
search.ch response fields, the opentransportdata SOAP request/response, the GTFS-RT JSON format
(`format=JSON`), the geo.admin `identify` attributes for GPS → postcode, Zefix field names, and how well
`notices.discover()` picks pages on real commune websites (`/notices status`).

## Ideas the owner mentioned
- History of traffic situations (e.g. `/routes VS yesterday`).
- TomTom traffic incidents (free tier, 2500 req/month) as an extra source.
