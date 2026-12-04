"""
Telegram address bot for parcel delivery in Switzerland

You send                                You get
--------------------------------------  -------------------------------------------------
Hans Müller ; 1964                      the person in that postcode (Müller/Mueller/Muller)
Hans Müller ; Route de Savoie, Conthey  filtered by street; if not found, the street's numbers
Hans Müller                             uses your GPS area, or the whole of Switzerland
079 123 45 67                           the number's owner (if listed)
📷 photo of the label                   reads name + address and searches by itself
📍 location                             sets your area (the postcode where you are)
several lines                           list mode: one search per line
/street Route de Savoie 1964            every house number on the street
/company Migros ; Conthey               commercial register (Zefix) + OpenStreetMap
/area  ·  /area 1964  ·  /area off      show / set / clear your area
/routes VS                              closures, accidents, snow, traffic, roadworks
/passes                                 mountain passes
/notices                                roadworks and closures published by the communes
/postauto Anniviers                     public transport disruptions
"""

import asyncio
import html
import json
import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import quote_plus

import httpx
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ExtBot,
    MessageHandler,
    TypeHandler,
    filters,
)

import access
import label
import notices
import passes_ap
import sources
import traffic
import traffic_alerts
import transit

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
DEFAULT_CANTON = os.environ.get("TRAFFIC_CANTON", "VS")
MAX_LIST = 25
MAX_BUTTONS = 5
MAX_TRAFFIC = 25
MAX_NOTICES = 20
# Delete questions and answers from the chat after X hours (0 = never; Telegram only allows up to 48 h)
DELETE_AFTER_HOURS = min(float(os.environ.get("DELETE_AFTER_HOURS", "10")), 47)
DELETE_QUEUE_FILE = Path(os.environ.get("DELETE_QUEUE_FILE", "delete_queue.json"))  # message IDs only, no personal data

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")


# ---------------------------------------------------------------- auto-delete

_to_delete: list[list] = []  # [chat_id, message_id, when]


def _load_queue():
    try:
        _to_delete.extend(json.loads(DELETE_QUEUE_FILE.read_text()))
    except (FileNotFoundError, ValueError):
        pass


def _save_queue():
    try:
        DELETE_QUEUE_FILE.write_text(json.dumps(_to_delete))
    except OSError:
        log.exception("saving %s", DELETE_QUEUE_FILE)


def schedule_delete(chat_id: int, message_id: int):
    if DELETE_AFTER_HOURS <= 0:
        return
    _to_delete.append([chat_id, message_id, time.time() + DELETE_AFTER_HOURS * 3600])
    _save_queue()


async def delete_now(bot, items: list[list]) -> int:
    deleted = 0
    for chat_id, message_id, _ in items:
        try:
            if await ExtBot.delete_message(bot, chat_id, message_id):
                deleted += 1
        except Exception:
            pass  # already deleted, or older than 48 h
    return deleted


async def delete_loop(app: Application):
    while True:
        await asyncio.sleep(60)
        now = time.time()
        due = [x for x in _to_delete if x[2] <= now]
        if due:
            await delete_now(app.bot, due)
            _to_delete[:] = [x for x in _to_delete if x[2] > now]
            _save_queue()


class SelfCleaningBot(ExtBot):
    """Every message the bot sends is scheduled for deletion."""

    async def send_message(self, *args, **kwargs):
        m = await super().send_message(*args, **kwargs)
        schedule_delete(m.chat_id, m.message_id)
        return m


async def track_incoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The messages you write are scheduled for deletion too."""
    m = update.message
    if m and authorized(update):
        schedule_delete(m.chat_id, m.message_id)


# ---------------------------------------------------------------- access and groups

# Each user's level, worked out by the gatekeeper before any command runs
LEVEL: dict[int, str | None] = {}

# Only public information is used in the group; addresses and photos are private-only
GROUP_CMDS = {"routes", "traffic", "passes", "cols", "notices", "postauto", "transit", "bus",
              "start", "help", "clear", "groupid"}
PRIVATE_CMDS = {"street", "company", "area"}


def authorized(update: Update) -> bool:
    u = update.effective_user
    return bool(u) and LEVEL.get(u.id) in ("admin", "group_admin", "member")


def is_admin(update: Update) -> bool:
    u = update.effective_user
    return bool(u) and LEVEL.get(u.id) in ("admin", "group_admin")


def in_group(update: Update) -> bool:
    c = update.effective_chat
    return bool(c) and c.type in ("group", "supergroup")


async def admins_only_in_group(update: Update) -> bool:
    """In the group, some actions are for admins only. Returns True if it blocked."""
    if in_group(update) and not is_admin(update):
        await update.effective_message.reply_text("🔒 In the group, only admins can do this.")
        return True
    return False


def _command(update: Update) -> str | None:
    m = update.message
    if not m or not m.text or not m.text.startswith("/"):
        return None
    return m.text[1:].split()[0].split("@")[0].lower()


async def gatekeeper(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs before everything else: decides who may do what, in private and in the group."""
    if update.chat_join_request:
        await access.join_request(update, context)
        raise ApplicationHandlerStop
    if update.chat_member:  # someone joined/left the group: recompute their access
        access.forget(update.chat_member.new_chat_member.user.id)
        raise ApplicationHandlerStop
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat:
        raise ApplicationHandlerStop

    if chat.type in ("group", "supergroup"):
        cmd = _command(update)
        if cmd == "groupid":
            if user.id in access.ADMIN_IDS or access.open_mode():
                await update.message.reply_text(f"This group's ID: {chat.id}\nSet GROUP_ID={chat.id} in the service and restart.")
            raise ApplicationHandlerStop
        if not access.open_mode() and chat.id != access.GROUP_ID:
            raise ApplicationHandlerStop  # other groups: ignore
        LEVEL[user.id] = await access.level(context.bot, user.id) or "member"
        if update.callback_query:
            return
        if cmd in GROUP_CMDS:
            return
        if cmd in PRIVATE_CMDS:
            await send_to_private(update, context)
        raise ApplicationHandlerStop  # normal group chat: the bot stays out of it

    if chat.type != "private":
        raise ApplicationHandlerStop
    if context.user_data.get("note_for") and await access.admin_note(update, context):
        raise ApplicationHandlerStop
    LEVEL[user.id] = await access.level(context.bot, user.id)
    if LEVEL[user.id]:
        return
    if update.callback_query and update.callback_query.data.startswith("acd:"):
        return
    await access.handle_stranger(update, context)
    raise ApplicationHandlerStop


async def send_to_private(update: Update, context):
    """A customer lookup made in the group: delete it and send the person to a private chat."""
    try:
        await update.message.delete()  # needs the bot to be an admin with "delete messages"
        deleted = True
    except Exception:
        deleted = False
    button = InlineKeyboardMarkup([[InlineKeyboardButton("🔒 Open the bot in private",
                                                         url=f"https://t.me/{context.bot.username}")]])
    name = esc(update.effective_user.first_name or "")
    await context.bot.send_message(
        update.effective_chat.id,
        f"🔒 {name}, addresses, names and label photos are private-only — to protect customer data."
        + (" (I deleted your message)" if deleted else ""),
        parse_mode=ParseMode.HTML, reply_markup=button)


# ---------------------------------------------------------------- helpers

def http(context: ContextTypes.DEFAULT_TYPE) -> httpx.AsyncClient:
    return context.application.bot_data["http"]


def esc(s) -> str:
    return html.escape(str(s or ""))


def split_query(text: str) -> tuple[str, str | None]:
    if ";" in text:
        who, where = [p.strip() for p in text.split(";", 1)]
        return who, where or None
    return text.strip(), None


def area_of(context) -> dict | None:
    return context.user_data.get("area")


def resolve_where(where: str | None, context) -> tuple[str | None, str]:
    """With no filter typed, uses the GPS area. Returns (filter, description)."""
    if where:
        return where, where
    a = area_of(context)
    if a:
        return a["postcode"], f"{a['postcode']} {a['locality']} (area)"
    return None, ""


def address_text(d: dict) -> tuple[str, str]:
    street = " ".join(x for x in [d.get("street"), d.get("streetno")] if x)
    locality = " ".join(x for x in [d.get("zip"), d.get("city")] if x)
    return street, locality


def name_text(d: dict) -> str:
    return (
        " ".join(x for x in [d.get("firstname"), d.get("name")] if x)
        or d.get("org")
        or d.get("title")
        or "?"
    )


def format_result(i: int, d: dict) -> str:
    street, locality = address_text(d)
    canton = f" ({d['canton']})" if d.get("canton") else ""
    source = "" if d.get("source") == "search.ch" else f"  <i>[{esc(d.get('source'))}]</i>"
    lines = [f"<b>{i}. {esc(name_text(d))}</b>{source}"]
    if d.get("occupation"):
        lines.append(f"<i>{esc(d['occupation'])}</i>")
    if street:
        warning = "" if d.get("streetno") else "  ⚠️ no number"
        lines.append(f"🏠 {esc(street)}{warning}")
    else:
        lines.append("🏠 (no street in the listing)")
    if locality:
        lines.append(f"📍 {esc(locality)}{esc(canton)}")
    if d.get("phone"):
        lines.append(f"📞 {esc(d['phone'])}")
    return "\n".join(lines)


def remember_street(context, text: str) -> str:
    streets = context.user_data.setdefault("streets", {})
    if len(streets) > 200:
        streets.clear()
    key = str(len(streets) + 1)
    streets[key] = text
    return key


def keyboard(results: list[dict], context) -> InlineKeyboardMarkup | None:
    rows = []
    for i, d in enumerate(results[:MAX_BUTTONS], 1):
        street, locality = address_text(d)
        buttons = []
        if d.get("lat") and d.get("lon"):
            q = f"{d['lat']},{d['lon']}"
        else:
            q = ", ".join(x for x in [street, locality] if x) or f"{name_text(d)}, {locality}"
        buttons.append(InlineKeyboardButton(
            f"🗺️ Map {i}", url=f"https://www.google.com/maps/search/?api=1&query={quote_plus(q)}"
        ))
        if d.get("street") and d.get("zip"):
            key = remember_street(context, f"{d['street']} {d['zip']}")
            buttons.append(InlineKeyboardButton(f"🔢 Street numbers {i}", callback_data=f"street:{key}"))
        rows.append(buttons)
    return InlineKeyboardMarkup(rows) if rows else None


async def reply(update: Update, text: str, markup=None):
    """Sends in parts if it goes over Telegram's limit."""
    msg = update.effective_message
    parts, current = [], ""
    for block in text.split("\n\n"):
        if len(current) + len(block) + 2 > 3900:
            parts.append(current)
            current = ""
        current = f"{current}\n\n{block}" if current else block
    parts.append(current)
    for n, p in enumerate(parts):
        await msg.reply_text(
            p,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=markup if n == len(parts) - 1 else None,
        )


# ---------------------------------------------------------------- combined search

async def search(who: str, where: str | None, description: str, context, extra_street: str | None = None):
    """search.ch (with variants) -> OpenStreetMap -> street numbers. Returns (text, keyboard)."""
    c = http(context)
    total, res, used = await sources.searchch_tolerant(who, where, c)

    header = []
    if res:
        header.append(f"{total} result(s)" + (f", showing {len(res)}" if total > len(res) else ""))
        if used != who:
            header.append(f"🔤 Found as “{esc(used)}”")
        if not where and total > 1:
            header.append("⚠️ Several people with this name — add ; postcode or share your 📍 location")
    else:
        try:
            res = await sources.osm(who, where, c)
        except Exception:
            log.exception("osm")
            res = []
        header.append("Not in the phone directory." + (" Found on OpenStreetMap:" if res else ""))

    if description:
        header.append(f"Filter: {esc(description)}")

    blocks = ["\n".join(header)] + [format_result(i, d) for i, d in enumerate(res, 1)]

    # No person, but a street: show the possible doors straight away
    street_query = extra_street or (where if sources.has_street(where) else None)
    if not res and street_query:
        try:
            addresses = await sources.street_numbers(street_query, c)
        except Exception:
            log.exception("geo.admin")
            addresses = []
        if addresses:
            blocks.append(f"🔢 <b>Existing numbers ({len(addresses)}):</b>\n" + esc("\n".join(addresses)))

    if not res and not street_query:
        blocks.append("Tip: add the street (e.g. Name ; Route de Savoie, 1964) to see the house numbers.")

    return "\n\n".join(blocks), keyboard(res, context)


# ---------------------------------------------------------------- handlers

GPS_KEYBOARD = ReplyKeyboardMarkup(
    [[KeyboardButton("📍 Use my area", request_location=True)]],
    resize_keyboard=True,
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    if in_group(update):
        await update.message.reply_text(
            "🛣️ In the group:\n"
            "• /routes VS → closures, accidents, snow, traffic and roadworks (/routes VS snow · /routes A9)\n"
            "• /passes → Valais mountain passes (/passes all)\n"
            "• /notices → roadworks and closures from the communes (/notices Anniviers)\n"
            "• /postauto Anniviers → PostAuto/train disruptions\n"
            "• Admins: /routes on · /passes on · /notices on → alerts for the group\n\n"
            "🔒 Addresses, phone numbers and label photos: private chat with the bot only.")
        return
    ocr = "✅" if label.ocr_available() else "❌ (install tesseract)"
    zefix = "✅" if sources.zefix_enabled() else "❌ (no access configured)"
    await update.message.reply_text(
        "Send:\n"
        "• Name ; postcode  (e.g. Hans Müller ; 1964)\n"
        "• Name ; street, locality\n"
        "• A phone number\n"
        f"• 📷 A photo of the label {ocr}\n"
        "• 📍 Your location → sets your area; then the name is enough\n"
        "• Several lines → one search per line\n"
        "• /street Route de Savoie 1964\n"
        f"• /company Name ; locality  (Zefix {zefix})\n"
        "• /area · /area 1964 · /area off\n"
        "• /routes VS → closures, accidents, snow, traffic and roadworks (/routes VS snow · /routes A9)\n"
        "• /routes on → 🔔 real-time alerts (/routes on snow · /routes off)\n"
        "• /passes → Valais mountain passes (/passes all · /passes on for alerts)\n"
        "• /postauto Anniviers → PostAuto/train disruptions\n"
        "• /notices → roadworks and closures published by the communes (/notices Anniviers · /notices on for alerts)\n"
        "• /clear → delete the whole chat now\n\n"
        "🔒 Photos are deleted right after reading. "
        + (f"Messages are deleted after {DELETE_AFTER_HOURS:g} h.\n\n" if DELETE_AFTER_HOURS > 0 else "\n\n")
        + f"Your ID: {update.effective_user.id}"
        + ("\n\n👑 Admin: /requests (access requests) · /invite (single-use link)"
           if update.effective_user.id in access.ADMIN_IDS else ""),
        reply_markup=GPS_KEYBOARD,
    )


# ---------------------------------------------------------------- commune notices

def format_notice(n: dict, with_commune: bool = True) -> str:
    link = n["url"].split("#t")[0] if "#t" in n["url"] else n["url"]
    head = f"📢 <b>{esc(n['commune'])}</b> · " if with_commune else "📢 "
    return f"{head}{esc(notices.fmt_time(n['when']))}\n{esc(n['text'])}\n<a href=\"{esc(link)}\">open notice</a>"


def commune_notices_block(context, area: str) -> str:
    """Summary of commune notices to add to /routes."""
    state = context.application.bot_data.get("notices")
    if not state or not state.notices:
        return ""
    if area.upper() == notices.CANTON:
        n = len(notices.recent(state, days=3))
        return f"📢 {n} new commune notice(s) in the last 3 days → /notices" if n else ""
    items = notices.recent(state, days=14, commune=area)[:5]
    if not items:
        return ""
    return "<b>Commune notices (14 days):</b>\n\n" + "\n\n".join(format_notice(n) for n in items)


async def cmd_notices(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/notices · /notices Anniviers · /notices on|off · /notices status · /notices refresh"""
    if not authorized(update):
        return
    state: notices.State = context.application.bot_data["notices"]
    arg = " ".join(context.args).strip()
    chat_id = update.effective_chat.id
    if arg.lower() in ("on", "off", "refresh") and await admins_only_in_group(update):
        return

    if arg.lower() == "on":
        if chat_id not in state.subscribers:
            state.subscribers.append(chat_id)
            state.save()
        await update.message.reply_text(
            f"🔔 Alerts on: you'll be told when a commune in {notices.CANTON} publishes roadworks or closures "
            f"(checked every {notices.INTERVAL_MIN} min). /notices off to turn off.")
        return
    if arg.lower() == "off":
        if chat_id in state.subscribers:
            state.subscribers.remove(chat_id)
            state.save()
        await update.message.reply_text("🔕 Alerts off.")
        return
    if arg.lower() == "status":
        r = notices.status_summary(state)
        last = notices.fmt_time(r["last_round"]) if r["last_round"] else "not yet"
        txt = (f"<b>Notices — {notices.CANTON}</b>\n"
               f"Communes: {r['total']} ({r['with_site']} with a website)\n"
               f"Pages watched: {r['pages']}\n"
               f"Notices recorded: {r['notices']}\n"
               f"Last check: {last}\n"
               f"Alerts: {'🔔 on' if chat_id in state.subscribers else '🔕 off'}")
        if r["no_site"]:
            txt += f"\n\nNo known website ({len(r['no_site'])}): {esc(', '.join(r['no_site'][:30]))}"
        if r["with_error"]:
            txt += f"\n\nWebsite unreachable ({len(r['with_error'])}): {esc(', '.join(r['with_error'][:30]))}"
        txt += f"\n\n<i>To fix, edit communes_{notices.CANTON}.json (set \"manual\": true on the pages you pick).</i>"
        await reply(update, txt)
        return
    if arg.lower() == "refresh":
        lock: asyncio.Lock = context.application.bot_data["notices_lock"]
        if lock.locked():
            await update.message.reply_text("⏳ A check is already running.")
            return
        await update.message.reply_text("⏳ Looking for every commune's pages again… (a few minutes)")
        async with lock:
            new = await notices.full_round(http(context), state, rediscover=True)
        r = notices.status_summary(state)
        await update.message.reply_text(f"✅ Done: {r['pages']} pages in {r['with_site']} communes, {len(new)} new notice(s).")
        return

    items = notices.recent(state, days=7, commune=arg or None)
    if not items:
        if not state.last_round:
            msg = ("⏳ The first check hasn't finished yet (or run /notices refresh). On the first pass the bot only "
                   "records what already exists; from then on it tells you about anything new.")
        else:
            msg = f"No new notices in the last 7 days{' for ' + arg if arg else ''}."
        await update.message.reply_text(msg)
        return
    head = f"<b>📢 Commune notices{(' — ' + esc(arg)) if arg else ''} (7 days)</b>: {len(items)}"
    if len(items) > MAX_NOTICES:
        head += f", showing {MAX_NOTICES}"
    await reply(update, "\n\n".join([head] + [format_notice(n) for n in items[:MAX_NOTICES]]))


async def notices_loop(app: Application):
    """Checks the communes periodically and sends alerts to subscribers."""
    state: notices.State = app.bot_data["notices"]
    lock: asyncio.Lock = app.bot_data["notices_lock"]
    await asyncio.sleep(30)
    last_discovery = 0.0
    while True:
        try:
            rediscover = time.time() - last_discovery > 7 * 86400  # pages re-checked once a week
            async with lock:
                new = await notices.full_round(app.bot_data["http"], state, rediscover=rediscover)
            if rediscover:
                last_discovery = time.time()
            if new:
                log.info("new notices: %d", len(new))
                for chat_id in list(state.subscribers):
                    parts = [format_notice(n) for n in new[:10]]
                    if len(new) > 10:
                        parts.append(f"… and {len(new) - 10} more → /notices")
                    try:
                        await app.bot.send_message(chat_id, "🔔 <b>New roadworks/closure notices</b>\n\n" + "\n\n".join(parts),
                                                   parse_mode=ParseMode.HTML, disable_web_page_preview=True)
                    except Exception:
                        log.exception("alert to %s", chat_id)
        except Exception:
            log.exception("notices loop")
        await asyncio.sleep(notices.INTERVAL_MIN * 60)


# ---------------------------------------------------------------- traffic

CATEGORY_NAMES = {"closed": "⛔ closures", "accident": "💥 accidents", "winter": "❄️ snow/ice/chains",
                  "traffic": "🚗 traffic jams", "works": "🚧 roadworks", "other": "⚠️ other"}


async def cmd_routes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/routes VS · /routes VS closed · /routes VS works · /routes Conthey · /routes A9 · /routes on|off"""
    if not authorized(update):
        return
    args = list(context.args)
    if args and args[0].lower() in ("on", "off"):
        await routes_alerts(update, context, args)
        return
    category = None
    if args and args[-1].lower() in traffic.FILTERS:
        category = traffic.FILTERS[args.pop().lower()]
    area = " ".join(args).strip() or DEFAULT_CANTON
    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    try:
        everything = await traffic.fetch(http(context))
    except traffic.TrafficError as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    except Exception as e:
        log.exception("traffic")
        await update.message.reply_text(f"Error fetching traffic: {e}")
        return

    title, res = traffic.filter_situations(everything, area, category)
    filter_txt = f" · {CATEGORY_NAMES[category]} only" if category else ""
    if not res:
        extra = commune_notices_block(context, area)
        await reply(update, f"✅ {esc(title)}{esc(filter_txt)}: nothing to report in the national feed (FEDRO)."
                            + (f"\n\n{extra}" if extra else ""))
        return

    counts = {c: sum(s["category"] == c for s in res) for c in traffic.ICON}
    summary = " · ".join(f"{traffic.ICON[c]} {n}" for c, n in counts.items() if n)
    head = f"<b>🛣️ {esc(title)}</b>{esc(filter_txt)}\n{len(res)} situation(s): {summary}"
    if len(res) > MAX_TRAFFIC:
        head += f"\n(showing the {MAX_TRAFFIC} most important — add “closed” or “works” to filter)"
    blocks = [head] + [esc(traffic.format_situation(s)) for s in res[:MAX_TRAFFIC]]
    blocks.append("<i>Source: FEDRO / VMZ-CH via opentransportdata.swiss — motorways and main roads.</i>")
    blocks.append(commune_notices_block(context, area))
    blocks.append(await transit_block(context, area))
    await reply(update, "\n\n".join(b for b in blocks if b))


async def routes_alerts(update: Update, context, args: list[str]):
    if await admins_only_in_group(update):
        return
    watcher: traffic_alerts.Watcher = context.application.bot_data["watcher"]
    chat_id = update.effective_chat.id
    if args[0].lower() == "off":
        watcher.unsubscribe(chat_id)
        await update.message.reply_text("🔕 Traffic alerts off.")
        return
    rest = [a.lower() for a in args[1:]]
    option = next((a for a in rest if a in traffic_alerts.OPTIONS), "")
    canton = next((a.upper() for a in args[1:] if a.upper() in traffic.CANTONS), DEFAULT_CANTON)
    if not traffic.enabled():
        await update.message.reply_text("⚠️ OTD_API_KEY is missing — no alerts without it.")
        return
    sub = watcher.subscribe(chat_id, canton, option)
    kinds = ", ".join(CATEGORY_NAMES[c] for c in sub["cats"])
    await update.message.reply_text(
        f"🔔 Real-time alerts on — {canton}\n"
        f"You'll get: {kinds} (new ones, when they get worse and when they end).\n"
        f"Checked every 5 min.\n\n"
        "Options: /routes on snow · /routes on all · /routes on VD · /routes off\n"
        "Passes anywhere in Switzerland: /passes on")


async def traffic_loop(app: Application):
    """Every 5 min, compares the feed and sends alerts to subscribers."""
    watcher: traffic_alerts.Watcher = app.bot_data["watcher"]
    await asyncio.sleep(20)
    while True:
        try:
            if watcher.subs and traffic.enabled():
                situations = await traffic.fetch(app.bot_data["http"], force=True)
                events = watcher.compare(situations)
                if events:
                    log.info("traffic: %d events", len(events))
                for chat_id, sub in list(watcher.subs.items()):
                    mine = [e for e in events if watcher.wants(e, sub)]
                    if not mine:
                        continue
                    parts = [traffic_alerts.format_event(e) for e in mine[:12]]
                    if len(mine) > 12:
                        parts.append(f"… and {len(mine) - 12} more → /routes")
                    try:
                        await app.bot.send_message(int(chat_id), f"🚨 <b>Traffic {esc(sub.get('canton', ''))}</b>\n\n"
                                                   + "\n\n".join(parts),
                                                   parse_mode=ParseMode.HTML, disable_web_page_preview=True)
                    except Exception:
                        log.exception("traffic alert %s", chat_id)
        except Exception:
            log.exception("traffic loop")
        await asyncio.sleep(300)


# ---------------------------------------------------------------- mountain passes

PASS_ICON = {"closed": "⛔", "winter": "❄️", "accident": "💥", "works": "🚧", "traffic": "🚗",
             "other": "⚠️", "clear": "✅"}
PASS_ORDER = ["closed", "winter", "accident", "works", "traffic", "other", "clear"]
# Our pass names -> alpen-paesse.ch names
AP_NAMES = {"Grand-Saint-Bernard": "Grosser Sankt Bernhard", "Simplon": "Simplonpass", "Furka": "Furkapass",
            "Grimsel": "Grimselpass", "Nufenen / Novena": "Nufenenpass", "Gothard": "Gotthardpass",
            "Susten": "Sustenpass", "Oberalp": "Oberalppass", "Lukmanier": "Lukmanierpass",
            "San Bernardino": "San Bernardinopass", "Splügen": "Splügenpass", "Julier": "Julierpass",
            "Albula": "Albulapass", "Flüela": "Flüelapass", "Bernina": "Berninapass", "Maloja": "Malojapass",
            "Ofen / Fuorn": "Ofenpass", "Umbrail": "Umbrailpass", "Klausen": "Klausenpass",
            "Brünig": "Brünigpass"}


def _pass_line(p: dict, ap: dict) -> str:
    txt = f"{PASS_ICON[p['status']]} <b>{esc(p['name'])}</b>"
    sit = p["situation"]
    if sit and p["status"] != "clear":
        text = sit["text"] if len(sit["text"]) <= 220 else sit["text"][:220].rsplit(" ", 1)[0] + "…"
        txt += f"\n{esc(text)}"
        if sit.get("end"):
            txt += f"\n🕒 until {sit['end'].strftime('%d.%m %H:%M')}"
    else:
        txt += " — no closure in the feed"
    # alpen-paesse (only with permission)
    key = AP_NAMES.get(p["name"])
    if key and key in ap:
        a = ap[key]
        txt += f"\n📌 alpen-paesse: {esc(a['status'])}" + (f" (since {esc(a['since'])})" if a.get("since") else "")
    return txt


async def cmd_passes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/passes · /passes all · /passes on · /passes off"""
    if not authorized(update):
        return
    arg = " ".join(context.args).strip().lower()
    watcher: traffic_alerts.Watcher = context.application.bot_data["watcher"]
    if arg in ("on", "off"):
        if await admins_only_in_group(update):
            return
        on = arg == "on"
        watcher.set_passes(update.effective_chat.id, on)
        await update.message.reply_text(
            "🔔 Pass alerts on: you'll be told when a pass anywhere in Switzerland closes, has snow/ice or reopens."
            if on else "🔕 Pass alerts off.")
        return
    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    try:
        everything = await traffic.fetch(http(context))
    except traffic.TrafficError as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    except Exception as e:
        log.exception("passes")
        await update.message.reply_text(f"Error fetching traffic: {e}")
        return
    try:
        ap = await passes_ap.fetch(http(context))
    except Exception:
        log.exception("alpen-paesse")
        ap = {}
    names = list(traffic.PASSES) if arg == "all" else traffic.PASSES_VS
    passes = traffic.pass_status(everything, names)
    passes.sort(key=lambda p: PASS_ORDER.index(p["status"]))
    title = "all passes" if len(names) > len(traffic.PASSES_VS) else "Valais passes (/passes all for Switzerland)"
    footer = ("<i>Source: FEDRO / VMZ-CH. “No closure in the feed” = no active message; "
              "long-standing winter closures may not show up.</i>")
    if passes_ap.AUTHORIZED:
        footer += "\n<i>📌 alpen-paesse.ch status — © IG Alpenpässe, reproduced with permission.</i>"
    await reply(update, f"<b>🏔️ {title}</b>\n\n" + "\n\n".join(_pass_line(p, ap) for p in passes) + "\n\n" + footer)


# ---------------------------------------------------------------- public transport

async def transit_block(context, area: str) -> str:
    if not transit.KEY or area.upper() in traffic.CANTONS:
        return ""
    try:
        res = transit.filter_alerts(await transit.fetch(http(context)), [area])[:5]
    except Exception:
        log.exception("transit")
        return ""
    if not res:
        return ""
    return "<b>Public transport:</b>\n\n" + "\n\n".join(esc(transit.format_alert(a, 200)) for a in res)


async def cmd_postauto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/postauto · /postauto Anniviers · /postauto Grimentz · /postauto 451"""
    if not authorized(update):
        return
    arg = " ".join(context.args).strip()
    canton = DEFAULT_CANTON
    if arg.upper() in traffic.CANTONS:
        canton, arg = arg.upper(), ""
    terms = [arg] if arg else traffic.CANTONS.get(canton, [canton])
    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    try:
        res = transit.filter_alerts(await transit.fetch(http(context)), terms)
    except transit.TransitError as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    except Exception as e:
        log.exception("postauto")
        await update.message.reply_text(f"Error fetching disruptions: {e}")
        return
    title = arg or f"{canton} — {traffic.CANTON_NAMES.get(canton, canton)}"
    if not res:
        await update.message.reply_text(f"✅ {title}: no announced public transport disruptions.")
        return
    head = f"<b>🚌 Public transport — {esc(title)}</b>: {len(res)} disruption(s)"
    if len(res) > 15:
        head += ", showing 15"
    footer = "<i>Source: opentransportdata.swiss (GTFS-RT Service Alerts).</i>"
    await reply(update, "\n\n".join([head] + [esc(transit.format_alert(a)) for a in res[:15]] + [footer]))


# ---------------------------------------------------------------- chat, area, lookups

async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """End of shift: delete every scheduled message in this chat now."""
    if not authorized(update) or await admins_only_in_group(update):
        return
    chat_id = update.effective_chat.id
    this_chat = [x for x in _to_delete if x[0] == chat_id]
    this_chat.append([chat_id, update.message.message_id, 0])
    n = await delete_now(context.bot, this_chat)
    _to_delete[:] = [x for x in _to_delete if x[0] != chat_id]
    _save_queue()
    context.user_data.pop("streets", None)
    notice = await ExtBot.send_message(context.bot, chat_id, f"🧹 {n} messages deleted.",
                                       reply_markup=None if in_group(update) else GPS_KEYBOARD)
    await asyncio.sleep(5)
    await delete_now(context.bot, [[chat_id, notice.message_id, 0]])


async def cmd_area(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    arg = " ".join(context.args).strip()
    if arg.lower() in ("off", "clear", "0"):
        context.user_data.pop("area", None)
        await update.message.reply_text("Area cleared — searching the whole of Switzerland.")
    elif arg:
        parts = arg.split(maxsplit=1)
        context.user_data["area"] = {"postcode": parts[0], "locality": parts[1] if len(parts) > 1 else ""}
        await update.message.reply_text(f"Area: {arg}")
    else:
        a = area_of(context)
        txt = f"Current area: {a['postcode']} {a['locality']}" if a else "No area. Share your location or /area 1964."
        await update.message.reply_text(txt, reply_markup=GPS_KEYBOARD)


async def on_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    loc = update.message.location
    try:
        a = await sources.area_from_gps(loc.latitude, loc.longitude, http(context))
    except Exception as e:
        log.exception("gps")
        await update.message.reply_text(f"Error getting your area: {e}")
        return
    if not a:
        await update.message.reply_text("I couldn't find any buildings near that position.")
        return
    context.user_data["area"] = {"postcode": a["postcode"], "locality": a["locality"]}
    near = f"\nNear: {a['street']} {a['number']}".rstrip() if a.get("street") else ""
    await update.message.reply_text(
        f"📍 Area: {a['postcode']} {a['locality']}{near}\nNow just type the name.\n(/area off to clear)"
    )


async def cmd_street(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    text = " ".join(context.args)
    if not text:
        await update.message.reply_text("E.g. /street Route de Savoie 1964")
        return
    a = area_of(context)
    if a and not any(ch.isdigit() for ch in text.split()[-1]):
        text = f"{text} {a['postcode']}"
    await send_street_numbers(update, context, text)


async def send_street_numbers(update: Update, context, text: str):
    try:
        addresses = await sources.street_numbers(text, http(context))
    except Exception as e:
        log.exception("geo.admin")
        await update.effective_message.reply_text(f"Building register error: {e}")
        return
    if not addresses:
        await update.effective_message.reply_text(f"No addresses for “{text}”. Add the postcode.")
        return
    note = "\n\n(max. 50 — add the postcode to narrow it down)" if len(addresses) >= 50 else ""
    await reply(update, f"🔢 <b>{esc(text)}</b> — {len(addresses)} addresses:\n{esc(chr(10).join(addresses))}{note}")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not authorized(update):
        await q.answer()
        return
    await q.answer()
    if q.data.startswith("street:"):
        text = context.user_data.get("streets", {}).get(q.data[7:])
        if text:
            await send_street_numbers(update, context, text)
        else:
            await q.message.reply_text("Button expired — run the search again.")


async def cmd_company(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    who, where = split_query(" ".join(context.args))
    if not who:
        await update.message.reply_text("E.g. /company Migros ; Conthey")
        return
    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    c = http(context)
    res, notes = [], []
    if sources.zefix_enabled():
        try:
            z = await sources.zefix(who, c)
            if where:
                f = where.lower()
                z = [e for e in z if f in f"{e.get('zip')} {e.get('city')}".lower()] or z
            res += z
        except Exception as e:
            log.exception("zefix")
            notes.append(f"Zefix: error ({esc(e)})")
    try:
        res += await sources.osm(who, where, c)
    except Exception as e:
        log.exception("osm")
        notes.append(f"OpenStreetMap: error ({esc(e)})")
    if not res:
        await update.message.reply_text("Nothing found in the commercial register or on OpenStreetMap.")
        return
    blocks = [f"{len(res)} result(s)"] + notes + [format_result(i, d) for i, d in enumerate(res, 1)]
    await reply(update, "\n\n".join(blocks), keyboard(res, context))


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    if not label.ocr_available():
        await update.message.reply_text("OCR is not installed on the server (see README: tesseract).")
        return
    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    msg = update.message
    file = await (msg.photo[-1] if msg.photo else msg.document).get_file()
    data = bytes(await file.download_as_bytearray())
    try:
        await msg.delete()  # the photo leaves the chat right after it's downloaded
    except Exception:
        log.warning("could not delete the photo")

    try:
        text = await asyncio.to_thread(label.read_image, data)
    except Exception as e:
        log.exception("ocr")
        await msg.reply_text(f"OCR error: {e}")
        return
    info = label.parse(text)
    if not info:
        await msg.reply_text("I couldn't read the address. Take the photo closer, straight and with good light — or type: Name ; postcode")
        return

    read = ["📦 <b>Read on the label:</b>", esc(info["name"] or "(name?)"), esc(info["street"] or "(street?)"),
            esc(f"{info['postcode']} {info['locality']}")]
    if info["phone"]:
        read.append(f"📞 {esc(info['phone'])}  ← already on the label")
    read.append("<i>If I misread it, type: Name ; postcode</i>")
    await msg.reply_text("\n".join(read), parse_mode=ParseMode.HTML)

    if not info["name"]:
        if info["street"]:
            await send_street_numbers(update, context, f"{info['street']} {info['postcode']}")
        return
    extra_street = f"{info['street']} {info['postcode']}" if info["street"] else None
    res_text, markup = await search(info["name"], info["postcode"], f"{info['postcode']} {info['locality']}",
                                    context, extra_street)
    await reply(update, res_text, markup)


async def list_mode(update: Update, context, lines: list[str]):
    """List mode: one line per recipient, compact answer."""
    c = http(context)
    if len(lines) > MAX_LIST:
        await update.message.reply_text(f"Max {MAX_LIST} lines at a time — I'll do the first {MAX_LIST}.")
        lines = lines[:MAX_LIST]
    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)

    async def one(n, line):
        who, where = split_query(line)
        where, _ = resolve_where(where, context)
        try:
            total, res, _ = await sources.searchch_tolerant(who, where, c)
        except Exception as e:
            return f"<b>{n}. {esc(who)}</b>\n   ⚠️ error: {esc(e)}"
        if not res:
            return f"<b>{n}. {esc(who)}</b>\n   ❌ not found"
        d = res[0]
        street, locality = address_text(d)
        phone = f" · 📞 {esc(d['phone'])}" if d.get("phone") else ""
        more = f"  <i>(+{total - 1} others)</i>" if total > 1 else ""
        return f"<b>{n}. {esc(name_text(d))}</b>{more}\n   🏠 {esc(street or '?')}, {esc(locality)}{phone}"

    sem = asyncio.Semaphore(4)

    async def limited(n, l):
        async with sem:
            return await one(n, l)

    results = await asyncio.gather(*(limited(n, l) for n, l in enumerate(lines, 1)))
    found = sum("❌" not in r and "⚠️ error" not in r for r in results)
    await reply(update, f"📋 {found}/{len(lines)} found\n\n" + "\n\n".join(results))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    text = update.message.text.strip()
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if len(lines) > 1:
        await list_mode(update, context, lines)
        return

    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    who, where = split_query(text)
    if re.fullmatch(r"[\d\s+/().-]{9,}", who):
        description = where or ""  # phone number: don't apply the area
    else:
        where, description = resolve_where(where, context)
    try:
        res_text, markup = await search(who, where, description, context)
    except sources.SourceError as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    except Exception as e:
        log.exception("search")
        await update.message.reply_text(f"Error: {e}")
        return
    await reply(update, res_text, markup)


# ---------------------------------------------------------------- startup

async def on_startup(app: Application):
    app.bot_data["http"] = httpx.AsyncClient(timeout=15, follow_redirects=True)
    _load_queue()
    app.bot_data["delete_loop"] = asyncio.create_task(delete_loop(app))
    app.bot_data["notices"] = notices.State()
    app.bot_data["notices_lock"] = asyncio.Lock()
    app.bot_data["notices_loop"] = asyncio.create_task(notices_loop(app))
    app.bot_data["watcher"] = traffic_alerts.Watcher()
    app.bot_data["traffic_loop"] = asyncio.create_task(traffic_loop(app))
    log.info("OCR: %s | Zefix: %s | delete after %s h (%d pending)",
             label.ocr_available(), sources.zefix_enabled(), DELETE_AFTER_HOURS, len(_to_delete))


async def on_shutdown(app: Application):
    app.bot_data["delete_loop"].cancel()
    app.bot_data["notices_loop"].cancel()
    app.bot_data["traffic_loop"].cancel()
    await app.bot_data["http"].aclose()


def main():
    app = (
        Application.builder()
        .bot(SelfCleaningBot(TELEGRAM_TOKEN))
        .post_init(on_startup)
        .post_shutdown(on_shutdown)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(TypeHandler(Update, gatekeeper), group=-2)
    app.add_handler(TypeHandler(Update, track_incoming), group=-1)
    app.add_handler(CommandHandler("requests", access.cmd_requests))
    app.add_handler(CommandHandler("invite", access.cmd_invite))
    app.add_handler(CallbackQueryHandler(access.admin_button, pattern=r"^acd:"))
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler(["routes", "traffic"], cmd_routes))
    app.add_handler(CommandHandler("notices", cmd_notices))
    app.add_handler(CommandHandler(["passes", "cols"], cmd_passes))
    app.add_handler(CommandHandler(["postauto", "transit", "bus"], cmd_postauto))
    app.add_handler(CommandHandler("street", cmd_street))
    app.add_handler(CommandHandler("area", cmd_area))
    app.add_handler(CommandHandler("company", cmd_company))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^street:"))
    app.add_handler(MessageHandler(filters.LOCATION, on_location))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("Bot running")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
