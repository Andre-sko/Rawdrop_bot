"""
Bot access control.

- Admins (ADMIN_IDS): everything, and they decide on join requests.
- Group members (GROUP_ID): can use the bot in private. Leaving the group = losing access.
- Strangers: only see the access questionnaire.

Two ways in, both with a questionnaire:
  1. Invite: the group link with "approve new members". Whoever asks to join gets the questionnaire in private.
  2. Direct: whoever writes to the bot can request access. If accepted, they get a single-use link.
"""

import html
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ParseMode

log = logging.getLogger("access")

GROUP_ID = int(os.environ["GROUP_ID"]) if os.environ.get("GROUP_ID", "").lstrip("-").isdigit() else None
_ids = lambda v: {int(x) for x in os.environ.get(v, "").split(",") if x.strip().lstrip("-").isdigit()}
ADMIN_IDS = _ids("ADMIN_IDS") or _ids("ALLOWED_USER_IDS")
EXTRA_IDS = _ids("ALLOWED_USER_IDS")
REQUESTS_FILE = Path(os.environ.get("REQUESTS_FILE", "requests.json"))
DAYS_BETWEEN_REQUESTS = 7
LINK_VALID_H = 48
LEVEL_CACHE_S = 600
TZ = ZoneInfo("Europe/Zurich")

QUESTIONS = [
    "1/4 — Full name?",
    "2/4 — Which company do you deliver for (or what is your job)?",
    "3/4 — Which area do you work in? (e.g. Sion, Conthey, Upper Valais)",
    "4/4 — Who told you about the group?",
]
RULES = (
    "📜 <b>Group rules</b>\n"
    "• Customer addresses, names and phone numbers are looked up <b>in private</b> with the bot only.\n"
    "• The data is only for making the delivery — never share it outside.\n"
    "• In the group: traffic, passes, roadworks and notices.\n\n"
    "Do you accept these rules?"
)

esc = html.escape


def open_mode() -> bool:
    """With no admins and no group configured, the bot is open (as in the early versions)."""
    return not ADMIN_IDS and not GROUP_ID


# ---------------------------------------------------------------- requests (persistence)

def _load() -> dict:
    try:
        return json.loads(REQUESTS_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


_requests: dict = _load()


def _save():
    tmp = REQUESTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_requests, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(REQUESTS_FILE)


def request_of(uid: int) -> dict | None:
    return _requests.get(str(uid))


def pending() -> list[tuple[str, dict]]:
    return [(u, r) for u, r in _requests.items() if r.get("status") == "pending"]


# ---------------------------------------------------------------- levels

_level_cache: dict[int, tuple[str | None, float]] = {}


async def level(bot, uid: int) -> str | None:
    """'admin', 'group_admin', 'member' or None."""
    if open_mode():
        return "admin"
    if uid in ADMIN_IDS:
        return "admin"
    c = _level_cache.get(uid)
    if c and time.time() - c[1] < LEVEL_CACHE_S:
        return c[0]
    res = "member" if uid in EXTRA_IDS else None
    if GROUP_ID:
        try:
            m = await bot.get_chat_member(GROUP_ID, uid)
            if m.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
                res = "group_admin"
            elif m.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED):
                res = res or "member"
        except Exception:
            pass  # not in the group
    _level_cache[uid] = (res, time.time())
    return res


def forget(uid: int):
    _level_cache.pop(uid, None)


# ---------------------------------------------------------------- questionnaire

def _user_card(user) -> str:
    name = " ".join(x for x in [user.first_name, user.last_name] if x)
    return f"{name}" + (f" (@{user.username})" if user.username else "") + f" · id {user.id}"


async def _ask(bot, uid: int, r: dict):
    step = r["step"]
    if step < len(QUESTIONS):
        await bot.send_message(uid, QUESTIONS[step])
    else:
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ I accept", callback_data="acq:rules:yes"),
            InlineKeyboardButton("❌ I don't accept", callback_data="acq:rules:no"),
        ]])
        await bot.send_message(uid, RULES, parse_mode=ParseMode.HTML, reply_markup=keyboard)


def _start(user, via: str) -> dict:
    r = {
        "status": "questions", "step": 0, "answers": [], "via": via,
        "telegram": _user_card(user), "started": time.time(),
    }
    _requests[str(user.id)] = r
    _save()
    return r


async def handle_stranger(update: Update, context) -> None:
    """Everything a stranger writes in private goes through here."""
    user = update.effective_user
    bot = context.bot
    r = request_of(user.id)
    q = update.callback_query

    if q:
        await q.answer()
        if q.data == "acq:start":
            if r and r.get("status") == "pending":
                await bot.send_message(user.id, "⏳ Your request is already being reviewed.")
                return
            via = "invite" if r and r.get("via") == "invite" and r.get("status") == "questions" else "direct"
            r = _start(user, via=via)
            await bot.send_message(user.id, "I'll ask you 4 quick questions and show you the rules. Then an admin decides.")
            await _ask(bot, user.id, r)
        elif q.data.startswith("acq:rules:") and r and r.get("status") == "questions" and r["step"] >= len(QUESTIONS):
            if q.data.endswith("yes"):
                r["status"] = "pending"
                r["submitted"] = time.time()
                _save()
                await q.edit_message_reply_markup(None)
                await bot.send_message(user.id, "✅ Request sent. You'll get the answer here as soon as an admin decides.")
                await notify_admins(bot, user.id, r)
            else:
                r["status"] = "withdrawn"
                _save()
                await q.edit_message_reply_markup(None)
                await bot.send_message(user.id, "OK, request cancelled. You can't join without accepting the rules.")
        return

    msg = update.effective_message
    if not msg:
        return
    text = (msg.text or "").strip()

    # in the middle of the questionnaire
    if r and r.get("status") == "questions" and r["step"] < len(QUESTIONS):
        if not text or text.startswith("/"):
            await bot.send_message(user.id, "Please answer with text:\n" + QUESTIONS[r["step"]])
            return
        r["answers"].append(text[:300])
        r["step"] += 1
        _save()
        await _ask(bot, user.id, r)
        return

    if r and r.get("status") == "pending":
        await bot.send_message(user.id, "⏳ Your request is being reviewed. You'll get the answer here.")
        return
    if r and r.get("status") == "refused":
        again = r.get("decided", 0) + DAYS_BETWEEN_REQUESTS * 86400
        if time.time() < again:
            date = datetime.fromtimestamp(again, TZ).strftime("%d.%m")
            await bot.send_message(user.id, f"Your request was refused. You can ask again from {date}.")
            return
    if r and r.get("status") == "accepted" and GROUP_ID:
        await bot.send_message(user.id, "Your request was accepted, but you're not in the group. Use the link I sent you "
                                        "or ask an admin for a new one.")
        return

    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("📝 Request access", callback_data="acq:start")]])
    await bot.send_message(
        user.id,
        "👋 This bot is private, for the delivery drivers' group.\n"
        "To request access, answer a short questionnaire.",
        reply_markup=keyboard,
    )


async def join_request(update: Update, context) -> None:
    """Someone asked to join the group through the invite link (with approval)."""
    jr = update.chat_join_request
    if not GROUP_ID or jr.chat.id != GROUP_ID:
        return
    user = jr.from_user
    r = _start(user, via="invite")
    try:
        await context.bot.send_message(
            jr.user_chat_id,
            "👋 We got your request to join the group.\n"
            "Before we approve it, answer 4 quick questions and confirm the rules.",
        )
        await _ask(context.bot, user.id, r)
    except Exception:
        log.exception("could not write to %s", user.id)
        r["status"] = "pending"
        r["answers"] = ["(could not send the questionnaire)"]
        _save()
        await notify_admins(context.bot, user.id, r)


# ---------------------------------------------------------------- admin decisions

def _request_text(uid: str | int, r: dict) -> str:
    via = {"invite": "🔗 group invite link", "direct": "💬 wrote to the bot"}.get(r.get("via"), r.get("via"))
    lines = ["📝 <b>Access request</b>", f"👤 {esc(r['telegram'])}", f"Came in via: {via}", ""]
    for question, answer in zip(QUESTIONS, r.get("answers", [])):
        lines.append(f"<b>{esc(question.split(' — ', 1)[-1])}</b>\n{esc(answer)}")
    if r.get("status") == "pending" and r.get("answers") and r.get("step", 0) >= len(QUESTIONS):
        lines.append("\n✅ Accepted the rules")
    return "\n".join(lines)


def _buttons(uid) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Accept", callback_data=f"acd:ok:{uid}")],
        [InlineKeyboardButton("❌ Refuse with note", callback_data=f"acd:note:{uid}"),
         InlineKeyboardButton("🚫 Refuse", callback_data=f"acd:no:{uid}")],
    ])


async def notify_admins(bot, uid, r: dict):
    r.setdefault("cards", [])
    for admin in ADMIN_IDS:
        try:
            m = await bot.send_message(admin, _request_text(uid, r), parse_mode=ParseMode.HTML,
                                       reply_markup=_buttons(uid))
            r["cards"].append([admin, m.message_id])
        except Exception:
            log.exception("could not notify admin %s", admin)
    _save()


async def _close_cards(bot, r: dict, outcome: str):
    for chat_id, mid in r.get("cards", []):
        try:
            await bot.edit_message_text(_request_text("", r) + f"\n\n{outcome}", chat_id=chat_id, message_id=mid,
                                        parse_mode=ParseMode.HTML)
        except Exception:
            pass


async def accept(bot, uid: str, by: str) -> str:
    r = _requests[uid]
    if r.get("via") == "invite" and GROUP_ID:
        try:
            await bot.approve_chat_join_request(GROUP_ID, int(uid))
            notice = "✅ Your request was accepted — you're in the group. Welcome! Type /help to see what the bot does."
        except Exception:
            r["via"] = "direct"  # the join request expired: send a link instead
    if r.get("via") != "invite" or not GROUP_ID:
        if GROUP_ID:
            link = await bot.create_chat_invite_link(
                GROUP_ID, member_limit=1, name=f"access {uid}"[:32],
                expire_date=datetime.now(TZ) + timedelta(hours=LINK_VALID_H))
            notice = (f"✅ Your request was accepted!\nJoin the group with this link (works once, valid for "
                      f"{LINK_VALID_H} h):\n{link.invite_link}\n\nOnce you've joined, you can use the bot here in private.")
        else:
            notice = "✅ Your request was accepted! You can now use the bot. Type /help."
    r.update(status="accepted", decided=time.time(), by=by)
    _save()
    forget(int(uid))
    await bot.send_message(int(uid), notice, disable_web_page_preview=True)
    await _close_cards(bot, r, f"✅ <b>Accepted</b> by {esc(by)}")
    return "accepted"


async def refuse(bot, uid: str, by: str, note: str | None) -> str:
    r = _requests[uid]
    if r.get("via") == "invite" and GROUP_ID:
        try:
            await bot.decline_chat_join_request(GROUP_ID, int(uid))
        except Exception:
            pass
    r.update(status="refused", decided=time.time(), by=by, note=note or "")
    _save()
    text = "❌ Your access request was refused."
    if note:
        text += f"\n\nNote from the admin:\n{note}"
    try:
        await bot.send_message(int(uid), text)
    except Exception:
        log.exception("could not tell %s about the refusal", uid)
    await _close_cards(bot, r, f"❌ <b>Refused</b> by {esc(by)}" + (f"\nNote: {esc(note)}" if note else ""))
    return "refused"


async def admin_button(update: Update, context) -> None:
    q = update.callback_query
    if q.from_user.id not in ADMIN_IDS:
        await q.answer("Admins only.", show_alert=True)
        return
    _, action, uid = q.data.split(":", 2)
    r = _requests.get(uid)
    if not r or r.get("status") != "pending":
        await q.answer("This request has already been decided.", show_alert=True)
        return
    await q.answer()
    by = q.from_user.first_name or str(q.from_user.id)
    if action == "ok":
        await accept(context.bot, uid, by)
    elif action == "no":
        await refuse(context.bot, uid, by, None)
    elif action == "note":
        context.user_data["note_for"] = uid
        await context.bot.send_message(
            q.from_user.id, f"✍️ Write the refusal note for {r['telegram']} (or /cancel):",
            reply_markup=ForceReply(selective=True))


async def admin_note(update: Update, context) -> bool:
    """If the admin was writing a refusal note, handle it. Returns True if the message was used."""
    uid = context.user_data.get("note_for")
    msg = update.message
    if not uid or not msg or update.effective_chat.type != "private":
        return False
    context.user_data.pop("note_for", None)
    if (msg.text or "").strip().lower() in ("/cancel", "cancel"):
        await msg.reply_text("OK, cancelled. The request is still pending.")
        return True
    r = _requests.get(uid)
    if not r or r.get("status") != "pending":
        await msg.reply_text("This request has already been decided.")
        return True
    await refuse(context.bot, uid, update.effective_user.first_name or "admin", (msg.text or "").strip()[:800])
    await msg.reply_text("Sent. ❌")
    return True


# ---------------------------------------------------------------- admin commands

async def cmd_requests(update: Update, context) -> None:
    if update.effective_user.id not in ADMIN_IDS:
        return
    items = pending()
    if not items:
        await update.message.reply_text("No pending requests.")
        return
    for uid, r in items:
        await update.message.reply_text(_request_text(uid, r), parse_mode=ParseMode.HTML, reply_markup=_buttons(uid))


async def cmd_invite(update: Update, context) -> None:
    """Single-use link to join directly (no questionnaire) — for people you already know."""
    if update.effective_user.id not in ADMIN_IDS or update.effective_chat.type != "private":
        return
    if not GROUP_ID:
        await update.message.reply_text("Set GROUP_ID first (use /groupid inside the group).")
        return
    link = await context.bot.create_chat_invite_link(
        GROUP_ID, member_limit=1, name="direct invite",
        expire_date=datetime.now(TZ) + timedelta(hours=LINK_VALID_H))
    await update.message.reply_text(
        f"🔗 Single-use link, valid for {LINK_VALID_H} h (joins directly, no questionnaire):\n{link.invite_link}\n\n"
        "For people you don't know, share the group link with “approve new members” turned on instead — "
        "that way they go through the questionnaire.", disable_web_page_preview=True)
